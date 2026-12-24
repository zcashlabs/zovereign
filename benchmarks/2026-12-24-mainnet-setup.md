# Fresh Mainnet Snapshot Setup Benchmark (2026-12-24)

End-to-end timing and full-Mainnet acceptance verification (`tests/accept_mainnet.py --restart`) of a clean, from-scratch Mainnet bootstrap using published Zakura and Ztreamer snapshots on a freshly wiped bare-metal host with an empty Docker data volume, measuring the combined impact of Tier 1 (PRs #72–#77) and Tier 2 (PRs #82–#85) startup optimizations.

![Fresh Mainnet snapshot setup timing breakdown (2026-12-24)](assets/mainnet-setup-2026-12-24.png)

## Environment

| Component | Value |
| --- | --- |
| Date | 2026-12-24 (UTC) |
| OS / Architecture | Ubuntu 22.04.5 LTS (`x86_64`) |
| CPU | Intel Xeon E-2286G (12 threads @ 4.00 GHz) |
| Memory | 31 GiB RAM |
| Storage | 1 TB NVMe SSD (`Micron_2200_MTFDHBA1T0TCK`) |
| Runtime | Zakura `1.10.0` (archive DB major `35`) + Ztreamer `v0.4.4` |
| Commit / Image digest | `2685b61` (`sha256:fa0396d5d5fe8285589ab3863d67c32a274d32f5e572b0f2953ee2c0bc190eea`) |
| Included optimizations | Tier 1: PR #72 (readiness/health polling), PR #73 (work-stealing `pwrite` downloader), PR #74 (inline SHA-256), PR #75 (`--download-workers` / Linux fast-path), PR #76 (native Rust tar helper), PR #77 (concurrent Ztreamer pre-staging); Tier 2: PR #82 (overlapped streaming tar extraction), PR #83 (persistent HTTP keep-alive range pool, `64 MiB` tail chunk splitting & mirror striping), PR #84 (concurrent `ztreamerd` launch during Zakura P2P catch-up), PR #85 (continuous background pre-staging & explicit `User-Agent` on read-through proxy) |
| Download concurrency | 8 persistent keep-alive HTTP(S) connections |

## Snapshots used

- **Zakura archive:** `zakura-mainnet-20261224T065151Z-3709687.tar.zst` (height `3,709,687`, `277,085,503,473` bytes / `258.06 GiB` compressed)
- **Ztreamer signed index:** `https://snapshot.ztreamer.sh/mainnet` (`423` epochs, `3,709` ranges covering blocks `0..3,708,999`, `18,331,581,432` bytes / `17.07 GiB`; `100%` pre-staged locally in background across tail download, Zakura boot, and `ztreamerd` import)
- **Total downloaded:** `275.1 GiB` (`295.4 GB`)
- **Peak `/data` footprint during streaming download + extraction:** `526.4 GiB` (`533.9 GiB` root filesystem peak)
- **Final on-disk `/data` footprint:** `288 GiB` (`270.32 GiB` `/data/zakura` + `17.83 GiB` `/data/ztreamer-index`; compressed Zakura archive and pre-staged Ztreamer cache both removed automatically, `leftover_archives: []`)

## Phase breakdown

| # | Phase | Start (UTC) | End (UTC) | Duration | Share | Throughput / notes |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Zakura snapshot download (+ streamed extract) | `16:38:45` | `17:18:56` | **40m 11s** | 74.8% | `258.06 GiB` @ `109.6 MiB/s` avg (8 keep-alive connections); `zstd` + `zovereign-extract` streamed concurrently (PR #82/#83) |
| 2 | SHA-256 checksum verification | `17:18:56` | `17:18:58` | **1.5s** | <0.1% | Inline incremental verification overlapped with download (PR #74) |
| 3 | Streamed zstd extract & install finalize | `17:18:58` | `17:19:01` | **3.6s** | 0.1% | Final tail pipe flush, DB validation, atomic rename, `.part` unlink (PR #82) |
| 4 | Zakura startup & early `ztreamerd` handoff | `17:19:01` | `17:19:36` | **0m 34s** | 1.1% | RPC ready in `6.3s` (`3,708,687`); synced to `3,709,047 >= 3,708,999` and launched `ztreamerd` early while P2P catch-up continued (PR #84) |
| 5 | Ztreamer signed snapshot import | `17:19:36` | `17:32:27` | **12m 52s** | 23.9% | `17.07 GiB` (`423` epochs / `3,709` ranges) @ `22.7 MiB/s` via loopback cache; overlapped remaining `1m 16s` of Zakura P2P sync to `3,711,203` (PR #77/#84/#85) |
| 6 | Ztreamer finalized-tip catch-up | `17:32:27` | `17:32:27` | **0.14s** | <0.1% | Indexed `3,709,000 → 3,711,229` (`2,230` blocks); gRPC `SERVING` on `:9067` |
| 7 | Health check settle | `17:32:27` | `17:32:30` | **2.8s** | 0.1% | First passing Docker `healthy` probe serving compact block `3,711,228` (`RestartCount: 0`) |
| — | **Total (to gRPC serving)** | `16:38:45` | `17:32:27` | **53m 43s** | — | Wallet gRPC listening on `127.0.0.1:9067` |
| — | **Total (to Docker `healthy`)** | `16:38:45` | `17:32:30` | **53m 45s** | **100%** | `zovereign health` returns `ready: true` (`consensus.state == "matched"`, `NU8`) |

## Cold-restart & Mainnet acceptance verification

Immediately after reaching `healthy`, `python3 tests/accept_mainnet.py --container zovereign --restart` verified database format `35.0.0`, matched NU8 consensus (`branch: 42e13092`, `last_supported_block: 3,728,739`, `pq_transparent: true`), clean `/data/bootstrap` artifact removal, and non-destructive cold restart reuse:

- **Restart count during initial bootstrap:** `0`
- **Cold restart to gRPC `SERVING`:** **`8.49s`** (`17:32:43.41Z → 17:32:51.90Z`; Zakura reused `/data/zakura`, Ztreamer confirmed sealed index `3,710,999 >= 3,708,999` and skipped snapshot import)
- **Cold restart to Docker `healthy`:** **`10.46s`** (`17:32:43.41Z → 17:32:53.87Z`, serving compact block `3,711,229`, `passed: true`, `restart_without_download: true`)

## Progression across all three runs (2026-12-21 → 2026-12-22 → 2026-12-24)

All three runs were measured on identical bare-metal hardware (`Intel Xeon E-2286G 12T`, `31 GiB RAM`, `1 TB Micron 2200 NVMe SSD`) running Zakura `1.10.0` (DB major `35`) + Ztreamer `v0.4.4`:

![Mainnet setup benchmark progression (2026-12-21 vs 2026-12-22 vs 2026-12-24)](assets/mainnet-setup-progression.png)

| Phase | 2026-12-21 (Baseline) | 2026-12-22 (Tier 1) | 2026-12-24 (Tier 1 + 2) | Delta vs Baseline | Change vs Baseline |
| --- | --- | --- | --- | --- | --- |
| Zakura snapshot download | `41m 41s` | `39m 25s` | `40m 11s` | `-1m 30s` | `-3.6%` |
| SHA-256 checksum verification | `16m 12s` | `3.4s` | `1.5s` | `-16m 11s` | `-99.8%` |
| Zstd archive extraction & install | `15m 23s` | `14m 10s` | `3.6s` | `-15m 19s` | `-99.6%` |
| Zakura startup & handoff | `0m 40s` | `0m 42s` | `0m 34s` | `-6s` | `-14.2%` |
| Ztreamer signed snapshot import | `14m 00s` | `12m 05s` | `12m 52s` | `-1m 08s` | `-8.1%` |
| Ztreamer finalized-tip catch-up | `0.12s` | `0.08s` | `0.14s` | `+0.02s` | — |
| Health check settle | `2m 31s` | `~3.8s` | `2.8s` | `-2m 28s` | `-98.2%` |
| **Non-download (local work + sync + health)** | **`48m 46s`** | **`27m 05s`** | **`13m 34s`** | **`-35m 12s`** | **`-72.2%`** |
| **Total (to gRPC serving)** | **`1h 27m 56s`** | **`1h 06m 26s`** | **`53m 43s`** | **`-34m 13s`** | **`-38.9%`** |
| **Total (to Docker `healthy`)** | **`1h 30m 27s`** | **`1h 06m 30s`** | **`53m 45s`** | **`-36m 42s`** | **`-40.6%`** |

## Notes

- Measured from Docker container start (`2026-12-24T16:38:44.80Z`) to the first passing Docker health probe (`2026-12-24T17:32:30.29Z`). Excludes the initial Docker image pull.
- Compared to the 2026-12-22 Tier 1 run (`1h 06m 30s`), Tier 2 cut non-download post-archive time in half again (`27m 05s → 13m 34s`, **`-49.9%`**) and shaved an additional **`12m 44s` (`-19.2%`)** off total wall-clock setup by streaming `zstd` + `zovereign-extract` directly alongside range downloads (`14m 10s → 3.6s`) and launching `ztreamerd` concurrently with Zakura's remaining `1m 16s` P2P catch-up once local node height covered `sealed_through` (`3,708,999`).
- Network bandwidth now accounts for **`74.8%`** of end-to-end setup time on a ~1 Gbps link (`109.6 MiB/s`), with almost all remaining non-download time spent inside `ztreamerd`'s local Ed25519/BLAKE3/Merkle verification, JSON-RPC attestation sampling, and LMDB indexing (`12m 52s`). Structured machine-readable data is recorded in [mainnet-setup-history.json](mainnet-setup-history.json).
