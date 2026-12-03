//! Local, single-account wallet management for a private user directory.
mod bridge;
mod payment;
pub use payment::{Payment, Recovery};

use anyhow::{bail, ensure, Context, Result};
use argon2::{Algorithm, Argon2, Params, Version};
use bip39::{Language, Mnemonic};
use bridge::{call, helper, Request, VERSION};
use rand::{rngs::OsRng, RngCore};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    fs::{self, DirBuilder, File, OpenOptions},
    io::Write,
    os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
};
use url::{Host, Url};
use zeroize::Zeroizing;
use zovereign_core::config::atomic_json;

/// Generate a 24-word English BIP39 phrase using OS entropy.
///
/// # Errors
/// Returns an error when entropy or phrase encoding is unavailable.
pub fn new_phrase() -> Result<Zeroizing<String>> {
    let mut entropy = Zeroizing::new([0_u8; 32]);
    OsRng.try_fill_bytes(entropy.as_mut())?;
    Ok(Zeroizing::new(
        Mnemonic::from_entropy(&*entropy)?.to_string(),
    ))
}

/// Validate and normalize a supported English BIP39 recovery phrase.
///
/// # Errors
/// Rejects invalid word lists or checksums.
pub fn recovery_phrase(input: &str) -> Result<Zeroizing<String>> {
    let phrase = Mnemonic::parse_in(Language::English, input)
        .map_err(|_| anyhow::anyhow!("Invalid English recovery phrase or checksum"))?;
    Ok(Zeroizing::new(phrase.to_string()))
}

/// Decrypt an age-encrypted mnemonic backup into memory.
///
/// # Errors
/// Rejects incorrect passphrases, malformed envelopes and invalid recovery phrases.
pub fn read_backup(path: &Path, password: &str) -> Result<Zeroizing<String>> {
    use std::io::Read as _;
    ensure!(!password.is_empty(), "Enter the original backup passphrase");
    let identity = age::scrypt::Identity::new(password.to_owned().into());
    let file = File::open(path)?;
    ensure!(
        file.metadata()?.len() < 64 * 1024,
        "Unexpected wallet backup size"
    );
    let identity_ref: &dyn age::Identity = &identity;
    let reader = age::Decryptor::new(file)
        .context("Cannot read the encrypted wallet backup")?
        .decrypt(std::iter::once(identity_ref))
        .context("Could not unlock the wallet backup. Check the original backup passphrase")?;
    let mut words = Zeroizing::new(String::new());
    reader.take(1024).read_to_string(&mut words)?;
    recovery_phrase(&words)
}

/// Source of the single local account.
pub enum Source<'a> {
    /// New account at the synchronized tip.
    New(&'a str),
    /// Recover the first account derived from a phrase.
    Restore(&'a str),
    /// Track an account using its unified full viewing key.
    View(&'a str),
}
impl std::fmt::Debug for Source<'_> {
    fn fmt(&self, fmt: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        fmt.write_str("Wallet account source (redacted)")
    }
}

/// Operations available on an existing encrypted wallet.
#[derive(Debug)]
pub enum Read<'a> {
    /// Synchronize to the observed tip or an explicit (height, display hash).
    Sync(Option<(u32, &'a str)>),
    /// Return a shielded receiving address.
    Address,
    /// Return a public address for depositing transparent funds.
    TransparentAddress,
    /// Read amounts and the local scan height.
    Balance,
    /// Read transaction history at the local scan height.
    History,
}

#[derive(Serialize, Deserialize)]
struct Profile {
    format: u8,
    endpoint: String,
    salt: String,
    version: String,
    database: String,
}

fn key(passphrase: &str, salt: &[u8]) -> Result<Zeroizing<String>> {
    let mut bytes = Zeroizing::new([0_u8; 32]);
    let params = Params::new(64 * 1024, 3, 1, Some(32))
        .map_err(|_| anyhow::anyhow!("Invalid KDF parameters"))?;
    Argon2::new(Algorithm::Argon2id, Version::V0x13, params)
        .hash_password_into(passphrase.as_bytes(), salt, bytes.as_mut())
        .map_err(|_| anyhow::anyhow!("Derive wallet key"))?;
    Ok(Zeroizing::new(hex::encode(bytes.as_slice())))
}

fn validate_endpoint(endpoint: &str) -> Result<()> {
    let url = Url::parse(endpoint)?;
    let local = matches!(url.host(), Some(Host::Ipv4(ip)) if ip.is_loopback())
        || matches!(url.host(), Some(Host::Ipv6(ip)) if ip.is_loopback());
    ensure!(
        url.host().is_some()
            && (url.scheme() == "https" || (local && url.scheme() == "http"))
            && url.username().is_empty()
            && url.password().is_none()
            && url.path() == "/"
            && url.query().is_none()
            && url.fragment().is_none(),
        "Use a TLS wallet server endpoint or HTTP on a numeric loopback address"
    );
    Ok(())
}

fn backup(dir: &Path, phrase: &str, passphrase: &str) -> Result<()> {
    let file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(dir.join("recovery.age"))?;
    let mut encrypted =
        age::Encryptor::with_user_passphrase(passphrase.to_owned().into()).wrap_output(file)?;
    encrypted.write_all(phrase.as_bytes())?;
    encrypted.finish()?.sync_all()?;
    Ok(())
}

/// An exclusive wallet session. The process lock is released on drop.
#[derive(Debug)]
pub struct Wallet {
    root: PathBuf,
    _lock: File,
}
struct Unlocked {
    endpoint: String,
    db: PathBuf,
    key: Zeroizing<String>,
    bundle: PathBuf,
}
impl Unlocked {
    fn request<'a>(&'a self, action: &'a str) -> Request<'a> {
        Request {
            protocol: 1,
            action,
            endpoint: &self.endpoint,
            db: &self.db,
            key: &self.key,
            secret: None,
            birthday: None,
            height: None,
            hash: None,
        }
    }
}

impl Wallet {
    /// Check that the bundled SDK can take a crash-safe database lock on this host.
    ///
    /// # Errors
    /// Returns an error on unsupported hosts or if the required system utility is missing.
    pub fn check_host() -> Result<()> {
        ensure!(
            cfg!(any(target_arch = "x86_64", target_arch = "aarch64")),
            "Wallet bundles require AMD64 or ARM64"
        );
        match std::env::consts::OS {
            "linux" => ensure!(
                Path::new("/usr/bin/flock").is_file(),
                "Install util-linux for /usr/bin/flock"
            ),
            "macos" => ensure!(
                Path::new("/usr/bin/perl").is_file(),
                "The Mac wallet requires the system /usr/bin/perl for database locking"
            ),
            _ => bail!("Persistent wallets require Linux or macOS"),
        }
        Ok(())
    }

    /// Open a private profile root, taking its exclusive lock.
    ///
    /// # Errors
    /// Rejects unsupported hosts, public directories and competing owners.
    pub fn open(root: &Path) -> Result<Self> {
        Self::check_host()?;
        DirBuilder::new().recursive(true).mode(0o700).create(root)?;
        let meta = fs::symlink_metadata(root)?;
        ensure!(
            meta.is_dir() && meta.permissions().mode() & 0o077 == 0,
            "Choose a private wallet directory (mode 0700)"
        );
        let root = root.canonicalize()?;
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .open(root.join("session.lock"))?;
        lock.try_lock()
            .context("Wallet is in use by another command")?;
        Ok(Self { root, _lock: lock })
    }

    /// Check whether a wallet is already installed.
    pub fn exists(&self) -> bool {
        self.root.join("profile").exists()
    }

    /// Read the saved endpoint for a new or existing profile.
    ///
    /// # Errors
    /// Returns a storage or validation error for an unreadable or malformed record.
    pub fn saved_endpoint(&self) -> Result<Option<String>> {
        let endpoint = if self.exists() {
            let meta: Profile =
                serde_json::from_reader(File::open(self.root.join("profile/profile.json"))?)?;
            ensure!(meta.format == 1, "Unsupported wallet profile format");
            meta.endpoint
        } else {
            match File::open(self.root.join("endpoint.json")) {
                Ok(file) => serde_json::from_reader(file)?,
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
                Err(error) => return Err(error.into()),
            }
        };
        validate_endpoint(&endpoint)?;
        Ok(Some(endpoint))
    }

    /// Remember a verified wallet route under the exclusive profile lock.
    ///
    /// # Errors
    /// Rejects unsupported URLs and invalid profile formats. A failed write preserves the old endpoint.
    pub fn save_endpoint(&self, endpoint: &str) -> Result<()> {
        validate_endpoint(endpoint)?;
        if self.exists() {
            let path = self.root.join("profile/profile.json");
            let mut profile: Value = serde_json::from_reader(File::open(&path)?)?;
            ensure!(
                profile["format"] == 1 && profile["endpoint"].is_string(),
                "Invalid wallet profile"
            );
            profile["endpoint"] = Value::String(endpoint.to_owned());
            atomic_json(&path, &profile)?;
        } else {
            atomic_json(&self.root.join("endpoint.json"), &endpoint)?;
        }
        Ok(())
    }

    /// Verify the configured node and capture its mainnet height before showing new recovery words.
    ///
    /// # Errors
    /// Returns installer, transport or network-identity errors.
    pub fn tip(&self, endpoint: &str) -> Result<u64> {
        validate_endpoint(endpoint)?;
        let bundle = helper(&self.root, VERSION)?;
        let request = serde_json::json!({ "protocol": 1, "action": "tip", "endpoint": endpoint });
        call(&bundle, &request, &mut |_| {})?["height"]
            .as_u64()
            .context("Missing mainnet block height")
    }

    /// Build a new encrypted wallet privately and publish it after SDK creation succeeds.
    ///
    /// # Errors
    /// Rejects occupied profiles and returns installer, encryption, or SDK failures.
    pub fn create(
        &self,
        source: Source<'_>,
        endpoint: &str,
        birthday: Option<u32>,
        password: &str,
        progress: &mut dyn FnMut(u64),
    ) -> Result<Value> {
        ensure!(!self.exists(), "A wallet already exists in this directory");
        validate_endpoint(endpoint)?;
        ensure!(!password.is_empty(), "A wallet passphrase is required");
        let bundle = helper(&self.root, VERSION)?;
        let stage = tempfile::tempdir_in(&self.root)?;
        let mut salt = [0_u8; 16];
        OsRng.try_fill_bytes(&mut salt)?;
        let derived = key(password, &salt)?;
        let (action, secret) = match source {
            Source::New(phrase) => ("init", phrase),
            Source::Restore(phrase) => ("restore", phrase),
            Source::View(view) => ("watch", view),
        };
        if !matches!(source, Source::View(_)) {
            backup(stage.path(), secret, password)?;
        }
        let db = stage.path().join("db-first");
        let req = Request {
            protocol: 1,
            action,
            secret: Some(secret),
            endpoint,
            db: &db,
            key: &derived,
            birthday,
            height: None,
            hash: None,
        };
        let value = call(&bundle, &req, progress)?;
        atomic_json(
            &stage.path().join("profile.json"),
            &Profile {
                format: 1,
                endpoint: endpoint.into(),
                salt: hex::encode(salt),
                version: VERSION.into(),
                database: "db-first".into(),
            },
        )?;
        fs::rename(stage.path(), self.root.join("profile"))?;
        File::open(&self.root)?.sync_all()?;
        Ok(value)
    }

    fn unlock(&self, password: &str, progress: &mut dyn FnMut(u64)) -> Result<Unlocked> {
        let profile_dir = self.root.join("profile");
        let meta = profile_dir.join("profile.json");
        let mut profile: Profile = serde_json::from_reader(
            File::open(&meta).context("No wallet. Run wallet init, restore or watch first")?,
        )?;
        ensure!(
            profile.format == 1
                && profile.database.starts_with("db-")
                && profile
                    .database
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-'),
            "Unknown wallet storage format"
        );
        validate_endpoint(&profile.endpoint)?;
        let salt: [u8; 16] = hex::decode(&profile.salt)?
            .try_into()
            .map_err(|_| anyhow::anyhow!("Invalid wallet salt"))?;
        let derived = key(password, &salt)?;
        let bundle = helper(&self.root, VERSION)?;
        let mut db = profile_dir.join(&profile.database);
        ensure!(db.is_dir(), "Wallet database directory is missing");
        if profile.version != VERSION {
            let old = helper(&self.root, &profile.version)?;
            let parse = |s: &str| {
                s.split('.')
                    .map(str::parse::<u32>)
                    .collect::<Result<Vec<_>, _>>()
            };
            ensure!(
                parse(VERSION)? > parse(&profile.version)?,
                "Wallet was opened by a newer CLI"
            );
            let stage = tempfile::Builder::new()
                .prefix("db-")
                .tempdir_in(&profile_dir)?;
            // The SDK itself takes this flock even if the Rust parent was interrupted.
            let guard = OpenOptions::new()
                .read(true)
                .write(true)
                .open(db.join("owner.lock"))?;
            guard
                .try_lock()
                .context("Close the wallet before upgrading")?;
            let status = std::process::Command::new("/bin/cp")
                .args(["-a", "--"])
                .arg(db.join("."))
                .arg(stage.path())
                .status()?;
            ensure!(
                status.success(),
                "Could not copy the closed wallet for upgrade"
            );
            let probe = Request {
                protocol: 1,
                action: "probe",
                endpoint: &profile.endpoint,
                db: stage.path(),
                key: &derived,
                birthday: None,
                secret: None,
                height: None,
                hash: None,
            };
            let baseline = call(&old, &probe, progress)?;
            ensure!(
                call(&bundle, &probe, progress)? == baseline,
                "Wallet upgrade changed account or balance during reopen"
            );
            db = stage.keep();
            profile.version = VERSION.to_owned();
            profile.database = db
                .file_name()
                .and_then(|s| s.to_str())
                .context("Invalid staged wallet path")?
                .into();
            atomic_json(&meta, &profile)?;
        }
        Ok(Unlocked {
            endpoint: profile.endpoint,
            db,
            key: derived,
            bundle,
        })
    }

    /// Query or synchronize the active database; upgrade on a closed snapshot first.
    ///
    /// # Errors
    /// Returns errors on incorrect passphrases, incompatible upgrades and incomplete scans.
    pub fn read(
        &self,
        op: Read<'_>,
        password: &str,
        progress: &mut dyn FnMut(u64),
    ) -> Result<Value> {
        let unlocked = self.unlock(password, progress)?;
        let mut req = unlocked.request("");
        req.action = match op {
            Read::Address => "address",
            Read::TransparentAddress => "transparentAddress",
            Read::Balance => "balance",
            Read::History => "history",
            Read::Sync(target) => {
                if let Some((height, hash)) = target {
                    ensure!(
                        hash.len() == 64 && hash.bytes().all(|c| c.is_ascii_hexdigit()),
                        "Expected a 64-digit block hash"
                    );
                    req.height = Some(height);
                    req.hash = Some(hash);
                }
                "sync"
            }
        };
        call(&unlocked.bundle, &req, progress)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn private_transport_and_phrase() -> Result<()> {
        for bad in [
            "http://server.example:9067",
            "https://user:secret@host",
            "ftp://127.0.0.1",
            "https://example.org/p?q",
        ] {
            ensure!(validate_endpoint(bad).is_err(), "Accepted invalid endpoint");
        }
        for good in [
            "http://127.0.0.1:9067",
            "http://[::1]:9067",
            "https://wallet.example:443",
        ] {
            validate_endpoint(good)?;
        }
        let phrase = new_phrase()?;
        ensure!(phrase.split_whitespace().count() == 24, "Phrase length");
        ensure!(
            recovery_phrase(&phrase)?.as_str() == phrase.as_str(),
            "Phrase round trip"
        );
        Ok(())
    }
}
