# Zovereign

<img src="assets/zovereign-logo.png" alt="Zovereign logo" width="396">

Run your own Zcash node and connect a wallet to it. Zovereign runs Zakura, the
node, and lightwalletd, the service your wallet talks to, together in Docker.
Prefer to run the node without Docker? [Use Nix](#run-natively-with-nix).

<a id="quick-start"></a>
<a id="set-up-a-node-and-connect-your-wallet"></a>

## Run a node and local wallet

You can run both the full node and the bundled wallet on your own **Mac**
(Apple Silicon or Intel) or **Linux computer with glibc** (AMD64 or ARM64)
if it meets the requirements below. On a Mac, Docker Desktop runs the node
and the wallet runs directly on macOS.

For our mainnet test, we used a bare-metal Linux server because the test Mac
lacked the required **700 GiB free on the Docker data volume**. If you have
the same storage constraint, run the node on a machine with enough space
and keep the wallet on your computer. [Connect your wallet to a remote node](docs/wallet.md#connect-to-a-node-on-another-computer)

### 1. Check your machine

| You need | What to check |
| --- | --- |
| CPU | At least 4 CPUs available to Docker, AMD64 or ARM64. Intel and AMD CPUs need BMI2 and ADX. |
| Memory | At least 15 GiB available to Docker. Plan for 16 GiB or more. |
| Storage | At least 700 GiB **free on the Docker data volume** before first setup. Plan for a 1 TB SSD. |
| Network | A reliable internet connection. The first download was about 300 GB in November 2026. Allow several hours. |

Start Docker and run `docker info` as the account that will own the node. You
should see a **Server** section. On Docker Desktop, allocate the CPU, memory,
and disk to its Linux VM. [Install Docker on Linux](https://docs.docker.com/engine/install/) · [Docker Desktop on Mac](https://docs.docker.com/desktop/setup/install/mac-install/)

<a id="install-the-cli-on-macos-or-linux"></a>

### 2. Install Zovereign

Build the CLI from source. You need Git, a C compiler and stable Rust with Cargo.
On Ubuntu, `sudo apt install git build-essential` provides Git and the compiler.
On macOS, install the Xcode Command Line Tools with `xcode-select --install`.
[Install Rust and Cargo](https://rustup.rs/)

From a fresh terminal, run the following. If you already have this repository,
open its directory and start at the `cargo install` line.

```sh
git clone https://github.com/zcashlabs/zovereign.git
cd zovereign
cargo install --locked --path crates/zovereign-cli --root "$HOME/.local"
export PATH="$HOME/.local/bin:$PATH"
zovereign --version
```

Add the same `export PATH` line to your shell’s login file once so the command
works after you log back in. For Bash, use the first existing file among
`~/.bash_profile`, `~/.bash_login` and `~/.profile` (create `~/.profile` if needed).
For Zsh, use `~/.zprofile` (or `$ZDOTDIR/.zprofile` if you set `ZDOTDIR`).

### 3. Start the node

```sh
zovereign check
zovereign up
zovereign status --watch
```

Run these one at a time. Continue when `check` reports **Ready** for
Docker, CPU count and memory. `up` checks the CPU instructions
and free disk space, then starts downloading the node data. When the watch
shows **ready**, press Ctrl+C to leave it. The node keeps running. Restarts
reuse the data on the same volume. The initial chain history comes from the
snapshot publishers. [How snapshots are verified](docs/single-container.md#trust-and-validation-boundary)

Already running a CLI-managed node? Skip `up`. If you started a compatible node with
Docker or Compose yourself, run `zovereign adopt --container zovereign` using
your container’s name. Then check readiness.

```sh
zovereign health
```

Look for **`ready: true`**. Your node has served a recent Zcash block to a wallet client.

You can test the CLI locally with small Docker containers. On any supported
host that meets the requirements above, you can also verify mainnet sync and
data reuse after a restart. [Test the CLI and node](docs/testing/test-cli-on-a-vm.md)

### 4. Connect your wallet

If the wallet and node share a computer, install the wallet helper there and run `connect --device local`,
`wallet init`, `wallet sync` and `wallet balance`. The wallet guide walks through
each command. [Set up your local wallet](docs/wallet.md#install-the-wallet-helper) · [Test the wallet on macOS or Linux](docs/testing/test-wallet.md)

Already have a wallet app? [Connect an app on the node host](docs/wallet.md#wallet-on-the-node-host)
or [connect a phone privately](docs/wallet.md#connect-a-phone-wallet).

[Node commands](docs/cli.md#commands) · [Project website](https://zcashlabs.github.io/zovereign/) · [Contributing](CONTRIBUTING.md)

## Run natively with Nix

With [Nix](https://nixos.org/download/) and flakes enabled, run on Linux or
macOS (x86_64 or ARM64) as your ordinary user:

```bash
git clone https://github.com/zcashlabs/zovereign.git
cd zovereign
nix run .
```

The first build can take a while. Budget at least 4 CPU cores, 16 GiB RAM,
and 700 GiB of free SSD storage directly on the host. The
[snapshot trust boundary](docs/single-container.md#trust-and-validation-boundary)
also applies. Native full-mainnet acceptance is pending on all four platforms.

Logs stream to the terminal; Ctrl-C stops both services and preserves data.
Run `nix run .` again to resume, `nix run . -- health` to check readiness, or
`nix run . -- --help` for options. Update with `git pull --ff-only` while stopped.

Data defaults to `${XDG_DATA_HOME:-$HOME/.local/share}/zovereign` on Linux or
`~/Library/Application Support/zovereign` on macOS. Override it with `DATA_DIR`
and use the same directory on subsequent runs.

The native package runs Zakura 1.9.0 with archive format 32. If you have a
format-30 installation, keep it intact and use a separate `DATA_DIR` for a fresh
restore. Updating the checkout does not migrate an existing native data
directory. See the [format-32 upgrade notes](docs/single-container.md#upgrading-to-the-format-32-archive)
for the distinction between a standalone migration and a managed startup.

The native lightwalletd includes the same wallet RPC limits and scan-start
fixes as the Docker package. Export [configuration](docs/single-container.md#configuration)
in your shell; `.env` is not read. gRPC defaults to `127.0.0.1:9067`; `GRPC_BIND_ADDR` accepts
a loopback or wildcard host and port. For remote clients, use a trusted tunnel
or set both `TLS_CERT` and `TLS_KEY` before binding publicly. Use the same data
directory and gRPC/TLS settings for health checks.

For the bundled wallet, install the [wallet helper](docs/wallet.md#install-the-wallet-helper)
and use an explicit endpoint rather than Docker discovery:

```sh
zovereign wallet init --endpoint http://127.0.0.1:9067
```

Use your actual gRPC address if you changed it. The standalone `zovereign` CLI
above is separate from the Nix node launcher.
