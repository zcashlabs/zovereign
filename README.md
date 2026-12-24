# Zovereign

<img src="assets/zovereign-logo.png" alt="Zovereign logo" width="396">

Run your own Zcash archive node and light-wallet server in one Docker container.
Zovereign pairs **Zakura 1.10.0** (full node, format 35) with **Ztreamer v0.4.4**
(ZIP 307 compact-block server), bootstrapping from published snapshots in hours
instead of days from genesis.

**Why run your own stack?** Shielded Zcash wallets encrypt sender, receiver,
amount, and memos, but a third-party light-wallet server still sees your IP
address, sync timing, broadcast timing, and transparent queries. Running your
own Zakura + Ztreamer stack keeps those queries on your own machine while your
wallet validates blocks independently. Keep spending keys on your personal
computer or phone (never on a remote node server) and use shielded Unified
Addresses. [Learn how Zcash nodes and light wallets work](https://z.cash/learn/)

> **NU8 (active on Mainnet):** Zakura 1.10.0 activates NU8 at Mainnet block
> **3,685,000** (public Testnet **4,726,000**) and supports Mainnet through
> block **3,728,739**. Updating a 1.9.3 node runs in place with `zovereign update`
> (format 35 kept on the same volume); format-32 nodes use the
> [NU8 upgrade guide](docs/testing/nu8.md).

**New node?** Follow [the setup steps](#run-a-node-and-local-wallet). **Already healthy?** Choose where your wallet runs. **Want a smaller developer sandbox first?** Try [public Testnet](#try-public-testnet-60-gib) (60 GiB).

Zovereign works with any Zcash wallet that can use your own server.

| Where is your wallet? | What to do |
| --- | --- |
| Same computer as the node | On the node host, run `zovereign connect --device local` and enter the printed address in your wallet's custom server settings. [Local wallet setup](docs/wallet.md#wallet-on-the-node-host) |
| Another Mac or Linux computer | Open an SSH tunnel from that computer to the node's wallet port, then use the tunnel's local address in your wallet. [Remote wallet setup](docs/wallet.md#wallet-on-another-mac-or-linux-computer) |
| Phone | Select your phone with `zovereign connect --device private` and verify the connection in the wallet app. [Private phone setup](docs/wallet.md#connect-a-phone-wallet) |
| Wallet server, such as zipherd | On the node host, run `zovereign connect --device server` to give it authenticated access to the node RPC. [Run a wallet server](docs/wallet-server.md) |

<a id="quick-start"></a>
<a id="set-up-a-node-and-connect-your-wallet"></a>
<a id="run-a-node-and-local-wallet"></a>

## Set up your node

You can run the node on a Linux host or a Mac with Docker Desktop.
Keep your wallet keys on your personal computer or phone — the node host only
needs Docker and storage for the chain.
We used a bare-metal Linux server because our test Mac lacked the required 700 GiB free on the Docker data volume.
[Connect a wallet from another computer](docs/wallet.md#wallet-on-another-mac-or-linux-computer)

### 1. Check your machine

These requirements apply to the **node host**. If the node is already healthy, go straight to [connecting your wallet](#4-connect-your-wallet).

| You need | What to check |
| --- | --- |
| CPU | At least 4 CPUs available to Docker, AMD64 or ARM64. Intel and AMD CPUs need BMI2 and ADX. |
| Memory | At least 15 GiB available to Docker. Plan for 16 GiB or more. |
| Storage | At least 700 GiB **free on the Docker data volume** before first setup. Plan for a 1 TB SSD. |
| Network | A reliable internet connection. The first download is roughly 300 GB (Zakura archive plus compact-block snapshot). Allow several hours. |

Start Docker and run `docker info` as the account that will own the node. You
should see a **Server** section. On Docker Desktop, allocate the CPU, memory,
and disk to its Linux VM. On a public Linux server, allow only SSH (`22/tcp`)
and Zcash P2P (`8233/tcp`) publicly; keep wallet gRPC (`9067`) and node RPC
(`8232`) on host loopback, and allow `8443/tcp` on `tailscale0` only when using
private phone TLS. [Install Docker on Linux](https://docs.docker.com/engine/install/) · [Docker Desktop on Mac](https://docs.docker.com/desktop/setup/install/mac-install/)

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
shows **Ready**, press Ctrl+C to leave it. The node keeps running. Restarts
reuse the data on the same volume. The initial chain history comes from the
snapshot publishers. [How snapshots are verified](docs/single-container.md#trust-and-validation-boundary)

Already running a CLI-managed node? Skip `up`. If you started a compatible node with
Docker or Compose yourself, run `zovereign adopt --container zovereign` using
your container’s name. Then check readiness.

```sh
zovereign health
```

Look for **Ready**. Your node has served a recent Zcash block to a wallet client.

You can test the CLI locally with small Docker containers. On any supported
host that meets the requirements above, you can also verify mainnet sync and
data reuse after a restart. [Test the CLI and node](docs/testing/test-cli-on-a-vm.md)

### 4. Connect your wallet

Run `zovereign connect --device local` to test the wallet service and print its address.
Enter that address in your wallet's custom server settings.
For a wallet server such as zipherd, run `zovereign connect --device server` instead.

[Connect a wallet app on this computer](docs/wallet.md#wallet-on-the-node-host) · [Connect a phone privately](docs/wallet.md#connect-a-phone-wallet) · [Run a wallet server](docs/wallet-server.md)

### Try public Testnet (60 GiB)

Want to test Zovereign on a laptop or smaller VM before provisioning 1 TB for Mainnet? Run an isolated public Testnet node alongside or without Mainnet (requires 60 GiB free; syncs from peers on container `zovereign-testnet`, port `19067`):

```sh
zovereign --testnet check
zovereign --testnet up
zovereign --testnet status --watch
```

See the [NU8 test guide](docs/testing/nu8.md#5-run-public-testnet-independently) for Testnet verification checks.

## First-setup benchmark

On a fresh bare-metal Linux `x86_64` host (Intel Xeon E-2286G 12T, 31 GiB RAM, 1 TB NVMe, ~110 MiB/s download, measured **24 December 2026** on Zakura `1.10.0` + Ztreamer `v0.4.4`, commit `2685b61`), a full Mainnet bootstrap from published snapshots reached gRPC serving in **53m 43s** and passed Docker health checks in **53m 45s** (`288 GiB` final disk usage, `8.5s` cold restart to gRPC serving) — down **40.6%** (`36m 42s`) from the `1h 30m 27s` baseline on 21 December 2026, with non-download local work cut by **72.2%** (`48m 46s → 13m 34s`):

![Fresh Mainnet snapshot setup timing breakdown (2026-12-24)](benchmarks/assets/mainnet-setup-2026-12-24.png)

Full phase-by-phase breakdown, historical runs, and structured JSON data for progression analysis live in [benchmarks/2026-12-24-mainnet-setup.md](benchmarks/2026-12-24-mainnet-setup.md), [benchmarks/README.md](benchmarks/README.md), and [benchmarks/mainnet-setup-history.json](benchmarks/mainnet-setup-history.json). Actual times vary with network bandwidth and SSD throughput.

[Node commands](docs/cli.md#commands) · [Benchmarks](benchmarks/README.md) · [Project website](https://zcashlabs.github.io/zovereign/) · [Contributing](CONTRIBUTING.md)
