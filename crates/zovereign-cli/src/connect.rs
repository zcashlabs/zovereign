//! Guided local and single-device wallet connections.
use super::{confirm, Cli};
use anyhow::{bail, ensure, Context, Result};
use clap::{Args, ValueEnum};
use serde_json::{json, Value};
use std::{
    io::{self, IsTerminal, Write},
    process::Command,
};
use zovereign_core::Manager;

mod private;
mod probe;
mod tailnet;

#[derive(Debug, Clone, Copy, ValueEnum)]
enum Location {
    Local,
    Private,
    /// A wallet server on this computer, such as zipherd, using the node RPC.
    Server,
}

#[derive(Debug, Args)]
pub(super) struct Connect {
    /// This computer, a private Tailscale device, or a wallet server on this computer.
    #[arg(long, value_enum, conflicts_with = "test")]
    device: Option<Location>,
    /// Loopback port for the node RPC (--device server). Default: 8232, or 18232 on Testnet.
    #[arg(long, requires = "device")]
    port: Option<u16>,
    /// Group allowed to read the RPC cookie (--device server). Default: 65532, the zipherd image's group.
    #[arg(long, requires = "device")]
    group: Option<u32>,
    /// Exact Tailscale device DNS name, stable ID, or IP. Omit to select from your devices.
    #[arg(long, requires = "device")]
    peer: Option<String>,
    /// Test this wallet endpoint from this computer, without a Docker installation.
    #[arg(long, value_name = "URL", conflicts_with = "remove")]
    pub(super) test: Option<String>,
    /// Stop and remove this installation's private endpoint, or with --device server, turn off wallet server mode.
    #[arg(long)]
    remove: bool,
}

fn choose(prompt: &str, count: usize) -> Result<usize> {
    eprint!("{prompt} ");
    io::stderr().flush()?;
    let mut input = String::new();
    io::stdin().read_line(&mut input)?;
    let choice: usize = input
        .trim()
        .parse()
        .context("Enter the number of a listed choice")?;
    ensure!((1..=count).contains(&choice), "Select a listed choice");
    Ok(choice - 1)
}

pub(super) fn test(address: &str, network: zovereign_core::manager::Network) -> Result<Value> {
    probe::test(address, network)
}

fn funnel_on(value: &Value) -> bool {
    match value {
        Value::Object(obj) => obj.iter().any(|(k, v)| {
            (k == "AllowFunnel"
                && v.as_object()
                    .is_some_and(|m| m.values().any(|flag| flag == true)))
                || funnel_on(v)
        }),
        Value::Array(items) => items.iter().any(funnel_on),
        _ => false,
    }
}

fn private_only() -> Result<()> {
    let out = Command::new("tailscale")
        .args(["serve", "status", "--json"])
        .output()?;
    ensure!(
        out.status.success(),
        "Could not verify Tailscale Serve/Funnel configuration"
    );
    let cfg: Value = serde_json::from_slice(&out.stdout)?;
    ensure!(
        cfg.is_object() || cfg.is_null(),
        "Unrecognized Tailscale Serve configuration"
    );
    ensure!(!funnel_on(&cfg),"This node has a public Tailscale Funnel. Inspect its configuration before setting up private access");
    Ok(())
}

fn interactive(cli: &Cli) -> bool {
    !cli.json && io::stdin().is_terminal()
}

pub(super) fn run(m: &Manager, args: &Connect, cli: &Cli) -> Result<Value> {
    let root = m.store().root();
    if matches!(args.device, Some(Location::Server)) {
        return server(m, args, cli);
    }
    ensure!(
        args.port.is_none() && args.group.is_none(),
        "--port and --group apply only to --device server"
    );
    ensure!(
        !args.remove || args.device.is_none(),
        "--remove applies to the private endpoint, or to --device server"
    );
    if args.remove {
        confirm("Remove this installation's private wallet listener?", cli)?;
        let _lock = m.store().lock()?;
        return private::remove(root);
    }
    let interactive = interactive(cli);
    let location = if let Some(location) = args.device {
        location
    } else if interactive {
        if let Some(saved) = private::saved(root)? {
            eprintln!(
                "Saved endpoint for {}: {} (choose 2 to retest)",
                saved.peer.dns,
                saved.address()
            );
        }
        eprintln!("Where is your wallet?\n  1. On this computer\n  2. On my phone or another private device\n  3. A wallet server on this computer, such as zipherd");
        match choose("Choose 1, 2 or 3:", 3)? {
            0 => Location::Local,
            1 => Location::Private,
            _ => return server(m, args, cli),
        }
    } else {
        let mut report = m.connect()?;
        if let Some(saved) = private::saved(root)? {
            report["private_endpoint"] = saved.summary();
        }
        report["choices"] = json!(["--device local", "--device private", "--device server"]);
        return Ok(report);
    };
    let local = matches!(location, Location::Local);
    ensure!(
        !local || args.peer.is_none(),
        "--peer applies only to --device private"
    );
    let _lock = m.store().lock()?;
    if m.health()?["ready"] != true {
        let mut status = m.status()?;
        status["ready"] = json!(false);
        status["next"] =
            json!("Wait for node readiness with 'zovereign status --watch', then rerun connect");
        return Ok(status);
    }
    let backend = m.local_wallet_backend()?;
    if local {
        let address = format!("http://{backend}");
        let mut result = probe::test(&address, cli.network())?;
        result["instructions"] = json!(if cli.testnet {
            "Enter this address as the custom server in a Testnet wallet on this computer."
        } else {
            "Enter this address as the custom server in your wallet on this computer."
        });
        return Ok(result);
    }
    let limits = m.local_wallet_limits()?;
    probe::test(&format!("http://{backend}"), cli.network())
        .context("The local wallet endpoint must serve compact blocks before sharing")?;
    let net = tailnet::discover(cli)?;
    private_only()?;
    let saved = private::saved(root)?;
    let selected = args
        .peer
        .as_deref()
        .or_else(|| saved.as_ref().map(|s| s.peer.id.as_str()));
    let peer = if let Some(selector) = selected {
        let mut matches = net.peers.iter().filter(|p| {
            p.id == selector
                || p.dns.eq_ignore_ascii_case(selector.trim_end_matches('.'))
                || p.ips.iter().any(|ip| ip.to_string() == selector)
        });
        let found=matches.next().context("Selected device is unavailable. Join the same tailnet, or remove the saved endpoint to choose another device")?;
        ensure!(
            matches.next().is_none(),
            "More than one matching peer; use the stable Tailscale ID"
        );
        found
    } else {
        ensure!(
            !net.peers.is_empty(),
            "Install Tailscale on the other device, sign in to the same tailnet and rerun connect"
        );
        if !interactive {
            return Ok(
                json!({"setup_required":true,"peers":net.peers,"next":"Rerun connect --device private --peer DEVICE"}),
            );
        }
        for (i, p) in net.peers.iter().enumerate() {
            eprintln!("  {}. {}", i + 1, p.dns);
        }
        &net.peers[choose("Which device should have access?", net.peers.len())?]
    };
    let peer = peer.clone();
    let plan = private::Private {
        testnet: cli.testnet,
        host: net.host,
        peer,
        backend,
    };
    if let Some(previous) = saved {
        if previous != plan {
            bail!("Saved device or network settings differ. Run 'connect --remove' before replacing the private endpoint");
        }
    } else {
        confirm(&format!("Enable private TLS for {} at {}? Certificate issuance publishes the node hostname in certificate transparency logs.",plan.peer.dns,plan.address()),cli)?;
    }
    private::start(root, &plan)?;
    let mut result = plan.summary();
    let mut host_test = probe::test(&plan.address(),cli.network()).context("Private proxy configured but the host TLS/gRPC test failed. Check Tailscale DNS, certificate permission and the private Caddy log; rerun connect or use --remove")?;
    if host_test["wallet_limits"].is_null() {
        host_test["wallet_limits"] = serde_json::to_value(limits)?;
    }
    result["host_test"] = host_test;
    Ok(result)
}

/// Wallet server mode: report it, turn it on, or with --remove turn it off.
fn server(m: &Manager, args: &Connect, cli: &Cli) -> Result<Value> {
    use zovereign_core::manager::wallet_server;
    ensure!(
        args.peer.is_none(),
        "--peer does not apply to --device server"
    );
    let current = m.wallet_server()?;
    if args.remove {
        ensure!(
            args.port.is_none() && args.group.is_none(),
            "--port and --group do not apply with --remove"
        );
        if current["enabled"] != true && current["incomplete"] != true {
            return Ok(current);
        }
        confirm("Turn off wallet server mode? The node restarts once and wallet servers lose RPC access. The cookie volume is kept.", cli)?;
        return Ok(m.disable_wallet_server()?);
    }
    let mut report = if current["enabled"] == true {
        ensure!(
            args.port.is_none() && args.group.is_none(),
            "Wallet server mode is already on. To change --port or --group, turn it off with --remove first"
        );
        let mut report = current;
        report["address_history"] = m.address_history()?;
        report
    } else {
        let port = args
            .port
            .unwrap_or(wallet_server::default_port(cli.network()));
        let group = args.group.unwrap_or(wallet_server::DEFAULT_GROUP);
        confirm(&format!("Turn on wallet server mode? The node restarts once. Its RPC will then require a cookie and be published at 127.0.0.1:{port} on this computer only. Group {group} can read the cookie."), cli)?;
        m.enable_wallet_server(port, group)?
    };
    report["zipherd_toml"] = zipherd_toml(&report, cli.network());
    Ok(report)
}

/// The zipherd.toml lines for this node, with the cookie volume mounted at /node.
fn zipherd_toml(report: &Value, network: zovereign_core::manager::Network) -> Value {
    let lines = vec![
        format!(
            "chain = \"{}\"",
            match network {
                zovereign_core::manager::Network::Mainnet => "main",
                zovereign_core::manager::Network::Testnet => "test",
            }
        ),
        format!(
            "node_rpc = \"{}\"",
            report["node_rpc"].as_str().unwrap_or("")
        ),
        "node_rpc_cookie = \"/node/.cookie\"".to_owned(),
    ];
    // compact_blocks is left out: zipherd 0.3.0 panics at startup when it is set
    // (it opens the gRPC channel before starting its Tokio runtime).
    json!(lines)
}
