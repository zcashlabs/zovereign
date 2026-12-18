//! First-sync progress, live pipeline rendering, and wallet readiness.
use super::style::Detail;
use super::tui::{
    format_commas, format_elapsed, format_percent, permille, spinner_frame, Panel, StepState, Tone,
};
use super::{gibibytes, style_container_state, style_health, Style};
use serde_json::Value;
use std::fmt::Write as _;
use std::time::Duration;
use zovereign_core::doctor::LOW_DISK_BYTES;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum ReadyHint {
    Show,
    AlreadyShown,
}

/// Optional live-rendering metadata for foreground `up` and `status --watch`.
#[derive(Clone, Copy)]
pub(super) struct LiveMeta<'a> {
    pub(super) tick: usize,
    pub(super) elapsed: Duration,
    pub(super) footer_hint: &'a str,
}

const LOGS: &str = "Inspect the node with `zovereign logs --tail 50`.";

pub(super) fn wallet_ready(v: &Value) -> bool {
    v["readiness"]["support"] != "exceeded"
        && v["readiness"]["consensus"]["state"] != "incompatible"
        && v["state"] == "running"
        && v["health"] == "healthy"
        && v["runtime"]["phase"] == "ready"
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
        (Some("ready"), _) => "Ready",
        _ => "Waiting for a progress report",
    }
}

fn short_stage(v: &Value) -> &'static str {
    let runtime = &v["runtime"];
    if v["readiness"]["consensus"]["state"] == "incompatible" {
        return "Incompatible";
    }
    if v["readiness"]["support"] == "exceeded" {
        return "Support ended";
    }
    if wallet_ready(v) {
        return "Ready";
    }
    match (runtime["phase"].as_str(), runtime["service"].as_str()) {
        (Some("initializing"), _) => "Initializing",
        (Some("checking_database"), _) => "Checking DB",
        (Some("downloading"), _) => "Downloading",
        (Some("verifying"), _) => "Verifying",
        (Some("restoring" | "extracting"), _) => "Restoring",
        (Some("starting"), _) => "Starting",
        (Some("syncing"), Some("ztreamer")) => "Indexing",
        (Some("syncing"), _) => "Syncing",
        (Some("ready"), _) => "Checking health",
        (Some("stopped"), _) => "Stopped",
        (Some("error" | "failed"), _) => "Needs attention",
        _ if v["state"] != "running" => "Stopped",
        _ => "Starting",
    }
}

fn pipeline_steps(v: &Value) -> Vec<(&'static str, StepState)> {
    let runtime = &v["runtime"];
    let phase = runtime["phase"].as_str().unwrap_or("unknown");
    let service = runtime["service"].as_str().unwrap_or("");
    let testnet = v["readiness"]["network"].as_str() == Some("testnet");
    let ready = wallet_ready(v);
    let failed = matches!(phase, "error" | "failed")
        || v["readiness"]["consensus"]["state"] == "incompatible"
        || v["readiness"]["support"] == "exceeded";

    if testnet {
        let active_idx = if ready {
            4
        } else if phase == "ready"
            || (phase == "syncing" && service == "ztreamer")
            || (phase == "starting" && service == "ztreamer")
        {
            2
        } else if phase == "syncing" || phase == "starting" {
            1
        } else {
            0
        };
        let names = ["Start", "Zakura", "Ztreamer", "Ready"];
        return names
            .iter()
            .enumerate()
            .map(|(i, &name)| {
                let state = if ready || i < active_idx {
                    StepState::Done
                } else if i == active_idx {
                    if failed {
                        StepState::Failed
                    } else {
                        StepState::Active
                    }
                } else {
                    StepState::Pending
                };
                (name, state)
            })
            .collect();
    }

    let active_idx = if ready {
        5
    } else {
        match (phase, service) {
            ("initializing" | "checking_database", _) => 0,
            ("downloading" | "verifying", _) => 1,
            ("restoring" | "extracting", _) => 2,
            ("starting", "ztreamer") | ("syncing", "ztreamer") | ("ready", _) => 4,
            ("starting" | "syncing", _) => 3,
            _ => 0,
        }
    };
    let names = ["Start", "Snapshot", "Restore", "Zakura", "Ztreamer"];
    names
        .iter()
        .enumerate()
        .map(|(i, &name)| {
            let state = if ready || i < active_idx {
                StepState::Done
            } else if i == active_idx {
                if failed {
                    StepState::Failed
                } else {
                    StepState::Active
                }
            } else {
                StepState::Pending
            };
            (name, state)
        })
        .collect()
}

pub(super) fn status(v: &Value, style: Style, hint: ReadyHint, detail: Detail) -> String {
    status_live(v, style, hint, detail, None)
}

pub(super) fn status_live(
    v: &Value,
    style: Style,
    hint: ReadyHint,
    detail: Detail,
    live: Option<LiveMeta<'_>>,
) -> String {
    let runtime = &v["runtime"];
    let phase = runtime["phase"].as_str().unwrap_or("unknown");
    let state = v["state"].as_str().unwrap_or("unknown");
    let ready = wallet_ready(v);
    let label = if v["readiness"]["consensus"]["state"] == "incompatible" {
        "Incompatible node and wallet server"
    } else if v["readiness"]["support"] == "exceeded" {
        "Software support ended"
    } else if phase == "ready" && !ready {
        "Checking wallet readiness"
    } else {
        stage(runtime)
    };

    let network_title = match v["readiness"]["network"].as_str() {
        Some("testnet") => "Public Testnet",
        Some("mainnet") => "Mainnet",
        _ => "Node Status",
    };

    let badge = {
        let short = short_stage(v);
        let core = if ready {
            Tone::Ok.badge(style, short)
        } else if matches!(phase, "error" | "failed")
            || v["readiness"]["consensus"]["state"] == "incompatible"
            || v["readiness"]["support"] == "exceeded"
        {
            Tone::Fail.badge(style, short)
        } else if phase == "stopped" || state != "running" {
            Tone::Muted.badge(style, short)
        } else if let Some(meta) = live {
            format!(
                "{} {}",
                style.accent(spinner_frame(meta.tick)),
                style.accent(short)
            )
        } else {
            Tone::Active.badge(style, short)
        };
        if let Some(meta) = live {
            format!(
                "{core} {} {}",
                style.dim("·"),
                style.dim(format_elapsed(meta.elapsed))
            )
        } else {
            core
        }
    };

    let mut panel = Panel::new(network_title, Some(badge), style).label_width(13);
    panel.blank();

    if state == "running" && phase != "stopped" {
        let steps = pipeline_steps(v);
        panel.pipeline(&steps, live.map(|m| m.tick));
        panel.blank();
    }

    let stage_tone = if ready {
        Tone::Ok
    } else if matches!(phase, "error" | "failed")
        || v["readiness"]["consensus"]["state"] == "incompatible"
        || v["readiness"]["support"] == "exceeded"
    {
        Tone::Fail
    } else if phase == "stopped" || state != "running" {
        Tone::Muted
    } else {
        Tone::Active
    };
    panel.row_toned(stage_tone, "Stage", label, stage_tone);

    if let Some((pct, sub)) = snapshot_progress(runtime) {
        let tone = if pct >= 1000 { Tone::Ok } else { Tone::Active };
        panel.bar_row(tone, "Snapshot", pct, &format_percent(pct), Some(&sub));
    }

    if let Some((pct, sub)) = zakura_progress(runtime) {
        let tone = if ready || pct >= 1000 {
            Tone::Ok
        } else {
            Tone::Active
        };
        panel.bar_row(tone, "Zakura", pct, &format_percent(pct), Some(&sub));
    } else if let Some(line) = zakura_line(runtime) {
        let tone = if ready { Tone::Ok } else { Tone::Active };
        panel.row(tone, "Zakura", &line);
    }

    if let Some((pct, sub)) = ztreamer_progress(runtime) {
        let tone = if ready || pct >= 1000 {
            Tone::Ok
        } else {
            Tone::Active
        };
        panel.bar_row(tone, "Ztreamer", pct, &format_percent(pct), Some(&sub));
    } else if let Some(line) = ztreamer_line(runtime) {
        let tone = if ready { Tone::Ok } else { Tone::Active };
        panel.row(tone, "Ztreamer", &line);
    } else if ready {
        let msg = match runtime["compact_block_height"].as_u64() {
            Some(height) => format!(
                "Serving recent compact blocks (block {})",
                format_commas(height)
            ),
            None => "Serving recent compact blocks".to_owned(),
        };
        panel.row(Tone::Ok, "Ztreamer", &msg);
    }

    if let Some((used_pct, tone, summary)) = storage_progress(runtime) {
        panel.bar_row(
            tone,
            "Disk",
            used_pct,
            &format_percent(used_pct),
            Some(&summary),
        );
    }

    panel.divider(Some("Runtime"));
    let health = v["health"].as_str().unwrap_or("unknown");
    let container = v["container"].as_str().unwrap_or("unknown");
    let container_line = format!(
        "{container} ({}) {} {}: {}",
        style_container_state(state, style),
        style.dim("·"),
        style.dim("Health"),
        style_health(health, style),
    );
    let container_tone = if state == "running" && health == "healthy" {
        Tone::Ok
    } else if health == "unhealthy" || state == "restarting" {
        Tone::Fail
    } else if state == "running" {
        Tone::Warn
    } else {
        Tone::Muted
    };
    let padded_label = format!("{:<13}", "Container");
    panel.line(format!(
        "{}  {}  {container_line}",
        container_tone.styled_icon(style),
        style.bold(&padded_label),
    ));

    network_rows(&mut panel, &v["readiness"], Scope::Brief);

    if detail == Detail::Verbose {
        let mut added_divider = false;
        for key in ["message", "error", "node_error"] {
            if let Some(text) = runtime[key].as_str().filter(|s| !s.is_empty()) {
                if !added_divider {
                    panel.divider(Some("Detail"));
                    added_divider = true;
                }
                panel.kv(key, text);
            }
        }
    }

    panel.blank();

    if ready && hint == ReadyHint::Show {
        panel.footer(format!(
            "  {} Ready. Run {} to connect your wallet.",
            style.bold("Next:"),
            style.accent("`zovereign connect`")
        ));
    } else if phase == "stopped"
        && v["desired_running"] == false
        && v["readiness"]["support"] != "exceeded"
    {
        panel.footer(format!(
            "  {} Run {} when you want the node to resume.",
            style.bold("Next:"),
            style.accent("`zovereign start`")
        ));
    } else if let Some(next) = v["next"].as_str() {
        panel.footer(format!("  {} {next}", style.bold("Next:")));
    } else if matches!(phase, "error" | "failed" | "unknown") || state == "restarting" {
        panel.footer(format!("  {} {LOGS}", style.bold("Next:")));
    }

    if let Some(meta) = live {
        panel.footer(format!("  {}", style.dim(meta.footer_hint)));
    }

    panel.render()
}

pub(super) fn snapshot_progress(runtime: &Value) -> Option<(u64, String)> {
    let done = runtime["completed_bytes"].as_u64()?;
    let total = runtime["total_bytes"].as_u64().filter(|v| *v > 0)?;
    let pct = permille(done, total);
    let mut detail = format!("{} / {} GiB", gibibytes(done), gibibytes(total));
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
            detail,
            " · {speed} · about {} left to download",
            duration(seconds)
        );
    }
    Some((pct, detail))
}

pub(super) fn zakura_progress(runtime: &Value) -> Option<(u64, String)> {
    let height = runtime["node"]["blocks"].as_u64()?;
    let tip = runtime["node"]["estimatedheight"]
        .as_u64()
        .filter(|v| *v > 0)?;
    let pct = permille(height, tip);
    let behind = tip.saturating_sub(height);
    let detail = if behind == 0 {
        format!("{height} of about {tip} blocks (at tip)")
    } else {
        format!("{height} of about {tip} blocks ({behind} behind)")
    };
    Some((pct, detail))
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

pub(super) fn ztreamer_progress(runtime: &Value) -> Option<(u64, String)> {
    let indexed = runtime["wallet_server_height"].as_u64()?;
    let node = runtime["node"]["blocks"].as_u64().filter(|v| *v > 0)?;
    let pct = permille(indexed, node);
    let behind = node.saturating_sub(indexed);
    let detail = format!("indexed through block {indexed} ({behind} blocks behind Zakura)");
    Some((pct, detail))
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

pub(super) fn storage_progress(runtime: &Value) -> Option<(u64, Tone, String)> {
    let storage = &runtime["storage"];
    let total = storage["total_bytes"].as_u64().filter(|t| *t > 0)?;
    let free = storage["free_bytes"].as_u64()?.min(total);
    let used = storage["used_bytes"]
        .as_u64()
        .unwrap_or_else(|| total.saturating_sub(free))
        .min(total);
    let used_pct = permille(used, total);
    let tone = if free < LOW_DISK_BYTES {
        Tone::Fail
    } else if used_pct >= 850 {
        Tone::Warn
    } else {
        Tone::Ok
    };
    let free_gib = (free + (1024 * 1024 * 1024) / 2) / (1024 * 1024 * 1024);
    let total_gib = (total + (1024 * 1024 * 1024) / 2) / (1024 * 1024 * 1024);
    let summary = match storage["used_bytes"].as_u64() {
        Some(u) => {
            let used_gib = (u + (1024 * 1024 * 1024) / 2) / (1024 * 1024 * 1024);
            format!("{used_gib} GiB used, {free_gib} GiB free of {total_gib} GiB")
        }
        None => format!("{free_gib} GiB free of {total_gib} GiB"),
    };
    Some((used_pct, tone, summary))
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

#[derive(PartialEq, Eq)]
pub(super) enum Scope {
    Brief,
    Full,
}

pub(super) fn network_rows(panel: &mut Panel, r: &Value, detail: Scope) {
    let Some(name) = r["network"].as_str() else {
        return;
    };
    let c = &r["consensus"];
    let active = c["active"].as_str().unwrap_or("upgrade unknown");
    let next = match (c["next"].as_str(), c["activation_height"].as_u64()) {
        (Some(upgrade), Some(height)) => format!("next {upgrade} at block {height}"),
        _ if c["active"].is_string() => "no upgrade scheduled".into(),
        _ => "activation unknown".into(),
    };
    panel.row(
        Tone::Info,
        "Network",
        &format!("{name} · {active} · {next}"),
    );
    if let Some(limit) = r["last_supported_block"].as_u64() {
        let state = r["support"].as_str().unwrap_or("unknown");
        let cached = if r["cached"] == true {
            " (last observed height)"
        } else {
            ""
        };
        let tone = match state {
            "exceeded" => Tone::Fail,
            "reached" | "approaching" => Tone::Warn,
            _ => Tone::Info,
        };
        panel.row(
            tone,
            "Support",
            &format!(
                "Zakura {}: last supported block {limit} · {state}{cached}",
                r["zakura"].as_str().unwrap_or("unknown")
            ),
        );
    }
    if detail == Scope::Full || c["state"] == "incompatible" {
        let capability = |key: &str| match c[key].as_bool() {
            Some(true) => "yes",
            Some(false) => "no",
            None => "unknown",
        };
        let consensus_tone = if c["state"] == "incompatible" {
            Tone::Fail
        } else {
            Tone::Info
        };
        panel.row(
            consensus_tone,
            "Consensus",
            c["reason"].as_str().unwrap_or("metadata unavailable"),
        );
        panel.row(
            Tone::Info,
            "PQ support",
            &format!(
                "PQ address lookup: {} · PQ compact data: {}",
                capability("pq_transparent"),
                capability("pq_compact")
            ),
        );
    }
    if let Some(action) = r["action"].as_str() {
        panel.row_toned(Tone::Warn, "Warning", action, Tone::Warn);
    }
}

#[cfg(test)]
mod tests {
    use super::{network_rows, status_live, Detail, LiveMeta, Panel, ReadyHint, Scope};
    use crate::style::Style;
    use serde_json::json;
    use std::time::Duration;

    fn render_network(consensus: serde_json::Value) -> String {
        let mut panel = Panel::with_width("Test", None, Style::Plain, 80);
        network_rows(
            &mut panel,
            &json!({"network": "testnet", "consensus": consensus}),
            Scope::Brief,
        );
        panel.render()
    }

    #[test]
    fn network_line_names_scheduled_unscheduled_and_unknown_upgrades() {
        assert!(render_network(
            json!({"active": "NU7", "next": "NU8", "activation_height": 4_726_000})
        )
        .contains("testnet · NU7 · next NU8 at block 4726000"));
        assert!(
            render_network(json!({"active": "NU8", "next": null, "activation_height": null}))
                .contains("testnet · NU8 · no upgrade scheduled")
        );
        assert!(
            render_network(json!(null)).contains("testnet · upgrade unknown · activation unknown")
        );
    }

    #[test]
    fn live_status_renders_pipeline_progress_bar_and_detach_hint() {
        let status = json!({
            "container": "zovereign",
            "state": "running",
            "health": "starting",
            "readiness": {"network": "mainnet", "consensus": {"active": "NU8"}},
            "runtime": {
                "phase": "downloading",
                "completed_bytes": 150 * 1024_u64.pow(3),
                "total_bytes": 300 * 1024_u64.pow(3),
                "bytes_per_second": 48 * 1024 * 1024,
                "eta_seconds": 3200
            }
        });
        let rendered = status_live(
            &status,
            Style::Plain,
            ReadyHint::Show,
            Detail::Summary,
            Some(LiveMeta {
                tick: 2,
                elapsed: Duration::from_secs(134),
                footer_hint: "Press Ctrl+C to detach (node continues running in Docker)",
            }),
        );
        assert!(rendered.contains("Downloading"));
        assert!(rendered.contains("02:14"));
        assert!(rendered.contains("50.0%"));
        assert!(rendered.contains("48.0 MiB/s"));
        assert!(rendered.contains("━"));
        assert!(rendered.contains("Press Ctrl+C to detach"));
    }
}
