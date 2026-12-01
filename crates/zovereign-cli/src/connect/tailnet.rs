use super::{confirm, Cli};
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    net::{IpAddr, Ipv4Addr, Ipv6Addr},
    process::Command,
};

#[derive(Deserialize, Debug)]
#[serde(rename_all = "PascalCase")]
struct Status {
    #[serde(rename = "Self")]
    this: Option<Node>,
    #[serde(default)]
    cert_domains: Option<Vec<String>>,
    #[serde(default)]
    peer: Option<BTreeMap<String, Node>>,
}
#[derive(Deserialize, Debug)]
struct Node {
    #[serde(rename = "ID")]
    id: String,
    #[serde(rename = "DNSName")]
    dns: String,
    #[serde(rename = "TailscaleIPs", default)]
    ips: Vec<IpAddr>,
    #[serde(rename = "Expired", default)]
    expired: bool,
}

#[derive(Clone, Deserialize, Serialize, Debug, Eq, PartialEq)]
pub(super) struct Device {
    pub(super) id: String,
    pub(super) dns: String,
    pub(super) ips: Vec<IpAddr>,
}
#[derive(Debug)]
pub(super) struct Tailnet {
    pub(super) host: Device,
    pub(super) peers: Vec<Device>,
}

fn tail_address(ip: &IpAddr) -> bool {
    match ip {
        IpAddr::V4(v) => u32::from(*v) >> 22 == u32::from(Ipv4Addr::new(100, 64, 0, 0)) >> 22,
        IpAddr::V6(v) => {
            v.segments()[..3]
                == Ipv6Addr::new(0xfd7a, 0x115c, 0xa1e0, 0, 0, 0, 0, 0).segments()[..3]
        }
    }
}

fn device(node: Node) -> Option<Device> {
    let dns = node.dns.trim_end_matches('.').to_ascii_lowercase();
    let valid_dns = dns.len() <= 253
        && dns.ends_with(".ts.net")
        && dns.split('.').all(|label| {
            !label.is_empty()
                && label.len() <= 63
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        });
    if !valid_dns
        || node.expired
        || node.id.is_empty()
        || node.ips.is_empty()
        || !node.ips.iter().all(tail_address)
    {
        return None;
    }
    let mut ips = node.ips;
    ips.sort_unstable();
    ips.dedup();
    Some(Device {
        id: node.id,
        dns,
        ips,
    })
}

fn status() -> Result<serde_json::Value> {
    let output = Command::new("tailscale").args(["status", "--json"]).output()
        .context("Install Tailscale on the node and phone from https://tailscale.com/download, then sign both into the same tailnet")?;
    let value: serde_json::Value = serde_json::from_slice(&output.stdout)
        .context("Start the Tailscale service, then run 'tailscale up' on this server")?;
    ensure!(
        output.status.success() || value["BackendState"] != "Running",
        "Tailscale status failed"
    );
    Ok(value)
}

pub(super) fn discover(cli: &Cli) -> Result<Tailnet> {
    let mut current = status()?;
    if super::interactive(cli)
        && matches!(
            current["BackendState"].as_str(),
            Some("NeedsLogin" | "Stopped")
        )
    {
        confirm(
            "Connect this server to Tailscale now? Open the sign-in link if one appears.",
            cli,
        )?;
        let result = Command::new("tailscale")
            .args(["up", "--timeout=2m"])
            .stdout(std::process::Stdio::from(std::io::stderr()))
            .status()?;
        ensure!(result.success(), "Tailscale sign-in did not finish. Run 'tailscale up' on the server, then rerun connect");
        current = status()?;
    }
    ensure!(current["BackendState"] == "Running",
        "On this server run 'tailscale up', open its sign-in link, then rerun connect. Join the same tailnet on your other device");
    let status: Status =
        serde_json::from_value(current).context("Cannot read the devices in this tailnet")?;
    let host = status
        .this
        .and_then(device)
        .context("Enable MagicDNS and check the node has Tailscale addresses")?;
    ensure!(status.cert_domains.as_deref().unwrap_or_default().iter().any(|s| s.trim_end_matches('.').eq_ignore_ascii_case(&host.dns)),
        "Enable HTTPS certificates for this tailnet in the Tailscale DNS settings. Issuance records the node hostname in public certificate transparency logs");
    let mut peers: Vec<_> = status
        .peer
        .unwrap_or_default()
        .into_values()
        .filter_map(device)
        .collect();
    peers.sort_by(|a, b| a.dns.cmp(&b.dns));
    Ok(Tailnet { host, peers })
}
