# Benchmarks

Dated, sanitized benchmark runs for Zovereign setup, sync, and runtime performance. All historic reports, charts, and structured timings are preserved so speedups can be compared across releases.

## Recorded runs

| Date | Benchmark | Runtime | Platform | Headline result | Report |
| --- | --- | --- | --- | --- | --- |
| 2026-12-24 | Fresh Mainnet snapshot setup + restart acceptance (PRs #72–#85) | Zakura `1.10.0` (DB major 35) + Ztreamer `v0.4.4` | Bare-metal Linux `x86_64` (Xeon E-2286G 12T, 31 GiB RAM, 1 TB NVMe) | **53m 45s** to healthy (`-40.6%` vs baseline; `13m 34s` non-download work, `-72.2%`; `8.5s` cold restart; `288 GiB` on disk) | [2026-12-24-mainnet-setup.md](2026-12-24-mainnet-setup.md) |
| 2026-12-22 | Fresh Mainnet snapshot setup (PRs #72–#77) | Zakura `1.10.0` (DB major 35) + Ztreamer `v0.4.4` | Bare-metal Linux `x86_64` (Xeon E-2286G 12T, 31 GiB RAM, 1 TB NVMe) | **1h 06m 30s** to healthy (`-26.5%` vs baseline; `27m 05s` non-download work, `-44.5%`; `289 GiB` on disk) | [2026-12-22-mainnet-setup.md](2026-12-22-mainnet-setup.md) |
| 2026-12-21 | Fresh Mainnet snapshot setup (baseline) | Zakura `1.10.0` (DB major 35) + Ztreamer `v0.4.4` | Bare-metal Linux `x86_64` (Xeon E-2286G 12T, 31 GiB RAM, 1 TB NVMe) | **1h 30m 27s** to healthy (`1h 27m 56s` to gRPC serving; `288 GiB` on disk) | [2026-12-21-mainnet-setup.md](2026-12-21-mainnet-setup.md) |
| 2026-12-03 | Ztreamer vs. lightwalletd wallet-server layer | Zakura `1.9.0` (DB major 32) + Ztreamer `v0.2.0` | Bare-metal Linux `x86_64` (Xeon E-2286G 12T, 31 GiB RAM, 1 TB NVMe) | `12m 42s` Ztreamer import, `5.48x` spam-era scan throughput, `-61.4%` container RAM | [Chart](../docs/assets/ztreamer-benchmark-2026-12-03.png) · [Notes](../docs/single-container.md) |

## Mainnet setup progression

All Mainnet fresh-setup runs are tracked in [mainnet-setup-history.json](mainnet-setup-history.json) for longitudinal analysis.

![Mainnet setup benchmark progression (2026-12-21 vs 2026-12-22 vs 2026-12-24)](assets/mainnet-setup-progression.png)

| Date | Changes | Download | SHA-256 | Extract | Zakura boot | Ztreamer import | Health settle | Non-download | Total (healthy) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| [2026-12-21](2026-12-21-mainnet-setup.md) | Baseline (3 conn) | `41m 41s` | `16m 12s` | `15m 23s` | `0m 40s` | `14m 00s` | `2m 31s` | `48m 46s` | **1h 30m 27s** |
| [2026-12-22](2026-12-22-mainnet-setup.md) | Tier 1: PRs #72–#77 (8 conn, inline SHA-256, Rust tar, pre-stage, fast probes) | `39m 25s` | `3.4s` | `14m 10s` | `0m 42s` | `12m 05s` | `~3.8s` | `27m 05s` (`-44.5%`) | **1h 06m 30s** (`-26.5%`) |
| [2026-12-24](2026-12-24-mainnet-setup.md) | Tier 1 + 2: PRs #72–#85 (streamed tar extract, keep-alive pool, concurrent `ztreamerd` launch) | `40m 11s` | `1.5s` | `3.6s` | `0m 34s` | `12m 52s` | `2.8s` | `13m 34s` (`-72.2%`) | **53m 45s** (`-40.6%`) |

## Adding a new benchmark

1. Add a dated Markdown report in `benchmarks/YYYY-MM-DD-<topic>.md` and any chart images under `benchmarks/assets/` — keep all previous reports and assets intact.
2. Append a sanitized run entry to `benchmarks/mainnet-setup-history.json` (for Mainnet setup runs) so trend scripts and comparisons stay up to date.
3. Record the test date, commit/image digest, OS/architecture, CPU, RAM, storage type, runtime versions, and snapshot heights/sizes.
4. Keep reports sanitized — never include private server IP addresses, hostnames, SSH details, credentials, or raw private deployment logs.
5. Add a row to the tables above (and refresh `assets/mainnet-setup-progression.png` if relevant).
