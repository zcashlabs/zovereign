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
}

#[derive(Debug, Args)]
pub(super) struct Connect {
    /// This computer, or a private Tailscale device.
    #[arg(long,value_enum,conflicts_with_all=["test","remove"])]
    device: Option<Location>,
    /// Exact Tailscale device DNS name, stable ID, or IP. Omit to select from your devices.
    #[arg(long, requires = "device")]
    peer: Option<String>,
    /// Local wallet profile to configure (defaults to the standard wallet directory).
    #[arg(long, requires = "device")]
    wallet_dir: Option<std::path::PathBuf>,
    /// Test this wallet endpoint from this computer, without a Docker installation.
    #[arg(long, value_name = "URL", conflicts_with = "remove")]
    pub(super) test: Option<String>,
    /// Stop and remove this installation's private endpoint.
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
        eprintln!("Where is your wallet?\n  1. On this computer\n  2. On my phone or another private device");
        if choose("Choose 1 or 2:", 2)? == 0 {
            Location::Local
        } else {
            Location::Private
        }
    } else {
        let mut report = m.connect()?;
        if let Some(saved) = private::saved(root)? {
            report["private_endpoint"] = saved.summary();
        }
        report["choices"] = json!(["--device local", "--device private"]);
        return Ok(report);
    };
    let local = matches!(location, Location::Local);
    ensure!(
        !local || args.peer.is_none(),
        "--peer applies only to --device private"
    );
    ensure!(
        local || args.wallet_dir.is_none(),
        "--wallet-dir applies only to --device local"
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
        if cli.testnet {
            ensure!(
                args.wallet_dir.is_none(),
                "Testnet cannot save an endpoint to the Mainnet wallet"
            );
            result["wallet_endpoint_saved"] = json!(false);
            result["instructions"] = json!("Use this address only in a public Testnet wallet.");
            return Ok(result);
        }
        let mut wallet = Command::new("zcash-wallet-cli");
        if let Some(dir) = &args.wallet_dir {
            wallet.arg("--wallet-dir").arg(dir);
        }
        if cli.yes {
            wallet.arg("--yes");
        }
        if cli.json {
            wallet.stdin(std::process::Stdio::null());
        }
        let saved = match wallet
            .args(["endpoint", &address])
            .stdout(std::process::Stdio::null())
            .status()
        {
            Ok(status) => {
                ensure!(
                    status.success(),
                    "Standalone wallet did not save the endpoint"
                );
                true
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound && args.wallet_dir.is_none() => false,
            Err(e) => {
                return Err(e).context("Install zcash-wallet-cli to configure a wallet profile")
            }
        };
        result["wallet_endpoint_saved"] = json!(saved);
        result["instructions"] = json!(if saved {
            "Your local wallet is configured. Run zcash-wallet-cli sync after creating or restoring an account."
        } else {
            "Copy this endpoint into your wallet or pass it to zcash-wallet-cli init --endpoint."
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
