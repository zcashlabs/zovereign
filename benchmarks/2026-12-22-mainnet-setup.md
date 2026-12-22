# Fresh Mainnet Snapshot Setup Benchmark (2026-12-22)

End-to-end timing of a clean, from-scratch Mainnet bootstrap using published Zakura and Ztreamer snapshots on a freshly wiped host with an empty Docker data volume, measuring the impact of startup and bootstrap optimizations from PRs #72–#77.

![Fresh Mainnet snapshot setup timing breakdown (2026-12-22)](assets/mainnet-setup-2026-12-22.png)

## Environment

| Component | Value |
| --- | --- |
| Date | 2026-12-22 (UTC) |
| OS / Architecture | Ubuntu 24.04.5 LTS (`x86_64`) |
| CPU | Intel Xeon E-2286G (12 threads @ 4.00 GHz) |
| Memory | 31 GiB RAM |
| Storage | 1 TB NVMe SSD (`Micron_2200_MTFDHBA1T0TCK`) |
| Runtime | Zakura `1.10.0` (archive DB major `35`) + Ztreamer `v0.4.4` |
| Commit / Image digest | `3003992` (`sha256:bb363dbc780b4e97429eae705e59b5739181e0d7e8086383606a137c721e6348`) |
| Included optimizations | PR #72 (readiness/health polling), PR #73 (work-stealing `pwrite` downloader), PR #74 (inline SHA-256), PR #75 (`--download-workers` / Linux fast-path), PR #76 (native Rust tar helper), PR #77 (concurrent Ztreamer snapshot pre-staging) |
| Download concurrency | 8 parallel connections |

## Snapshots used

- **Zakura archive:** `zakura-mainnet-20261221T110718Z-3699950.tar.zst` (height `3,699,950`, `276,966,528,989` bytes / `257.95 GiB` compressed)
- **Ztreamer signed index:** `https://snapshot.ztreamer.sh/mainnet` (`422` epochs, `3,702` ranges covering blocks `0..3,701,999`, `18,325,878,759` bytes / `17.07 GiB`; pre-staged locally in background during Zakura extraction)
- **Total downloaded:** `275.0 GiB` (`295.3 GB`)
- **Final on-disk `/data` footprint:** `289 GiB` (compressed Zakura archive and pre-staged Ztreamer cache both removed automatically)

## Phase breakdown

| # | Phase | Start (UTC) | End (UTC) | Duration | Share | Throughput / notes |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Zakura snapshot download | `09:53:02` | `10:32:27` | **39m 25s** | 59.3% | `257.95 GiB` @ `111.7 MiB/s` avg (8 connections; 1 range retry) |
| 2 | SHA-256 checksum verification | `10:32:27` | `10:32:31` | **3.4s** | 0.1% | Inline incremental verification overlapped with download (PR #74) |
| 3 | Zstd archive extraction & install | `10:32:31` | `10:46:41` | **14m 10s** | 21.3% | Native Rust tar helper (PR #76); `17.07 GiB` Ztreamer snapshot pre-staged concurrently (PR #77) |
| 4 | Zakura startup & RPC ready | `10:46:41` | `10:47:23` | **0m 42s** | 1.1% | RPC ready in `8.1s`; reached tip `3,703,360` at `10:47:23` (`1m 08s` to gossip sync) |
| 5 | Ztreamer signed snapshot import | `10:47:23` | `10:59:28` | **12m 05s** | 18.2% | `17.07 GiB` from loopback cache @ `24.1 MiB/s` avg (`422` epochs / `3,702` ranges) |
| 6 | Ztreamer finalized-tip catch-up | `10:59:28` | `10:59:28` | **0.08s** | <0.1% | Indexed `3,702,000 → 3,703,282` (`1,283` blocks in `0.050s`); gRPC `SERVING` on `:9067` |
| 7 | Health check settle | `10:59:28` | `~10:59:32` | **~3.8s** | 0.1% | Internal ready & cache cleanup at `+1.2s`; first passing Docker `healthy` probe at `+3.8s` |
| — | **Total (to gRPC serving)** | `09:53:02` | `10:59:28` | **1h 06m 26s** | — | Wallet gRPC listening on `127.0.0.1:9067` |
| — | **Total (to Docker `healthy`)** | `09:53:02` | `~10:59:32` | **1h 06m 30s** | **100%** | `zovereign health` returns `ready: true` |

## Comparison vs. 2026-12-21 baseline

Measured on the exact same bare-metal host and Zakura/Ztreamer versions ([2026-12-21-mainnet-setup.md](2026-12-21-mainnet-setup.md)):

![Mainnet setup benchmark progression (2026-12-21 vs 2026-12-22)](assets/mainnet-setup-progression.png)

| Phase | 2026-12-21 | 2026-12-22 | Delta | Change |
| --- | --- | --- | --- | --- |
| Zakura snapshot download | `41m 41s` | `39m 25s` | `-2m 16s` | `-5.4%` |
| SHA-256 checksum verification | `16m 12s` | `3.4s` | `-16m 09s` | `-99.6%` |
| Zstd archive extraction & install | `15m 23s` | `14m 10s` | `-1m 13s` | `-7.9%` |
| Zakura startup & RPC ready | `0m 40s` | `0m 42s` | `+2s` | `+5.8%` |
| Ztreamer signed snapshot import | `14m 00s` | `12m 05s` | `-1m 55s` | `-13.7%` |
| Ztreamer finalized-tip catch-up | `0.12s` | `0.08s` | `-0.04s` | `-35.9%` |
| Health check settle | `2m 31s` | `~3.8s` | `-2m 27s` | `-97.5%` |
| **Non-download (local work + sync + health)** | **`48m 46s`** | **`27m 05s`** | **`-21m 41s`** | **`-44.5%`** |
| **Total (to gRPC serving)** | **`1h 27m 56s`** | **`1h 06m 26s`** | **`-21m 30s`** | **`-24.4%`** |
| **Total (to Docker `healthy`)** | **`1h 30m 27s`** | **`1h 06m 30s`** | **`-23m 57s`** | **`-26.5%`** |

## Notes

- Measured from Docker container start (`2026-12-22T09:53:01.9Z`) to the first passing Docker health probe (`~2026-12-22T10:59:31.9Z`, derived from the 15s steady-state probe cadence after internal readiness and `/data/bootstrap` cache cleanup completed at `10:59:29.3Z`). Excludes the initial Docker image pull.
- Non-download local work dropped by **44.5%** (`48m 46s → 27m 05s`), driven primarily by overlapping SHA-256 verification with range downloads (`-16m 09s`), faster health polling (`-2m 27s`), local pre-staging of Ztreamer's snapshot (`-1m 55s`), and native Rust tar extraction (`-1m 13s`).
- Network bandwidth is now the dominant factor (`59.3%` at `111.7 MiB/s`, saturating a ~1 Gbps link). Structured machine-readable data for trend analysis is recorded in [mainnet-setup-history.json](mainnet-setup-history.json).
