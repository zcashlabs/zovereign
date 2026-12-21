# Fresh Mainnet Snapshot Setup Benchmark (2026-12-21)

End-to-end timing of a clean, from-scratch Mainnet bootstrap using published Zakura and Ztreamer snapshots on a freshly wiped host with an empty Docker data volume.

![Fresh Mainnet snapshot setup timing breakdown (2026-12-21)](assets/mainnet-setup-2026-12-21.png)

## Environment

| Component | Value |
| --- | --- |
| Date | 2026-12-21 (UTC) |
| OS / Architecture | Ubuntu 24.04.5 LTS (`x86_64`) |
| CPU | Intel Xeon E-2286G (12 threads @ 4.00 GHz) |
| Memory | 31 GiB RAM |
| Storage | 1 TB NVMe SSD (`Micron_2200_MTFDHBA1T0TCK`) |
| Runtime | Zakura `1.10.0` (archive DB major `35`) + Ztreamer `v0.4.4` |
| Image digest | `sha256:0c3122f4e8dc44c3f62ef29f81e77a3b17cdfe8833de55883f32ff843c35e610` |
| Download concurrency | 3 parallel connections (default) |

## Snapshots used

- **Zakura archive:** `zakura-mainnet-20261220T130840Z-3696753.tar.zst` (height `3,696,753`, `276,943,560,172` bytes / `257.92 GiB` compressed)
- **Ztreamer signed index:** `https://snapshot.ztreamer.sh/mainnet` (`422` epochs, `3,698` ranges covering blocks `0..3,697,999`, `18,323,565,706` bytes / `17.07 GiB`)
- **Total downloaded:** `275.0 GiB` (`295.3 GB`)
- **Final on-disk `/data` footprint:** `288 GiB` (compressed Zakura archive removed automatically after extraction)

## Phase breakdown

| # | Phase | Start (UTC) | End (UTC) | Duration | Share | Throughput / notes |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Zakura snapshot download | `10:30:49` | `11:12:30` | **41m 41s** | 46.1% | `257.92 GiB` @ `105.6 MiB/s` avg (3 connections) |
| 2 | SHA-256 checksum verification | `11:12:30` | `11:28:42` | **16m 12s** | 17.9% | `271.9 MiB/s` avg |
| 3 | Zstd archive extraction & install | `11:28:42` | `11:44:05` | **15m 23s** | 17.0% | Compressed download deleted on completion |
| 4 | Zakura startup & RPC ready | `11:44:05` | `11:44:45` | **0m 40s** | 0.7% | Reached chain tip `3,700,039` at `11:45:14` (`1m 09s`, concurrent with step 5) |
| 5 | Ztreamer signed snapshot import | `11:44:45` | `11:58:44` | **14m 00s** | 15.5% | `17.07 GiB` @ `20.8 MiB/s` avg (`422` epochs / `3,698` ranges) |
| 6 | Ztreamer finalized-tip catch-up | `11:58:44` | `11:58:45` | **0.12s** | <0.1% | Indexed `3,697,999 → 3,699,971`; gRPC `SERVING` on `:9067` |
| 7 | Health check settle | `11:58:45` | `12:01:16` | **2m 31s** | 2.8% | First passing Docker `healthy` probe serving compact block `3,700,072` |
| — | **Total (to gRPC serving)** | `10:30:49` | `11:58:45` | **1h 27m 56s** | — | Wallet gRPC listening on `127.0.0.1:9067` |
| — | **Total (to Docker `healthy`)** | `10:30:49` | `12:01:16` | **1h 30m 27s** | **100%** | `zovereign health` returns `ready: true` |

## Notes

- Measured from Docker container start (`2026-12-21T10:30:49Z`) to the first passing health probe (`2026-12-21T12:01:16Z`). The initial Docker image pull (`ghcr.io/zcashlabs/zovereign:latest`, ~142 MB compressed) precedes container start and is not included.
- Network bandwidth is the largest factor (`46.1%` at `105.6 MiB/s`). Local SHA-256 verification and zstd extraction together took `31m 35s` on a single NVMe SSD.
- Subsequent restarts reuse `/data/zakura` and `/data/ztreamer-index` directly without re-downloading snapshots.
