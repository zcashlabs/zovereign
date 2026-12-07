//! Readable reports for day-to-day node commands.
use super::style::Detail;
use super::{format_value, gibibytes, shell::shell_arg, Style};
use serde_json::Value;
use std::fmt::{Display, Write as _};
use std::net::{IpAddr, SocketAddr};
use zovereign_core::doctor::{Corruption, Diagnosis, LOW_DISK_BYTES};

const WATCH: &str = "Follow progress with `zovereign status --watch`.";

#[derive(Clone, Copy)]
enum Mark {
    Pass,
    Fail,
    Wait,
    Info,
}

impl Mark {
    fn icon(self) -> &'static str {
        match self {
            Self::Pass => "✅",
            Self::Fail => "❌",
            Self::Wait => "⚠️",
            Self::Info => "ℹ️",
        }
    }
    fn heading(self, style: Style, name: &str, verdict: &str) -> String {
        let verdict = match self {
            Self::Pass => style.ok_bold(verdict),
            Self::Fail => style.fail_bold(verdict),
            Self::Wait => style.warn_bold(verdict),
            Self::Info => style.info(verdict),
        };
        format!("{} {} {verdict}\n\n", style.bold(name), self.icon())
    }
    fn row(self, out: &mut String, style: Style, label: &str, detail: impl Display) {
        let _ = writeln!(out, "  {} {}  {detail}", self.icon(), style.bold(label));
    }
}

pub(super) fn health(
    v: &Value,
    status: Option<&Value>,
    style: Style,
    detail_mode: Detail,
) -> String {
    if v["ready"] == true {
        let mut out = Mark::Pass.heading(style, "Health:", "Ready - your node can serve a wallet.");
        Mark::Pass.row(&mut out, style, "Container", "Running");
        let message = v["message"]
            .as_str()
            .unwrap_or("")
            .trim_start_matches("[zovereign] ");
        Mark::Pass.row(
            &mut out,
            style,
            "Wallet endpoint",
            if message.is_empty() {
                "Served a recent compact block"
            } else {
                message
            },
        );
        return out;
    }
    let detail = ["reason", "error", "message"]
        .iter()
        .filter_map(|key| v[*key].as_str())
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join("\n");
    let runtime = status.map(|s| &s["runtime"]).unwrap_or(&Value::Null);
    let bootstrap = matches!(
        runtime["phase"].as_str(),
        Some(
            "initializing"
                | "checking_database"
                | "downloading"
                | "verifying"
                | "restoring"
                | "starting"
        )
    );
    let heights = runtime["wallet_server_height"]
        .as_u64()
        .zip(runtime["node"]["blocks"].as_u64());
    let grpc_failed = detail.contains("grpcurl exited");
    let unmeasured_catchup = grpc_failed
        && runtime["phase"] == "syncing"
        && runtime["service"] == "ztreamer"
        && heights.is_none();
    let waiting = (grpc_failed
        && heights.is_some_and(|(indexed, node)| indexed < node.saturating_sub(1)))
        || detail.contains("catching up")
        || detail.contains("has not caught up")
        || (runtime["phase"] == "syncing"
            && runtime["service"] == "zakura"
            && detail.contains("Connection refused"));
    let stopped = v["reason"] == "Container is stopped";
    let mut out = if stopped {
        Mark::Wait.heading(style, "Health:", "Stopped")
    } else if unmeasured_catchup {
        Mark::Wait.heading(style, "Health:", "Waiting for wallet readiness")
    } else if bootstrap || waiting {
        Mark::Wait.heading(style, "Health:", "Waiting for sync")
    } else {
        Mark::Fail.heading(style, "Health:", "Not ready")
    };
    if stopped {
        Mark::Wait.row(
            &mut out,
            style,
            "Container",
            "Stopped. Run `zovereign start` when you want the node running.",
        );
        Mark::Info.row(
            &mut out,
            style,
            "Wallet endpoint",
            "Probe skipped while stopped.",
        );
    } else {
        if let Some(state) = status.and_then(|s| s["state"].as_str()) {
            let mark = if state == "running" {
                Mark::Pass
            } else {
                Mark::Wait
            };
            mark.row(&mut out, style, "Container", state);
        }
        if unmeasured_catchup {
            Mark::Wait.row(&mut out, style, "Wallet endpoint", format!("Ztreamer may still be catching up. {WATCH} If the probe keeps failing, run `zovereign doctor`."));
        } else if bootstrap || waiting {
            let phase = if runtime.is_null() || runtime["phase"] == "ready" {
                "Catching up"
            } else {
                match runtime["service"].as_str() {
                    Some("ztreamer") => "Waiting for the Ztreamer wallet server",
                    Some("zakura") => "Waiting for Zakura",
                    _ => "Preparing the node",
                }
            };
            Mark::Wait.row(
                &mut out,
                style,
                "Wallet endpoint",
                format!("{phase}. {WATCH}"),
            );
        } else {
            Mark::Fail.row(
                &mut out,
                style,
                "Wallet endpoint",
                "Could not serve a recent mainnet block. Run `zovereign doctor`.",
            );
        }
    }
    if detail_mode == Detail::Verbose && !detail.is_empty() {
        let _ = writeln!(out, "{detail}");
    }
    out
}

pub(super) fn stats(v: &Value, style: Style) -> String {
    let mut out = format!("{}\n", style.bold("Node resource usage"));
    for (label, key) in [
        ("CPU", "CPUPerc"),
        ("Memory used / limit", "MemUsage"),
        ("Disk read / write", "BlockIO"),
        ("Network in / out", "NetIO"),
    ] {
        let _ = writeln!(
            out,
            "  {label:<21} {}",
            v[key].as_str().unwrap_or("unavailable")
        );
    }
    out
}

pub(super) fn doctor(
    d: &Diagnosis,
    style: Style,
    detail_mode: Detail,
    config_dir: Option<&std::path::Path>,
) -> String {
    let cfg = &d.config;
    let cmd = config_dir.map_or_else(
        || "zovereign".to_owned(),
        |p| {
            format!(
                "ZOVEREIGN_CONFIG_DIR={} zovereign",
                shell_arg(&p.to_string_lossy())
            )
        },
    );
    let pending = cfg.pending.is_some();
    let problems = d.summary()["findings"].as_array().map_or(0, Vec::len);
    let mut out = if problems > 0
        || d.container
            .as_ref()
            .is_some_and(|c| cfg.desired_running && !c.running)
    {
        Mark::Fail.heading(style, "Doctor:", "Needs attention")
    } else if d.container.as_ref().is_some_and(|c| {
        !c.running || c.free_bytes.is_none() || c.health.as_deref() != Some("healthy")
    }) {
        Mark::Wait.heading(style, "Doctor:", "Some checks are pending")
    } else {
        Mark::Pass.heading(style, "Doctor:", "OK - no problems found")
    };
    let docker = format!("docker --context {}", shell_arg(&cfg.context));
    let name = shell_arg(&cfg.container);
    if pending {
        let action = if cfg.previous.is_some() {
            format!("Run `{cmd} repair --action rollback` before other repairs.")
        } else {
            format!("Inspect the update state with `{cmd} --json status` before changing the installation.")
        };
        Mark::Fail.row(&mut out, style, "Update journal", action);
    } else {
        Mark::Pass.row(&mut out, style, "Update journal", "No interrupted update");
    }
    let Some(c) = &d.container else {
        let action = if cfg.previous.is_some() {
            format!("Restore the retained container with `{cmd} repair --action rollback`.")
        } else {
            format!("Inspect existing containers with `{docker} ps -a` and locate the one using volume {} before reconfiguring.", cfg.volume)
        };
        Mark::Fail.row(&mut out, style, "Container", format!("Missing. {action}"));
        return out;
    };
    let constrained = c.oom_killed
        || c.free_bytes.is_some_and(|free| free < LOW_DISK_BYTES)
        || c.corruption.is_some();
    let retry = if pending {
        "Resolve the interrupted update first.".to_owned()
    } else if !cfg.desired_running {
        format!("Leave the node stopped until you choose `{cmd} start`.")
    } else if constrained {
        format!("Address the resource or database finding first, then run `{cmd} health`.")
    } else {
        format!(
            "After correcting the cause, run `{cmd} repair --action restart`, then `{cmd} health`."
        )
    };
    if let Some(error) = &c.error {
        let lower = error.to_ascii_lowercase();
        let action = if lower.contains("port is already allocated")
            || lower.contains("address already in use")
        {
            format!("A port is occupied. Use `{docker} ps --format '{{{{.Names}}}} {{{{.Ports}}}}'` to identify the owner and resolve the binding. {retry}")
        } else {
            format!("Inspect the failure with `{docker} inspect --format '{{{{.State.Error}}}}' {name}`. {retry}")
        };
        Mark::Fail.row(&mut out, style, "Container", action);
        if detail_mode == Detail::Verbose {
            let _ = writeln!(out, "    {error}");
        }
    } else if c.running {
        Mark::Pass.row(&mut out, style, "Container", "Running");
    } else if cfg.desired_running {
        Mark::Fail.row(
            &mut out,
            style,
            "Container",
            format!("Stopped unexpectedly. {retry}"),
        );
    } else {
        Mark::Info.row(&mut out, style, "Container", "Intentionally stopped");
    }
    if c.oom_killed {
        Mark::Fail.row(&mut out, style, "Memory", format!("Docker reported an out-of-memory exit. Check the container limit in bytes (0 means no explicit limit) with `{docker} inspect --format '{{{{.HostConfig.Memory}}}}' {name}`. Increase the container memory limit or the memory available to the Docker host/VM, then run `{cmd} check`."));
        if let Some(limit) = c.memory_limit {
            Mark::Info.row(&mut out, style, "Container limit", format!("{} GiB configured. If this limit is the constraint, set NEW_LIMIT to a capacity your host supports and run `{docker} update --memory \"${{NEW_LIMIT:?set NEW_LIMIT first}}\" {name}`. Then run `{cmd} check`.", gibibytes(limit)));
        }
    } else {
        Mark::Pass.row(&mut out, style, "Memory", "No out-of-memory exit reported");
    }
    match c.free_bytes {
        Some(free) if free < LOW_DISK_BYTES => Mark::Fail.row(&mut out, style, "Data volume",
            format!("{} GiB free. Inspect the mounted filesystem with `{docker} exec {name} df -h /data`. Expand it to restore at least 20 GiB free, then run `{cmd} doctor`.", gibibytes(free))),
        Some(free) => Mark::Pass.row(&mut out, style, "Data volume", format!("{} GiB free", gibibytes(free))),
        None => Mark::Info.row(&mut out, style, "Data volume", "Free space unavailable"),
    }
    match c.corruption {
        Some(Corruption::WalletIndex) => {
            let action = if pending { "Resolve the interrupted update first.".to_owned() } else {
                format!("If the error persists, allow space for another index, then run `{cmd} stop` and `{cmd} repair --action rebuild-index`. When ready, run `{cmd} start`.")
            };
            Mark::Fail.row(&mut out, style, "Wallet index", format!("Recent logs report index corruption. {action}"));
        }
        Some(Corruption::Unidentified) => Mark::Fail.row(&mut out, style, "Database logs",
            format!("Corruption reported without a confirmed wallet-index source. Identify the affected database with `{cmd} logs --tail 200` before choosing a repair.")),
        None => Mark::Pass.row(&mut out, style, "Database logs", "No corruption marker found in the last 200 lines"),
    }
    match (c.running, c.health.as_deref()) {
        (false, _) => Mark::Info.row(&mut out, style, "Wallet health", "No live check while stopped"),
        (true, Some("healthy")) => Mark::Pass.row(&mut out, style, "Wallet health", "Docker health check passed"),
        (true, Some("unhealthy")) => Mark::Fail.row(&mut out, style, "Wallet health",
            format!("Docker health check failed. Run `{cmd} health --verbose`. If syncing, follow `{cmd} status --watch`. {retry}")),
        _ => Mark::Wait.row(&mut out, style, "Wallet health", format!("Follow progress with `{cmd} status --watch`.")),
    }
    out
}

fn loopback_binding(bindings: &[Value]) -> Option<SocketAddr> {
    let [binding] = bindings else { return None };
    let ip: IpAddr = binding["HostIp"].as_str()?.parse().ok()?;
    let port: u16 = binding["HostPort"].as_str()?.parse().ok()?;
    (ip.is_loopback() && port != 0).then(|| SocketAddr::new(ip, port))
}

pub(super) fn connect(v: &Value, style: Style) -> String {
    if v.get("runtime").is_some() {
        return format_value(v, style);
    }
    if let Some(endpoint) = v["endpoint"].as_str() {
        let mut out = format!("{} {endpoint}\n", style.bold("Wallet endpoint:"));
        let probe = v.get("host_test").unwrap_or(v);
        if probe["ready"] == true {
            let _ = writeln!(
                out,
                "Verified from this computer: {} compact block {}{}.",
                probe["chain"].as_str().unwrap_or("mainnet"),
                probe["compact_block_height"],
                if probe["tls_verified"] == true {
                    " over trusted TLS"
                } else {
                    ""
                }
            );
        }
        if let Some(peer) = v["allowed_device"].as_str() {
            let _ = writeln!(
                out,
                "Allowed device: {peer}. Verification from that device is still needed."
            );
        }
        if let Some(next) = v["instructions"].as_str() {
            let _ = writeln!(out, "{next}");
        }
        return out;
    }
    if let Some(bindings) = v["bindings"].as_array() {
        let mut out = String::new();
        if let Some(address) = loopback_binding(bindings).filter(|_| v["tls"] == false) {
            let _ = writeln!(out, "{} http://{address}", style.bold("Wallet endpoint:"));
            let _ = writeln!(
                out,
                "Unverified. On the Docker host, run `zovereign connect --test http://{address}`."
            );
        } else {
            let _ = writeln!(out, "{}", style.bold("Wallet port on the Docker host"));
            for binding in bindings {
                let _ = writeln!(
                    out,
                    "  {} on {}",
                    binding["HostPort"].as_str().unwrap_or("?"),
                    binding["HostIp"].as_str().unwrap_or("?")
                );
            }
        }
        if let Some(endpoint) = v["private_endpoint"]["endpoint"].as_str() {
            let _ = writeln!(out, "Saved private endpoint: {endpoint}");
        }
        if v["tls"] == true {
            out.push_str("Use `zovereign connect --test https://HOST:PORT` with the certificate hostname and published port.\n");
        } else {
            out.push_str("Use `zovereign connect --device local` to configure a local wallet, or `--device private` for another device.\n");
        }
        return out;
    }
    format_value(v, style)
}

pub(super) fn update(v: &Value, style: Style) -> String {
    let available = v["available"].as_bool();
    let compatible = v["compatible"].as_bool();
    let cli = v["cli_update"].as_str();
    let (mark, verdict) = if available == Some(true) && compatible == Some(false) {
        (Mark::Fail, "Runtime update is incompatible")
    } else if available == Some(true) && compatible == Some(true) {
        (Mark::Pass, "Compatible runtime update available")
    } else if cli == Some("available") {
        (Mark::Info, "CLI update available")
    } else if available == Some(false) {
        (Mark::Pass, "Runtime is up to date")
    } else if v["updated"] == true {
        (Mark::Pass, "Runtime updated; previous container retained.")
    } else if v["accepted"] == true {
        (Mark::Pass, "Runtime update accepted")
    } else if v["rolled_back"] == true {
        (Mark::Pass, "Previous runtime restored")
    } else if v["updated"] == false {
        (Mark::Pass, "Runtime unchanged")
    } else if cli.is_some_and(|s| s.starts_with("updated to ")) {
        (Mark::Pass, "CLI updated")
    } else if cli == Some("up to date") {
        (Mark::Pass, "CLI is up to date")
    } else {
        (Mark::Info, "Nothing to update")
    };
    let mut out = mark.heading(style, "Update:", verdict);
    if let Some(has_update) = available {
        Mark::Pass.row(
            &mut out,
            style,
            "Image comparison",
            format!(
                "{} - {}",
                v["image"].as_str().unwrap_or("selected image"),
                if has_update {
                    "replacement available"
                } else {
                    "already installed"
                }
            ),
        );
        match compatible {
            Some(true) => Mark::Pass.row(
                &mut out,
                style,
                "Compatibility",
                "Bundled service versions and database format match",
            ),
            Some(false) => Mark::Fail.row(
                &mut out,
                style,
                "Compatibility",
                "Choose an image matching the installed service versions and database format.",
            ),
            None => Mark::Info.row(&mut out, style, "Compatibility", "Unknown"),
        }
        if has_update && compatible == Some(true) {
            Mark::Info.row(&mut out, style, "Next", "To apply this image, rerun the same update command without `--check` or `--search`.");
        }
    } else if v["updated"] == true {
        Mark::Pass.row(&mut out, style, "Runtime", "Replacement installed");
        if v["previous_retained"] == true {
            Mark::Pass.row(&mut out, style, "Rollback", "Previous container retained");
        }
        let next = if v["readiness_pending"] == true {
            "Run `zovereign health` before `zovereign update --accept`."
        } else {
            "The node is stopped. Run `zovereign start` when ready to verify the update."
        };
        Mark::Wait.row(&mut out, style, "Wallet readiness", next);
    } else if v["accepted"] == true || v["rolled_back"] == true {
        Mark::Pass.row(&mut out, style, "Runtime", verdict);
        if v["volume_preserved"] == true || v["data_preserved"] == true {
            Mark::Pass.row(&mut out, style, "Node data", "Retained");
        }
        if let Some(name) = v["failed_container_retained"].as_str() {
            Mark::Info.row(&mut out, style, "Retained replacement", name);
        }
    } else if let Some(reason) = v["reason"].as_str() {
        Mark::Info.row(&mut out, style, "Runtime", reason);
    }
    if let Some(cli) = cli {
        let mut detail = cli.to_owned();
        if let Some(latest) = v["cli_latest"].as_str() {
            let _ = write!(detail, " (latest {latest})");
        }
        if cli == "available" {
            detail.push_str(". Run `zovereign update --cli-only`.");
        }
        let mark = if cli == "up to date" || cli.starts_with("updated to ") {
            Mark::Pass
        } else {
            Mark::Info
        };
        mark.row(&mut out, style, "CLI", detail);
    }
    if let Some(message) = v["installation"].as_str() {
        Mark::Info.row(&mut out, style, "Node", message);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::{connect, update, Style};
    use serde_json::json;

    #[test]
    fn private_address_precedes_host_evidence_and_device_instructions() {
        let report = json!({
            "endpoint":"https://node.example:8443", "allowed_device":"phone",
            "host_test":{"ready":true, "chain":"main", "compact_block_height":100, "tls_verified":true},
            "device_verified":false, "instructions":"Run the server test on the phone."
        });
        let view = connect(&report, Style::Plain);
        assert!(view.starts_with("Wallet endpoint: https://node.example:8443\n"));
        assert!(view.contains("from this computer: main compact block 100 over trusted TLS"));
        assert!(view.contains("Verification from that device is still needed"));
        assert!(view.ends_with("Run the server test on the phone.\n"));
    }

    #[test]
    fn available_cli_update_is_the_heading_when_no_runtime_update_is_needed() {
        for mut result in [json!({}), json!({"available": false, "compatible": true})] {
            result["cli_update"] = json!("available");
            result["cli_latest"] = json!("v1.2.3");

            let view = update(&result, Style::Plain);
            assert_eq!(view.lines().next(), Some("Update: ℹ️ CLI update available"));
            assert!(view.contains("latest v1.2.3"));
        }
    }

    #[test]
    fn incompatible_runtime_gets_no_apply_instruction() {
        let report = json!({"available":true, "compatible":false, "image":"candidate", "cli_update":"up to date"});
        let view = update(&report, Style::Plain);
        assert!(view.starts_with("Update: ❌ Runtime update is incompatible"));
        assert!(!view.contains("To apply"));
        assert!(view.contains("✅ CLI  up to date"));
        assert!(update(&json!({"accepted":true}), Style::Plain).contains("accepted"));
    }
}
