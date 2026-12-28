![zovereign by Zcash Labs: run your own Zcash infrastructure](./banner.png)

# zovereign [![GitHub Actions][gha-badge]][gha] [![X][x-badge]][x]

[gha]: https://github.com/zcashlabs/zovereign/actions/workflows/container-test.yml
[gha-badge]: https://github.com/zcashlabs/zovereign/actions/workflows/container-test.yml/badge.svg?branch=main
[x]: https://x.com/zcashlabs
[x-badge]: https://img.shields.io/twitter/follow/zcashlabs

Zovereign makes you sovereign over your own Zcash infrastructure: a full [Zcash](https://z.cash) archive node and a light-wallet server, running on your machine in one Docker container. Built by [Zcash Labs](https://zcashlabs.com), it pairs [Zakura](https://github.com/zakura-core/zakura) with [ztreamer](https://github.com/zcashlabs/ztreamer) and starts from published snapshots, so setup takes hours instead of days.

**Why run your own?** Shielded Zcash hides the sender, receiver, amount and memo. But if your wallet uses someone else's server, that server still sees your IP address, when you sync and broadcast, and your transparent queries. With Zovereign, your wallet asks your own node.

**[Set up a node](#set-up-your-node)** · [Connect a wallet](#4-connect-your-wallet) · [Try Testnet (60 GiB)](#try-public-testnet-60-gib) · [Update for NU8](#nu8-and-updates) · [Command reference](docs/cli.md#commands)

<a id="quick-start"></a>
<a id="set-up-a-node-and-connect-your-wallet"></a>
<a id="run-a-node-and-local-wallet"></a>

## Set up your node

Run these steps on the **node host**: a Linux machine, or a Mac with Docker Desktop. Your wallet and its spending keys stay on your own computer or phone, never on a remote node server.

### 1. Check your machine

| | Minimum | Notes |
| --- | --- | --- |
| CPU | 4 CPUs, AMD64 or ARM64 | Intel and AMD CPUs need BMI2 and ADX |
| Memory | 15 GiB available to Docker | Plan for 16 GiB or more |
| Storage | 700 GiB **free on the Docker data volume** | Plan for a 1 TB SSD |
| Network | About 300 GB for the first download | Allow several hours |

Start Docker, then run `docker info` as the account that will own the node. You should see a **Server** section. [Install Docker on Linux](https://docs.docker.com/engine/install/) · [Docker Desktop on Mac](https://docs.docker.com/desktop/setup/install/mac-install/)

- **Docker Desktop:** give its Linux VM the CPU, memory and disk listed above.
- **Public server:** open only SSH (`22/tcp`) and Zcash P2P (`8233/tcp`) to the internet. See [Ports](#ports).

<a id="install-the-cli-on-macos-or-linux"></a>

### 2. Install Zovereign

Build the CLI from source with Git, a C compiler and [Rust 1.89 or later](https://rustup.rs/). For Git and the compiler, run `sudo apt install git build-essential` on Ubuntu or `xcode-select --install` on macOS.

```sh
git clone https://github.com/zcashlabs/zovereign.git
cd zovereign
cargo install --locked --path crates/zovereign-cli --root "$HOME/.local"
export PATH="$HOME/.local/bin:$PATH"
zovereign --version
```

To keep the command after you log out, add the `export PATH` line to your shell's login file.

<details>
<summary>Which login file?</summary>

- **Bash:** the first of `~/.bash_profile`, `~/.bash_login` and `~/.profile` that exists. If none does, create `~/.profile`.
- **Zsh:** `~/.zprofile`, or `$ZDOTDIR/.zprofile` if you set `ZDOTDIR`.

</details>

A signed CLI release with a one-line installer is planned. Until then, build from source.

<!--
WHEN THE SIGNED CLI RELEASE IS PUBLISHED: put this block first in step 2, move the
source build into a <details> block below it, and delete the "is planned" sentence.

```sh
installer=$(curl -fsSL --proto '=https' --proto-redir '=https' https://raw.githubusercontent.com/zcashlabs/zovereign/main/scripts/install-cli.sh) && /bin/sh -c "$installer"
```

The installer checks the release's Sigstore signature and the binary's SHA-256.
-->

### 3. Start the node

Run these one at a time:

```sh
zovereign check            # Docker, CPU count and memory should report Ready
zovereign up               # checks disk and CPU features, then downloads the chain
zovereign status --watch   # follow progress until it shows Ready
```

Press Ctrl+C to leave the watch. The node keeps running, and restarts reuse the same data. Confirm that it can serve a wallet:

```sh
zovereign health
```

**Ready** means your node has served a recent Zcash block to a wallet client.

Already run a compatible node with Docker or Compose? Use `zovereign adopt --container zovereign` with your container's name instead of `up`.

### 4. Connect your wallet

Zovereign works with any Zcash wallet that lets you choose your own server. Pick the row that matches where your wallet runs:

| Your wallet is on | Do this | Guide |
| --- | --- | --- |
| The node host | Run `zovereign connect --device local` and enter the printed address in your wallet | [Local wallet](docs/wallet.md#wallet-on-the-node-host) |
| Another Mac or Linux computer | Open an SSH tunnel to the node, then use the tunnel's local address | [Remote wallet](docs/wallet.md#wallet-on-another-mac-or-linux-computer) |
| A phone | Run `zovereign connect --device private` and select your phone. Uses private TLS over Tailscale | [Phone wallet](docs/wallet.md#connect-a-phone-wallet) |
| A wallet server, such as zipherd | Run `zovereign connect --device server` for cookie-authenticated node RPC | [Wallet server](docs/wallet-server.md) |

Use shielded Unified Addresses where you can. [How Zcash nodes and light wallets work](https://z.cash/learn/)

## Try public Testnet (60 GiB)

Testnet runs on a laptop or small VM with 60 GiB free. It syncs from peers in its own container, `zovereign-testnet`, on port `19067`, with or without a Mainnet node beside it.

```sh
zovereign --testnet check
zovereign --testnet up
zovereign --testnet status --watch
```

[Verify a Testnet node](docs/testing/nu8.md#5-run-public-testnet-independently)

## How it works

```text
              ┌─────────────── zovereign container ───────────────┐
Zcash peers ──┤► Zakura 1.11.0 ─── private RPC ──► ztreamer v0.4.5 ├──► your wallet
        :8233 │  full archive node                compact blocks  │ :9067
              └──────────────── one data volume ──────────────────┘
```

One supervisor starts both services, restores the snapshots, and checks health by serving a real compact block. If either service stops, the container restarts and reuses its data.

### Ports

| Port | Serves | Reachable from |
| --- | --- | --- |
| `8233` | Zcash P2P | The internet |
| `9067` | Wallet gRPC | The node host only. Use an SSH tunnel or private TLS for other devices |
| `8232` | Node RPC | Inside the container only. [Wallet server mode](docs/wallet-server.md) publishes it on the host's loopback and requires a cookie |
| `8443` | Private phone TLS | Your Tailscale network, only when you turn it on. Allow it on `tailscale0`, never publicly |

### Platforms

Docker selects the native AMD64 or ARM64 image automatically.

| Host | How it runs | Full Mainnet setup |
| --- | --- | --- |
| Linux AMD64 | Docker | Verified 24 December 2026 |
| Linux ARM64 | Docker | Not yet verified. CI builds and tests the image natively |
| macOS, Intel or Apple silicon | Docker Desktop, Linux containers | Not yet verified |
| Windows | Docker Desktop with WSL 2, Linux containers. The CLI supports macOS and Linux only, so [run the image directly](docs/single-container.md#run-the-published-image-directly) | Not yet verified |

### What you trust

Snapshots save days of syncing, but the chain history in them comes from their publishers.

- **Zakura snapshot:** SHA-256 catches a corrupted download. It can't catch a publisher who replaces both the archive and its manifest.
- **ztreamer snapshot:** signed with an Ed25519 key built into `ztreamerd`, then sampled against your own node.
- **After setup:** your node follows the network itself and needs no remote RPC. That doesn't turn the imported history into an independent check from genesis.

[Full trust and validation boundary](docs/single-container.md#trust-and-validation-boundary)

## NU8 and updates

NU8 has been active on Mainnet since block **3,685,000** and on public Testnet since block **4,726,000**. The current runtime, Zakura 1.11.0 (database format 35), supports Mainnet through block **3,752,904**.

| Your node | Do this |
| --- | --- |
| Zakura 1.10.0 or 1.9.3 (format 35) | Run `zovereign update`. It updates in place on the same volume |
| Database format 32 | Follow the [NU8 upgrade guide](docs/testing/nu8.md) |

## Benchmarks

A fresh Mainnet setup from published snapshots, measured on **24 December 2026**:

| Metric | Result |
| --- | ---: |
| Empty disk to serving wallets (gRPC) | 53m 43s |
| Empty disk to Docker `healthy` | 53m 45s |
| Final size of `/data` | 288 GiB |
| Cold restart to serving wallets | 8.5 s |

This run used Zakura 1.10.0 and ztreamer v0.4.4 (commit `2685b61`) on a bare-metal Linux AMD64 server: Intel Xeon E-2286G, 31 GiB RAM, 1 TB NVMe, about 110 MiB/s download. Download speed accounts for most of the time, so your result will vary. [Phase breakdown](benchmarks/2026-12-24-mainnet-setup.md) · [All runs](benchmarks/README.md)

## Documentation

| Guide | Covers |
| --- | --- |
| [CLI reference](docs/cli.md) | Commands, updates, monitoring and repair |
| [Wallet guide](docs/wallet.md) | Local, remote and phone wallets |
| [Wallet server guide](docs/wallet-server.md) | Authenticated node RPC for zipherd and similar |
| [Runtime reference](docs/single-container.md) | Startup, recovery, configuration and trust |
| [Test on your own VM](docs/testing/test-cli-on-a-vm.md) | CLI checks and Mainnet acceptance |
| [Contributing](CONTRIBUTING.md) | Development, CI and releases |

[Project website](https://zcashlabs.github.io/zovereign/)
