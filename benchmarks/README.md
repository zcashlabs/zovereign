# Benchmarks

Dated, sanitized benchmark runs for Zovereign setup, sync, and runtime performance.

## Recorded runs

| Date | Benchmark | Runtime | Platform | Headline result | Report |
| --- | --- | --- | --- | --- | --- |
| 2026-12-21 | Fresh Mainnet snapshot setup | Zakura `1.10.0` (DB major 35) + Ztreamer `v0.4.4` | Bare-metal Linux `x86_64` (Xeon E-2286G 12T, 31 GiB RAM, 1 TB NVMe) | **1h 30m 27s** to healthy (`1h 27m 56s` to gRPC serving; `288 GiB` on disk) | [2026-12-21-mainnet-setup.md](2026-12-21-mainnet-setup.md) |
| 2026-12-03 | Ztreamer vs. lightwalletd wallet-server layer | Zakura `1.9.0` (DB major 32) + Ztreamer `v0.2.0` | Bare-metal Linux `x86_64` (Xeon E-2286G 12T, 31 GiB RAM, 1 TB NVMe) | `12m 42s` Ztreamer import, `5.48x` spam-era scan throughput, `-61.4%` container RAM | [Chart](../docs/assets/ztreamer-benchmark-2026-12-03.png) · [Notes](../docs/single-container.md) |

## Adding a new benchmark

1. Add a dated Markdown report in `benchmarks/YYYY-MM-DD-<topic>.md` and any chart images under `benchmarks/assets/`.
2. Record the test date, OS/architecture, CPU, RAM, storage type, runtime versions, and snapshot heights/sizes.
3. Keep reports sanitized — never include private server IP addresses, hostnames, SSH details, credentials, or raw private deployment logs.
4. Add a row to the table above.
