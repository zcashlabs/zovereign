# Node CLI reference

<a id="run-your-own-zcash-mainnet-node"></a>

For first-time setup, follow [Run a node and local wallet](../README.md#run-a-node-and-local-wallet).
The commands below cover operating an installed node.

<a id="wallet-on-the-node-host"></a>
<a id="connect-a-phone-wallet"></a>

## Follow the first sync

Run `zovereign status --watch` on the node host. A fresh snapshot download shows its size, average speed since this download started or resumed, and approximate time left for the download. Verification and database restoration follow. Zakura catches up to mainnet, then the Ztreamer wallet server catches up to Zakura. An index height appears when the runtime can measure it. The download estimate and index height require an image built with these progress fields.

When the wallet endpoint can serve a recent compact block and the container is healthy, the watch prints **Ready** and suggests `zovereign connect`. Press Ctrl+C to close the watch.

## Connect a wallet

Run `zovereign connect --device local` on the node host.
It tests the wallet service and prints the address to enter in your wallet's custom server settings.

[Connect a wallet app or phone](wallet.md) · [Run a wallet server](wallet-server.md)

To inspect the published wallet port, run `zovereign --json connect` on the node host and read `HostPort` under `bindings`.
Keep wallet keys on the machine that runs the wallet.

### Wallet server mode

`zovereign connect --device server` gives a wallet server on the node host, such as zipherd, authenticated access to the node's JSON-RPC.
It checks the node's transparent address history first, then restarts the node once with these settings:

- Every RPC call requires Zakura's cookie.
- The RPC is published on `127.0.0.1:8232` (`18232` on Testnet); `--port` chooses another.
- A copy of the cookie is kept in the `CONTAINER-wallet-rpc` volume, readable by group 65532; `--group` chooses another.

The change is journaled like an update: keep it with `update --accept`, or undo it with `update --rollback`.
Updates and rollbacks preserve the settings.
Rerun the command to show the settings and the `zipherd.toml` lines.
`--remove` turns the mode off and keeps the cookie volume.
`zovereign doctor` reports the address history check and the mode.
[Run a wallet server](wallet-server.md)

Run `zovereign connect </dev/null` for a noninteractive connection report. A single plaintext loopback binding shows a copyable URL and a command to test it on the Docker host. For TLS, use the hostname on the certificate.

The human health report says **Ready** after the wallet probe succeeds. Scripts can check `zovereign --json health` for `"ready": true`.

### Wallet request limits

The protected runtime configures `ztreamerd` with **32 concurrent gRPC streams per connection** (`--grpc-max-concurrent-streams`, via `ZOVEREIGN_MAX_ACTIVE_RPCS`) and at most **4 concurrent `GetBlockRange` streams** (`--max-concurrent-blockrange`, via `ZOVEREIGN_MAX_BLOCK_SCANS`). When the block-range scan limit is reached, `ztreamerd` rejects the excess stream with gRPC `UNAVAILABLE`. Retry after a delay. Other requests can still use the remaining capacity while the scan slots are busy. These limits apply to simultaneous work. Zovereign does not configure a requests-per-minute quota per IP or per user. The default wallet port is local to the Docker host; the private phone setup restricts access to the selected device. The separate Zakura JSON-RPC service listens on loopback inside the container, unless [wallet server mode](#wallet-server-mode) is on.

Before exposing a private phone endpoint, `zovereign connect --device private` checks that the managed container runs a supported runtime image and has valid concurrency settings (`1 <= ZOVEREIGN_MAX_BLOCK_SCANS < ZOVEREIGN_MAX_ACTIVE_RPCS <= 4096`). To test reachability and compact-block service on the node host, run:

```sh
zovereign --json connect --test http://127.0.0.1:9067
```

Look for `ready: true`, `chain: "main"`, and a recent `compact_block_height`. Standard `ztreamerd` does not emit custom limit headers, so `wallet_limits` is `null` in remote `--test` probes (legacy patched servers that advertise custom headers still populate `wallet_limits`).

## Install a release

When a signed CLI release is available, use its pinned install command from
the release notes, or use the command below on macOS or Linux. The current
[source installation instructions](../README.md#2-install-zovereign) work before that release.

```sh
installer=$(curl -fsSL --proto '=https' --proto-redir '=https' https://raw.githubusercontent.com/zcashlabs/zovereign/main/scripts/install-cli.sh) && /bin/sh -c "$installer"
```

The downloaded script
fetches assets from that same version, checks the Sigstore signature on
`SHA256SUMS` against this project's release workflow on `main`, and checks the
binary's SHA-256 before replacing `~/.local/bin/zovereign`.

You need HTTPS access, curl, and either sha256sum or shasum. The installer
uses an existing compatible Cosign or downloads a temporary verifier whose
SHA-256 is pinned in the installer. If needed, it adds `~/.local/bin` to the
startup configuration for Bash, Zsh, Fish, or a POSIX login shell. Open a new
session and run `zovereign --version` or run `"$HOME/.local/bin/zovereign" --version`
immediately. To update later, run `zovereign update`; see
[Update the CLI and runtime](#update-the-cli-and-runtime). Running the
installer again also updates the CLI binary.

## Build from source

To install the CLI for everyday use, follow [the node guide](../README.md#2-install-zovereign). To run it directly from a development checkout, use the commands below.

Requires Rust 1.89+ to build, and the Docker CLI with access to a running Linux
Docker engine to operate the stack. Compose, Node.js, Python and Rust are not
required on an end user's host when using a prebuilt CLI binary. The optional
release monitor needs curl. The runtime image contains its own Python.

```bash
cargo build --locked
./target/debug/zovereign --version
./target/debug/zovereign --help
./target/debug/zovereign check
```

For a new installation, run `./target/debug/zovereign setup`. To manage a
compatible container you already run with Docker or Compose, use
`./target/debug/zovereign adopt --container zovereign`, substituting its name.

Run `zovereign` for a one-screen overview of an installed node. It shows node
and wallet readiness, disk used and free on the filesystem mounted at `/data`,
the published wallet endpoint, the background monitor’s latest release check,
and one suggested next command. Older runtime images may report only free and
total space. The overview reads the cached release check. Use
`zovereign update --check` to check for updates now.

On a new machine, running `zovereign` starts guided setup. For scripts,
`zovereign --json` returns the installed node’s status plus an `overview` object.
Use `--yes` for unattended setup/adoption. Setup checks engine OS, native CPU
architecture, Docker's usable CPU/RAM, CPU instructions inside the Docker VM,
and free space on the actual named volume. It currently requires 4 CPUs,
15 GiB usable RAM (allocate 16 GiB), and 700 GiB free on a planned 1 TB SSD.
The storage gate is a conservative initial policy, not a precise prediction of
extraction size or future chain growth. Runtime extraction reserves still apply.
It does not install Docker, resize disks, open cloud firewalls or start a stopped
Docker VM. Docker reports port conflicts at container start; existing data remains.

Fresh setup pulls the requested registry reference even when it is cached,
then records and creates the container from the resolved immutable image ID.
A failed pull stops setup without falling back to the cached image. For a
locally built or preloaded image, explicitly select local mode:

```bash
./target/debug/zovereign setup --local-image --image zovereign:local
```

Local mode never pulls and fails if the image is missing from the selected
engine. Both modes enforce the same version and capacity checks. Fresh setup requires
Zakura 1.11.0, archive format 35 and Ztreamer v0.4.5. Adoption also
recognizes the previous 1.10.0 / 35 / v0.4.4 and 1.9.3 / 35 / v0.4.3-nu8 runtimes, which `update`
replaces in place because the database format is unchanged, and the
1.9.0 / 32 / v0.2.0 Mainnet runtime for status and migration. Use the [NU8 test guide](testing/nu8.md) for local candidate builds,
the separate public Testnet profile and the offline migration check.
A regular update continues to reject mismatched database formats.
If Docker loses an image, `update --check` uses the managed container's
versions and reports `current_image_available: false`. A regular update
stays blocked. Follow the [stopped-node recovery steps](testing/nu8.md#when-docker-no-longer-has-the-original-image)
to inspect space or supply an explicitly verified format-32 base template.

On an interactive terminal, `zovereign up` (or `setup`) stays attached in the
foreground showing live snapshot, restore, and sync progress until you press
`Ctrl+C` (which detaches while keeping the node running in Docker). Pass
`-d` / `--detach` to return immediately in the background, or
`--download-workers <1..16>` to override the runtime image's default (`8`)
parallel snapshot range connections. You can always reattach to live progress
with `zovereign status --watch`.
If your runtime image predates structured status, use `logs` and `health` to
follow startup. Build the image from the same checkout to test detailed progress.

## Commands

```bash
zovereign start
zovereign stop
zovereign status --watch
zovereign --health                 # alias for health; exit 1 when not ready
zovereign --stats                  # alias for stats
zovereign stats --watch
zovereign logs --follow
zovereign connect --device local
zovereign connect --device private
zovereign connect --device server  # wallet server RPC access, e.g. zipherd
zovereign doctor
zovereign repair --action restart
zovereign up                       # alias for setup (stays attached on TTY)
zovereign up -d                    # start in detached/background mode
zovereign up --download-workers 12 # tune parallel snapshot range connections (1..=16)
zovereign update --search          # alias for --check: CLI and runtime
zovereign update                   # CLI, then runtime; also --update
zovereign update --cli-only
zovereign update --runtime-only
zovereign update --accept          # after the new runtime is healthy
zovereign update --rollback
```

`--json` returns structured results/errors on stdout. Watch commands emit one
JSON object per line. Docker pull progress, prompts and streamed logs use stderr.
Human-readable output uses ANSI colors on interactive terminals and respects
`NO_COLOR`, `CLICOLOR_FORCE`, `CLICOLOR=0`, and `TERM=dumb`; override with
`--color <auto|always|never>` (`--json` never emits color codes).
Machine-readable runtime phases include initializing, checking_database,
downloading, verifying, restoring, starting, syncing, ready, stopped and error.
Download fields distinguish committed bytes and total compressed bytes; status
includes node height/hash and volume capacity. A status observation does not
start services or change the bootstrap state.

State lives in `$XDG_CONFIG_HOME/zovereign` or `~/.config/zovereign`; override with
`--config-dir` or `ZOVEREIGN_CONFIG_DIR`. `installation.json` records the Docker
context/engine identity, volume, desired running state and update journal.
Mutations acquire an exclusive file lock. The CLI never removes a database
volume. Restart repair requires confirmation and respects an intentional stop.
`doctor` surfaces low space, OOM, pending updates, unhealthy service checks and
recent ztreamer index corruption reports; it does not prove database integrity.
On a running node, `doctor` also checks transparent address history, which wallet servers need for complete balances.
It samples four blocks across the chain and requires `getaddresstxids`, `getaddressbalance` and `getaddressutxos` to agree with what each block shows.
In human output, `health`, `doctor`, and `update` mark each observed check as passed (✅), failed (❌), pending (⚠️), or informational (ℹ️). A stopped node has no live wallet health measurement. For low disk space or an out-of-memory exit, `doctor` shows commands for the configured Docker context. Expand the affected disk or adjust the host/VM or container memory limit, then rerun the indicated check.

### Recover a confirmed Ztreamer index error

Use this procedure if the **wallet index** continues to report LMDB corruption. A generic database error can also come from Zakura and needs diagnosis first. Allow free space for a replacement wallet index while the old one stays on the data volume. Resolve an interrupted runtime update before starting.

```sh
zovereign stop
zovereign repair --action rebuild-index
zovereign start
zovereign status --watch
zovereign health
```

Review the confirmation before continuing. The repair takes the supervisor’s volume lock, moves the existing index to a unique backup directory, prints its path, and leaves the node stopped. Starting the node builds a fresh wallet index against the existing Zakura database. The old index remains available for inspection. Other database rebuilds and migrations require manual recovery.

For a failed command, follow the suggested action. Add `--verbose` to see the underlying error, or use `--json` in scripts. A raw system error points to `zovereign doctor` for the selected installation.

## VM and operating system support

The code does not depend on a particular cloud provider. Run it inside a VM over
SSH, or select a named Docker context, including a remote context:

```bash
zovereign --context my-vps --config-dir ~/.config/zovereign/my-vps setup
```

The saved engine ID prevents accidental mutations if a context later points to
a different machine. Capacity checks run on that engine's data volume, not the
laptop controlling it. Wallet bindings likewise refer to the Docker host.
Use a named context rather than a bare DOCKER_HOST override for managed setups.

The host CLI currently targets macOS and Linux hosts or VMs, using a Linux Docker
engine on amd64 or arm64. Unsupported engine operating systems and architectures
are rejected. Docker Desktop/Colima need their own VM resource allocation and
startup configuration. Nested/container VMs without Docker socket access or
required virtualization support cannot operate this stack.

The CLI CI builds Linux amd64/arm64 musl binaries and macOS Intel/Apple Silicon binaries as artifacts.
These workflows are not evidence of full mainnet acceptance on each VM or OS.
The CLI has fast tests with a fake Docker boundary and opt-in integration tests
against real Docker using small service fixtures. CI runs the latter on Linux
amd64 and arm64; macOS can run them through an existing Colima or Docker Desktop
engine. Full-runtime, reboot and mainnet acceptance on the VM matrix remain
separate release gates.

## Startup and monitoring

```bash
zovereign startup enable           # Docker unless-stopped policy
zovereign startup disable          # Docker restart policy no
zovereign startup render --platform linux
zovereign startup install          # systemd user service / macOS login agent
zovereign startup uninstall
# Linux system service, when running as an administrator:
sudo /absolute/path/to/zovereign --config-dir /absolute/config startup install --system
zovereign agent --once --no-update-check
```

Install/copy the CLI to a permanent path before installing its monitor. Both
Linux/systemd and macOS/launchd record the installer's `PATH`, resolved Docker
configuration directory (`DOCKER_CONFIG`, or `~/.docker`) and an explicit
`ZOVEREIGN_DOCKER` executable override when present. No Homebrew, Docker Desktop,
Colima or user-specific executable path is hard-coded. Relative PATH entries and
Docker paths are resolved at installation so the service manager's working
directory does not change their meaning. Only these Docker-related environment
settings are recorded; credentials and arbitrary shell variables are not copied.

Linux user units honor an absolute `XDG_CONFIG_HOME` and otherwise use
`~/.config/systemd/user`. System units use `/etc/systemd/system`; macOS login
agents use `~/Library/LaunchAgents`. Linux installation checks the selected
systemd manager before writing a service. On Linux hosts or containers without
a systemd manager, run `zovereign agent` through that host's
supervisor instead. Removing a monitor does not require recapturing the old
installation environment.

Run `startup install` from an environment where the selected Docker context works.
Reinstall the monitor after moving the CLI or changing its Docker environment.
The service account must have access to that context, socket and any credentials;
for example, use a user service for a rootless Docker engine owned by that user.
SSH contexts also need working unattended SSH authentication under the service
account; recording a context does not create credentials or forward an interactive
SSH agent.

To refresh an existing monitor after rebuilding the CLI (use the original
`--system` scope as well when refreshing a Linux system service):

```bash
zovereign --config-dir /absolute/config startup uninstall
zovereign --config-dir /absolute/config startup install
cat /absolute/config/monitor.json
```

Check that `checked_at` advances and `status` contains the managed container
state rather than an `error`. A Docker executable lookup failure includes the
underlying OS error. The saved engine/context remain in use when the shell's
default context changes. `startup enable` configures the container's restart
policy on any supported Docker engine and does not require systemd or launchd.

The monitor records health in `monitor.json` and checks GitHub releases daily with
bounded HTTP timeouts. Cached release notices appear on subsequent interactive
commands. Unknown release/source revisions are not reported as proven upgrades.
Use `agent --no-update-check` for offline installations. No telemetry is sent.

Docker alone restarts failed containers. The monitor never restarts stopped or
unhealthy containers, so it cannot fight an update, repair or intentional stop.
Ensure Docker itself starts independently. systemd user services need login or
lingering for unattended operation; use the explicit system service for a
suitable Linux server. macOS Docker VMs/login agents generally start after login.
Non-systemd VMs can use their existing supervisor to run `zovereign agent`.

## Update the CLI and runtime

`zovereign update --search` reports whether a newer CLI release and a newer
runtime image are available, without changing anything. `zovereign update`
updates both, asking before each change:

1. If a newer CLI release exists, the CLI verifies and installs it over the
   running binary, in the same directory. The installer script is compiled into
   the CLI, so the Sigstore signature and SHA-256 checks that verified this
   binary also verify its replacement. Nothing is fetched to decide how to verify.
   A failed check leaves the current binary in place.
2. The updated CLI then updates the runtime image with
   `update --runtime-only`, so a CLI release that supports a newer runtime can
   install it in the same run.

Before setup, `update` updates only the CLI. `--cli-only` and `--runtime-only`
limit an update or check to one part. An explicit `--image` or `--local-image`
is runtime-only. Source builds report that self-update is unavailable; rebuild
them or use the installer. The CLI looks up the latest release through GitHub's
`releases/latest` redirect, which needs HTTPS access to github.com.
A CLI update cannot be rolled back with `update --rollback`, which applies to the
runtime. To return to an earlier CLI, run that release's pinned install command.

## Update contract and recovery

Updates pull a candidate image, then compare the bundled Zakura version, database
major and ztreamer version. This first implementation only replaces images
with the exact same tuple. A new bundled version needs an explicit reviewed
migration path; changing environment version strings is not a migration.
Use `update --local-image --image IMAGE` (also with `--check`) for an image
already built or loaded on the selected engine. This skips the registry pull;
the same compatibility and settings checks still apply. A missing image fails
before the running container is stopped.

The old container is stopped, its automatic restart disabled, and it is renamed
and retained. The replacement attaches the same volume. The journal is saved
before every destructive container transition; a failed create can be recovered
with `repair --action rollback`. A new image is not accepted automatically:
check `health`, then `update --accept`. Acceptance removes only the old stopped
container, never its data volume. Updates of intentionally stopped installations
leave the replacement stopped. Failed replacement containers are also retained
for diagnosis after rollback. Remove them explicitly after review.

Ports, TLS mounts, environment overrides, labels and log options are preserved
for supported Docker configurations. Adoption itself changes no runtime options.
Updates refuse unsupported custom networks/resource settings/entrypoints before
stopping services. Compose deployments using a custom network can be adopted
for daily controls but currently need the documented manual image update.

## Try a pull request

Open the PR's **Checks** tab and follow **Test and package CLI** to the successful
workflow run for the revision you want to test. While signed in to GitHub,
download the matching ZIP from the run's **Artifacts** section. Choose the machine
where you will type the command. An Intel Linux server needs the Linux AMD64
artifact even if you SSH into it from an Apple Silicon Mac.

| CLI host | Artifact |
| --- | --- |
| Linux x86_64 (Intel or AMD) | `zovereign-x86_64-unknown-linux-musl` |
| Linux ARM64 | `zovereign-aarch64-unknown-linux-musl` |
| macOS Apple Silicon | `zovereign-aarch64-apple-darwin` |
| macOS Intel | `zovereign-x86_64-apple-darwin` |

Extract the ZIP into an empty directory on that host. From that directory, run

```sh
chmod +x ./zovereign
./zovereign --version
./zovereign --help
```

With Docker running, `./zovereign check` checks the engine and host resources.
For a new node, run `./zovereign setup` and then `./zovereign status --watch`.
For an existing CLI-managed node, use the account, Docker context and configuration
directory from its original setup, then run `./zovereign status`, `./zovereign health`
and `./zovereign stats`. Set `ZOVEREIGN_CONFIG_DIR` if the node uses a custom profile.

PR binaries report the workspace version. The workflow run identifies the exact
revision. The installer downloads signed binaries from numbered GitHub Releases.
To build or test the PR yourself, follow the [VM and bare-metal test guide](testing/test-cli-on-a-vm.md#prepare-a-clean-checkout).

<a id="real-docker-management-integration"></a>

## Verification

Contributors can run the [automated Docker tests](../CONTRIBUTING.md#host-cli)
or follow the [VM test guide](testing/test-cli-on-a-vm.md) to verify a full mainnet installation.

## Rust guidance

The Rust workspace adds a host CLI around the existing combined Docker image.
`zovereign-core` owns configuration, Docker operations and lifecycle decisions;
`zovereign-cli` owns terminal prompts and presentation. A desktop application can
call the same library without parsing terminal output. The existing Python
runtime remains responsible for snapshots and the two node processes.

The workspace lint policy is adapted from
[BeautifulRust](https://github.com/morganlinton/BeautifulRust/tree/b9718436d77ee7bcf17cdcb6aa27628feb95d97a).
It enforces selected application and library rules without enabling every
opinionated pedantic lint. The Codex skills are installed outside this repository.

The shared API returns `zovereign_core::Error` and documents failure modes.
Log streaming uses `LogMode`; service changes use `ServiceScope` and
`ServiceAction`. The CLI owns polling cadence and calls `record_observation()`
for one read-only observation. Docker/configuration fields are accessed through
immutable methods. These replace the initial unpublished API's boolean modes,
public mutable handles and opaque application error type. The serialized update
stages retain their existing names, and unrecognized stages are rejected.

Unpublished API changes from this review:

| Before | After | Purpose |
| --- | --- | --- |
| `logs(follow: bool, tail)` | `logs(mode: LogMode, tail)` | Makes log-stream behavior explicit. |
| `startup::install(..., system: bool, remove: bool)` | `startup::configure(..., ServiceScope, ServiceAction)` | Prevents mixing service scope and action flags. |
| `monitor(interval, once: bool)` | `record_observation()` | Keeps scheduling and looping in the caller. |
| `anyhow::Result<T>` in shared operations | `zovereign_core::Result<T>` | Gives callers a concrete documented error type. |
| Mutable `docker`, `store` and `root` fields | `docker()`, `store()` and `root()` accessors | Keeps installation identity encapsulated. |
