use anyhow::{ensure, Context, Result};
use clap::{Args, Subcommand};
use serde_json::Value;
use std::{
    env,
    fs::OpenOptions,
    io::{BufRead, BufReader, Write},
    path::PathBuf,
};
use zeroize::Zeroizing;
use zovereign_wallet::{
    new_phrase, read_backup, recovery_phrase, Payment, Read, Recovery as PaymentRecovery, Source,
};

#[derive(Args)]
pub(super) struct Wallet {
    /// Private profile directory (default: XDG_DATA_HOME/zovereign/wallet).
    #[arg(long, global = true)]
    wallet_dir: Option<PathBuf>,
    #[command(subcommand)]
    command: Action,
}

#[derive(Args)]
struct Endpoint {
    /// Wallet server (ztreamer or lightwalletd) URL. Plaintext is allowed only on numeric loopback.
    #[arg(long)]
    endpoint: Option<String>,
}

#[derive(Args)]
struct Recovery {
    #[command(flatten)]
    node: Endpoint,
    /// Start at or before the first transaction belonging to the account.
    #[arg(
        long,
        conflicts_with = "full_scan",
        required_unless_present = "full_scan"
    )]
    birthday: Option<u32>,
    /// Recover all supported shielded history.
    #[arg(long)]
    full_scan: bool,
}

#[derive(Subcommand)]
enum Action {
    /// Create one account, confirm its recovery phrase, and encrypt the wallet.
    Init(Endpoint),
    /// Restore the first account from an English phrase or its encrypted backup.
    Restore {
        #[command(flatten)]
        options: Recovery,
        /// Read a passphrase-encrypted Zovereign recovery.age file.
        #[arg(long)]
        backup: Option<PathBuf>,
    },
    /// Import a unified full viewing key via a hidden prompt.
    Watch(Recovery),
    /// Download compact blocks and scan locally. Target a specific block with both options.
    Sync {
        #[arg(long, requires = "hash")]
        height: Option<u32>,
        #[arg(long, requires = "height")]
        hash: Option<String>,
    },
    /// Show the account's shielded receiving address.
    Address {
        /// Show an owned public deposit address for subsequent shielding.
        #[arg(long)]
        transparent: bool,
    },
    /// Review and sign one payment. Accepts an address or a single-recipient ZIP 321 URI.
    Send {
        recipient: String,
        /// Exact amount in ZEC (omit for a URI containing an amount).
        amount: Option<String>,
        /// Enter a private text memo at the terminal.
        #[arg(long)]
        memo: bool,
        /// Stable ID for one payment intent.
        #[arg(long)]
        request_id: Option<String>,
    },
    /// Review and shield eligible owned transparent funds.
    Shield {
        #[arg(long)]
        request_id: Option<String>,
    },
    /// Inspect the payment journal, or act on one recorded operation.
    Resume {
        /// Journal operation ID or recorded transaction ID. Omit to list operations.
        #[arg(value_name = "OPERATION_ID_OR_TXID")]
        operation_id: Option<String>,
        /// Review and retry the original finalized transaction bytes.
        #[arg(long, requires = "operation_id", conflicts_with = "abandon")]
        retry: bool,
        /// Release an unbuilt proposal's locks after review.
        #[arg(long, requires = "operation_id")]
        abandon: bool,
    },
    /// Show local balances in zatoshis and their scan height.
    Balance,
    /// Show locally recorded wallet transactions.
    History,
}

fn hidden(prompt: &str) -> Result<Zeroizing<String>> {
    Ok(Zeroizing::new(rpassword::prompt_password(prompt).context(
        "Open a private interactive terminal for wallet input",
    )?))
}

fn approve(review: &Value) -> Result<bool> {
    let mut tty = OpenOptions::new()
        .read(true)
        .write(true)
        .open("/dev/tty")
        .context("A private terminal is required for payment approval")?;
    // JSON escapes terminal control characters. Escape non-ASCII too (including bidi text in memos).
    let mut display = String::new();
    for character in serde_json::to_string_pretty(review)?.chars() {
        if character.is_ascii() && character != '\x7f' {
            display.push(character);
        } else {
            display.extend(character.escape_unicode());
        }
    }
    writeln!(tty, "{display}")?;
    write!(
        tty,
        "Type approve to authorize this exact action, or press Enter to cancel: "
    )?;
    tty.flush()?;
    let mut line = String::new();
    BufReader::new(&tty).read_line(&mut line)?;
    Ok(line.trim_end() == "approve")
}

pub(super) fn open(path: Option<&std::path::Path>) -> Result<zovereign_wallet::Wallet> {
    let root = match path {
        Some(path) => path.to_owned(),
        None => {
            let base = env::var_os("XDG_DATA_HOME")
                .map(PathBuf::from)
                .filter(|p| p.is_absolute())
                .or_else(|| {
                    env::var_os("HOME").map(|home| PathBuf::from(home).join(".local/share"))
                })
                .context("Set HOME or --wallet-dir")?;
            base.join("zovereign/wallet")
        }
    };
    zovereign_wallet::Wallet::open(&root)
}

impl Endpoint {
    fn resolve(&self, wallet: &zovereign_wallet::Wallet) -> Result<String> {
        match &self.endpoint {
            Some(url) => Ok(url.clone()),
            None => Ok(wallet
                .saved_endpoint()?
                .unwrap_or_else(|| "http://127.0.0.1:9067".to_owned())),
        }
    }
}

pub(super) fn run(command: &Wallet) -> Result<Value> {
    let wallet = open(command.wallet_dir.as_deref())?;
    let creating = matches!(
        command.command,
        Action::Init(_) | Action::Restore { .. } | Action::Watch(_)
    );
    if creating {
        ensure!(!wallet.exists(), "Wallet already exists");
    } else {
        ensure!(
            wallet.exists(),
            "No wallet here. Use wallet init, restore or watch first"
        );
    }
    if let Action::Init(options) = &command.command {
        eprintln!(
            "Connected to mainnet at block {}",
            wallet.tip(&options.resolve(&wallet)?)?
        );
    }
    let password = hidden("Wallet encryption passphrase: ")?;
    ensure!(!password.is_empty(), "Enter a nonempty wallet passphrase");
    if creating {
        ensure!(
            password.as_str() == hidden("Confirm wallet encryption passphrase: ")?.as_str(),
            "Passphrases differ"
        );
    }
    let mut progress = |height| eprintln!("Scanned through block {height}");
    match &command.command {
        Action::Init(options) => {
            let phrase = new_phrase()?;
            let mut tty = OpenOptions::new().write(true).open("/dev/tty")?;
            writeln!(
                tty,
                "Write down these 24 recovery words privately and in order:\n{}",
                phrase.as_str()
            )?;
            let confirmation = hidden("Re-enter all 24 words to confirm your backup: ")?;
            ensure!(
                recovery_phrase(&confirmation)?.as_str() == phrase.as_str(),
                "Backup confirmation differs"
            );
            wallet.create(
                Source::New(&phrase),
                &options.resolve(&wallet)?,
                None,
                &password,
                &mut progress,
            )
        }
        Action::Restore { options, backup } => {
            let phrase = match backup {
                Some(path) => read_backup(path, &hidden("Original backup passphrase: ")?)?,
                None => recovery_phrase(&hidden("English recovery phrase: ")?)?,
            };
            wallet.create(
                Source::Restore(&phrase),
                &options.node.resolve(&wallet)?,
                options.birthday,
                &password,
                &mut progress,
            )
        }
        Action::Watch(options) => {
            let view = hidden("Unified full viewing key: ")?;
            wallet.create(
                Source::View(&view),
                &options.node.resolve(&wallet)?,
                options.birthday,
                &password,
                &mut progress,
            )
        }
        Action::Sync { height, hash } => wallet.read(
            Read::Sync(height.zip(hash.as_deref())),
            &password,
            &mut progress,
        ),
        Action::Address { transparent } => wallet.read(
            if *transparent {
                Read::TransparentAddress
            } else {
                Read::Address
            },
            &password,
            &mut progress,
        ),
        Action::Send {
            recipient,
            amount,
            memo,
            request_id,
        } => {
            let text = if *memo {
                Some(hidden("Private memo: ")?)
            } else {
                None
            };
            wallet.payment(
                Payment::Send {
                    recipient,
                    amount: amount.as_deref(),
                    memo: text.as_ref().map(|s| s.as_str()),
                    request_id: request_id.as_deref(),
                },
                &password,
                &mut approve,
            )
        }
        Action::Shield { request_id } => wallet.payment(
            Payment::Shield {
                request_id: request_id.as_deref(),
            },
            &password,
            &mut approve,
        ),
        Action::Resume {
            operation_id,
            retry,
            abandon,
        } => {
            let mode = if *retry {
                PaymentRecovery::Retry
            } else if *abandon {
                PaymentRecovery::Abandon
            } else {
                PaymentRecovery::Inspect
            };
            wallet.payment(
                Payment::Resume {
                    operation_id: operation_id.as_deref(),
                    mode,
                },
                &password,
                &mut approve,
            )
        }
        Action::Balance => wallet.read(Read::Balance, &password, &mut progress),
        Action::History => wallet.read(Read::History, &password, &mut progress),
    }
}
