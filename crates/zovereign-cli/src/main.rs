//! Terminal presentation and prompts for the shared Zovereign installation operations.
mod diagnostics;

use anyhow::{bail, Context, Result};
use clap::{
    error::{ContextKind, ContextValue, ErrorKind},
    CommandFactory, Parser, Subcommand,
};
use serde_json::{json, Value};
use std::{
    ffi::OsString,
    io::{self, IsTerminal, Write},
    path::PathBuf,
    thread,
    time::{Duration, Instant},
};
use zovereign_core::{
    config::atomic_json,
    manager::{
        epoch, ImageSource, LogMode, Network, SetupOptions, DEFAULT_IMAGE, MAX_DOWNLOAD_WORKERS,
        MIN_CPUS, MIN_FREE_STORAGE_GIB, MIN_MEMORY_BYTES, MIN_MEMORY_GIB, SUPPORTED_ARCHITECTURES,
    },
    startup, Manager, StateStore,
};

mod connect;
mod self_update;
mod style;
mod tui;

use style::{ColorChoice, Style};
use tui::{permille, LiveScreen, Panel, ScreenMode, SigintGuard, Tone};

mod report;

// Shared by Clap's explicit setup and the command-free first-run path.
const DEFAULT_CONTAINER: &str = "zovereign";
const DEFAULT_VOLUME: &str = "zovereign-data";
const DEFAULT_GRPC_PORT: u16 = 9067;
const DEFAULT_P2P_PORT: u16 = 8233;
const DEFAULT_LOCAL_IMAGE: bool = false;

mod progress;

#[derive(Parser)]
#[command(
    name = "zovereign",
    version = option_env!("ZOVEREIGN_RELEASE_VERSION").unwrap_or(env!("CARGO_PKG_VERSION")),
    about = "Install and manage your own persistent Zcash infrastructure"
)]
struct Cli {
    #[arg(long, global = true)]
    config_dir: Option<PathBuf>,
    /// Use a separate public Testnet profile, ports, database and index.
    #[arg(long, global = true)]
    testnet: bool,
    #[arg(long, global = true)]
    context: Option<String>,
    /// Emit JSON on stdout; progress and streamed logs use stderr.
    #[arg(long, global = true)]
    json: bool,
    /// Include the underlying error or runtime diagnostic in human-readable output.
    #[arg(long, global = true)]
    verbose: bool,
    /// Control terminal color output (auto, always, never); ignored with --json.
    #[arg(long, global = true, value_enum, default_value_t = ColorChoice::Auto)]
    color: ColorChoice,
    /// Skip interactive confirmation for nondestructive operations.
    #[arg(short = 'y', long, global = true)]
    yes: bool,
    #[arg(long,conflicts_with_all=["stats","update"])]
    health: bool,
    #[arg(long,conflicts_with_all=["health","update"])]
    stats: bool,
    #[arg(long,conflicts_with_all=["health","stats"])]
    update: bool,
    #[command(subcommand)]
    command: Option<Commands>,
}
#[derive(Subcommand)]
enum Commands {
    /// Install and start the node and ztreamer; downloads begin after checks.
    #[command(visible_alias = "up")]
    Setup {
        #[arg(long,default_value=DEFAULT_IMAGE)]
        image: String,
        /// Use a local/preloaded image without contacting its registry.
        #[arg(long, default_value_t = DEFAULT_LOCAL_IMAGE)]
        local_image: bool,
        #[arg(long, default_value = DEFAULT_CONTAINER)]
        container: String,
        #[arg(long, default_value = DEFAULT_VOLUME)]
        volume: String,
        #[arg(long, default_value_t = DEFAULT_GRPC_PORT)]
        grpc_port: u16,
        #[arg(long, default_value_t = DEFAULT_P2P_PORT)]
        p2p_port: u16,
        /// Parallel HTTP range connections for snapshot download (1..=16; image default: 8).
        #[arg(
            long,
            value_name = "COUNT",
            value_parser = clap::value_parser!(u8).range(1..=i64::from(MAX_DOWNLOAD_WORKERS))
        )]
        download_workers: Option<u8>,
        /// Start the node in the background and return immediately instead of staying attached.
        #[arg(short = 'd', long)]
        detach: bool,
    },
    /// Check or migrate an existing Mainnet format-32 installation onto a new volume.
    Migrate {
        /// An already built or pulled combined format-35 image.
        #[arg(long)]
        image: String,
        /// A separate, pre-created empty Docker volume.
        #[arg(long)]
        volume: String,
        /// Trusted format-32 base image digest for a stopped container whose original image is missing.
        #[arg(long)]
        source_template: Option<String>,
        /// Report required space without stopping the node or writing data.
        #[arg(long)]
        check: bool,
    },
    /// Adopt a README/Compose deployment without changing its container.
    Adopt {
        #[arg(long, default_value = DEFAULT_CONTAINER)]
        container: String,
    },
    /// Check resources visible to the selected Docker engine.
    Check,
    Start,
    Stop,
    Status {
        #[arg(long)]
        watch: bool,
    },
    Health,
    Stats {
        #[arg(long)]
        watch: bool,
    },
    Logs {
        #[arg(short, long)]
        follow: bool,
        #[arg(long, default_value_t = 100)]
        tail: u32,
    },
    /// Connect a wallet on this computer or one private Tailscale device.
    Connect(connect::Connect),
    Doctor,
    /// Safe targeted recovery. Databases are never deleted by this command.
    Repair {
        #[arg(long,value_parser=["restart","rollback","rebuild-index"],default_value="restart")]
        action: String,
    },
    /// Update the CLI and runtime, check for updates, or roll back or accept a runtime update.
    ///
    /// With the default image, the CLI updates itself first, then the updated CLI
    /// updates the runtime. An explicit --image or --local-image updates only the runtime.
    Update {
        #[arg(long,default_value=DEFAULT_IMAGE)]
        image: String,
        /// Use an image already present on the selected Docker engine.
        #[arg(long, conflicts_with_all=["rollback", "accept"])]
        local_image: bool,
        /// Report available CLI and runtime updates without changing anything.
        #[arg(long, visible_alias = "search", conflicts_with_all=["rollback","accept"])]
        check: bool,
        #[arg(long, conflicts_with = "accept")]
        rollback: bool,
        #[arg(long)]
        accept: bool,
        /// Check or update only the CLI binary.
        #[arg(long, conflicts_with_all=["image", "local_image", "rollback", "accept", "runtime_only"])]
        cli_only: bool,
        /// Check or update only the runtime image.
        #[arg(long, conflicts_with_all=["rollback", "accept"])]
        runtime_only: bool,
    },
    /// Configure Docker restarts or print a host monitor service template.
    Startup {
        #[arg(value_parser=["enable","disable","render","install","uninstall"],default_value="render")]
        action: String,
        #[arg(long)]
        platform: Option<String>,
        /// Install a Linux system service instead of a user service (requires root).
        #[arg(long)]
        system: bool,
    },
    /// Persist periodic health observations and daily release notices.
    Agent {
        #[arg(long, default_value_t = 60)]
        interval: u64,
        #[arg(long)]
        once: bool,
        /// Disable network release checks for offline installations.
        #[arg(long)]
        no_update_check: bool,
    },
}
mod shell;

fn confirm(message: &str, cli: &Cli) -> Result<()> {
    if cli.yes {
        return Ok(());
    }
    if !io::stdin().is_terminal() {
        bail!("{message} Run interactively or pass --yes.");
    }
    eprint!("{message} [y/N] ");
    io::stderr().flush()?;
    let mut answer = String::new();
    io::stdin().read_line(&mut answer)?;
    if !["y", "yes"].contains(&answer.trim().to_lowercase().as_str()) {
        bail!("Cancelled");
    }
    Ok(())
}
/// The command prefix that doctor's hints repeat, so they select this same installation.
fn doctor_command(cli: &Cli) -> String {
    let mut cmd = cli.config_dir.as_deref().map_or_else(
        || "zovereign".to_owned(),
        |p| {
            format!(
                "ZOVEREIGN_CONFIG_DIR={} zovereign",
                shell::shell_arg(&p.to_string_lossy())
            )
        },
    );
    if cli.testnet {
        cmd.push_str(" --testnet");
    }
    cmd
}

/// What a runtime change does to the container's wallet server settings.
#[derive(Clone, Copy)]
enum RuntimeChange {
    /// An update recreates the container with the same settings.
    Update,
    /// A rollback restores the previous container and its settings.
    Rollback,
}

/// A prompt suffix for changes that restart a node with wallet server mode on.
fn wallet_server_note(m: &Manager, change: RuntimeChange) -> &'static str {
    if !m.wallet_server().is_ok_and(|w| w["enabled"] == true) {
        return "";
    }
    match change {
        RuntimeChange::Update => " Connected wallet servers lose the node RPC until it is back; their settings keep working.",
        RuntimeChange::Rollback => " Connected wallet servers lose the node RPC while it restarts, and keep it only if the restored container had wallet server mode on.",
    }
}
fn gibibytes(bytes: u64) -> String {
    const GIB: u64 = 1_073_741_824;
    {
        let centis = (u128::from(bytes) * 100 + u128::from(GIB) / 2) / u128::from(GIB);
        format!("{}.{:02}", centis / 100, centis % 100)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum PreflightFooter {
    ShowNextStep,
    OmitNextStep,
}

fn format_preflight(v: &Value, footer: PreflightFooter, style: Style) -> String {
    let ready = v["ready"] == true;
    let testnet = v["network"].as_str() == Some("testnet");
    let badge = if ready {
        Tone::Ok.badge(style, "Ready")
    } else {
        Tone::Fail.badge(style, "Not ready")
    };
    let title = if testnet {
        "Preflight Check · Public Testnet"
    } else {
        "Preflight Check"
    };
    let mut panel = Panel::new(title, Some(badge), style).label_width(12);
    panel.blank();

    let os = v["os"].as_str().unwrap_or("unknown");
    let arch = v["architecture"].as_str().unwrap_or("unknown");
    let os_ok = os == "linux";
    let arch_ok = SUPPORTED_ARCHITECTURES.contains(&arch);
    match (os_ok, arch_ok) {
        (true, true) => {
            panel.row(Tone::Ok, "Docker", &format!("{os} ({arch})"));
        }
        (false, false) => {
            panel.row_toned(
                Tone::Fail,
                "Docker",
                &format!("{os} ({arch}) - Docker must run Linux containers; unsupported CPU architecture"),
                Tone::Fail,
            );
        }
        (false, true) => {
            panel.row_toned(
                Tone::Fail,
                "Docker",
                &format!("{os} ({arch}) - Docker must run Linux containers"),
                Tone::Fail,
            );
        }
        (true, false) => {
            panel.row_toned(
                Tone::Fail,
                "Docker",
                &format!("{os} ({arch}) - Unsupported Docker CPU architecture: {arch}"),
                Tone::Fail,
            );
        }
    }

    let min_cpus = format!("(min {MIN_CPUS})");
    match v["cpus"].as_u64() {
        Some(cpus) if cpus >= MIN_CPUS => {
            panel.row_with_meta(Tone::Ok, "CPUs", &format!("{cpus} available"), &min_cpus);
        }
        Some(cpus) => {
            panel.row_toned(
                Tone::Fail,
                "CPUs",
                &format!(
                    "{cpus} available {min_cpus} - Allocate at least {MIN_CPUS} CPUs to Docker"
                ),
                Tone::Fail,
            );
        }
        None => {
            panel.row_toned(
                Tone::Fail,
                "CPUs",
                &format!("unknown {min_cpus} - Allocate at least {MIN_CPUS} CPUs to Docker"),
                Tone::Fail,
            );
        }
    }

    let min_mem = format!("(min {MIN_MEMORY_GIB} GiB)");
    match v["memory_bytes"].as_u64() {
        Some(bytes) if bytes >= MIN_MEMORY_BYTES => {
            panel.row_with_meta(
                Tone::Ok,
                "Memory",
                &format!("{} GiB available", gibibytes(bytes)),
                &min_mem,
            );
        }
        Some(bytes) => {
            panel.row_toned(
                Tone::Fail,
                "Memory",
                &format!(
                    "{} GiB available {min_mem} - {}",
                    gibibytes(bytes),
                    memory_fix(Host::current())
                ),
                Tone::Fail,
            );
        }
        None => {
            panel.row_toned(
                Tone::Fail,
                "Memory",
                &format!("unknown {min_mem} - {}", memory_fix(Host::current())),
                Tone::Fail,
            );
        }
    }

    let minimum = v["minimum_disk_gib"]
        .as_u64()
        .unwrap_or(MIN_FREE_STORAGE_GIB);
    let min_storage = format!("(min {minimum} GiB)");
    let ssd_note = if testnet {
        ""
    } else {
        "; 1 TB SSD recommended"
    };
    match v["storage_free_bytes"].as_u64() {
        Some(free_bytes) => {
            let meets = free_bytes >= minimum * 1024_u64.pow(3);
            let tone = if meets { Tone::Ok } else { Tone::Fail };
            match v["storage_total_bytes"].as_u64().filter(|t| *t > 0) {
                Some(total_bytes) => {
                    let free_pct = permille(free_bytes, total_bytes);
                    let summary = format!(
                        "{} GiB free of {} GiB {min_storage}",
                        gibibytes(free_bytes),
                        gibibytes(total_bytes)
                    );
                    let detail = if meets {
                        summary
                    } else {
                        format!(
                            "{summary} - Free up space on the Docker data volume (at least {minimum} GiB free required{ssd_note})"
                        )
                    };
                    panel.bar_row(
                        tone,
                        "Storage",
                        free_pct,
                        &format!("{} free", tui::format_percent(free_pct)),
                        Some(&detail),
                    );
                }
                None => {
                    let summary = format!("{} GiB free", gibibytes(free_bytes));
                    if meets {
                        panel.row_with_meta(Tone::Ok, "Storage", &summary, &min_storage);
                    } else {
                        panel.row_toned(
                            Tone::Fail,
                            "Storage",
                            &format!(
                                "{summary} {min_storage} - Free up space on the Docker data volume (at least {minimum} GiB free required{ssd_note})"
                            ),
                            Tone::Fail,
                        );
                    }
                }
            }
        }
        None => {
            panel.row_toned(
                Tone::Info,
                "Storage",
                &format!(
                    "Checked on the data volume during setup (min {minimum} GiB free{ssd_note})"
                ),
                Tone::Muted,
            );
        }
    }

    if let Some(issues) = v["issues"].as_array() {
        for issue in issues.iter().filter_map(Value::as_str) {
            let covered = issue == "Docker must run Linux containers"
                || issue.starts_with("Unsupported Docker CPU architecture:")
                || issue.starts_with("Allocate at least ")
                || issue.starts_with("Allocate 16 GiB RAM to Docker")
                || issue.starts_with("Free up space on the Docker data volume");
            if !covered {
                panel.row_toned(Tone::Fail, "Issue", issue, Tone::Fail);
            }
        }
    }

    if let Some(warnings) = v["warnings"].as_array() {
        for warning in warnings.iter().filter_map(Value::as_str) {
            panel.row_toned(Tone::Warn, "Warning", warning, Tone::Warn);
        }
    }

    if matches!(arch, "x86_64" | "amd64") {
        panel.row_toned(
            Tone::Info,
            "CPU flags",
            "BMI2 and ADX verified inside Docker during setup",
            Tone::Muted,
        );
    }

    panel.blank();

    let prefix = if testnet {
        "zovereign --testnet"
    } else {
        "zovereign"
    };
    if !ready {
        panel.footer(format!(
            "  Fix the failed checks above, then rerun {}.",
            style.accent(format!("'{prefix} check'"))
        ));
    } else if footer == PreflightFooter::ShowNextStep {
        panel.footer(format!(
            "  {} run {} to install and start the node.",
            style.bold("Next:"),
            style.accent(format!("'{prefix} up'"))
        ));
    }

    panel.render()
}

/// The machine running the CLI, for setup hints that differ by operating system.
#[derive(Clone, Copy)]
enum Host {
    MacOs,
    Other,
}

impl Host {
    const fn current() -> Self {
        if cfg!(target_os = "macos") {
            Self::MacOs
        } else {
            Self::Other
        }
    }
}

/// The fix for too little Docker memory. Docker Desktop hides this setting, so name it on macOS.
fn memory_fix(host: Host) -> String {
    let fix = format!("Allocate 16 GiB RAM to Docker (at least {MIN_MEMORY_GIB} GiB usable)");
    match host {
        Host::MacOs => format!("{fix}. In Docker Desktop, open Settings → Resources → Memory"),
        Host::Other => fix,
    }
}

fn print_preflight(v: &Value, cli: &Cli, footer: PreflightFooter) -> Result<()> {
    let mut output = io::stdout().lock();
    if cli.json {
        writeln!(output, "{v}")?;
    } else {
        let style = Style::for_stdout(cli.color);
        let text = format_preflight(v, footer, style);
        output.write_all(text.as_bytes())?;
    }
    Ok(())
}

impl Cli {
    fn network(&self) -> Network {
        if self.testnet {
            Network::Testnet
        } else {
            Network::Mainnet
        }
    }
    fn detail(&self) -> style::Detail {
        if self.verbose {
            style::Detail::Verbose
        } else {
            style::Detail::Summary
        }
    }
}

fn style_phase(phase: &str, style: Style) -> String {
    match phase {
        "ready" => style.ok_bold(phase),
        "error" | "failed" | "unhealthy" => style.fail_bold(phase),
        "downloading" | "verifying" | "extracting" | "restoring" | "starting" | "syncing" => {
            style.warn_bold(phase)
        }
        _ => style.info(phase),
    }
}

fn style_container_state(state: &str, style: Style) -> String {
    match state {
        "running" => style.ok(state),
        "exited" | "dead" => style.fail(state),
        "paused" | "restarting" | "created" => style.warn(state),
        _ => style.dim(state),
    }
}

fn style_health(health: &str, style: Style) -> String {
    match health {
        "healthy" => style.ok_bold(health),
        "unhealthy" => style.fail_bold(health),
        "starting" => style.warn_bold(health),
        _ => style.dim(health),
    }
}

fn style_object_value(key: &str, value: &Value, style: Style) -> String {
    match value {
        Value::Bool(flag) => match key {
            "ready" | "healthy" | "installed" | "data_preserved" | "compatible"
            | "tls_verified" | "running" => {
                if *flag {
                    style.ok_bold("true")
                } else {
                    style.fail_bold("false")
                }
            }
            "device_verified" => {
                if *flag {
                    style.ok_bold("true")
                } else {
                    style.warn("false")
                }
            }
            "available" | "update_available" => {
                if *flag {
                    style.accent("true")
                } else {
                    style.dim("false")
                }
            }
            _ => flag.to_string(),
        },
        Value::String(text) => match key {
            "health" => style_health(text, style),
            "phase" => style_phase(text, style),
            "state" | "status" => match text.as_str() {
                "ready" | "healthy" | "running" | "ok" | "mined" => style.ok_bold(text),
                "unhealthy" | "error" | "failed" | "dead" | "abandoned" => style.fail_bold(text),
                "starting" | "pending" | "syncing" | "downloading" | "verifying" | "extracting"
                | "restoring" | "restarting" | "exited" | "stopped" | "paused" => style.warn(text),
                _ => text.clone(),
            },
            _ => text.clone(),
        },
        _ => value.to_string(),
    }
}

fn format_value(v: &Value, style: Style) -> String {
    format_action_card("Result", v, style, None)
}

fn format_action_card(title: &str, v: &Value, style: Style, footer_note: Option<&str>) -> String {
    if v.get("runtime").is_some() {
        return progress::status(v, style, progress::ReadyHint::Show, style::Detail::Summary);
    }
    let Some(object) = v.as_object() else {
        return format!("{v}\n");
    };
    let badge = if object.get("stopped") == Some(&Value::Bool(true)) {
        Some(Tone::Info.badge(style, "Stopped"))
    } else if object.get("running") == Some(&Value::Bool(true))
        || object.get("installed") == Some(&Value::Bool(true))
        || object.get("adopted") == Some(&Value::Bool(true))
        || object.get("restarted") == Some(&Value::Bool(true))
        || object.get("ready") == Some(&Value::Bool(true))
    {
        Some(Tone::Ok.badge(style, "Done"))
    } else if object.get("ready") == Some(&Value::Bool(false))
        || object.get("can_migrate") == Some(&Value::Bool(false))
    {
        Some(Tone::Fail.badge(style, "Blocked"))
    } else {
        None
    };

    let mut panel = Panel::new(title, badge, style).label_width(16);
    panel.blank();
    for (key, value) in object {
        if value.is_null() {
            continue;
        }
        let label = key.replace('_', " ");
        let rendered = style_object_value(key, value, style);
        let tone = match value {
            Value::Bool(true) => Tone::Ok,
            Value::Bool(false)
                if matches!(
                    key.as_str(),
                    "ready" | "healthy" | "compatible" | "can_migrate"
                ) =>
            {
                Tone::Fail
            }
            _ => Tone::Info,
        };
        if rendered.contains('\x1b') {
            let padded = format!("{label:<16}");
            panel.line(format!(
                "{}  {}  {rendered}",
                tone.styled_icon(style),
                style.bold(&padded),
            ));
        } else {
            panel.row(tone, &label, &rendered);
        }
    }
    panel.blank();
    if let Some(note) = footer_note {
        panel.footer(format!("  {note}"));
    }
    panel.render()
}

fn rewrite_testnet(text: String, network: Network) -> String {
    if network != Network::Testnet {
        return text;
    }
    let updated = text
        .replace("'zovereign ", "'zovereign --testnet ")
        .replace("`zovereign ", "`zovereign --testnet ")
        .replace("--testnet --testnet ", "--testnet ");
    if updated.contains("Public Testnet") {
        updated
    } else {
        format!("Public Testnet\n{updated}")
    }
}

fn watch_status_live(cli: &Cli, m: &Manager, detach_context: &str) -> Result<i32> {
    let _sigint = SigintGuard::install();
    let interactive = io::stdout().is_terminal();
    let style = Style::for_stdout(cli.color);
    let mut screen = LiveScreen::new(if interactive {
        ScreenMode::Interactive
    } else {
        ScreenMode::Stream
    });
    let started = Instant::now();
    let poll_every = Duration::from_secs(2);
    let frame_step = Duration::from_millis(120);
    let mut tick = 0usize;
    let mut hint = progress::ReadyHint::Show;
    let footer_hint = if detach_context == "up" {
        "Press Ctrl+C to detach (node continues running in Docker)"
    } else {
        "Press Ctrl+C to stop watching (node continues running in Docker)"
    };

    loop {
        let status = m.status()?;
        let poll_start = Instant::now();
        loop {
            let rendered = rewrite_testnet(
                progress::status_live(
                    &status,
                    style,
                    hint,
                    cli.detail(),
                    Some(progress::LiveMeta {
                        tick,
                        elapsed: started.elapsed(),
                        footer_hint,
                    }),
                ),
                cli.network(),
            );
            screen.draw(&rendered)?;
            if progress::wallet_ready(&status) {
                hint = progress::ReadyHint::AlreadyShown;
            }
            if tui::is_interrupted() {
                let cmd = if cli.testnet {
                    "zovereign --testnet"
                } else {
                    "zovereign"
                };
                let closing = if detach_context == "up" {
                    format!(
                        "{} Node continues running in Docker. Resume with {} or stop with {}.",
                        style.ok_bold("Detached."),
                        style.accent(format!("'{cmd} status --watch'")),
                        style.accent(format!("'{cmd} stop'")),
                    )
                } else {
                    format!(
                        "{} Node continues running in Docker.",
                        style.dim("Stopped watching.")
                    )
                };
                screen.finish(Some(&closing))?;
                return Ok(0);
            }
            if !interactive {
                thread::sleep(Duration::from_secs(5));
                break;
            }
            if poll_start.elapsed() >= poll_every {
                break;
            }
            thread::sleep(frame_step);
            tick = tick.wrapping_add(1);
        }
    }
}

fn watch_stats_live(cli: &Cli, m: &Manager) -> Result<i32> {
    let _sigint = SigintGuard::install();
    let interactive = io::stdout().is_terminal();
    let style = Style::for_stdout(cli.color);
    let mut screen = LiveScreen::new(if interactive {
        ScreenMode::Interactive
    } else {
        ScreenMode::Stream
    });
    let started = Instant::now();
    let poll_every = Duration::from_secs(3);
    let frame_step = Duration::from_millis(120);
    let mut tick = 0usize;
    let footer_hint = "Press Ctrl+C to stop watching";

    loop {
        let stats = m.stats()?;
        let poll_start = Instant::now();
        loop {
            let rendered = rewrite_testnet(
                report::stats_live(
                    &stats,
                    style,
                    Some(progress::LiveMeta {
                        tick,
                        elapsed: started.elapsed(),
                        footer_hint,
                    }),
                ),
                cli.network(),
            );
            screen.draw(&rendered)?;
            if tui::is_interrupted() {
                screen.finish(Some(&style.dim("Stopped watching.")))?;
                return Ok(0);
            }
            if !interactive {
                thread::sleep(poll_every);
                break;
            }
            if poll_start.elapsed() >= poll_every {
                break;
            }
            thread::sleep(frame_step);
            tick = tick.wrapping_add(1);
        }
    }
}

fn print_value(v: &Value, cli: &Cli) -> Result<()> {
    print_report(v, cli, |style| format_value(v, style))
}

fn print_report(v: &Value, cli: &Cli, render: impl FnOnce(Style) -> String) -> Result<()> {
    let mut output = io::stdout().lock();
    if cli.json {
        writeln!(output, "{v}")?;
    } else {
        let text = rewrite_testnet(render(Style::for_stdout(cli.color)), cli.network());
        output.write_all(text.as_bytes())?;
    }
    Ok(())
}

fn release_notice(m: &Manager, cli: &Cli) -> Result<()> {
    let path = m.store().root().join("release.json");
    if let Ok(b) = std::fs::read(path) {
        let v: Value = serde_json::from_slice(&b)?;
        if v["available"] == true {
            let style = Style::for_stderr(cli.color);
            eprintln!(
                "{} Review it with {}.",
                style.warn_bold(format!("Zovereign release {} is available.", v["tag"])),
                style.accent(format!("'zovereign update --check --image {}'", v["image"])),
            );
        }
    }
    Ok(())
}
fn check_release(m: &Manager) -> Result<()> {
    let p = m.store().root().join("release.json");
    if let Ok(b) = std::fs::read(&p) {
        if let Ok(v) = serde_json::from_slice::<Value>(&b) {
            if epoch().saturating_sub(v["checked_at"].as_u64().unwrap_or(0)) < 86400 {
                return Ok(());
            }
        }
    }
    let out = std::process::Command::new("curl")
        .args([
            "--fail",
            "--silent",
            "--show-error",
            "--location",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--connect-timeout",
            "5",
            "--max-time",
            "15",
            "--max-filesize",
            "1048576",
            "-H",
            "Accept: application/vnd.github+json",
            "-H",
            "User-Agent: zovereign-cli",
            "https://api.github.com/repos/zcashlabs/zovereign/releases/latest",
        ])
        .output()
        .context("Install curl for background release checks")?;
    if !out.status.success() {
        bail!("Release check unavailable; services continue running");
    }
    let r: Value = serde_json::from_slice(&out.stdout)?;
    let tag = r["tag_name"].as_str().context("Release has no tag")?;
    if !tag.starts_with('v')
        || !tag
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b".-".contains(&b))
    {
        bail!("Invalid release tag");
    }
    let c = m.config()?;
    let info = m
        .docker()
        .inspect("image", &c.image)?
        .context("Current image unavailable")?;
    let current = info["Config"]["Labels"]["org.opencontainers.image.revision"]
        .as_str()
        .unwrap_or("");
    let target = r["target_commitish"].as_str().unwrap_or("");
    let comparable =
        current.len() == 40 && target.len() == 40 && target.bytes().all(|b| b.is_ascii_hexdigit());
    Ok(atomic_json(
        &p,
        &json!({"checked_at":epoch(),"tag":tag,"image":format!("ghcr.io/zcashlabs/zovereign:{tag}"),"available":comparable && current!=target,"comparison_known":comparable,"url":r["html_url"]}),
    )?)
}
/// The home screen for an installed node. JSON keeps every status field and adds `overview`.
fn overview(cli: &Cli, m: &Manager) -> Result<i32> {
    let status = m.status()?;
    let connect = m.connect().ok();
    let release = std::fs::read(m.store().root().join("release.json"))
        .ok()
        .and_then(|b| serde_json::from_slice::<Value>(&b).ok());
    let view = report::Overview::new(&status, connect.as_ref(), release.as_ref(), epoch());
    let mut v = status.clone();
    v["overview"] = view.summary();
    print_report(&v, cli, |style| view.render(style, cli.detail()))?;
    Ok(0)
}
fn run(cli: &Cli) -> Result<i32> {
    if cli.command.is_some() && (cli.health || cli.stats || cli.update) {
        bail!("Use a command or a --health/--stats/--update alias, not both");
    }
    if cli.testnet && matches!(cli.command, Some(Commands::Startup { .. })) {
        bail!("The host startup service is Mainnet only. Manage Testnet with --testnet.");
    }
    if let Some(Commands::Connect(options)) = &cli.command {
        if let Some(url) = &options.test {
            let result = connect::test(url, cli.network())?;
            print_report(&result, cli, |style| report::connect(&result, style))?;
            return Ok(0);
        }
    }
    let root = cli
        .config_dir
        .clone()
        .map(Ok)
        .unwrap_or_else(StateStore::default_root)?;
    let m = Manager::on_network(root, cli.context.clone(), cli.network())?;
    let command = if cli.health {
        Commands::Health
    } else if cli.stats {
        Commands::Stats { watch: false }
    } else if cli.update {
        Commands::Update {
            image: DEFAULT_IMAGE.into(),
            local_image: false,
            check: false,
            rollback: false,
            accept: false,
            cli_only: false,
            runtime_only: false,
        }
    } else {
        match &cli.command {
            Some(command) => return dispatch(cli, &m, command),
            None => {
                if m.store().load()?.is_some() {
                    return overview(cli, &m);
                } else {
                    Commands::Setup {
                        image: DEFAULT_IMAGE.into(),
                        local_image: DEFAULT_LOCAL_IMAGE,
                        container: DEFAULT_CONTAINER.into(),
                        volume: DEFAULT_VOLUME.into(),
                        grpc_port: DEFAULT_GRPC_PORT,
                        p2p_port: DEFAULT_P2P_PORT,
                        download_workers: None,
                        detach: false,
                    }
                }
            }
        }
    };
    dispatch(cli, &m, &command)
}
/// Which parts of the installation an update command covers.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum UpdateScope {
    /// The CLI first, then the runtime with the updated CLI.
    Stack,
    Cli,
    Runtime,
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum UpdateAction {
    Check,
    Apply,
}
fn update(
    cli: &Cli,
    m: &Manager,
    image: &str,
    source: ImageSource,
    scope: UpdateScope,
    action: UpdateAction,
) -> Result<i32> {
    let release = match scope {
        UpdateScope::Runtime => None,
        UpdateScope::Stack | UpdateScope::Cli => Some(self_update::check()?),
    };
    let configured = m.store().load()?.is_some();
    let mut v = match (scope, action) {
        (UpdateScope::Cli, _) => json!({}),
        // Before setup, a stack update has only the CLI to update.
        (UpdateScope::Stack, _) if !configured => {
            json!({"installation": "not set up; run 'zovereign up' to set up a node, or 'zovereign adopt --container NAME' to manage an existing one"})
        }
        (_, UpdateAction::Check) => m.updates(image, source)?,
        (_, UpdateAction::Apply) => {
            if let Some(tag) = release.as_ref().and_then(self_update::Check::available) {
                confirm(
                    &format!(
                        "Update the Zovereign CLI to {tag}, then the runtime?{}",
                        wallet_server_note(m, RuntimeChange::Update)
                    ),
                    cli,
                )?;
                let exe = self_update::install(tag)?;
                if !cli.json {
                    eprintln!(
                        "Updated the Zovereign CLI to {tag}. Continuing with the runtime update."
                    );
                }
                return runtime_hand_off(cli, m, &exe, tag);
            }
            confirm(&format!("Change the runtime? Services may be briefly unavailable; databases will be retained.{}", wallet_server_note(m, RuntimeChange::Update)),cli)?;
            m.update(image, source)?
        }
    };
    if let Some(release) = release {
        let mut fields = release.fields();
        // Reached with an available release only when no runtime update ran.
        if let (UpdateAction::Apply, Some(tag)) = (action, release.available()) {
            confirm(&format!("Update the Zovereign CLI to {tag}?"), cli)?;
            self_update::install(tag)?;
            fields.insert("cli_update".into(), json!(format!("updated to {tag}")));
        }
        if let Some(object) = v.as_object_mut() {
            object.extend(fields);
        }
    }
    print_report(&v, cli, |style| report::update(&v, style))?;
    Ok(0)
}
/// Let the newly installed CLI update the runtime, since it may support newer runtimes.
fn runtime_hand_off(cli: &Cli, m: &Manager, exe: &std::path::Path, tag: &str) -> Result<i32> {
    let profile = m.store().root();
    let base = if cli.testnet {
        profile.parent().context("Missing Testnet profile parent")?
    } else {
        profile
    };
    let mut args: Vec<OsString> = vec!["--config-dir".into(), base.into()];
    if cli.testnet {
        args.push("--testnet".into());
    }
    if let Some(context) = &cli.context {
        args.extend(["--context".into(), context.into()]);
    }
    if cli.json {
        args.push("--json".into());
    }
    if cli.yes {
        args.push("--yes".into());
    }
    if cli.verbose {
        args.push("--verbose".into());
    }
    args.extend(["update".into(), "--runtime-only".into()]);
    let output = if cli.json {
        self_update::Output::Json
    } else {
        self_update::Output::Text
    };
    let (code, value) = self_update::hand_off(exe, &args, output)?;
    if let Some(mut value) = value {
        if let Some(object) = value.as_object_mut() {
            object.insert("cli_update".into(), json!(format!("updated to {tag}")));
        }
        print_value(&value, cli)?;
    }
    Ok(code)
}
fn dispatch(cli: &Cli, m: &Manager, command: &Commands) -> Result<i32> {
    if !cli.json {
        release_notice(m, cli).ok();
    }
    let v = match command {
        Commands::Check => {
            let checks = m.preflight()?;
            print_preflight(&checks, cli, PreflightFooter::ShowNextStep)?;
            return Ok(if checks["ready"] == true { 0 } else { 1 });
        }
        Commands::Migrate {
            image,
            volume,
            source_template,
            check,
        } => {
            let plan = m.migrate(image, volume, source_template.as_deref(), |report| {
                if *check {
                    return Ok(false);
                }
                eprintln!("{} → {}. Required {} bytes, available {} bytes.",
                    report["source_volume"], report["volume"], report["required_bytes"], report["available_bytes"]);
                if report["source_image_available"] == false {
                    eprintln!("The original image is missing. Your template supplies configuration defaults only.");
                    eprintln!("Rollback will restore the stopped container and volumes. It cannot recover the original image.");
                } else {
                    eprintln!("Running nodes will stop for the offline copy, conversion and catch-up.");
                }
                eprintln!("Keep the original volumes and an independent backup. Older versions cannot open the upgraded copy.");
                eprint!("Type migrate to confirm the one-way upgrade on the copy: ");
                io::stderr().flush()?;
                let mut line = String::new();
                io::stdin().read_line(&mut line)?;
                if line.trim() != "migrate" {
                    return Err(anyhow::anyhow!("Cancelled before shutdown").into());
                }
                Ok(true)
            })?;
            if !cli.json && plan["sufficient_space"] == false {
                eprintln!("Insufficient space for the copy. Use a larger destination volume. The original node was not stopped.");
            }
            print_value(&plan, cli)?;
            return Ok(i32::from(plan["can_migrate"] == false));
        }
        Commands::Setup {
            image,
            local_image,
            container,
            volume,
            grpc_port,
            p2p_port,
            download_workers,
            detach,
        } => {
            let container = if cli.testnet && container == DEFAULT_CONTAINER {
                "zovereign-testnet"
            } else {
                container
            };
            let volume = if cli.testnet && volume == DEFAULT_VOLUME {
                "zovereign-testnet-data"
            } else {
                volume
            };
            let grpc = if cli.testnet && *grpc_port == DEFAULT_GRPC_PORT {
                19067
            } else {
                *grpc_port
            };
            let p2p = if cli.testnet && *p2p_port == DEFAULT_P2P_PORT {
                18233
            } else {
                *p2p_port
            };
            if m.store().load()?.is_some() {
                bail!("Installation already configured; use start or status");
            }
            let result = if m.docker().inspect("container", container)?.is_some() {
                confirm(
                    "An existing container was found. Adopt it with its data and settings?",
                    cli,
                )?;
                m.adopt(container)?
            } else {
                let checks = m.preflight()?;
                if !cli.json {
                    print_preflight(&checks, cli, PreflightFooter::OmitNextStep)?;
                }
                if checks["ready"] != true {
                    return Ok(1);
                }
                confirm(
                    if cli.testnet {
                        "Install public Testnet? This syncs from peers into a separate volume. Use test funds only."
                    } else {
                        "Install Zovereign? Initial setup downloads about 300 GB and needs a 1 TB SSD. Snapshot history depends on its publishers."
                    },
                    cli,
                )?;
                if !cli.json {
                    let style = Style::for_stderr(cli.color);
                    eprintln!(
                        "{} Preparing image and starting container {}...",
                        style.accent("▸"),
                        style.bold(container)
                    );
                }
                m.setup_with_preflight(
                    &SetupOptions {
                        image,
                        source: if *local_image {
                            ImageSource::Local
                        } else {
                            ImageSource::Registry
                        },
                        container,
                        volume,
                        grpc_port: grpc,
                        p2p_port: p2p,
                        download_workers: *download_workers,
                    },
                    checks,
                )?
            };
            if !cli.json && !*detach && io::stdout().is_terminal() {
                return watch_status_live(cli, m, "up");
            }
            if !cli.json && *detach {
                print_report(&result, cli, |style| {
                    format_action_card(
                        "Started (Detached)",
                        &result,
                        style,
                        Some("Running in detached mode. Follow progress with `zovereign status --watch`."),
                    )
                })?;
                return Ok(0);
            }
            result
        }
        Commands::Adopt { container } => {
            let container = if cli.testnet && container == DEFAULT_CONTAINER {
                "zovereign-testnet"
            } else {
                container
            };
            if m.store().load()?.is_some() {
                bail!("An installation is already configured");
            }
            confirm(
                "Adopt this Zovereign installation without changing its runtime?",
                cli,
            )?;
            m.adopt(container)?
        }
        Commands::Start => m.start()?,
        Commands::Stop => m.stop()?,
        Commands::Status { watch } => {
            if *watch && !cli.json {
                return watch_status_live(cli, m, "status");
            }
            loop {
                let v = m.status()?;
                print_report(&v, cli, |style| {
                    progress::status(&v, style, progress::ReadyHint::Show, cli.detail())
                })?;
                if !watch {
                    return Ok(0);
                }
                thread::sleep(Duration::from_secs(5));
            }
        }
        Commands::Health => {
            let v = m.health()?;
            print_report(&v, cli, |style| {
                let status = (v["ready"] == false && v["reason"].is_null())
                    .then(|| m.status().ok())
                    .flatten();
                report::health(&v, status.as_ref(), style, cli.detail())
            })?;
            return Ok(if v["ready"] == true { 0 } else { 1 });
        }
        Commands::Stats { watch } => {
            if *watch && !cli.json {
                return watch_stats_live(cli, m);
            }
            loop {
                let stats = m.stats()?;
                print_report(&stats, cli, |style| report::stats(&stats, style))?;
                if !watch {
                    return Ok(0);
                }
                thread::sleep(Duration::from_secs(3));
            }
        }
        Commands::Logs { follow, tail } => {
            m.logs(
                if *follow {
                    LogMode::Follow
                } else {
                    LogMode::Tail
                },
                *tail,
            )?;
            return Ok(0);
        }
        Commands::Connect(options) => connect::run(m, options, cli)?,
        Commands::Doctor => {
            let diagnosis = m.diagnose()?;
            print_report(&diagnosis.summary(), cli, |style| {
                report::doctor(&diagnosis, style, cli.detail(), &doctor_command(cli))
            })?;
            return Ok(0);
        }
        Commands::Repair { action } => {
            if action == "rebuild-index" {
                confirm("Move the stopped Ztreamer index to a backup on the data volume? The next start will download a fresh wallet index.", cli)?;
                m.preserve_wallet_index()?
            } else {
                confirm(
                    "Apply this recovery action? Databases and volumes will be retained.",
                    cli,
                )?;
                if action == "rollback" {
                    m.rollback()?
                } else {
                    m.restart()?
                }
            }
        }
        Commands::Update {
            image,
            local_image,
            check,
            rollback,
            accept,
            cli_only,
            runtime_only,
        } => {
            if *rollback {
                confirm(&format!("Restore the previous runtime? Services may be briefly unavailable; databases will be retained.{}", wallet_server_note(m, RuntimeChange::Rollback)),cli)?;
                m.rollback()?
            } else if *accept {
                confirm("Accept the new runtime? This removes the retained previous container, so rollback is no longer possible. Data volumes are kept.",cli)?;
                m.accept_update()?
            } else {
                let scope = if *cli_only {
                    UpdateScope::Cli
                } else if *runtime_only || image != DEFAULT_IMAGE || *local_image {
                    // An explicit image is a runtime-only operation.
                    UpdateScope::Runtime
                } else {
                    UpdateScope::Stack
                };
                let source = if *local_image {
                    ImageSource::Local
                } else {
                    ImageSource::Registry
                };
                let action = if *check {
                    UpdateAction::Check
                } else {
                    UpdateAction::Apply
                };
                return update(cli, m, image, source, scope, action);
            }
        }
        Commands::Startup {
            action,
            platform,
            system,
        } => {
            if action == "install" || action == "uninstall" {
                m.config()?;
                confirm("Install/remove the host status monitor service?", cli)?;
                let root = m.store().root().canonicalize()?;
                let path = startup::configure(
                    &std::env::current_exe()?,
                    &root,
                    if *system {
                        startup::ServiceScope::System
                    } else {
                        startup::ServiceScope::User
                    },
                    if action == "uninstall" {
                        startup::ServiceAction::Uninstall
                    } else {
                        startup::ServiceAction::Install
                    },
                )?;
                json!({"service_file":path,"action":action,"note":"Docker must start independently at boot/login. A Linux user service requires login or lingering."})
            } else if action == "render" {
                let platform = platform
                    .clone()
                    .unwrap_or_else(|| std::env::consts::OS.into());
                let root = m
                    .store()
                    .root()
                    .canonicalize()
                    .context("Run setup/adopt before rendering startup configuration")?;
                let template = startup::render(&platform, &std::env::current_exe()?, &root)?;
                if cli.json {
                    json!({"platform":platform,"template":template})
                } else {
                    io::stdout().write_all(template.as_bytes())?;
                    return Ok(0);
                }
            } else {
                confirm("Change this container's Docker restart policy?", cli)?;
                // No shell/systemd assumption: works with rootless Docker and any init.
                let _lock = m.store().lock()?;
                let c = m.config()?;
                m.status()?;
                let policy = if action == "enable" {
                    "unless-stopped"
                } else {
                    "no"
                };
                m.docker().run(&zovereign_core::docker::s(&[
                    "update",
                    "--restart",
                    policy,
                    &c.container,
                ]))?;
                json!({"restart_policy":policy,"host_startup":"Ensure Docker itself starts at boot/login. Use startup render for the optional monitor. Linux user services require login or lingering."})
            }
        }
        Commands::Agent {
            interval,
            once,
            no_update_check,
        } => loop {
            m.record_observation()?;
            if !no_update_check {
                if let Err(e) = check_release(m) {
                    eprintln!("{e}");
                }
            }
            if *once {
                return Ok(0);
            }
            thread::sleep(Duration::from_secs((*interval).max(10)));
        },
    };
    print_report(&v, cli, |style| match command {
        Commands::Connect(_) => report::connect(&v, style),
        Commands::Update { .. } => report::update(&v, style),
        Commands::Start => format_action_card("Start", &v, style, None),
        Commands::Stop => format_action_card("Stop", &v, style, None),
        Commands::Adopt { .. } => format_action_card("Adopt", &v, style, None),
        Commands::Repair { .. } => format_action_card("Repair", &v, style, None),
        Commands::Startup { .. } => format_action_card("Startup", &v, style, None),
        Commands::Setup { .. } => format_action_card("Setup", &v, style, None),
        _ => format_value(&v, style),
    })?;
    Ok(0)
}
/// Return the Damerau-Levenshtein edit distance between `a` and `b` when it is at most 1.
fn edit_distance_at_most_one(a: &str, b: &str) -> Option<u8> {
    let a: Vec<char> = a.chars().collect();
    let b: Vec<char> = b.chars().collect();
    if a == b {
        return Some(0);
    }
    if a.len() == b.len() {
        let mismatch = a.iter().zip(&b).position(|(x, y)| x != y)?;
        let substitution = a.get(mismatch + 1..) == b.get(mismatch + 1..);
        let transposition = mismatch + 1 < a.len()
            && a.get(mismatch) == b.get(mismatch + 1)
            && a.get(mismatch + 1) == b.get(mismatch)
            && a.get(mismatch + 2..) == b.get(mismatch + 2..);
        return (substitution || transposition).then_some(1);
    }
    let (shorter, longer) = if a.len() + 1 == b.len() {
        (&a, &b)
    } else if b.len() + 1 == a.len() {
        (&b, &a)
    } else {
        return None;
    };
    let mismatch = shorter
        .iter()
        .zip(longer)
        .position(|(x, y)| x != y)
        .unwrap_or(shorter.len());
    (shorter.get(mismatch..) == longer.get(mismatch + 1..)).then_some(1)
}

fn visible_subcommand_names(cmd: &clap::Command) -> Vec<&str> {
    let mut names = Vec::new();
    for sub in cmd.get_subcommands() {
        if sub.is_hide_set() {
            continue;
        }
        names.push(sub.get_name());
        names.extend(sub.get_visible_aliases());
    }
    names
}

fn fallback_subcommand_suggestions(invalid: &str, cmd: &clap::Command) -> Vec<String> {
    let needle = invalid.to_lowercase();
    let mut exact = Vec::new();
    let mut one_edit = Vec::new();

    for candidate in visible_subcommand_names(cmd) {
        let candidate_lower = candidate.to_lowercase();
        match edit_distance_at_most_one(&needle, &candidate_lower) {
            Some(0) if !exact.iter().any(|seen| seen == candidate) => {
                exact.push(candidate.to_owned());
            }
            Some(1) if !one_edit.iter().any(|seen| seen == candidate) => {
                one_edit.push(candidate.to_owned());
            }
            _ => {}
        }
    }

    if !exact.is_empty() {
        exact
    } else {
        one_edit
    }
}

fn has_suggested_subcommand(err: &clap::Error) -> bool {
    matches!(
        err.get(ContextKind::SuggestedSubcommand),
        Some(ContextValue::String(s)) if !s.is_empty()
    ) || matches!(
        err.get(ContextKind::SuggestedSubcommand),
        Some(ContextValue::Strings(items)) if !items.is_empty()
    )
}

fn parse_cli_from<I, T>(args: I) -> std::result::Result<Cli, clap::Error>
where
    I: IntoIterator<Item = T>,
    T: Into<OsString> + Clone,
{
    Cli::try_parse_from(args).map_err(|mut err| {
        if err.kind() == ErrorKind::InvalidSubcommand && !has_suggested_subcommand(&err) {
            if let Some(ContextValue::String(invalid)) = err.get(ContextKind::InvalidSubcommand) {
                let mut cmd = Cli::command();
                cmd.build();
                let suggestions = fallback_subcommand_suggestions(invalid, &cmd);
                if !suggestions.is_empty() {
                    err.insert(
                        ContextKind::SuggestedSubcommand,
                        ContextValue::Strings(suggestions),
                    );
                }
            }
        }
        err
    })
}

fn main() {
    let cli = parse_cli_from(std::env::args_os()).unwrap_or_else(|err| err.exit());
    match run(&cli) {
        Ok(code) => std::process::exit(code),
        Err(e) => {
            if e.downcast_ref::<io::Error>()
                .is_some_and(|error| error.kind() == io::ErrorKind::BrokenPipe)
            {
                return;
            }
            if cli.json {
                println!("{}", json!({"error":format!("{e:#}")}));
            } else {
                let style = Style::for_stderr(cli.color);
                eprintln!(
                    "{} {}",
                    style.fail_bold("Error:"),
                    diagnostics::human_error(&e, &cli)
                );
            }
            std::process::exit(1);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{
        edit_distance_at_most_one, format_preflight, format_value, memory_fix, parse_cli_from,
        progress, Cli, Commands, Host, PreflightFooter, Style,
    };
    use clap::{error::ErrorKind, Parser};
    use serde_json::json;

    #[test]
    fn formats_ready_x86_preflight_with_next_step() {
        let report = json!({
            "ready": true,
            "engine_id": "98be1209-aef4-49e7-83ff-17eb024f95ce",
            "os": "linux",
            "architecture": "x86_64",
            "cpus": 12,
            "memory_bytes": 33_547_161_600_u64,
            "storage_free_bytes": 862_u64 * 1024_u64.pow(3),
            "storage_total_bytes": 922_u64 * 1024_u64.pow(3),
            "issues": [],
            "warnings": [],
            "storage": "Checked on the Docker data volume; plan for a 1 TB SSD."
        });

        let rendered = format_preflight(&report, PreflightFooter::ShowNextStep, Style::Plain);
        assert!(rendered.contains("◆ Zovereign · Preflight Check"));
        assert!(rendered.contains("✓ Ready"));
        assert!(rendered.contains("✓  Docker        linux (x86_64)"));
        assert!(rendered.contains("✓  CPUs          12 available"));
        assert!(rendered.contains("(min 4)"));
        assert!(rendered.contains("✓  Memory        31.24 GiB available"));
        assert!(rendered.contains("(min 15 GiB)"));
        assert!(rendered.contains("✓  Storage"));
        assert!(rendered.contains("862.00 GiB free of 922.00 GiB (min 700 GiB)"));
        assert!(
            rendered.contains("•  CPU flags     BMI2 and ADX verified inside Docker during setup")
        );
        assert!(rendered.contains("Next: run 'zovereign up' to install and start the node."));
    }

    #[test]
    fn omits_next_step_and_x86_cpu_flags_on_arm64_setup() {
        let report = json!({
            "ready": true,
            "engine_id": "vm-1",
            "os": "linux",
            "architecture": "aarch64",
            "cpus": 4,
            "memory_bytes": 16_u64 * 1024_u64.pow(3),
            "storage_free_bytes": null,
            "storage_total_bytes": null,
            "issues": [],
            "warnings": [],
            "storage": "Checked on the data volume during setup; plan for a 1 TB SSD."
        });

        let rendered = format_preflight(&report, PreflightFooter::OmitNextStep, Style::Plain);
        assert!(rendered.contains("✓ Ready"));
        assert!(rendered.contains("✓  Docker        linux (aarch64)"));
        assert!(rendered.contains("✓  CPUs          4 available"));
        assert!(rendered.contains("✓  Memory        16.00 GiB available"));
        assert!(rendered.contains("•  Storage"));
        assert!(rendered.contains("Checked on the data volume during setup"));
        assert!(!rendered.contains("CPU flags"));
        assert!(!rendered.contains("Next: run 'zovereign up'"));
    }

    #[test]
    fn memory_fix_names_the_docker_desktop_setting_only_on_macos() {
        assert_eq!(
            memory_fix(Host::Other),
            "Allocate 16 GiB RAM to Docker (at least 15 GiB usable)"
        );
        assert_eq!(
            memory_fix(Host::MacOs),
            "Allocate 16 GiB RAM to Docker (at least 15 GiB usable). In Docker Desktop, open Settings → Resources → Memory"
        );
    }

    #[test]
    fn formats_failed_checks_warnings_and_unmapped_issues() {
        let report = json!({
            "ready": false,
            "engine_id": "vm-2",
            "os": "windows",
            "architecture": "riscv64",
            "cpus": 2,
            "memory_bytes": 8_u64 * 1024_u64.pow(3),
            "storage_free_bytes": 420_u64 * 1024_u64.pow(3),
            "storage_total_bytes": 500_u64 * 1024_u64.pow(3),
            "issues": [
                "Docker must run Linux containers",
                "Unsupported Docker CPU architecture: riscv64",
                "Allocate at least 4 CPUs to Docker",
                "Allocate 16 GiB RAM to Docker (at least 15 GiB usable)",
                "Free up space on the Docker data volume (at least 700 GiB free required; 1 TB SSD recommended)",
                "Custom extra issue"
            ],
            "warnings": [
                "The vfs storage driver can use substantial extra disk space"
            ],
            "storage": "Checked on the Docker data volume; plan for a 1 TB SSD."
        });

        let rendered = format_preflight(&report, PreflightFooter::ShowNextStep, Style::Plain);
        assert!(rendered.contains("✗ Not ready"));
        assert!(rendered.contains("✗  Docker"));
        assert!(rendered.contains("windows (riscv64)"));
        assert!(rendered.contains("✗  CPUs"));
        assert!(rendered.contains("2 available (min 4)"));
        assert!(rendered.contains("✗  Memory"));
        assert!(rendered.contains("8.00 GiB available"));
        assert!(rendered.contains("✗  Storage"));
        assert!(rendered.contains("420.00 GiB free of 500.00 GiB"));
        assert!(rendered.contains("✗  Issue         Custom extra issue"));
        assert!(rendered.contains("▲  Warning"));
        assert!(rendered.contains("The vfs storage driver"));
        assert!(rendered.contains("Fix the failed checks above, then rerun 'zovereign check'."));
        assert!(!rendered.contains("engine id"));
        assert!(!rendered.contains("issues: []"));
    }

    #[test]
    fn colored_preflight_highlights_verdict_badges_and_commands() {
        let ready_report = json!({
            "ready": true,
            "os": "linux",
            "architecture": "x86_64",
            "cpus": 12,
            "memory_bytes": 33_547_161_600_u64,
            "storage_free_bytes": 862_u64 * 1024_u64.pow(3),
            "storage_total_bytes": 922_u64 * 1024_u64.pow(3),
            "issues": [],
            "warnings": [],
        });

        let colored_ready =
            format_preflight(&ready_report, PreflightFooter::ShowNextStep, Style::Ansi);
        assert!(colored_ready.contains("\x1b[1;32mReady\x1b[0m"));
        assert!(colored_ready.contains("\x1b[1mDocker      \x1b[0m"));
        assert!(colored_ready.contains("862.00 GiB free of 922.00 GiB"));
        assert!(colored_ready.contains("\x1b[1mCPU flags   \x1b[0m"));
        assert!(colored_ready.contains("\x1b[1;36m'zovereign up'\x1b[0m"));

        let failing_report = json!({
            "ready": false,
            "os": "linux",
            "architecture": "x86_64",
            "cpus": 2,
            "memory_bytes": 8_u64 * 1024_u64.pow(3),
            "storage_free_bytes": 100_u64 * 1024_u64.pow(3),
            "issues": [
                "Allocate at least 4 CPUs to Docker",
                "Free up space on the Docker data volume (at least 700 GiB free required; 1 TB SSD recommended)"
            ],
            "warnings": ["The vfs storage driver can use substantial extra disk space"],
        });

        let colored_fail =
            format_preflight(&failing_report, PreflightFooter::ShowNextStep, Style::Ansi);
        assert!(colored_fail.contains("\x1b[1;31mNot ready\x1b[0m"));
        assert!(colored_fail.contains("\x1b[1mCPUs        \x1b[0m"));
        assert!(colored_fail.contains("100.00 GiB free"));
        assert!(colored_fail.contains("\x1b[1mWarning     \x1b[0m"));
        assert!(colored_fail.contains("\x1b[1;36m'zovereign check'\x1b[0m"));
    }

    #[test]
    fn colored_status_and_key_value_outputs_highlight_states() {
        let status = json!({
            "state": "running",
            "health": "healthy",
            "container": "zovereign",
            "runtime": {
                "phase": "ready",
                "node": {"blocks": 3_634_648, "estimatedheight": 3_634_650}
            }
        });
        let plain_status = progress::status(
            &status,
            Style::Plain,
            progress::ReadyHint::Show,
            super::style::Detail::Summary,
        );
        assert!(plain_status.contains("✓ Ready"));
        assert!(plain_status.contains("3634648 of about 3634650 blocks (2 behind)"));
        assert!(plain_status.contains("zovereign (running)"));
        assert!(plain_status.contains("Health: healthy"));
        assert!(plain_status.contains("Ready. Run `zovereign connect` to connect your wallet."));

        let repeated = progress::status(
            &status,
            Style::Plain,
            progress::ReadyHint::AlreadyShown,
            super::style::Detail::Summary,
        );
        assert!(!repeated.contains("zovereign connect"));
        let colored_status = progress::status(
            &status,
            Style::Ansi,
            progress::ReadyHint::Show,
            super::style::Detail::Summary,
        );
        assert!(colored_status.contains("\x1b[1;32mReady\x1b[0m"));
        assert!(colored_status.contains("\x1b[32mrunning\x1b[0m"));
        assert!(colored_status.contains("\x1b[1;32mhealthy\x1b[0m"));

        let health = json!({"ready": true, "available": false, "status": "ok"});
        let colored_health = format_value(&health, Style::Ansi);
        assert!(colored_health.contains("\x1b[1;32mtrue\x1b[0m"));
        assert!(colored_health.contains("\x1b[2mfalse\x1b[0m"));
        assert!(colored_health.contains("\x1b[1;32mok\x1b[0m"));
    }

    #[test]
    fn up_supports_short_and_long_detach_flags() {
        let detached = Cli::parse_from(["zovereign", "up", "-d"]);
        assert!(matches!(
            detached.command,
            Some(Commands::Setup { detach: true, .. })
        ));
        let detached_long = Cli::parse_from(["zovereign", "setup", "--detach"]);
        assert!(matches!(
            detached_long.command,
            Some(Commands::Setup { detach: true, .. })
        ));
        let foreground = Cli::parse_from(["zovereign", "up"]);
        assert!(matches!(
            foreground.command,
            Some(Commands::Setup { detach: false, .. })
        ));
    }

    #[test]
    fn edit_distance_at_most_one_handles_single_edits_and_rejects_far_strings() {
        assert_eq!(edit_distance_at_most_one("up", "up"), Some(0));
        assert_eq!(edit_distance_at_most_one("uo", "up"), Some(1));
        assert_eq!(edit_distance_at_most_one("ip", "up"), Some(1));
        assert_eq!(edit_distance_at_most_one("pu", "up"), Some(1));
        assert_eq!(edit_distance_at_most_one("u", "up"), Some(1));
        assert_eq!(edit_distance_at_most_one("upp", "up"), Some(1));
        assert_eq!(edit_distance_at_most_one("ls", "up"), None);
        assert_eq!(edit_distance_at_most_one("x", "up"), None);
        assert_eq!(edit_distance_at_most_one("", "up"), None);
        assert_eq!(edit_distance_at_most_one("xyz", "up"), None);
    }

    #[test]
    fn short_subcommand_typos_suggest_up_via_clap_error_formatting() {
        for typo in ["uo", "ip", "pu", "UP", "Uo"] {
            let Err(err) = parse_cli_from(["zovereign", typo]) else {
                panic!("expected InvalidSubcommand error for '{typo}'");
            };
            assert_eq!(err.kind(), ErrorKind::InvalidSubcommand);
            assert_eq!(err.exit_code(), 2);
            let rendered = err.render().to_string();
            assert!(
                rendered.contains("tip: a similar subcommand exists: 'up'"),
                "expected 'up' suggestion for '{typo}', got:\n{rendered}"
            );
        }

        let Err(err) = parse_cli_from(["zovereign", "--testnet", "uo"]) else {
            panic!("expected InvalidSubcommand error for '--testnet uo'");
        };
        assert_eq!(err.kind(), ErrorKind::InvalidSubcommand);
        assert!(err
            .render()
            .to_string()
            .contains("tip: a similar subcommand exists: 'up'"));

        let Err(err) = parse_cli_from(["zovereign", "help", "uo"]) else {
            panic!("expected InvalidSubcommand error for 'help uo'");
        };
        assert_eq!(err.kind(), ErrorKind::InvalidSubcommand);
        assert!(err
            .render()
            .to_string()
            .contains("tip: a similar subcommand exists: 'up'"));
    }

    #[test]
    fn preserves_clap_suggestions_case_fallback_and_ignores_unrelated_commands() {
        let Err(err) = parse_cli_from(["zovereign", "migrat"]) else {
            panic!("expected InvalidSubcommand error for 'migrat'");
        };
        assert_eq!(err.kind(), ErrorKind::InvalidSubcommand);
        assert!(err
            .render()
            .to_string()
            .contains("tip: a similar subcommand exists: 'migrate'"));

        let Err(err) = parse_cli_from(["zovereign", "statu"]) else {
            panic!("expected InvalidSubcommand error for 'statu'");
        };
        assert_eq!(err.kind(), ErrorKind::InvalidSubcommand);
        let rendered = err.render().to_string();
        assert!(
            rendered.contains("some similar subcommands exist:") && rendered.contains("'status'"),
            "expected Clap suggestion for 'statu', got:\n{rendered}"
        );

        let Err(err) = parse_cli_from(["zovereign", "STATUS"]) else {
            panic!("expected InvalidSubcommand error for 'STATUS'");
        };
        assert_eq!(err.kind(), ErrorKind::InvalidSubcommand);
        assert!(err
            .render()
            .to_string()
            .contains("tip: a similar subcommand exists: 'status'"));

        for unknown in ["xyz", "ls", "x", ""] {
            let Err(err) = parse_cli_from(["zovereign", unknown]) else {
                panic!("expected InvalidSubcommand error for '{unknown}'");
            };
            assert_eq!(err.kind(), ErrorKind::InvalidSubcommand);
            let rendered = err.render().to_string();
            assert!(
                !rendered.contains("similar subcommand"),
                "did not expect a suggestion for '{unknown}', got:\n{rendered}"
            );
        }

        let Ok(cli) = parse_cli_from(["zovereign", "up"]) else {
            panic!("expected 'zovereign up' to parse");
        };
        assert!(matches!(cli.command, Some(Commands::Setup { .. })));
    }
}
