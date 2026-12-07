//! Short operator-facing diagnostics. The original error chain remains available for JSON and verbose output.
use super::{shell::shell_arg, Cli, Commands, StateStore};
use std::fmt::Write as _;
use zovereign_core::{Config, Docker};

fn selected_installation(cli: &Cli) -> Option<Config> {
    let root = cli
        .config_dir
        .clone()
        .or_else(|| StateStore::default_root().ok())?;
    StateStore::new(root).load().ok().flatten()
}

fn selected_docker(cli: &Cli) -> Docker {
    let context = cli
        .context
        .clone()
        .or_else(|| selected_installation(cli).map(|c| c.context));
    Docker::new(context)
}

fn bound_port(detail: &str) -> Option<u16> {
    // Docker can report both sides of a mapping, e.g. "127.0.0.1:19067 -> ...:9067".
    detail.split_whitespace().find_map(|word| {
        let bound = word.trim_end_matches([':', ',', '.', ')']);
        if let Ok(address) = bound.parse::<std::net::SocketAddr>() {
            return Some(address.port());
        }
        // Docker Engine may join the host and container as "host:port:container:port/tcp".
        let (address, rest) = bound.split_once(':')?;
        address.parse::<std::net::Ipv4Addr>().ok()?;
        rest.split(':').next()?.parse().ok()
    })
}

fn explain(e: &anyhow::Error, cli: &Cli) -> String {
    let detail = format!("{e:#}");
    if let Some(refusal) = detail.strip_prefix("Docker run failed: Index repair: ") {
        return refusal.to_owned();
    }
    if e.chain()
        .any(|cause| cause.to_string() == "Image is missing ZTREAMER_VERSION")
    {
        let config = selected_installation(cli);
        let context = cli
            .context
            .as_deref()
            .or_else(|| config.as_ref().map(|c| c.context.as_str()));
        let docker = context.map_or_else(
            || "docker".to_owned(),
            |name| format!("docker --context {}", shell_arg(name)),
        );
        let mut message = String::from("The image is missing ZTREAMER_VERSION. This CLI requires the combined Zakura and Ztreamer runtime.");
        if let Some(c) = config {
            message.push_str(&format!(
                " Your profile selects container {}.",
                shell_arg(&c.container)
            ));
        }
        message.push_str(&format!(" Check the container names and their images with `{docker} ps -a --format '{{{{.Names}}}} {{{{.Image}}}}'`."));
        return message;
    }
    let message = detail.to_ascii_lowercase();
    if message.starts_with("could not execute docker cli") {
        return "The Docker CLI could not start. Check that `docker --version` works in this terminal.".into();
    }
    if message.starts_with("docker ")
        && (message.contains(" failed:") || message.starts_with("docker command failed with"))
    {
        if message.contains("port is already allocated")
            || message.contains("address already in use")
        {
            let port = bound_port(&detail).map_or_else(
                || "A requested host port".into(),
                |p| format!("Host port {p}"),
            );
            return format!("{port} is already in use. Inspect published ports with `docker ps` on the selected Docker host before changing a binding.");
        }
        if message.contains("no space left on device") {
            return "The Docker host ran out of disk space. Check free space on its data volume and expand it before retrying.".into();
        }
        if message.starts_with("docker pull failed:")
            && message.contains("error response from daemon")
        {
            return "Docker could not download the runtime image. Check the image name, registry access and available space on the Docker host. Rerun with `--verbose` for the registry response.".into();
        }
        if message.contains("permission denied") {
            return "Docker access was denied. Verify your permissions for the selected Docker context with `docker context ls`.".into();
        }
        if message.contains("context")
            && (message.contains("not found") || message.contains("does not exist"))
        {
            return "The selected Docker context could not be found. List configured contexts with `docker context ls`.".into();
        }
        if [
            "cannot connect",
            "connection refused",
            "error during connect",
            "failed to connect",
            "no route to host",
            "i/o timeout",
            "error dialing",
            "connection timed out",
            "dial unix",
        ]
        .iter()
        .any(|needle| message.contains(needle))
        {
            let docker = selected_docker(cli);
            return match docker.endpoint().as_deref() {
                Some(host) if host.starts_with("unix://") => format!("The local Docker engine is unreachable. {} Then rerun `zovereign check`.",
                    if cfg!(target_os = "macos") {"Start Docker Desktop or your Docker VM."} else {"Check that your Docker service is running."}),
                Some(_) => format!("The selected Docker host is unreachable (context: {}). Check its network connection and verify the address with `docker context ls`.", docker.context().unwrap_or("active")),
                None => "The selected Docker engine is unreachable. Inspect the configured host with `docker context ls`.".into(),
            };
        }
        return "Docker could not complete this command. Check the selected host with `docker context ls` and rerun with `--verbose` for Docker’s diagnostic.".into();
    }
    if message.contains("wallet endpoint has not reached its estimated chain tip") {
        return "The wallet server is catching up. On the node host, follow progress with `zovereign status --watch`.".into();
    }
    if message.contains("could not establish a trusted http/2 connection")
        || message.contains("wallet endpoint failed /")
        || message.contains("wallet grpc channel unavailable")
    {
        return "The wallet endpoint could not serve the request. Verify the address and tunnel or TLS settings, then run `zovereign health` on the node host.".into();
    }
    let summary = e.to_string();
    if e.chain().nth(1).is_some() {
        return format!("{summary}\nFor more detail, rerun with `--verbose`.");
    }
    // Setup, cancellation and safety checks supply their own operator-facing messages.
    if e.is::<&'static str>()
        || e.is::<String>()
        || e.downcast_ref::<zovereign_core::Error>()
            .is_some_and(zovereign_core::Error::has_operation_message)
    {
        return summary;
    }
    // A raw system or library error has no more detail to reveal. Diagnose the same installation.
    let (mut command, subject) = if matches!(cli.command, Some(Commands::Doctor)) {
        (String::from("zovereign check"), "Docker and the host")
    } else {
        (String::from("zovereign doctor"), "the node")
    };
    if let Some(dir) = &cli.config_dir {
        let _ = write!(
            command,
            " --config-dir {}",
            shell_arg(&dir.to_string_lossy())
        );
    }
    if let Some(context) = &cli.context {
        let _ = write!(command, " --context {}", shell_arg(context));
    }
    format!("{summary}\nRun `{command}` to check {subject}.")
}

pub(super) fn human_error(e: &anyhow::Error, cli: &Cli) -> String {
    if cli.verbose {
        format!("{e:#}")
    } else {
        explain(e, cli)
    }
}

#[cfg(test)]
mod tests {
    use super::{human_error, Cli};
    use clap::Parser;
    use std::io;

    #[test]
    fn bare_permission_error_preserves_detail_and_points_to_the_next_check() {
        let error = anyhow::Error::from(io::Error::from_raw_os_error(13));
        for (args, hint) in [
            (
                ["zovereign", "status"],
                "Run `zovereign doctor` to check the node.",
            ),
            (
                ["zovereign", "doctor"],
                "Run `zovereign check` to check Docker and the host.",
            ),
        ] {
            let cli = Cli::parse_from(args);
            assert_eq!(human_error(&error, &cli), format!("{error}\n{hint}"));
        }
    }
}
