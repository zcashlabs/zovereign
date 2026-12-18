//! Readable TUI reports for day-to-day node commands.
use super::progress::{
    network_rows, snapshot_progress, stage, storage_progress, wallet_ready, zakura_line,
    zakura_progress, ztreamer_line, ztreamer_progress, LiveMeta, Scope,
};
use super::style::Detail;
use super::tui::{
    format_elapsed, format_percent, parse_percent_permille, spinner_frame, Panel, Tone,
};
use super::{format_value, gibibytes, shell::shell_arg, Style};
use serde_json::{json, Value};
use std::fmt::Write as _;
use std::net::{IpAddr, SocketAddr};
use zovereign_core::doctor::{Corruption, Diagnosis, LOW_DISK_BYTES};

const WATCH: &str = "Follow progress with `zovereign status --watch`.";

pub(super) fn health(
    v: &Value,
    status: Option<&Value>,
    style: Style,
    detail_mode: Detail,
) -> String {
    if v["ready"] == true {
        let mut panel =
            Panel::new("Health", Some(Tone::Ok.badge(style, "Ready")), style).label_width(15);
        panel.blank();
        panel.row(Tone::Ok, "Status", "Ready - your node can serve a wallet.");
        panel.row(Tone::Ok, "Container", "Running");
        let message = v["message"]
            .as_str()
            .unwrap_or("")
            .trim_start_matches("[zovereign] ");
        panel.row(
            Tone::Ok,
            "Wallet endpoint",
            if message.is_empty() {
                "Served a recent compact block"
            } else {
                message
            },
        );
        if v["readiness"]["network"].is_string() {
            panel.divider(Some("Network"));
            network_rows(&mut panel, &v["readiness"], Scope::Full);
        }
        panel.blank();
        return panel.render();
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
        || detail.contains("Zakura RPC is starting")
        || (runtime["phase"] == "syncing"
            && runtime["service"] == "zakura"
            && detail.contains("Connection refused"));
    let stopped = v["reason"] == "Container is stopped";

    let (tone, verdict) = if stopped {
        (Tone::Warn, "Stopped")
    } else if unmeasured_catchup {
        (Tone::Warn, "Waiting for wallet readiness")
    } else if bootstrap || waiting {
        (Tone::Warn, "Waiting for sync")
    } else {
        (Tone::Fail, "Not ready")
    };

    let mut panel = Panel::new("Health", Some(tone.badge(style, verdict)), style).label_width(15);
    panel.blank();

    if stopped {
        panel.row(
            Tone::Warn,
            "Container",
            if v["readiness"]["support"] == "exceeded" {
                "Stopped. This release cannot follow Mainnet past its support limit."
            } else {
                "Stopped. Run `zovereign start` when you want the node running."
            },
        );
        panel.row(
            Tone::Info,
            "Wallet endpoint",
            "Probe skipped while stopped.",
        );
    } else {
        if let Some(state) = status.and_then(|s| s["state"].as_str()) {
            let state_tone = if state == "running" {
                Tone::Ok
            } else {
                Tone::Warn
            };
            panel.row(state_tone, "Container", state);
        }
        if unmeasured_catchup {
            panel.row(
                Tone::Warn,
                "Wallet endpoint",
                &format!(
                    "Ztreamer may still be catching up. {WATCH} If the probe keeps failing, run `zovereign doctor`."
                ),
            );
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
            panel.row(Tone::Warn, "Wallet endpoint", &format!("{phase}. {WATCH}"));
        } else {
            panel.row(
                Tone::Fail,
                "Wallet endpoint",
                "Could not serve a recent block. Run `zovereign doctor`.",
            );
        }
    }

    if v["readiness"]["network"].is_string() {
        panel.divider(Some("Network"));
        network_rows(&mut panel, &v["readiness"], Scope::Full);
    }

    if detail_mode == Detail::Verbose && !detail.is_empty() {
        panel.divider(Some("Detail"));
        panel.note(&detail, Some(Tone::Muted));
    }

    panel.blank();
    panel.render()
}

pub(super) fn stats(v: &Value, style: Style) -> String {
    stats_live(v, style, None)
}

pub(super) fn stats_live(v: &Value, style: Style, live: Option<LiveMeta<'_>>) -> String {
    let badge = live.map(|meta| {
        format!(
            "{} {} {} {}",
            style.accent(spinner_frame(meta.tick)),
            style.accent("Live"),
            style.dim("·"),
            style.dim(format_elapsed(meta.elapsed)),
        )
    });

    let mut panel = Panel::new("Node Resource Usage", badge, style).label_width(16);
    panel.blank();

    let cpu_raw = v["CPUPerc"].as_str().unwrap_or("unavailable");
    if let Some(pct) = parse_percent_permille(cpu_raw) {
        let tone = if pct >= 900 {
            Tone::Fail
        } else if pct >= 750 {
            Tone::Warn
        } else {
            Tone::Active
        };
        panel.bar_row(tone, "CPU", pct, cpu_raw.trim(), None);
    } else {
        panel.row(Tone::Info, "CPU", cpu_raw);
    }

    let mem_usage = v["MemUsage"].as_str().unwrap_or("unavailable");
    let mem_perc = v["MemPerc"].as_str();
    if let Some(pct) = mem_perc.and_then(parse_percent_permille) {
        let tone = if pct >= 900 {
            Tone::Fail
        } else if pct >= 800 {
            Tone::Warn
        } else {
            Tone::Ok
        };
        panel.bar_row(
            tone,
            "Memory",
            pct,
            mem_perc.unwrap_or(&format_percent(pct)).trim(),
            Some(mem_usage),
        );
    } else {
        panel.row(Tone::Info, "Memory", mem_usage);
    }

    panel.divider(Some("I/O"));
    panel.row(
        Tone::Info,
        "Disk read/write",
        v["BlockIO"].as_str().unwrap_or("unavailable"),
    );
    panel.row(
        Tone::Info,
        "Network in/out",
        v["NetIO"].as_str().unwrap_or("unavailable"),
    );
    if let Some(pids) = v["PIDs"].as_str().filter(|s| !s.is_empty()) {
        panel.row(Tone::Info, "Processes", pids);
    }
    panel.blank();

    if let Some(meta) = live {
        panel.footer(format!("  {}", style.dim(meta.footer_hint)));
    }

    panel.render()
}

/// What the bare `zovereign` command shows for an installed node: one screen with the
/// node's state, disk, wallet endpoint, release notice and the single most useful next step.
/// Built only from local records, so it never waits on the network or a wallet probe.
pub(super) struct Overview<'a> {
    status: &'a Value,
    endpoints: Vec<String>,
    tls: bool,
    release: Option<&'a Value>,
    now: u64,
}

impl<'a> Overview<'a> {
    /// `connect` is the wallet binding report and `release` the monitor's cached release check.
    pub(super) fn new(
        status: &'a Value,
        connect: Option<&Value>,
        release: Option<&'a Value>,
        now: u64,
    ) -> Self {
        let endpoints = connect
            .and_then(|c| c["bindings"].as_array())
            .into_iter()
            .flatten()
            .filter_map(|b| {
                let port = b["HostPort"].as_str().filter(|p| !p.is_empty())?;
                // Docker reports an empty host address for a binding on every interface.
                let ip = b["HostIp"]
                    .as_str()
                    .filter(|ip| !ip.is_empty())
                    .unwrap_or("0.0.0.0");
                Some(if ip.contains(':') {
                    format!("[{ip}]:{port}")
                } else {
                    format!("{ip}:{port}")
                })
            })
            .collect();
        Self {
            status,
            endpoints,
            tls: connect.is_some_and(|c| c["tls"] == true),
            release,
            now,
        }
    }

    fn runtime(&self) -> &Value {
        &self.status["runtime"]
    }

    fn running(&self) -> bool {
        self.status["state"] == "running"
    }

    fn intentionally_stopped(&self) -> bool {
        !self.running() && self.status["desired_running"] == false
    }

    fn health_check_failed(&self) -> bool {
        self.running() && self.status["health"] == "unhealthy"
    }

    fn needs_attention(&self) -> bool {
        !self.status["pending_operation"].is_null()
            || self.status["state"] == "restarting"
            || (!self.running() && self.status["desired_running"] != false)
            || (self.running()
                && matches!(
                    self.runtime()["phase"].as_str(),
                    Some("error" | "failed" | "unknown") | None
                ))
    }

    fn storage(&self) -> Option<(u64, u64)> {
        let storage = &self.runtime()["storage"];
        let total = storage["total_bytes"].as_u64().filter(|t| *t > 0)?;
        Some((storage["free_bytes"].as_u64()?.min(total), total))
    }

    fn low_disk(&self) -> bool {
        self.storage()
            .is_some_and(|(free, _)| free < LOW_DISK_BYTES)
    }

    /// The newer release recorded by the monitor, if it differs from the installed runtime.
    fn release_available(&self) -> Option<&str> {
        let r = self.release?;
        if r["available"] == true {
            r["tag"].as_str()
        } else {
            None
        }
    }

    /// The one command most worth running now, in order of urgency.
    pub(super) fn next(&self) -> String {
        if !self.status["pending_operation"].is_null() {
            return "An update was interrupted. Run `zovereign doctor` before changing anything else.".into();
        }
        if let Some(action) = self.status["readiness"]["action"].as_str() {
            return action.to_owned();
        }
        if self.intentionally_stopped() {
            return "Run `zovereign start` when you want the node running.".into();
        }
        if !self.running() {
            return "The node stopped unexpectedly. Run `zovereign doctor` to find out why.".into();
        }
        if self.needs_attention() {
            return "Run `zovereign doctor` to find the problem.".into();
        }
        if self.low_disk() {
            return "Free space is low. Run `zovereign doctor` for the fix.".into();
        }
        if self.health_check_failed() {
            return "Run `zovereign health` to diagnose the failed wallet health check.".into();
        }
        if !wallet_ready(self.status) {
            return "Follow progress with `zovereign status --watch`.".into();
        }
        if let Some(tag) = self.release_available() {
            return format!(
                "Release {tag} is available. Review it with `zovereign update --check`."
            );
        }
        "Run `zovereign connect` to connect your wallet.".into()
    }

    /// Fields added to the status report under `overview` for `--json` callers.
    pub(super) fn summary(&self) -> Value {
        json!({
            "wallet_endpoints": self.endpoints,
            "wallet_tls": self.tls,
            "release": self.release,
            "next": self.next(),
        })
    }

    pub(super) fn render(&self, style: Style, detail_mode: Detail) -> String {
        let runtime = self.runtime();
        let ready = wallet_ready(self.status);
        let (tone, verdict) = if self.status["readiness"]["consensus"]["state"] == "incompatible"
            || self.status["readiness"]["support"] == "exceeded"
        {
            (Tone::Fail, "Needs attention")
        } else if ready {
            (Tone::Ok, "Ready")
        } else if self.intentionally_stopped() {
            (Tone::Info, "Stopped")
        } else if self.needs_attention() || self.health_check_failed() {
            (Tone::Fail, "Needs attention")
        } else if runtime["phase"] == "ready" {
            (Tone::Warn, "Checking wallet readiness")
        } else {
            (Tone::Warn, stage(runtime))
        };

        let title = match self.status["readiness"]["network"].as_str() {
            Some("testnet") => "Public Testnet",
            Some("mainnet") => "Mainnet",
            _ => "Overview",
        };
        let mut panel = Panel::new(title, Some(tone.badge(style, verdict)), style).label_width(15);
        panel.blank();

        network_rows(&mut panel, &self.status["readiness"], Scope::Brief);

        if let Some((pct, sub)) = snapshot_progress(runtime) {
            panel.bar_row(
                Tone::Active,
                "Snapshot",
                pct,
                &format_percent(pct),
                Some(&sub),
            );
        }

        if let Some((pct, sub)) = zakura_progress(runtime) {
            let z_tone = if ready || pct >= 1000 {
                Tone::Ok
            } else {
                Tone::Warn
            };
            panel.bar_row(z_tone, "Zakura", pct, &format_percent(pct), Some(&sub));
        } else {
            match (zakura_line(runtime), self.running()) {
                (Some(line), _) => {
                    let z_tone = if ready { Tone::Ok } else { Tone::Warn };
                    panel.row(z_tone, "Zakura", &line);
                }
                (None, true) => {
                    panel.row(Tone::Warn, "Zakura", "Waiting for a progress report");
                }
                (None, false) => {
                    panel.row(Tone::Info, "Zakura", "Not running");
                }
            }
        }

        if ready {
            panel.row(Tone::Ok, "Wallet server", "Serving recent blocks");
        } else if self.health_check_failed() {
            panel.row(Tone::Fail, "Wallet server", "Wallet health check failed");
        } else if let Some((pct, sub)) = ztreamer_progress(runtime) {
            panel.bar_row(
                Tone::Warn,
                "Wallet server",
                pct,
                &format_percent(pct),
                Some(&sub),
            );
        } else if let Some(line) = ztreamer_line(runtime) {
            panel.row(Tone::Warn, "Wallet server", &line);
        } else if self.running() {
            panel.row(Tone::Warn, "Wallet server", "Not serving wallets yet");
        } else {
            panel.row(Tone::Info, "Wallet server", "Not running");
        }

        if let Some((used_pct, d_tone, mut summary)) = storage_progress(runtime) {
            if self.low_disk() {
                summary.push_str(". Below the 20 GiB safety margin.");
            }
            panel.bar_row(
                d_tone,
                "Disk",
                used_pct,
                &format_percent(used_pct),
                Some(&summary),
            );
        } else if self.running() {
            panel.row(Tone::Info, "Disk", "Not reported yet");
        } else {
            panel.row(Tone::Info, "Disk", "Measured while the node runs");
        }

        if self.endpoints.is_empty() {
            panel.row(
                Tone::Info,
                "Wallet endpoint",
                "Not published on the Docker host",
            );
        } else {
            let mut detail = self.endpoints.join(", ");
            if self.tls {
                detail.push_str(" (TLS)");
            }
            panel.row(Tone::Info, "Wallet endpoint", &detail);
        }

        let checked = self
            .release
            .and_then(|r| r["checked_at"].as_u64())
            .map(|at| ago(self.now.saturating_sub(at)));
        match (self.release, checked) {
            (Some(r), Some(when)) => {
                let tag = r["tag"].as_str().unwrap_or("unknown");
                let (u_tone, detail) = if r["available"] == true {
                    (
                        Tone::Info,
                        format!("Release {tag} available (checked {when})"),
                    )
                } else if r["comparison_known"] == false {
                    (
                        Tone::Info,
                        format!(
                            "Latest release {tag}; could not compare it with this runtime (checked {when})"
                        ),
                    )
                } else {
                    (Tone::Ok, format!("Up to date with {tag} (checked {when})"))
                };
                panel.row(u_tone, "Update", &detail);
            }
            _ => {
                panel.row(
                    Tone::Info,
                    "Update",
                    "Not checked yet. The background monitor checks once a day.",
                );
            }
        }

        if detail_mode == Detail::Verbose {
            let mut added = false;
            for key in ["message", "error", "node_error"] {
                if let Some(detail) = runtime[key].as_str().filter(|s| !s.is_empty()) {
                    if !added {
                        panel.divider(Some("Detail"));
                        added = true;
                    }
                    panel.kv(key, detail);
                }
            }
        }

        panel.blank();
        panel.footer(format!("  {} {}", style.bold("Next:"), self.next()));
        panel.render()
    }
}

fn ago(seconds: u64) -> String {
    match seconds {
        0..3600 => "within the last hour".into(),
        3600..86_400 => format!("{} h ago", seconds / 3600),
        _ => format!("{} d ago", seconds / 86_400),
    }
}

pub(super) fn doctor(d: &Diagnosis, style: Style, detail_mode: Detail, cmd: &str) -> String {
    let cfg = &d.config;
    let pending = cfg.pending.is_some();
    let problems = d.summary()["findings"].as_array().map_or(0, Vec::len);
    let (tone, verdict) = if problems > 0
        || d.container
            .as_ref()
            .is_some_and(|c| cfg.desired_running && !c.running)
    {
        (Tone::Fail, "Needs attention")
    } else if d.container.as_ref().is_some_and(|c| {
        !c.running || c.free_bytes.is_none() || c.health.as_deref() != Some("healthy")
    }) {
        (Tone::Warn, "Some checks are pending")
    } else {
        (Tone::Ok, "OK - no problems found")
    };

    let mut panel = Panel::new("Doctor", Some(tone.badge(style, verdict)), style).label_width(15);
    panel.blank();

    let docker = format!("docker --context {}", shell_arg(&cfg.context));
    let name = shell_arg(&cfg.container);
    if pending {
        let action = if cfg.previous.is_some() {
            format!("Run `{cmd} repair --action rollback` before other repairs.")
        } else {
            format!("Inspect the update state with `{cmd} --json status` before changing the installation.")
        };
        panel.row(Tone::Fail, "Update journal", &action);
    } else {
        panel.row(Tone::Ok, "Update journal", "No interrupted update");
    }

    let Some(c) = &d.container else {
        let action = if cfg.previous.is_some() {
            format!("Restore the retained container with `{cmd} repair --action rollback`.")
        } else {
            format!("Inspect existing containers with `{docker} ps -a` and locate the one using volume {} before reconfiguring.", cfg.volume)
        };
        panel.row(Tone::Fail, "Container", &format!("Missing. {action}"));
        if d.readiness["network"].is_string() {
            panel.divider(Some("Network"));
            network_rows(&mut panel, &d.readiness, Scope::Full);
        }
        panel.blank();
        return panel.render();
    };

    let constrained = c.oom_killed
        || c.free_bytes.is_some_and(|free| free < LOW_DISK_BYTES)
        || c.corruption.is_some();
    let retry = if pending {
        "Resolve the interrupted update first.".to_owned()
    } else if d.readiness["support"] == "exceeded" {
        "The installed release has reached its Mainnet limit. Keep the original data and review the upgrade first.".to_owned()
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
        panel.row(Tone::Fail, "Container", &action);
        if detail_mode == Detail::Verbose {
            panel.kv("detail", error);
        }
    } else if c.running {
        panel.row(Tone::Ok, "Container", "Running");
    } else if cfg.desired_running {
        panel.row(
            Tone::Fail,
            "Container",
            &format!("Stopped unexpectedly. {retry}"),
        );
    } else {
        panel.row(Tone::Info, "Container", "Intentionally stopped");
    }

    if c.oom_killed {
        panel.row(
            Tone::Fail,
            "Memory",
            &format!("Docker reported an out-of-memory exit. Check the container limit in bytes (0 means no explicit limit) with `{docker} inspect --format '{{{{.HostConfig.Memory}}}}' {name}`. Increase the container memory limit or the memory available to the Docker host/VM, then run `{cmd} check`."),
        );
        if let Some(limit) = c.memory_limit {
            panel.row(
                Tone::Info,
                "Container limit",
                &format!("{} GiB configured. If this limit is the constraint, set NEW_LIMIT to a capacity your host supports and run `{docker} update --memory \"${{NEW_LIMIT:?set NEW_LIMIT first}}\" {name}`. Then run `{cmd} check`.", gibibytes(limit)),
            );
        }
    } else {
        panel.row(Tone::Ok, "Memory", "No out-of-memory exit reported");
    }

    match c.free_bytes {
        Some(free) if free < LOW_DISK_BYTES => {
            panel.row(
                Tone::Fail,
                "Data volume",
                &format!("{} GiB free. Inspect the mounted filesystem with `{docker} exec {name} df -h /data`. Expand it to restore at least 20 GiB free, then run `{cmd} doctor`.", gibibytes(free)),
            );
        }
        Some(free) => {
            panel.row(
                Tone::Ok,
                "Data volume",
                &format!("{} GiB free", gibibytes(free)),
            );
        }
        None => {
            panel.row(Tone::Info, "Data volume", "Free space unavailable");
        }
    }

    match c.corruption {
        Some(Corruption::WalletIndex) => {
            let action = if pending {
                "Resolve the interrupted update first.".to_owned()
            } else {
                format!("If the error persists, allow space for another index, then run `{cmd} stop` and `{cmd} repair --action rebuild-index`. When ready, run `{cmd} start`.")
            };
            panel.row(
                Tone::Fail,
                "Wallet index",
                &format!("Recent logs report index corruption. {action}"),
            );
        }
        Some(Corruption::Unidentified) => {
            panel.row(
                Tone::Fail,
                "Database logs",
                &format!("Corruption reported without a confirmed wallet-index source. Identify the affected database with `{cmd} logs --tail 200` before choosing a repair."),
            );
        }
        None => {
            panel.row(
                Tone::Ok,
                "Database logs",
                "No corruption marker found in the last 200 lines",
            );
        }
    }

    match (c.running, c.health.as_deref()) {
        (false, _) => panel.row(Tone::Info, "Wallet health", "No live check while stopped"),
        (true, Some("healthy")) => {
            panel.row(Tone::Ok, "Wallet health", "Docker health check passed")
        }
        (true, Some("unhealthy")) => panel.row(
            Tone::Fail,
            "Wallet health",
            &format!("Docker health check failed. Run `{cmd} health --verbose`. If syncing, follow `{cmd} status --watch`. {retry}"),
        ),
        _ => panel.row(
            Tone::Warn,
            "Wallet health",
            &format!("Follow progress with `{cmd} status --watch`."),
        ),
    };

    match &c.address_history {
        None => {
            panel.row(Tone::Info, "Address history", "No live check while stopped");
        }
        Some(h) if h["ok"] == true => {
            panel.row(
                Tone::Ok,
                "Address history",
                &format!(
                    "Transparent history verified at {} sampled blocks",
                    h["checked"].as_array().map_or(0, Vec::len)
                ),
            );
        }
        Some(h) if h["pending"] == true => {
            panel.row(
                Tone::Warn,
                "Address history",
                &format!("Waiting for the node RPC. Follow progress with `{cmd} status --watch`."),
            );
        }
        Some(h) if h["unsupported"] == true => {
            panel.row(
                Tone::Info,
                "Address history",
                &format!("Not checked: this runtime image is too old. Check for a newer one with `{cmd} update --check`."),
            );
        }
        Some(h) => {
            panel.row(
                Tone::Fail,
                "Address history",
                &format!("The node cannot serve transparent address history, so wallet servers would show incomplete balances. Run `{cmd} doctor --verbose` to see the failing block."),
            );
            if detail_mode == Detail::Verbose {
                panel.kv("detail", h["error"].as_str().unwrap_or("unknown error"));
            }
        }
    }

    let w = &c.wallet_server;
    if w["enabled"] == true {
        panel.row(
            Tone::Ok,
            "Wallet server",
            &format!(
                "On at {} (cookie in volume {})",
                w["node_rpc"].as_str().unwrap_or("?"),
                w["cookie_volume"].as_str().unwrap_or("?")
            ),
        );
    } else if w["incomplete"] == true {
        panel.row(
            Tone::Fail,
            "Wallet server",
            &format!("Partly configured. Run `{cmd} connect --device server` to finish, or `{cmd} connect --device server --remove` to turn it off."),
        );
    } else {
        panel.row(
            Tone::Info,
            "Wallet server",
            &format!("Off. Turn on with `{cmd} connect --device server`."),
        );
    }

    if d.readiness["network"].is_string() {
        panel.divider(Some("Network"));
        network_rows(&mut panel, &d.readiness, Scope::Full);
    }

    panel.blank();
    panel.render()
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
    if v.get("cookie_volume").is_some() {
        return wallet_server(v, style);
    }
    if let Some(endpoint) = v["endpoint"].as_str() {
        let probe = v.get("host_test").unwrap_or(v);
        let verified = probe["ready"] == true;
        let badge = if verified {
            Some(Tone::Ok.badge(style, "Verified"))
        } else {
            Some(Tone::Info.badge(style, "Configured"))
        };
        let mut panel = Panel::new("Wallet Connection", badge, style).label_width(15);
        panel.blank();
        panel.row(
            if verified { Tone::Ok } else { Tone::Info },
            "Wallet endpoint",
            endpoint,
        );
        if verified {
            panel.row(
                Tone::Ok,
                "Host check",
                &format!(
                    "Verified from this computer: {} compact block {}{}.",
                    probe["chain"].as_str().unwrap_or("mainnet"),
                    probe["compact_block_height"],
                    if probe["tls_verified"] == true {
                        " over trusted TLS"
                    } else {
                        ""
                    }
                ),
            );
        }
        if let Some(peer) = v["allowed_device"].as_str() {
            panel.row(
                Tone::Warn,
                "Allowed device",
                &format!("{peer}. Verification from that device is still needed."),
            );
        }
        panel.blank();
        if let Some(next) = v["instructions"].as_str() {
            panel.footer(format!("  {next}"));
        }
        return panel.render();
    }
    if let Some(bindings) = v["bindings"].as_array() {
        let mut panel = Panel::new(
            "Wallet Connection",
            Some(Tone::Info.badge(style, "Bindings")),
            style,
        )
        .label_width(15);
        panel.blank();
        if let Some(address) = loopback_binding(bindings).filter(|_| v["tls"] == false) {
            panel.row(Tone::Info, "Wallet endpoint", &format!("http://{address}"));
            panel.row(
                Tone::Warn,
                "Verification",
                &format!("Unverified. On the Docker host, run `zovereign connect --test http://{address}`."),
            );
        } else {
            for binding in bindings {
                panel.row(
                    Tone::Info,
                    "Wallet port",
                    &format!(
                        "{} on {}",
                        binding["HostPort"].as_str().unwrap_or("?"),
                        binding["HostIp"].as_str().unwrap_or("?")
                    ),
                );
            }
        }
        if let Some(endpoint) = v["private_endpoint"]["endpoint"].as_str() {
            panel.row(Tone::Info, "Private endpoint", endpoint);
        }
        panel.blank();
        if v["tls"] == true {
            panel.footer("  Use `zovereign connect --test https://HOST:PORT` with the certificate hostname and published port.");
        } else {
            panel.footer("  Use `zovereign connect --device local` to configure a local wallet, or `--device private` for another device.");
        }
        return panel.render();
    }
    format_value(v, style)
}

fn wallet_server(v: &Value, style: Style) -> String {
    if v["enabled"] != true {
        let (tone, verdict, note) = if v["cookie_volume_kept"].is_string() {
            (
                Tone::Ok,
                "Turning off",
                format!(
                    "The node RPC is private again. The cookie volume {} is kept; remove it with `docker volume rm` once no wallet server uses it.",
                    v["cookie_volume_kept"].as_str().unwrap_or("")
                ),
            )
        } else if v["incomplete"] == true {
            (
                Tone::Fail,
                "Partly configured",
                "Run `zovereign connect --device server` to finish, or add `--remove` to turn it off.".to_owned(),
            )
        } else {
            (
                Tone::Info,
                "Off",
                "Turn it on with `zovereign connect --device server`.".to_owned(),
            )
        };
        let mut panel =
            Panel::new("Wallet Server", Some(tone.badge(style, verdict)), style).label_width(15);
        panel.blank();
        panel.row(tone, "Wallet server", verdict);
        panel.note(&note, None);
        panel.blank();
        if let Some(next) = v["next"].as_str() {
            panel.footer(format!("  {next}"));
        }
        return panel.render();
    }

    let verdict = if v["changed"] == true {
        "Turning on"
    } else {
        "On"
    };
    let mut panel =
        Panel::new("Wallet Server", Some(Tone::Ok.badge(style, verdict)), style).label_width(15);
    panel.blank();
    panel.row(
        Tone::Info,
        "Node RPC",
        &format!(
            "{} (cookie required, this computer only)",
            v["node_rpc"].as_str().unwrap_or("?")
        ),
    );
    panel.row(
        Tone::Info,
        "Cookie",
        &format!(
            "Volume {}, file .cookie, readable by group {}",
            v["cookie_volume"].as_str().unwrap_or("?"),
            v["group"]
        ),
    );
    if let Some(url) = v["compact_blocks"].as_str() {
        panel.row(Tone::Info, "Compact blocks", url);
    }
    match &v["address_history"] {
        h if h["ok"] == true => {
            panel.row(Tone::Ok, "Address history", "Verified");
        }
        h if h["pending"] == true => {
            panel.row(Tone::Warn, "Address history", "Waiting for the node RPC");
        }
        Value::Null => {}
        h => {
            panel.row(
                Tone::Fail,
                "Address history",
                h["error"].as_str().unwrap_or("Check failed"),
            );
        }
    }
    if let Some(lines) = v["zipherd_toml"].as_array() {
        panel.divider(Some(
            "zipherd.toml (mount cookie volume read-only at /node)",
        ));
        for line in lines {
            panel.line(format!("  {}", style.accent(line.as_str().unwrap_or(""))));
        }
        panel.line(format!(
            "  {}",
            style.dim(format!(
                "Docker: -v {}:/node:ro --network host",
                v["cookie_volume"].as_str().unwrap_or("?")
            ))
        ));
    }
    if v["zipherd_toml"].is_array() && v["compact_blocks"].is_string() {
        panel.blank();
        panel.note(
            if v["compact_blocks_tls"] == true {
                "compact_blocks is left out: this node serves TLS for its public hostname, not 127.0.0.1."
            } else {
                "compact_blocks is left out: zipherd 0.3.0 crashes when it is set. Add the Compact blocks address once zipherd fixes this, for a faster first sync."
            },
            Some(Tone::Muted),
        );
    }
    panel.blank();
    if let Some(next) = v["next"].as_str() {
        panel.footer(format!("  {next}"));
    }
    panel.render()
}

pub(super) fn update(v: &Value, style: Style) -> String {
    let available = v["available"].as_bool();
    let compatible = v["compatible"].as_bool();
    let cli = v["cli_update"].as_str();
    let (tone, verdict) = if v["current_image_available"] == false {
        (Tone::Fail, "Original image missing")
    } else if available == Some(true) && compatible == Some(false) {
        (Tone::Fail, "Runtime update is incompatible")
    } else if available == Some(true) && compatible == Some(true) {
        (Tone::Ok, "Compatible runtime update available")
    } else if cli == Some("available") {
        (Tone::Info, "CLI update available")
    } else if available == Some(false) {
        (Tone::Ok, "Runtime is up to date")
    } else if v["updated"] == true {
        (Tone::Ok, "Runtime updated; previous container retained.")
    } else if v["accepted"] == true {
        (Tone::Ok, "Runtime update accepted")
    } else if v["rolled_back"] == true {
        (Tone::Ok, "Previous runtime restored")
    } else if v["updated"] == false {
        (Tone::Ok, "Runtime unchanged")
    } else if cli.is_some_and(|s| s.starts_with("updated to ")) {
        (Tone::Ok, "CLI updated")
    } else if cli == Some("up to date") {
        (Tone::Ok, "CLI is up to date")
    } else {
        (Tone::Info, "Nothing to update")
    };

    let mut panel = Panel::new("Update", Some(tone.badge(style, verdict)), style).label_width(16);
    panel.blank();

    if let Some(has_update) = available {
        panel.row(
            Tone::Ok,
            "Image comparison",
            &format!(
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
            _ if v["current_image_available"] == false => {
                panel.row(
                    Tone::Fail,
                    "Compatibility",
                    if v["current_contract"]["database_major"] == "32" {
                        "Using saved container versions for comparison only. Run `zovereign migrate --help` to review copy recovery."
                    } else {
                        "Using saved container versions for comparison only. Restore the original image before updating."
                    },
                );
            }
            Some(true) => {
                panel.row(
                    Tone::Ok,
                    "Compatibility",
                    "Bundled service versions and database format match",
                );
            }
            Some(false) => {
                panel.row(
                    Tone::Fail,
                    "Compatibility",
                    "Choose an image matching the installed service versions and database format.",
                );
            }
            None => {
                panel.row(Tone::Info, "Compatibility", "Unknown");
            }
        }
        if has_update && compatible == Some(true) {
            panel.footer("  Next: To apply this image, rerun the same update command without `--check` or `--search`.");
        }
    } else if v["updated"] == true {
        panel.row(Tone::Ok, "Runtime", "Replacement installed");
        if v["previous_retained"] == true {
            panel.row(Tone::Ok, "Rollback", "Previous container retained");
        }
        let next = if v["readiness_pending"] == true {
            "Run `zovereign health` before `zovereign update --accept`."
        } else {
            "The node is stopped. Run `zovereign start` when ready to verify the update."
        };
        panel.row(Tone::Warn, "Wallet readiness", next);
    } else if v["accepted"] == true || v["rolled_back"] == true {
        panel.row(Tone::Ok, "Runtime", verdict);
        if v["volume_preserved"] == true || v["data_preserved"] == true {
            panel.row(Tone::Ok, "Node data", "Retained");
        }
        if let Some(name) = v["failed_container_retained"].as_str() {
            panel.row(Tone::Info, "Retained old", name);
        }
    } else if let Some(reason) = v["reason"].as_str() {
        panel.row(Tone::Info, "Runtime", reason);
    }

    if let Some(cli) = cli {
        let mut detail = cli.to_owned();
        if let Some(latest) = v["cli_latest"].as_str() {
            let _ = write!(detail, " (latest {latest})");
        }
        if cli == "available" {
            detail.push_str(". Run `zovereign update --cli-only`.");
        }
        let c_tone = if cli == "up to date" || cli.starts_with("updated to ") {
            Tone::Ok
        } else {
            Tone::Info
        };
        panel.row(c_tone, "CLI", &detail);
    }
    if let Some(message) = v["installation"].as_str() {
        panel.row(Tone::Info, "Node", message);
    }
    panel.blank();
    panel.render()
}

#[cfg(test)]
mod tests {
    use super::{connect, stats, update, Detail, Overview, Style};
    use serde_json::json;

    #[test]
    fn private_address_precedes_host_evidence_and_device_instructions() {
        let report = json!({
            "endpoint":"https://node.example:8443", "allowed_device":"phone",
            "host_test":{"ready":true, "chain":"main", "compact_block_height":100, "tls_verified":true},
            "device_verified":false, "instructions":"Run the server test on the phone."
        });
        let view = connect(&report, Style::Plain);
        let collapsed = view
            .replace('│', " ")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        assert!(collapsed.contains("Wallet endpoint https://node.example:8443"));
        assert!(collapsed.contains("from this computer: main compact block 100 over trusted TLS"));
        assert!(collapsed.contains("Verification from that device is still needed"));
        assert!(collapsed.contains("Run the server test on the phone."));
    }

    #[test]
    fn available_cli_update_is_the_heading_when_no_runtime_update_is_needed() {
        for mut result in [json!({}), json!({"available": false, "compatible": true})] {
            result["cli_update"] = json!("available");
            result["cli_latest"] = json!("v1.2.3");

            let view = update(&result, Style::Plain);
            assert!(view
                .lines()
                .next()
                .is_some_and(|l| l.contains("CLI update available")));
            assert!(view.contains("latest v1.2.3"));
        }
    }

    #[test]
    fn incompatible_runtime_gets_no_apply_instruction() {
        let report = json!({"available":true, "compatible":false, "image":"candidate", "cli_update":"up to date"});
        let view = update(&report, Style::Plain);
        assert!(view.contains("✗ Runtime update is incompatible"));
        assert!(!view.contains("To apply"));
        assert!(view.contains("✓  CLI"));
        assert!(view.contains("up to date"));
        assert!(update(&json!({"accepted":true}), Style::Plain).contains("accepted"));
    }

    fn ready_node() -> serde_json::Value {
        const GIB: u64 = 1024 * 1024 * 1024;
        json!({
            "state": "running",
            "health": "healthy",
            "desired_running": true,
            "pending_operation": null,
            "runtime": {
                "phase": "ready",
                "node": {"blocks": 3_634_648, "estimatedheight": 3_634_650},
                "storage": {"used_bytes": 400 * GIB, "free_bytes": 488 * GIB, "total_bytes": 900 * GIB}
            }
        })
    }

    fn bindings() -> serde_json::Value {
        json!({"bindings": [{"HostIp": "127.0.0.1", "HostPort": "9067"}], "tls": false})
    }

    #[test]
    fn overview_shows_disk_endpoint_update_and_one_next_step() {
        let status = ready_node();
        let connect = bindings();
        let release = json!({"checked_at": 1_000, "tag": "v0.3.0", "available": true, "comparison_known": true});
        let view = Overview::new(&status, Some(&connect), Some(&release), 1_000 + 3 * 3600)
            .render(Style::Plain, Detail::Summary);
        assert!(view.contains("✓ Ready"));
        assert!(view.contains("3634648 of about 3634650 blocks (2 behind)"));
        assert!(view.contains("Serving recent blocks"));
        assert!(view.contains("400 GiB used, 488 GiB free of 900 GiB"));
        assert!(view.contains("127.0.0.1:9067"));
        assert!(view.contains("Release v0.3.0 available (checked 3 h ago)"));
        assert!(view.contains(
            "Next: Release v0.3.0 is available. Review it with `zovereign update --check`."
        ));

        let current = json!({"checked_at": 1_000, "tag": "v0.3.0", "available": false, "comparison_known": true});
        let view = Overview::new(&status, Some(&connect), Some(&current), 1_000);
        assert!(view
            .render(Style::Plain, Detail::Summary)
            .contains("Up to date with v0.3.0 (checked within the last hour)"));
        assert_eq!(
            view.next(),
            "Run `zovereign connect` to connect your wallet."
        );
    }

    #[test]
    fn overview_next_step_follows_urgency() {
        let connect = bindings();
        let release = json!({"checked_at": 0, "tag": "v9.0.0", "available": true});
        let next = |status: &serde_json::Value| {
            Overview::new(status, Some(&connect), Some(&release), 0).next()
        };

        let mut syncing = ready_node();
        syncing["health"] = json!("starting");
        syncing["runtime"]["phase"] = json!("syncing");
        assert!(next(&syncing).contains("status --watch"));

        let mut unhealthy = ready_node();
        unhealthy["health"] = json!("unhealthy");
        let view = Overview::new(&unhealthy, Some(&connect), Some(&release), 0);
        assert!(view.next().contains("`zovereign health`"));
        assert!(view
            .render(Style::Plain, Detail::Summary)
            .contains("✗ Needs attention"));

        let mut low = ready_node();
        // Older runtimes only know the total and available space.
        low["runtime"]["storage"] =
            json!({"free_bytes": 5 * 1024_u64.pow(3), "total_bytes": 900 * 1024_u64.pow(3)});
        assert!(next(&low).contains("Free space is low"));
        let rendered_low = Overview::new(&low, None, None, 0).render(Style::Plain, Detail::Summary);
        assert!(rendered_low.contains("✗  Disk"));
        assert!(rendered_low.contains("5 GiB free of 900 GiB"));
        assert!(!rendered_low.contains("GiB used"));

        let mut stopped = ready_node();
        stopped["state"] = json!("exited");
        stopped["desired_running"] = json!(false);
        stopped["runtime"] = json!({"phase": "stopped"});
        assert_eq!(
            next(&stopped),
            "Run `zovereign start` when you want the node running."
        );
        let view =
            Overview::new(&stopped, Some(&connect), None, 0).render(Style::Plain, Detail::Summary);
        assert!(view.contains("• Stopped"));
        assert!(view.contains("Measured while the node runs"));
        assert!(view.contains("Not checked yet"));

        let mut crashed = stopped.clone();
        crashed["desired_running"] = json!(true);
        assert!(next(&crashed).contains("stopped unexpectedly"));

        let mut interrupted = ready_node();
        interrupted["pending_operation"] = json!({"kind": "update"});
        assert!(next(&interrupted).contains("update was interrupted"));
    }

    #[test]
    fn overview_endpoints_cover_all_interfaces_ipv6_and_tls() {
        let status = ready_node();
        let connect = json!({"tls": true, "bindings": [
            {"HostIp": "", "HostPort": "9067"}, {"HostIp": "::1", "HostPort": "9067"}
        ]});
        let view = Overview::new(&status, Some(&connect), None, 0);
        assert!(view
            .render(Style::Plain, Detail::Summary)
            .contains("0.0.0.0:9067, [::1]:9067 (TLS)"));
        assert_eq!(view.summary()["wallet_endpoints"][1], "[::1]:9067");
    }

    #[test]
    fn stats_renders_cpu_and_memory_bars() {
        let sample = json!({
            "CPUPerc": "24.50%",
            "MemPerc": "41.20%",
            "MemUsage": "6.59GiB / 16GiB",
            "BlockIO": "12.4GB / 4.2GB",
            "NetIO": "1.8GB / 320MB",
            "PIDs": "42"
        });
        let rendered = stats(&sample, Style::Plain);
        assert!(rendered.contains("Node Resource Usage"));
        assert!(rendered.contains("24.50%"));
        assert!(rendered.contains("41.20%"));
        assert!(rendered.contains("6.59GiB / 16GiB"));
        assert!(rendered.contains("━"));
        assert!(rendered.contains("42"));
    }
}
