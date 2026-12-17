# Run a wallet server

A wallet server is a wallet that runs as a background service and is controlled by other software through an API.
Exchanges, payment processors and mining pools use one to issue deposit addresses, report payments and send withdrawals.
[zipherd](https://github.com/atmospherelabs-dev/zipher-server) is one, with a Bitcoin Core-style JSON-RPC.

A light wallet only needs Zovereign's wallet service on port 9067.
A wallet server also needs the node's JSON-RPC, for transparent and post-quantum (Bonsai) funds, history and broadcasting.
Zovereign keeps that RPC private by default.
**Wallet server mode** opens it to programs on the node host, protected by a cookie.

## What wallet server mode changes

- Every node RPC call requires Zakura's cookie, including the node's own health checks.
- The RPC is published on the node host's loopback only: `127.0.0.1:8232`, or `127.0.0.1:18232` on Testnet.
- A copy of the cookie is kept in a Docker volume named after the container, for example `zovereign-wallet-rpc`, as the file `.cookie`.
- Only one group can read that copy: 65532 by default, the group of the zipherd Docker image.
- Zakura writes a new cookie each time the node starts, and the copy follows it.

The cookie grants the full node RPC, including administrative methods.
Give the cookie volume only to the wallet server.
For a wallet server on another machine, use an SSH tunnel rather than publishing the RPC.

## Turn it on

The node must be running and **Ready**.
On the node host, run:

```sh
zovereign connect --device server
```

Zovereign first checks that the node serves transparent address history, which wallet servers need.
It then restarts the node once with the new settings.
Use `--port` for another host port, and `--group` for another cookie group.

The change is kept like an update, so you can undo it.
When `zovereign health` reports **Ready**, keep it:

```sh
zovereign update --accept
```

To undo it instead, run `zovereign update --rollback`.

Run `zovereign connect --device server` again at any time to show the settings and recheck the address history.
`zovereign doctor` also shows both.

## Run zipherd with Docker

The steps below use the Mainnet defaults.
On Testnet, add `--testnet` to the `zovereign` commands and use the volume name the command prints, such as `zovereign-testnet-wallet-rpc`.

1. Build the zipherd image from its release.
   The `ghcr.io/atmospherelabs-dev/zipherd` image named in zipherd's README is not public yet, so build the same image from the release binary with zipherd's own Dockerfile.
   On an ARM64 host, use `aarch64` and `arm64` in place of `x86_64` and `amd64`.

   ```sh
   mkdir -p ~/zipherd-image/ctx/dist/amd64 && cd ~/zipherd-image
   base=https://github.com/atmospherelabs-dev/zipher-server
   curl -fsSLO "$base/releases/download/v0.3.0/zipherd-0.3.0-x86_64-linux-gnu.tar.gz"
   curl -fsSLO "$base/releases/download/v0.3.0/SHA256SUMS"
   grep ' zipherd-0.3.0-x86_64-linux-gnu.tar.gz$' SHA256SUMS | sha256sum -c -
   tar -xzf zipherd-0.3.0-x86_64-linux-gnu.tar.gz --strip-components=1 \
     -C ctx/dist/amd64 zipherd-0.3.0-x86_64-linux-gnu/zipherd
   curl -fsSL "$base/raw/v0.3.0/contrib/docker/Dockerfile" -o Dockerfile
   docker build -f Dockerfile -t zipherd:0.3.0 ctx
   ```

   Continue only if `sha256sum` prints `OK`.

2. Create zipherd's data folder, owned by the zipherd image's user:

   ```sh
   sudo install -d -m 0700 -o 65532 -g 65532 /srv/zipherd
   ```

3. Write `zipherd.toml` before creating the wallet, because `zipherd init` already asks the node for its height.
   Copy the lines that `zovereign connect --device server` prints, for example:

   ```toml
   chain = "main"
   node_rpc = "http://127.0.0.1:8232"
   node_rpc_cookie = "/node/.cookie"
   ```

   Save them as `/srv/zipherd/zipherd.toml`, then restrict the file:

   ```sh
   sudo chown 65532:65532 /srv/zipherd/zipherd.toml
   sudo chmod 600 /srv/zipherd/zipherd.toml
   ```

4. Create the wallet.
   It asks for a wallet passphrase and shows the 24-word recovery phrase once.

   ```sh
   docker run --rm -it --network host \
     -v /srv/zipherd:/data -v zovereign-wallet-rpc:/node:ro \
     zipherd:0.3.0 init
   ```

5. Start zipherd:

   ```sh
   docker run -d --name zipherd --restart unless-stopped --stop-timeout 120 --network host \
     -v /srv/zipherd:/data -v zovereign-wallet-rpc:/node:ro \
     zipherd:0.3.0
   docker logs -f zipherd
   ```

The cookie volume is mounted read-only at `/node`.
`--network host` lets zipherd reach the node on `127.0.0.1`, and keeps zipherd's own RPC on the host's loopback.
Follow [zipherd's documentation](https://github.com/atmospherelabs-dev/zipher-server) for its RPC, sending and backups.

A zipherd installed directly on the host cannot read the cookie, because Docker keeps volumes in a folder only root can open.
Run zipherd with Docker as shown.

zipherd's `compact_blocks` setting makes first syncs much faster, but zipherd 0.3.0 crashes at startup when it is set.
The command therefore leaves it out, and shows the address on its own line.
Add `compact_blocks = "ADDRESS"` once a zipherd release fixes this.
If your node serves TLS for a public hostname, leave it out regardless, because that certificate does not match `127.0.0.1`.

This setup was built and tested on Linux.
On Docker Desktop, host networking must be turned on in its settings, and the setup has not been tested there.

## Updates, rollbacks and restarts

`zovereign update` and `update --rollback` keep the port, the cookie volume and the group.
The same `zipherd.toml` keeps working without edits.
While the node restarts, the wallet server cannot reach the RPC.
zipherd reads the cookie again on every call, so it reconnects by itself once the node is back.
A rollback restores the previous container exactly, including whether wallet server mode was on.

## Turn it off

```sh
zovereign connect --device server --remove
zovereign update --accept
```

The node RPC becomes private again.
The cookie volume is kept; remove it with `docker volume rm` once no wallet server uses it.

## Test it

[`tests/accept_wallet_server.py`](../tests/accept_wallet_server.py) runs zipherd against an installation in wallet server mode.
It creates a throwaway wallet, waits for it to sync, gets an address and balances, and with `--restart` checks that zipherd recovers after a node restart.
The restart check confirms that the node's cookie changed, then waits for zipherd to scan two blocks past the node's height from before the restart, which takes a few minutes.
It uses the Docker context saved with the installation unless you pass `--context`.
It removes only the zipherd container and the work folder it created.
Run it on the node host as the user who manages the node, preferably against Testnet:

```sh
python3 tests/accept_wallet_server.py --testnet --restart \
  --image zipherd:0.3.0
```
