use anyhow::{bail, ensure, Context, Result};
use serde::Serialize;
use serde_json::Value;
use std::{
    fs,
    io::{self, BufRead, BufReader, Write},
    os::fd::AsFd,
    path::{Path, PathBuf},
    process::{Command, Stdio},
};
use zeroize::Zeroizing;

pub(super) const VERSION: &str = match option_env!("ZOVEREIGN_RELEASE_VERSION") {
    Some(version) => version,
    None => "dev",
};

pub(super) fn helper(root: &Path, version: &str) -> Result<PathBuf> {
    ensure!(
        version == "dev"
            || version.split('.').count() == 3
                && version
                    .split('.')
                    .all(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())),
        "Invalid wallet bundle version"
    );
    if version == "dev" {
        ensure!(
            VERSION == "dev",
            "Use the original development build to open a development wallet"
        );
        let dir = std::env::var_os("ZOVEREIGN_DEV_WALLET_BUNDLE")
            .context("Set ZOVEREIGN_DEV_WALLET_BUNDLE to the extracted development bundle")?;
        return verify_bundle(&fs::canonicalize(dir)?, version);
    }
    let dir = root.join("bundles");
    fs::create_dir_all(&dir)?;
    let bundle = dir.join(version);
    if !bundle.exists() {
        let stage = tempfile::tempdir_in(&dir)?;
        let status = Command::new("/bin/sh")
            .args([
                "-c",
                include_str!("../../../scripts/install-cli.sh"),
                "install-cli.sh",
                "--wallet",
            ])
            .arg(format!("v{version}"))
            .arg(stage.path())
            .stdout(Stdio::from(io::stderr().as_fd().try_clone_to_owned()?))
            .stdin(Stdio::null())
            .status()?;
        ensure!(
            status.success(),
            "Verified wallet bundle installation failed"
        );
        verify_bundle(stage.path(), version)?;
        fs::rename(stage.path(), &bundle)?;
    }
    verify_bundle(&bundle, version)
}

fn verify_bundle(dir: &Path, version: &str) -> Result<PathBuf> {
    let tag = fs::read_to_string(dir.join("VERSION")).context("Missing wallet bundle version")?;
    ensure!(
        tag.trim()
            == if version == "dev" {
                "dev".to_owned()
            } else {
                format!("v{version}")
            }
            && dir.join("bin/node").is_file()
            && dir.join("dist/helper.js").is_file(),
        "Wallet bundle does not match CLI"
    );
    Ok(dir.to_owned())
}

#[derive(Serialize)]
pub(super) struct Request<'a> {
    pub protocol: u8,
    pub action: &'a str,
    pub endpoint: &'a str,
    pub db: &'a Path,
    pub key: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub secret: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub birthday: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub height: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hash: Option<&'a str>,
}

pub(super) fn call(
    bundle: &Path,
    request: &impl Serialize,
    progress: &mut dyn FnMut(u64),
) -> Result<Value> {
    exchange(bundle, request, progress, None)
}

pub(super) struct Answer {
    pub approved: bool,
    pub secret: Option<Zeroizing<String>>,
}
type Reviewer<'a> = &'a mut dyn FnMut(&Value) -> Result<Answer>;

pub(super) fn exchange(
    bundle: &Path,
    request: &impl Serialize,
    progress: &mut dyn FnMut(u64),
    mut reviewer: Option<Reviewer<'_>>,
) -> Result<Value> {
    let mut command = Command::new(bundle.join("bin/node"));
    let entry = if reviewer.is_some() {
        "dist/payment-helper.js"
    } else {
        "dist/helper.js"
    };
    ensure!(bundle.join(entry).is_file(), "Wallet helper does not support this command. Install or rebuild the bundle matching this CLI");
    command.arg(bundle.join(entry));
    let mut child = command
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .context("Start bundled wallet runtime (check the bundle matches your host)")?;
    let result = (|| {
        let mut input = child.stdin.take().context("Open wallet request pipe")?;
        serde_json::to_writer(&mut input, request)?;
        input.write_all(b"\n")?;
        input.flush()?;
        let mut decisions = reviewer.is_some().then_some(input);
        let out = child.stdout.take().context("Open wallet response pipe")?;
        let mut result = None;
        let mut approval_error = None;
        for line in BufReader::new(out).lines() {
            let event: Value =
                serde_json::from_str(&line?).context("Invalid wallet helper response")?;
            ensure!(
                result.is_none(),
                "Unexpected message after final wallet response"
            );
            match event["type"].as_str() {
                Some("progress") => {
                    if let Some(height) = event["data"]["height"].as_u64() {
                        progress(height);
                    }
                }
                Some("review") => {
                    let review = &event["data"];
                    let operation = review["operationId"]
                        .as_str()
                        .context("Missing payment operation ID")?;
                    let commitment = review["commitment"]
                        .as_str()
                        .context("Missing payment review commitment")?;
                    let callback = reviewer
                        .take()
                        .context("Unsolicited wallet approval request")?;
                    let decision = match callback(review) {
                        Ok(answer) => answer,
                        Err(error) => {
                            approval_error = Some(error);
                            Answer {
                                approved: false,
                                secret: None,
                            }
                        }
                    };
                    // Stream borrowed secret material directly to the pipe; never store it in a JSON Value.
                    #[derive(Serialize)]
                    #[serde(rename_all = "camelCase")]
                    struct Reply<'a> {
                        operation_id: &'a str,
                        commitment: &'a str,
                        approved: bool,
                        #[serde(skip_serializing_if = "Option::is_none")]
                        secret: Option<&'a str>,
                    }
                    let mut pipe = decisions.take().context("Wallet approval pipe is closed")?;
                    serde_json::to_writer(
                        &mut pipe,
                        &Reply {
                            operation_id: operation,
                            commitment,
                            approved: decision.approved,
                            secret: decision.secret.as_ref().map(|s| s.as_str()),
                        },
                    )?;
                    pipe.write_all(b"\n")?;
                    pipe.flush()?;
                }
                Some("result") => result = Some(event["data"].clone()),
                Some("error") => {
                    let code = event["data"]
                        .as_str()
                        .filter(|s| {
                            s.len() <= 64 && s.bytes().all(|b| b.is_ascii_uppercase() || b == b'_')
                        })
                        .unwrap_or("UNKNOWN");
                    bail!("Wallet helper reported {code}");
                }
                _ => bail!("Unknown wallet helper response"),
            }
        }
        if let Some(error) = approval_error {
            return Err(error);
        }
        result.context("Wallet helper exited without a result")
    })();
    if result.is_err() {
        let _ = child.kill();
    }
    let status = child.wait()?;
    let value = result?;
    ensure!(status.success(), "Wallet helper exited unsuccessfully");
    Ok(value)
}
