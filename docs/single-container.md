# Node runtime reference

`zovereign up` runs the Zakura archive node and ztreamer in one Docker
container. For first-time setup, follow the [node guide](../README.md#run-a-node-and-local-wallet)
and the [wallet guide](wallet.md). This reference explains what happens to your
data during startup, recovery and upgrades.

The default `zovereign-data` volume holds the databases and download progress
under `/data`. Keep it when replacing a container. One container can use the
volume at a time. Port `8233` accepts Zcash peers. Wallet connections use
`127.0.0.1:9067` on the host, and node RPC stays inside the container.

## Capacity and first startup

Use a Linux amd64 or arm64 host with SSD storage. Start with 4 CPU cores, 16 GiB RAM,
and a dedicated 1 TB data volume; workload and future chain growth can require
more. On Docker Desktop, these resources must be allocated to Docker's VM.
Use Linux containers and WSL 2 on Windows. Docker and Compose select the native
architecture automatically; Apple Silicon uses the ARM64 image without amd64
emulation. The images run the Linux services inside Docker's VM on macOS and
Windows, rather than building native services for those operating systems.

CI runs fixture and bundled-binary tests natively on both Linux architectures.
Zakura 1.9.0 + ztreamer v0.2.0 passed full-mainnet acceptance on Linux amd64 on
3 December 2026. Full-mainnet acceptance on ARM64 and Docker Desktop is pending.
The pinned Zakura image does not support other CPU architectures.

On 14 November 2026, the published Zakura archive was about 275 GB compressed.
Initial bootstrap downloads and extracts the Zakura archive first; during
extraction, the compressed archive and restored database coexist, and the
compressed archive is deleted after installation. Once Zakura is ready,
`ztreamerd` populates its LMDB compact-block index in `/data/ztreamer-index` by
importing its signed mainnet snapshot from `https://snapshot.ztreamer.sh/mainnet`
(or indexing directly from local Zakura if replication is disabled). Allow
substantial free space for extraction, RocksDB maintenance, LMDB indexing, and
chain growth.

The entrypoint keeps a 20 GiB free-space reserve by default. It checks available
space before downloading and before extracting the Zakura archive. These checks
do not reserve space against other processes using the same filesystem.

First startup can take hours depending on bandwidth, SSD throughput, and node
catch-up. It avoids rebuilding all historical state from network blocks, but
still downloads the snapshots and processes blocks after their tips.

## Startup sequence and recovery

1. Initialize `/data` and `/data/ztreamer-index`, acquire an exclusive volume
   lock, and drop to UID/GID `10001`. Bootstrap, Zakura, and `ztreamerd` run
   without root privileges. Any pre-existing `/data/lightwalletd` directory from
   an earlier image is preserved untouched on disk.
2. Fetch the Zakura manifest and select the mainnet **archive** with the highest
   chain height whose database major matches the image's supported major `32`.
   The publisher's `latest` entry can require a newer format; an older compatible
   archive is used instead. Fail before downloading if no compatible archive is
   listed. Check the selected entry's height, checksum, URL, and size before use.
3. Pin the selected manifest in `/data/bootstrap/zakura.json`. Download using
   256 MiB HTTP ranges with three parallel connections and retries, checking
   returned range offsets and sizes. Ranges commit to the archive in order.
   Completed bytes persist in a `.part` file. Restarting continues that same
   snapshot, even if the publisher's `latest` entry has changed.
4. Verify the entire compressed archive's SHA-256, then extract into a staging
   directory. Accept only regular files and directories under `state/`; reject
   traversal, links, and special files. Require the expected mainnet database.
5. Write provenance to `.bootstrap.json`, rename staging to `/data/zakura`,
   and remove the compressed archive.
6. Start Zakura in mainnet archive mode. Wait for a working RPC response whose
   height is within five blocks of its estimated network tip.
7. Start `ztreamerd` in `--remote-rpc` mode against `http://127.0.0.1:8232`,
   pointing at `/data/ztreamer-index`. On first startup (when the index is not
   yet sealed), `ztreamerd` downloads and verifies chunks from
   `https://snapshot.ztreamer.sh/mainnet` using its built-in Ed25519 key,
   attests and samples the imported state against your local Zakura RPC, seals
   the index, and catches up any remaining live blocks. On restart it checks the
   published manifest. If the sealed index already covers it, ztreamer skips
   the import and catches up from Zakura.
8. Keep both processes supervised. If either exits, stop its peer and exit with
   an error so Docker's restart policy can restart the complete stack.

An existing completed Zakura bootstrap is reused without contacting the Zakura
snapshot publisher. Keep `/data/ztreamer-index` on the persistent volume so
ztreamer can reopen its sealed ranges. Changing a manifest URL does not
replace an installed database. The entrypoint refuses to overwrite a nonempty
Zakura database directory without its bootstrap marker. Use a separate volume
for independent deployments or tests.

Interrupted Zakura downloads resume. Interrupted extraction is retried from the
retained verified archive. A checksum mismatch discards the corrupt archive.
An extraction error removes only the staging directory. Interrupted `ztreamerd`
snapshot imports also resume on restart. Existing installed databases are
preserved. If a pinned Zakura archive has expired on the publisher, stop the
container and clear only `/data/bootstrap/zakura.*` to select a fresh archive;
preserve installed databases.

For a CLI-managed node, use `zovereign stop` for graceful shutdown. Both services receive
SIGTERM, allowing their databases to flush. An external SIGKILL or power loss
cannot guarantee graceful flushing; the next startup relies on the databases'
normal recovery.

## Logs and application health

Use `zovereign logs --tail 50` for recent startup messages and `zovereign health`
to check whether the wallet can read a recent compact block.

Docker health remains `starting` during the initial bootstrap, with a 24-hour
start period. The probe can report `healthy` earlier as soon as it succeeds.
It checks that Zakura serves mainnet in archive mode and is close to its
estimated tip, calls `ztreamerd`'s `GetLightdInfo`, and requests an actual
compact block one block behind the node tip with `GetBlock`. An open TCP port
alone is insufficient. Docker's standalone restart policy responds to process
exit, not to an `unhealthy` status.

## Configuration

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `DATA_DIR` | `/data` | Root of the persistent volume; mount your volume at the same path if changed. |
| `ZAKURA_SNAPSHOT_MANIFEST` | `https://zakura.valargroup.dev/mainnet/snapshots.json` | Zakura snapshot catalog. |
| `ZTREAMER_REPLICATE_FROM` | `https://snapshot.ztreamer.sh/mainnet` | Signed ztreamer snapshot URL for initial LMDB import. An empty value selects the published mainnet snapshot. |
| `ZTREAMER_SNAPSHOT_KEY` | unset | Optional hex-encoded Ed25519 public key overriding ztreamer's built-in mainnet snapshot key. |
| `ZTREAMER_INDEX_MAP_SIZE` | unset | Optional positive integer LMDB map size in bytes passed to `ztreamerd --index-map-size`. |
| `DOWNLOAD_CHUNK_MIB` | `256` | Size of each retryable HTTP range for Zakura bootstrap. |
| `ZOVEREIGN_MAX_ACTIVE_RPCS` | `32` | Maximum concurrent HTTP/2 gRPC streams per connection (`ztreamerd --grpc-max-concurrent-streams`). Maximum 4096. |
| `ZOVEREIGN_MAX_BLOCK_SCANS` | `4` | Maximum concurrent `GetBlockRange` streams (`ztreamerd --max-concurrent-blockrange`). Must be at least 1 and strictly below `ZOVEREIGN_MAX_ACTIVE_RPCS`. |
| `DOWNLOAD_WORKERS` | `3` | Parallel range requests, from 1 to 8. Completed ranges commit in order; uncommitted ranges are discarded on shutdown. |
| `DISK_RESERVE_GIB` | `20` | Free space retained during Zakura bootstrap. |
| `RPC_READY_TIMEOUT` | `86400` | Seconds allowed for Zakura RPC startup and catch-up. |
| `TLS_CERT`, `TLS_KEY` | unset | Paths to a readable PEM certificate and private key inside the container. Set both. |

The Dockerfile pins the upstream Zakura and grpcurl images by digest and compiles
`ztreamerd` from a checksum-verified source archive. Mainnet, loopback RPC,
archive mode, and the database paths are set by the supervisor. The image's
version and database-major environment values describe its bundled binaries;
changing those values does not upgrade the binaries or convert data.

If using a bind mount instead of a named volume, its parent directories must
be traversable by UID `10001`. The initial root setup adjusts ownership of the
data root, bootstrap directory, and `/data/ztreamer-index` only; it does not
recursively change ownership of unrelated host files.

<a id="upgrading-to-the-format-32-archive"></a>

## Upgrading to Zakura 1.9.0 and ztreamer v0.2.0

Zakura 1.9.0 supports mainnet through block **3,660,343**. Its format-32
database stores finalized transaction bodies in `static_files` alongside
RocksDB. Older Zakura binaries cannot reopen upgraded data. A previous
container alone cannot restore the old database. [Upstream release notes](https://github.com/zakura-core/zakura/releases/tag/v1.9.0)

**Upgrading from lightwalletd on a format-32 volume.** When reusing an existing
format-32 volume, `/data/zakura` is kept in place with no Zakura re-download,
`ztreamerd` initializes `/data/ztreamer-index` on first startup, and any
previous `/data/lightwalletd` directory is left untouched on disk. Once the
ztreamer stack is healthy and verified, operators can reclaim that space
manually if desired.

**Existing format-30 volume.** Zakura 1.9.0 can reuse the 1.8.7 mainnet archive on the
same filesystem. It discovers the older state directory, applies the supported
format changes from 30 through 31 to 32, and catches up from the persisted
chain state. It can skip the intermediate binary. Upstream recommends allowing about
11 GB of free space for the transaction-body move on a mainnet archive. Allow headroom for chain growth and RocksDB compaction. A recoverable
backup of the stopped state or a consistent filesystem snapshot needs its own
space. [Upstream cache reuse](https://github.com/zakura-core/zakura/blob/v1.9.0/crates/zakura-state/src/service/finalized_state/disk_db.rs#L1664-L1680)

After a native migration, `/data/zakura/state/v32/mainnet/version` reports
`32.0.0`. The `db_major: 30` in `/data/zakura/.bootstrap.json` still describes
the snapshot that seeded this installation.

**Current CLI limit.** Zovereign refuses cross-format image replacements.
Its bootstrap checks the original snapshot marker before it starts Zakura,
and that marker still records the format-30 download. Keep the original
marker as provenance. An in-place Zovereign upgrade needs an explicit
migration workflow before the existing volume can use this route.

**Fresh volume.** To test the currently supported fresh restore, use an empty
volume with 700 GiB free and keep the old volume intact. The following steps
apply to that option.

1. Record the old container, volume, port bindings and CLI config directory.
   Back up the entire old data volume with the node stopped or take a consistent
   filesystem snapshot. Keep independent copies of static files in any backup
   of a format-32 installation.
2. Use the matching 1.9.0 + ztreamer v0.2.0 CLI and runtime image. Run `setup`
   with a separate `ZOVEREIGN_CONFIG_DIR`, container and volume name. Choose
   unused wallet and P2P ports if the old installation is still running.
3. Wait for `status` to report ready, then run `health` and
   `python3 tests/accept_mainnet.py --container NEW_CONTAINER --restart`
   against the new installation. Switch clients after these checks pass.

The original volume remains usable by 1.8.7 only within its supported mainnet
window, through block 3,643,309.

## Serving remote clients with TLS

To connect a phone, follow the [private wallet connection guide](wallet.md#connect-a-phone-wallet).
For deployments that manage their own TLS, mount the certificate and key read-only
and set `TLS_CERT` and `TLS_KEY` to their paths inside the container. UID `10001`
needs read access. The operator handles certificate renewal. The internal health
probe connects over loopback. Wallets must verify the server certificate against its hostname.

## Trust and validation boundary

The snapshots provide historical node state and compact-block data. You still
trust the Zakura snapshot publisher for imported chain history: SHA-256 catches
corruption, not a publisher that replaces both archive and manifest. The
ztreamer snapshot is additionally signed with an Ed25519 key baked into
`ztreamerd` and attested/sampled against your local Zakura RPC before sealing. Running your own node subsequently removes
the need for a remote RPC backend, but does not turn imported Zakura snapshot
history into a from-genesis independent verification.

On 3 December 2026, Zakura 1.9.0 + ztreamer v0.2.0 was built and verified on a
clean Linux amd64 server (12 CPU threads, 31 GiB RAM, NVMe SSD) with
`DOWNLOAD_WORKERS=8`. All 26 tests in `tests/test_stack.py` (including real
`zakurad` and `ztreamerd` binary checks), 6 tests in `tests/test_cli_progress.py`,
and 11 real-Docker CLI tests in `tests/test_cli_docker.py` passed. The full
mainnet acceptance run (`tests/accept_mainnet.py --restart`) recorded:

- Downloaded, SHA-256 verified, and extracted the 275,969,288,805-byte Zakura
  1.9.0 format-32 archive (height 3,636,601) in ~58 minutes and synced to the
  live tip (`Nu7`).
- Imported `ztreamerd`'s 18,215,559,806-byte Ed25519-signed mainnet snapshot
  (409 epochs / 3,568 ranges through height 3,567,999, attested against local
  Zakura RPC) in 12 minutes 39 seconds, resulting in a 19.22 GB LMDB index in
  `/data/ztreamer-index`.
- Caught up the remaining 69,982 blocks (1.30 GB) from local Zakura in 3.49
  seconds, reaching `SERVING` and Docker `healthy` at height 3,638,081.
- Passed `tests/accept_mainnet.py --restart` (`passed: true`,
  `restart_without_download: true`), reusing `/data/zakura` and
  `/data/ztreamer-index` and returning
  to gRPC serving in 13.14 seconds (Docker `healthy` in 18.27 seconds).
- Verified non-destructive reuse when a pre-existing `/data/lightwalletd`
  directory is present on the same volume.

Full-mainnet acceptance on ARM64 and Docker Desktop remains pending.

For the commands and pass criteria, see [mainnet acceptance on a test host](testing/test-cli-on-a-vm.md#b-test-a-real-mainnet-node).

## Run the published image directly

```bash
docker run -d \
  --name zovereign --restart unless-stopped --stop-timeout 120 \
  --log-driver json-file --log-opt max-size=20m --log-opt max-file=3 \
  --mount type=volume,src=zovereign-data,dst=/data \
  -p 8233:8233 -p 127.0.0.1:9067:9067 \
  ghcr.io/zcashlabs/zovereign:latest
```

Docker pulls the image on first use. For release tags and the weekly build
schedule, see [image publication](../CONTRIBUTING.md#continuous-integration-and-image-publication).

If you already run this container, `zovereign adopt --container zovereign` lets
the CLI manage it using its existing volume. See [compatible updates and rollback](cli.md#update-contract-and-recovery).
