//! One dedicated Caddy instance; its admin socket and configuration belong to this installation.
use super::tailnet::Device;
use anyhow::{bail, ensure, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    fs, io,
    net::SocketAddr,
    os::unix::net::UnixStream,
    path::{Path, PathBuf},
    process::{Command, Stdio},
};
use zovereign_core::config::atomic_json;

#[derive(Debug, Serialize, Deserialize, PartialEq, Eq)]
pub(super) struct Private {
    #[serde(default)]
    pub(super) testnet: bool,
    pub(super) host: Device,
    pub(super) peer: Device,
    pub(super) backend: SocketAddr,
}

fn admin_address(dir: &Path) -> Result<String> {
    let path = dir.join("admin.sock");
    let s = path.to_str().context("Use a UTF-8 config directory")?;
    ensure!(
        s.len() < 100
            && !s
                .chars()
                .any(|c| c.is_control() || matches!(c, '"' | '\\' | '{' | '}' | '`' | '|')),
        "Use a shorter config directory without special characters for the private Caddy socket"
    );
    Ok(format!("unix/{s}"))
}

fn configuration(plan: &Private, admin: &str) -> String {
    // Only validated Tailscale IPs/names, a SocketAddr, and a quoted private socket enter the Caddyfile.
    let bind = plan
        .host
        .ips
        .iter()
        .map(ToString::to_string)
        .collect::<Vec<_>>()
        .join(" ");
    let allowed = plan
        .peer
        .ips
        .iter()
        .chain(&plan.host.ips)
        .map(ToString::to_string)
        .collect::<Vec<_>>()
        .join(" ");
    let name = &plan.host.dns;
    let backend = plan.backend;
    let port = plan.port();
    format!(
        r#"{{
    admin "{admin}"
    persist_config off
    auto_https disable_redirects
    servers {{
        protocols h2
        timeouts {{
            read_header 10s
        }}
    }}
}}
https://{name}:{port} {{
    bind {bind}
    tls {{
        get_certificate tailscale
    }}
    @wallet {{
        remote_ip {allowed}
        method POST
        path /cash.z.wallet.sdk.rpc.CompactTxStreamer/*
    }}
    handle @wallet {{
        reverse_proxy h2c://{backend}
    }}
    handle {{
        respond 403
    }}
}}
"#
    )
}

fn live(dir: &Path) -> Result<bool> {
    match UnixStream::connect(dir.join("admin.sock")) {
        Ok(_) => Ok(true),
        Err(e)
            if matches!(
                e.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
            ) =>
        {
            Ok(false)
        }
        Err(e) => Err(e.into()),
    }
}

pub(super) fn saved(root: &Path) -> Result<Option<Private>> {
    let path = root.join("private-wallet/endpoint.json");
    match fs::read(path) {
        Ok(data) => Ok(Some(
            serde_json::from_slice(&data).context("Unreadable private-wallet endpoint record")?,
        )),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.into()),
    }
}

impl Private {
    fn port(&self) -> u16 {
        if self.testnet {
            18443
        } else {
            8443
        }
    }
    pub(super) fn address(&self) -> String {
        format!("https://{}:{}", self.host.dns, self.port())
    }
    pub(super) fn summary(&self) -> Value {
        json!({"endpoint":self.address(), "allowed_device":self.peer.dns, "device_verified":false,
            "instructions":"Connect Tailscale on the selected device, enter the endpoint in your wallet's custom-server setting and run its server test or sync. On a computer, run zovereign connect --test URL."})
    }
}

fn directory(root: &Path) -> Result<PathBuf> {
    use std::os::unix::fs::DirBuilderExt;
    let dir = root.canonicalize()?.join("private-wallet");
    match fs::DirBuilder::new().mode(0o700).create(&dir) {
        Ok(()) => (),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
            ensure!(
                fs::symlink_metadata(&dir)?.is_dir(),
                "Invalid private-wallet configuration directory"
            );
        }
        Err(e) => return Err(e.into()),
    }
    Ok(dir)
}

pub(super) fn start(root: &Path, plan: &Private) -> Result<()> {
    let dir = directory(root)?;
    let admin = admin_address(&dir)?;
    let caddyfile = dir.join("Caddyfile");
    let config = configuration(plan, &admin);
    if let Some(old) = saved(root)? {
        ensure!(old == *plan, "Another private endpoint is recorded. Use 'connect --remove' before changing devices or ports");
        if caddyfile.exists() {
            ensure!(
                fs::read_to_string(&caddyfile)? == config,
                "Private Caddyfile changed. Inspect it before restarting"
            );
        }
        if live(&dir)? {
            return Ok(());
        }
    } else {
        ensure!(
            !caddyfile.exists() && !live(&dir)?,
            "Private proxy directory already contains an unmanaged configuration"
        );
    }
    // Journal before spawning. A second invocation may finish an interrupted setup.
    atomic_json(&dir.join("endpoint.json"), plan)?;
    fs::write(&caddyfile, config)?;
    let log = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(dir.join("caddy.log"))?;
    for action in ["validate", "start"] {
        let status = Command::new("caddy").args([action,"--adapter","caddyfile","--config"]).arg(&caddyfile)
            .stdin(Stdio::null()).stdout(log.try_clone()?).stderr(log.try_clone()?).status()
            .context("Install standard Caddy on the node (https://caddyserver.com/docs/install) and rerun connect")?;
        ensure!(
            status.success(),
            "Caddy {action} failed. See {}. Rerun connect after correcting the error",
            dir.join("caddy.log").display()
        );
    }
    Ok(())
}

pub(super) fn remove(root: &Path) -> Result<Value> {
    if saved(root)?.is_none() {
        return Ok(json!({"removed":false,"reason":"No saved private endpoint"}));
    }
    let dir = directory(root)?;
    let admin = admin_address(&dir)?;
    if live(&dir)? {
        let status = Command::new("caddy")
            .args(["stop", "--address", &admin])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .status()
            .context("Stop the private Caddy instance")?;
        if !status.success() {
            bail!("Could not stop the private endpoint; configuration was retained");
        }
    }
    for name in ["Caddyfile", "endpoint.json"] {
        match fs::remove_file(dir.join(name)) {
            Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e.into()),
            _ => (),
        }
    }
    Ok(json!({"removed":true,"data_preserved":true}))
}
