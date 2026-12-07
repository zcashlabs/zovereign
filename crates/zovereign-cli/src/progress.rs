//! First-sync progress and wallet readiness.
use super::style::Detail;
use super::{gibibytes, style_container_state, style_health, style_phase, Style};
use serde_json::Value;
use std::fmt::Write as _;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum ReadyHint {
    Show,
    AlreadyShown,
}

const LOGS: &str = "Inspect the node with `zovereign logs --tail 50`.";

pub(super) fn wallet_ready(v: &Value) -> bool {
    v["state"] == "running" && v["health"] == "healthy" && v["runtime"]["phase"] == "ready"
}

pub(super) fn stage(runtime: &Value) -> &str {
    match (runtime["phase"].as_str(), runtime["service"].as_str()) {
        (Some("initializing"), _) => "Preparing the node",
        (Some("checking_database"), _) => "Checking existing node data",
        (Some("downloading"), _) => "Downloading the chain snapshot",
        (Some("verifying"), _) => "Verifying the snapshot checksum",
        (Some("restoring" | "extracting"), _) => "Restoring the snapshot database",
        (Some("starting"), Some("ztreamer")) => "Starting the Ztreamer wallet server",
        (Some("syncing"), Some("ztreamer")) if runtime["wallet_server_height"].is_u64() => {
            "Catching up the Ztreamer wallet index"
        }
        (Some("syncing"), Some("ztreamer")) => "Waiting for the Ztreamer wallet server",
        (Some("syncing"), _) => "Waiting for Zakura to reach the chain tip",
        (Some("starting"), _) => "Starting the node",
        (Some("stopped"), _) => "Node stopped",
        (Some("error" | "failed"), _) => "Node needs attention",
        (Some("ready"), _) => "ready",
        _ => "Waiting for a progress report",
    }
}

pub(super) fn status(v: &Value, style: Style, hint: ReadyHint, detail: Detail) -> String {
    let runtime = &v["runtime"];
    let phase = runtime["phase"].as_str().unwrap_or("unknown");
    let state = v["state"].as_str().unwrap_or("unknown");
    let label = if phase == "ready" && !wallet_ready(v) {
        "Checking wallet readiness"
    } else {
        stage(runtime)
    };
    let styled = if wallet_ready(v) {
        style_phase("ready", style)
    } else if matches!(phase, "error" | "failed") {
        style.fail_bold(label)
    } else {
        style.info(label)
    };
    let mut out = format!(
        "{} {styled} ({})\n",
        style.bold("Zovereign:"),
        style_container_state(state, style)
    );
    for line in [
        snapshot_line(runtime).map(|s| format!("Snapshot: {s}")),
        zakura_line(runtime).map(|s| format!("Zakura: {s}")),
        ztreamer_line(runtime).map(|s| format!("Ztreamer: {s}")),
    ]
    .into_iter()
    .flatten()
    {
        let _ = writeln!(out, "{line}");
    }
    let health = v["health"].as_str().unwrap_or("unknown");
    let _ = writeln!(
        out,
        "{}: {}; {}: {}",
        style.bold("Health"),
        style_health(health, style),
        style.bold("container"),
        v["container"].as_str().unwrap_or("unknown")
    );
    if detail == Detail::Verbose {
        for key in ["message", "error", "node_error"] {
            if let Some(detail) = runtime[key].as_str() {
                let _ = writeln!(out, "{detail}");
            }
        }
    }
    if wallet_ready(v) && hint == ReadyHint::Show {
        out.push_str("Ready. Run `zovereign connect` to connect your wallet.\n");
    } else if phase == "stopped" && v["desired_running"] == false {
        out.push_str("Run `zovereign start` when you want the node to resume.\n");
    } else if let Some(next) = v["next"].as_str() {
        let _ = writeln!(out, "{next}");
    } else if matches!(phase, "error" | "failed" | "unknown") || state == "restarting" {
        let _ = writeln!(out, "{LOGS}");
    }
    out
}

/// Download progress, with speed and time left once the runtime has measured them.
pub(super) fn snapshot_line(runtime: &Value) -> Option<String> {
    let done = runtime["completed_bytes"].as_u64()?;
    let total = runtime["total_bytes"].as_u64().filter(|v| *v > 0)?;
    let tenths = (u128::from(done) * 1000 + u128::from(total) / 2) / u128::from(total);
    let mut line = format!(
        "{}.{}% - {} / {} GiB",
        tenths / 10,
        tenths % 10,
        gibibytes(done),
        gibibytes(total)
    );
    if let (Some(rate), Some(seconds)) = (
        runtime["bytes_per_second"].as_u64(),
        runtime["eta_seconds"].as_u64(),
    ) {
        let speed = if rate < 1024 * 1024 {
            format!("{} KiB/s", rate.div_ceil(1024))
        } else {
            format!(
                "{}.{} MiB/s",
                rate / (1024 * 1024),
                (rate % (1024 * 1024)) * 10 / (1024 * 1024)
            )
        };
        let _ = write!(
            line,
            " · {speed} · about {} left to download",
            duration(seconds)
        );
    }
    Some(line)
}

pub(super) fn zakura_line(runtime: &Value) -> Option<String> {
    let height = runtime["node"]["blocks"].as_u64()?;
    Some(match runtime["node"]["estimatedheight"].as_u64() {
        Some(tip) => format!(
            "{height} of about {tip} blocks ({} behind)",
            tip.saturating_sub(height)
        ),
        None => format!("block {height}"),
    })
}

pub(super) fn ztreamer_line(runtime: &Value) -> Option<String> {
    let indexed = runtime["wallet_server_height"].as_u64()?;
    Some(match runtime["node"]["blocks"].as_u64() {
        Some(node) => format!(
            "indexed through block {indexed} ({} blocks behind Zakura)",
            node.saturating_sub(indexed)
        ),
        None => format!("indexed through block {indexed}"),
    })
}

fn duration(seconds: u64) -> String {
    if seconds < 60 {
        format!("{seconds} s")
    } else if seconds < 3600 {
        format!("{} min", seconds.div_ceil(60))
    } else {
        format!("{} h {} min", seconds / 3600, seconds % 3600 / 60)
    }
}
