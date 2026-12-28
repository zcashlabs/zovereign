# Node runtime reference

`zovereign up` runs the Zakura archive node and ztreamer in one Docker container.
The current runtime pairs Zakura 1.11.0 (database format 35) with Ztreamer v0.4.5.
For first-time setup, follow the [node guide](../README.md#run-a-node-and-local-wallet) and the [wallet guide](wallet.md).
This reference explains what happens to your data during startup, recovery and upgrades.

The default `zovereign-data` volume holds the databases and download progress under `/data`.
Keep it when replacing a container.
One container can use the volume at a time.
Port `8233` accepts Zcash peers.
Wallet connections use `127.0.0.1:9067` on the host.
Node RPC stays inside the container, unless [wallet server mode](wallet-server.md) publishes it on the host's loopback with cookie authentication.

## Capacity and first startup

Use a Linux amd64 or arm64 host with SSD storage. Start with 4 CPU cores, 16 GiB RAM,
and a dedicated 1 TB data volume; workload and future chain growth can require
more. On Docker Desktop, these resources must be allocated to Docker's VM.
Use Linux containers and WSL 2 on Windows. Docker and Compose select the native
architecture automatically; Apple Silicon uses the ARM64 image without amd64
emulation. The images run the Linux services inside Docker's VM on macOS and
Windows, rather than building native services for those operating systems.

CI runs fixture and bundled-binary tests natively on both Linux architectures.
Full-Mainnet acceptance has run on Linux amd64; see the [test record](#trust-and-validation-boundary).
Full-Mainnet acceptance on ARM64 and Docker Desktop is pending.
The pinned Zakura image does not support other CPU architectures.

On 14 November 2026, the published Zakura archive was about 275 GB compressed.
Initial bootstrap downloads and extracts the Zakura archive first; during
extraction, the compressed archive and restored database coexist, and the
compressed archive is deleted after installation. While Zakura extracts and
starts up (whenever disk headroom above `DISK_RESERVE_GIB`
permits), the supervisor pre-stages Ztreamer's signed snapshot files from
`https://snapshot.ztreamer.sh/mainnet` into `/data/bootstrap/ztreamer-cache` and
launches `ztreamerd` against a read-through loopback HTTP cache as soon as
Zakura's archive RPC height covers the Ztreamer snapshot tip, overlapping
Ztreamer's local snapshot import with Zakura's remaining P2P catch-up.
`ztreamerd` populates its LMDB compact-block index in `/data/ztreamer-index`
with unchanged Ed25519 signature, BLAKE3 blob-digest, and local-RPC attestation
checks, and `/data/bootstrap/ztreamer-cache` is removed as soon as the stack is
ready. Allow substantial free space for extraction, RocksDB maintenance, LMDB
indexing, and chain growth.

The entrypoint keeps a 20 GiB free-space reserve by default. It checks available
space before downloading and before extracting the Zakura archive. These checks
do not reserve space against other processes using the same filesystem.

First startup can take hours depending on bandwidth, SSD throughput, and node
catch-up. It avoids rebuilding all historical state from network blocks, but
still downloads the snapshots and processes blocks after their tips.

## Startup sequence and recovery

The following snapshot steps apply to Mainnet. Public Testnet uses peer sync
and builds the wallet index locally. Use the separate Testnet profile in the
[NU8 test guide](testing/nu8.md).

1. Initialize `/data` and `/data/ztreamer-index`, acquire an exclusive volume
   lock, prepare the wallet server cookie folder when that mode is on, and drop to UID/GID `10001`. Bootstrap, Zakura, and `ztreamerd` run
   without root privileges. Any pre-existing `/data/lightwalletd` directory from
   an earlier image is preserved untouched on disk.
2. Fetch the Zakura manifest and select the mainnet **archive** with the highest
   chain height whose database major matches the image's supported major `35`.
   The publisher's `latest` entry can require a newer format; an older compatible
   archive is used instead. Fail before downloading if no compatible archive is
   listed. Check the selected entry's height, checksum, URL, and size before use.
3. Pin the selected manifest in `/data/bootstrap/zakura.json`. Download using
   128 MiB HTTP ranges (`64 MiB` across the final `2 GiB` tail, with mid-stream
   frontier and tail straggler hedging) over eight persistent keep-alive HTTP(S)
   worker connections by default, striping and failing over across all validated
   mirror URLs listed in the entry's `urls` field. Returned HTTP status codes,
   range offsets, and byte lengths are verified before writing directly into the
   `.part` archive. Completed byte intervals (including out-of-order ranges)
   persist across restarts so resuming continues that same snapshot without
   re-downloading finished ranges, even if the publisher's `latest` entry has
   changed (unless `ZOVEREIGN_DIRECT_STREAM=1` opts into single-write in-memory
   streaming without writing `.part` to disk).
4. Stream contiguous ordered download bytes simultaneously through incremental
   SHA-256 verification and `zstd` + the bundled `zovereign-extract` native
   helper into a quarantined staging directory (`/data/bootstrap/zakura.restore`),
   eliminating a separate post-download archive read pass. Accept only regular
   files and directories under `state/` (including >8 GiB PAX/GNU archive
   entries); reject traversal, links, and special files. Install `/data/zakura`
   only after the complete archive SHA-256, decompression, extraction, and
   mainnet database structure all pass verification.
5. Write provenance to `.bootstrap.json`, rename staging to `/data/zakura`,
   and remove the compressed archive.
6. Start Zakura in mainnet archive mode. Wait for a working RPC response whose
   height covers the pre-staged Ztreamer snapshot's `sealed_through` tip — or is
   actively advancing across polls at a rate projected to cover `sealed_through`
   within three minutes (well before `ztreamerd` reaches the tail epochs), or is
   within five blocks of its estimated network tip when not importing a
   pre-staged snapshot — allowing `ztreamerd`'s snapshot import to run
   concurrently with Zakura's remaining P2P catch-up.
7. Start `ztreamerd` in `--remote-rpc` mode against `http://127.0.0.1:8232` (with Zakura's cookie in wallet server mode),
   pointing at `/data/ztreamer-index`. On first startup (when the index is not
   yet initialized and replication uses an HTTP(S) snapshot URL rather than a
   `host:port` gRPC peer), `ztreamerd` reads pre-staged blobs from the local
   read-through loopback cache (using zero-copy Linux `sendfile` for cached blobs
   and streaming any uncached tail blobs transparently
   from `https://snapshot.ztreamer.sh/mainnet` or `ZTREAMER_REPLICATE_FROM`),
   verifies `latest.json` and the manifest `.sig` with its built-in Ed25519 key
   (or `ZTREAMER_SNAPSHOT_KEY`), verifies BLAKE3 digests on every range blob,
   attests and samples the imported state against your local Zakura RPC, seals
   the index, and catches up any remaining live blocks. When
   `ZOVEREIGN_DEFER_IMPORT_FSYNC=1` is set (or automatically on virtualized or
   network-attached storage whose median `fdatasync` latency is at least `20 ms`,
   disableable with `ZOVEREIGN_DEFER_IMPORT_FSYNC=0`), this initial unsealed
   import runs in a quarantined staging directory
   (`/data/ztreamer-index/.staging-import`) under `eatmydata ztreamerd --index-only`
   without opening `:9067`, then `fsync`s `data.mdb` and directory metadata,
   atomically promotes `/data/ztreamer-index/data.mdb`, and launches `ztreamerd`
   with normal synchronous LMDB durability before reporting `ready`. Once the health probe
   confirms Zakura is within five blocks of estimated tip and compact blocks are
   served near tip, the loopback cache shuts down and
   `/data/bootstrap/ztreamer-cache` is deleted. On restart `ztreamerd`
   checks the published manifest directly; if the sealed index already covers
   it, ztreamer skips the import and catches up from Zakura.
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
It checks that Zakura serves the selected network in archive mode and is close to its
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
| `DOWNLOAD_CHUNK_MIB` | `128` | Size of each retryable HTTP range for Zakura bootstrap. |
| `ZOVEREIGN_MAX_ACTIVE_RPCS` | `32` | Maximum concurrent HTTP/2 gRPC streams per connection (`ztreamerd --grpc-max-concurrent-streams`). Maximum 4096. |
| `ZOVEREIGN_MAX_BLOCK_SCANS` | `4` | Maximum concurrent `GetBlockRange` streams (`ztreamerd --max-concurrent-blockrange`). Must be at least 1 and strictly below `ZOVEREIGN_MAX_ACTIVE_RPCS`. |
| `DOWNLOAD_WORKERS` | `8` | Parallel range requests, from 1 to 16. Completed ranges (including out-of-order ranges) persist across restarts; only unfinished in-flight ranges retry. |
| `DISK_RESERVE_GIB` | `20` | Free space retained during Zakura bootstrap. |
| `ZOVEREIGN_SPARSE_RECLAIM` | unset | `1` progressively punches holes (`FALLOC_FL_PUNCH_HOLE`) in already-hashed-and-extracted `.part` blocks on Linux during streaming bootstrap to reduce peak disk usage on smaller volumes (interrupted downloads restart from byte 0 instead of resuming `.part`). |
| `ZOVEREIGN_DIRECT_STREAM` | unset | `1` streams parallel range chunks through a bounded `1 GiB` in-memory reorder window directly into `SHA-256` and `zstd -d \| zovereign-extract` without writing `zakura.tar.zst.part` to disk, cutting initial bootstrap disk writes and peak `/data` usage roughly in half on write-throughput-constrained storage (interrupted downloads restart from byte 0). |
| `ZOVEREIGN_DEFER_IMPORT_FSYNC` | `auto` | Stages first-time Mainnet Ztreamer snapshot imports in `/data/ztreamer-index/.staging-import` under `eatmydata ztreamerd --index-only`, then `fsync`s, atomically promotes `/data/ztreamer-index/data.mdb`, and starts `ztreamerd` with full synchronous LMDB durability before reporting `ready`. When unset or `auto`, activates automatically when median `fdatasync` latency on `/data` is `>= 20 ms` (e.g. cloud block storage or Docker Desktop `virtiofs`); set `1` to force on or `0` to force off. |
| `RPC_READY_TIMEOUT` | `86400` | Seconds allowed for Zakura RPC startup and catch-up. |
| `TLS_CERT`, `TLS_KEY` | unset | Paths to a readable PEM certificate and private key inside the container. Set both. |
| `ZOVEREIGN_WALLET_RPC` | unset | `1` turns on [wallet server mode](wallet-server.md): Zakura's RPC listens on all container interfaces with cookie authentication, and a copy of the cookie is kept in `/wallet-rpc`. Set by `zovereign connect --device server`. |
| `ZOVEREIGN_WALLET_RPC_GROUP` | `65532` | Group that can read the cookie copy in `/wallet-rpc`. |

The Dockerfile pins the upstream Zakura and grpcurl images by digest and compiles
`ztreamerd` from a checksum-verified source archive. The network, the RPC listener,
archive mode, and the database paths are set by the supervisor. The image's
version and database-major environment values describe its bundled binaries;
changing those values does not upgrade the binaries or convert data.

If using a bind mount instead of a named volume, its parent directories must
be traversable by UID `10001`. The initial root setup adjusts ownership of the
data root, bootstrap directory, and `/data/ztreamer-index` only; it does not
recursively change ownership of unrelated host files.

<a id="upgrading-to-the-format-32-archive"></a>

## Upgrading an existing archive

New installations require a format-35 Mainnet archive.
Installations on Zakura 1.10.0 (Ztreamer v0.4.4) or Zakura 1.9.3 (Ztreamer v0.4.3-nu8) also use format 35, so `zovereign update` replaces them in place on the same volume.
Older installations with Zakura 1.9.0 and Ztreamer v0.2.0 (format 32) use the [offline copy procedure](testing/nu8.md).
The original database, identity and index stay on their source volumes.
The copy includes a separately mounted Ztreamer index.
Switching to the candidate requires downtime.

A format-30 snapshot marker can describe a database already migrated to
format 32. Then `/data/zakura/state/v32/mainnet/version` reports `32.0.0`,
while `db_major: 30` in `/data/zakura/.bootstrap.json` still describes the
snapshot that seeded this installation. Zovereign checks the database version,
RocksDB identity, current manifest and transaction files independently. Keep
the original marker.
An actual format-30 database or a lightwalletd deployment needs a separate
upgrade procedure. Never point an older binary at a newer database.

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

The **Zakura 1.10.0 / format 35 + Ztreamer v0.4.4** runtime was
verified on a clean bare-metal Linux amd64 server on **17–18 December 2026**:

- Passed all Rust workspace tests, 39 tests in `tests/test_stack.py`,
  `tests/test_cli_progress.py`, `tests/test_cli_workflows.py`,
  `tests/test_cli_connect.py` (with real Caddy), `tests/test_cli_docker.py`,
  and `tests/test_migration_docker.py`.
- Restored the format-35 Mainnet archive, synced past NU8 activation
  (`3,685,000`), and served live compact blocks (`3,687,087+`) with matched
  consensus (`last supported block 3728739`, `PQ address lookup: yes`).
- Passed `ztreamerd` SIGTERM crash recovery with a single automatic restart
  reusing `/data/zakura` and `/data/ztreamer-index` without re-downloading.
- Verified `zovereign connect --device private` over Tailscale + Caddy with
  Vizor on iPhone, and confirmed `zovereign connect --remove` closed access
  immediately.

The most recent timed full-Mainnet acceptance breakdown (`tests/accept_mainnet.py --restart`)
ran on **24 December 2026** with **Zakura 1.10.0 (format 35) + Ztreamer v0.4.4**
(commit `2685b61`, image `sha256:fa0396d5d5fe...`) on a clean bare-metal Linux
amd64 server (Intel Xeon E-2286G, 12 CPU threads, 31 GiB RAM, 1 TB NVMe SSD,
`DOWNLOAD_WORKERS=8`):

- Downloaded, inline SHA-256 verified, and stream-extracted the
  `277,085,503,473`-byte (`258.06 GiB`) Zakura format-35 archive (height
  `3,709,687`) in **40 minutes 17 seconds** (`40m 11s` download at
  `109.6 MiB/s`, `1.5s` final SHA-256 tail check, `3.6s` extraction finalize).
- Started Zakura (RPC ready in `6.3s`), launched `ztreamerd` concurrently once
  Zakura reached `3,709,047 >= 3,708,999` (`34.3s` after Zakura start), and
  imported `ztreamerd`'s `18,331,581,432`-byte (`17.07 GiB`) Ed25519-signed
  mainnet snapshot (`423` epochs / `3,709` ranges through height `3,708,999`,
  pre-staged via local loopback cache and attested against local Zakura RPC) in
  **12 minutes 52 seconds** while Zakura completed its remaining `1m 16s` P2P
  sync to tip in parallel, producing a `17.83 GiB` (`19.14 GB`) LMDB index in
  `/data/ztreamer-index` (`288 GiB` total `/data` footprint).
- Indexed the remaining `2,230` blocks (`3,709,000 → 3,711,229`) from local
  Zakura in `0.14` seconds, reaching gRPC `SERVING` in **53 minutes 43 seconds**
  and Docker `healthy` in **53 minutes 45 seconds** (`RestartCount: 0`,
  matched `NU8` consensus `42e13092`, compact block `3,711,228` served).
- Passed `tests/accept_mainnet.py --restart` (`passed: true`,
  `restart_without_download: true`, `leftover_archives: []`), reusing
  `/data/zakura` and `/data/ztreamer-index` without re-downloading and returning
  to gRPC `SERVING` in **8.49 seconds** (Docker `healthy` in **10.46 seconds**).
- See [benchmarks/2026-12-24-mainnet-setup.md](../benchmarks/2026-12-24-mainnet-setup.md)
  for the full phase-by-phase breakdown and historical comparison against the
  21 December (`1h 30m 27s`) and 22 December (`1h 06m 30s`) runs. Prior
  3 December 2026 acceptance (`Zakura 1.9.0 + ztreamer v0.2.0`) also verified
  non-destructive reuse when a legacy `/data/lightwalletd` directory is present.

The current runtime (**Zakura 1.11.0 / format 35 + Ztreamer v0.4.5**) keeps the same database format and is checked with the same script; the [NU8 test guide](testing/nu8.md) covers updating and accepting an existing format-35 node.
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
