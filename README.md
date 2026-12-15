# Zovereign

<img src="assets/zovereign-logo.png" alt="Zovereign logo" width="396">

Run your own Zcash node and connect a wallet to it. Zovereign runs Zakura, the
node, and ztreamer, the service your wallet talks to, together in Docker.

**NU8:** This checkout pairs Zakura 1.10.0 with Ztreamer v0.4.4.
NU8 activates on Mainnet at block **3,685,000** and on public Testnet at block **4,726,000**.
Zakura 1.10.0 supports Mainnet through block **3,728,739**.
Zakura 1.9.x stopped at block 3,678,627, so update a 1.9.3 node now with `zovereign update`.
It keeps database format 35 and the same data volume.
Use the [NU8 test guide](docs/testing/nu8.md) to build and test locally.
Keep the original data volumes when migrating. A normal update refuses database format changes.

**New node?** Follow [the setup steps](#run-a-node-and-local-wallet). **Already healthy?** Choose where your wallet runs.

| Where is your wallet? | What to do |
| --- | --- |
| Same computer as the node | On the node host, run `zovereign connect --device local`. Use the printed address when setting up the standalone CLI or another wallet app. [Local wallet setup](docs/wallet.md#wallet-on-the-node-host) |
| Another Mac or Linux computer | Install the wallet on that computer, open an SSH tunnel to the node, then probe and sync from the wallet terminal. [Remote wallet setup](https://github.com/zcashlabs/zcash-wallet-cli/blob/main/docs/wallet.md#connect-to-a-node-on-another-computer) |
| Phone | Select your phone with `zovereign connect --device private` and verify the connection in the wallet app. [Private phone setup](docs/wallet.md#connect-a-phone-wallet) |

Use disposable wallets and test funds with the standalone terminal wallet. [Install the wallet CLI](https://github.com/zcashlabs/zcash-wallet-cli) · [Test sync, payments and recovery](https://github.com/zcashlabs/zcash-wallet-cli/blob/main/docs/testing/test-wallet.md)

<a id="quick-start"></a>
<a id="set-up-a-node-and-connect-your-wallet"></a>

## Run a node and local wallet

You can run the node on a Mac with Docker Desktop or a Linux host. The standalone wallet can run on the same computer or connect from another one. We used a bare-metal server because our test Mac lacked the required 700 GiB free on the Docker data volume. [Connect a wallet from another computer](https://github.com/zcashlabs/zcash-wallet-cli/blob/main/docs/wallet.md#connect-to-a-node-on-another-computer)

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

Look for **Ready**. Your node has served a recent Zcash block to a wallet client.

You can test the CLI locally with small Docker containers. On any supported
host that meets the requirements above, you can also verify mainnet sync and
data reuse after a restart. [Test the CLI and node](docs/testing/test-cli-on-a-vm.md)

### 4. Connect your wallet

Run `zovereign connect --device local` to verify and display the wallet endpoint. If `zcash-wallet-cli` is installed on this computer, Zovereign also saves the verified address for it. Install the [standalone wallet CLI](https://github.com/zcashlabs/zcash-wallet-cli) to create, sync or restore a wallet. The existing `zovereign wallet …` spelling forwards to that executable.

[Connect a wallet app on this computer](docs/wallet.md#wallet-on-the-node-host) · [Connect a phone privately](docs/wallet.md#connect-a-phone-wallet)

[Node commands](docs/cli.md#commands) · [Project website](https://zcashlabs.github.io/zovereign/) · [Contributing](CONTRIBUTING.md)
