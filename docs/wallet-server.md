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

## Connect a wallet server (for example, zipherd)

`zovereign connect --device server` prints the RPC endpoint, cookie volume, and a ready-to-paste `zipherd.toml` snippet (for Mainnet; on Testnet, add `--testnet` and use the printed volume name such as `zovereign-testnet-wallet-rpc`):

```toml
chain = "main"
node_rpc = "http://127.0.0.1:8232"
node_rpc_cookie = "/node/.cookie"
```

When running [zipherd](https://github.com/atmospherelabs-dev/zipher-server) (or another wallet server) in Docker on the node host, pass two flags so it can reach Zovereign's loopback RPC and rotated cookie:

- `--network host` — reaches `127.0.0.1:8232` and keeps the wallet server's own RPC on host loopback.
- `-v zovereign-wallet-rpc:/node:ro` — mounts the read-only cookie volume at `/node` (readable by group `65532` by default, or the `--group` you chose).

A binary installed directly on the host cannot read the cookie volume because Docker stores volumes in a root-only directory; run the wallet server in Docker or adjust `--group` for a containerised service. Follow [zipherd's documentation](https://github.com/atmospherelabs-dev/zipher-server) for building, initializing, running, and backing up zipherd itself.

Note: `zovereign connect --device server` omits `compact_blocks` from the printed snippet (and prints the compact-block address separately) because zipherd 0.3.0 crashes on startup when it is set. If your node serves TLS for a public hostname, leave `compact_blocks` unset regardless because that certificate does not match `127.0.0.1`. This mode was tested on Linux; Docker Desktop requires host networking enabled in its settings and has not been tested there.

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
