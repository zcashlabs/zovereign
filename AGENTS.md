# Agent instructions

## Project

Zovereign provides a multi-platform Linux amd64/arm64 Docker image containing Zakura 1.10.0
(archive database major 35), ztreamer v0.4.4, and a Python bootstrap and
supervision process. It restores a published mainnet Zakura snapshot, then serves
ztreamer against the bundled node's private RPC (importing ztreamer's signed
mainnet snapshot on first run). Read README.md,
CONTRIBUTING.md, and docs/single-container.md first.

## Code map

- `crates/zovereign-core`: shared host management; never remove data volumes.
- `crates/zovereign-cli`: terminal commands and prompts; keep `--json` usable.
  `src/self_update.rs` compiles in `scripts/install-cli.sh`, so CLI self-update
  reuses the release signature checks. Keep the installer usable both ways.
- `docs/cli.md`: host CLI commands, platform limits and pending VM acceptance.
- `tests/test_cli_workflows.py`: fast workflows against a fake Docker boundary.
- `tests/test_cli_installer.py` and `tests/test_cli_self_update.py`: installer and
  self-update against a local release fixture in `tests/cli_test_support.py`.
  Self-update tests need `ZOVEREIGN_TEST_BINARY` set to a versioned release build.
- `tests/test_cli_docker.py` and `tests/docker_fixture/`: opt-in real Docker
  lifecycle tests; small HTTP fixtures, no Zcash data. Pin the selected context
  and remove only this test run's labelled resources, never deployment volumes.
- Keep public CLI/test commands independent of a Docker provider and user path.
  Discover/select a context, preserve its identity, and keep platform startup
  adapters separate from shared lifecycle operations. Both service formats must
  preserve the installer's Docker environment; test nondefault executable/config paths.

- `docker/stack.py`: snapshot selection, range download, checksum verification,
  staged extraction, privilege dropping, supervision, and health probes.
- `Dockerfile`: pinned Zakura/grpcurl images, checksum-pinned ztreamer
  source and Rust toolchain, and runtime dependencies.
- `.github/workflows/container-test.yml`: native amd64/arm64 build and test
  matrix; publication combines the exact tested images after both jobs pass.
- `.github/workflows/release.yml`: manual versioned release on main; reuses
  the full container pipeline, tags the image, and creates a GitHub Release.
- `compose.yaml` and `.env.example`: local user startup defaults.
- `tests/test_stack.py`: fixture and real-binary regressions; no mainnet download.
- `tests/accept_mainnet.py`: opt-in acceptance for an existing real deployment.
- `website/dist/`: buildless landing page, styles, JavaScript, and illustrations.
  Keep installation commands aligned with README.md, benchmark claims dated,
  and the snapshot trust boundary clear. Check JavaScript with
  `node --check website/dist/site.js`; serve it using website/README.md.
  `.github/workflows/website.yml` deploys it to GitHub Pages on changes to `main`.
- `scripts/` and `deploy/digitalocean/`: separate snapshot publisher tooling.
  Do not change that infrastructure incidentally while editing the combined image.

## Development and checks

Run Docker builds and tests on the Docker host designated by the user, including
a remote host when requested. Keep public instructions independent of any
particular VPS address, SSH access, or credentials.

```bash
docker compose config --quiet
docker build -t zovereign:test .
docker run --rm --entrypoint python3 \
  -e STACK_MODULE=/opt/zovereign/stack.py \
  --mount "type=bind,src=$(pwd)/tests,dst=/tests,readonly" \
  zovereign:test /tests/test_stack.py
```

Use a separate image tag for tests against a live Docker host. The fixture
command needs no production volume. Avoid downloading mainnet snapshots unless
the task requires integration validation. Do not claim a real restore passed
when only fixtures ran. CI builds, tests, and publishes on relevant main pushes.

## Runtime invariants

- Preserve persistent data. Never delete a deployment volume, run `down -v`,
  or prune volumes as ordinary cleanup. Keep unrelated work and user edits.
- Keep mainnet archive mode and RPC on `127.0.0.1:8232` inside the container.
  The only exception is opt-in wallet server mode (`ZOVEREIGN_WALLET_RPC=1`):
  the RPC then requires Zakura's cookie on every listener and client, and is
  published only on the host's loopback.
  gRPC binds host loopback by default; remote serving requires a tunnel or TLS.
- Lock each data volume. Do not let two live nodes open the same database.
- Pin manifest identity during resumable downloads; validate byte ranges and
  the complete SHA-256 before extraction. Preserve committed download progress.
- Reject incompatible network or database major. Reject
  unsafe tar paths, links, and special files. Install only validated staging
  directories and refuse to overwrite unrecognized existing data.
- Bootstrap and both daemons run as UID/GID 10001. Zakura consumes `ZAKURA_*`
  as native config: filter wrapper metadata from its child environment while
  retaining supported `ZAKURA_SECTION__KEY` settings and mandatory overrides.
- ztreamerd runs in remote-RPC mode against `127.0.0.1:8232`, stores its LMDB
  index under `/data/ztreamer-index` (leaving any legacy `/data/lightwalletd`
  directory untouched), and imports from `https://snapshot.ztreamer.sh/mainnet`
  on first startup when unsealed. Test the real binary when changing flags,
  logging, process ownership, or environment handling.
- Shut both daemons down gracefully; if either dies, stop its peer and exit so
  Docker can restart the stack. Keep process groups and PID 1 signal handling.
- Health must verify mainnet/archive RPC near the estimated tip and a real
  compact block through ztreamerd, not only open ports.

## Documentation and publication

Keep README's clean-checkout commands, Compose defaults, supported platform,
resource requirements, and config documentation aligned. Linux amd64 and arm64
have native CI builds and fixture/real-binary coverage. Mainnet verification on Linux
amd64 passed for Zakura 1.9.0 + ztreamer v0.2.0 (2026-12-03) and for Zakura 1.10.0 +
ztreamer v0.4.4 NU8 + private TLS (2026-12-18); do not imply ARM64 or Docker Desktop has passed full
acceptance. Keep automatic native architecture selection in public
commands and Compose; do not force amd64 by default.
Pin upstream versions and digests together. Document database compatibility
when upgrading. Never commit credentials, `.env`, node databases, downloaded
archives, Terraform state, or raw private deployment reports. Keep the Docker
context allowlist narrow. Public registry visibility requires verification;
do not advertise anonymous pulls before they work.

## Rust management code

Use the installed BeautifulRust `rust-best-practices` and `rust-review` skills
when available. Workspace lints enforce selected rules: no production unwraps,
explicit shared operation modes, documented errors and safe-code explanations.
Keep CLI presentation in the CLI crate and shared lifecycle operations reusable.
Run `cargo fmt --check`, `cargo clippy --workspace --all-targets --all-features --locked -- -D warnings`,
`cargo test --workspace --locked` and `cargo doc --workspace --no-deps --locked`.
