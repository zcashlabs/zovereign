# Test the NU8 candidate on a node host

Use a Linux host or a Mac with Docker Desktop.
Run the CLI on the Docker host.
These checks leave an existing Mainnet container running.

[Zakura 1.9.3](https://github.com/zakura-core/zakura/releases/tag/v1.9.3) supports Mainnet through **3,678,627**.
[Ztreamer v0.4.3-nu8](https://github.com/zcashlabs/ztreamer/releases/tag/v0.4.3-nu8) is a prerelease.
[ZIP 280](https://zips.z.cash/zip-0280) sets public Testnet activation at **4,726,000**, branch **42e13092**.
This candidate has no Mainnet NU8 activation.
Check the latest upstream release and live height before scheduling Mainnet downtime.
If the chain is at or beyond the support limit, keep the original data.
A release cutoff and a network activation are different events.

## 1. Build and run the offline checks

Start in the root of this checkout with Docker, Rust, Python 3, OpenSSL and jq available.
Use Bash.
Pin your intended Docker context.
On Linux, a tmux session keeps long builds attached after SSH drops.

```bash
export DOCKER_CONTEXT="$(docker context show)"
export ZOVEREIGN_DOCKER_CONTEXT="$DOCKER_CONTEXT"
docker info --format '{{.Architecture}} {{.NCPU}} CPUs {{.MemTotal}} bytes'
cargo test --locked --workspace
cargo build --locked --bin zovereign
export ZV="$PWD/target/debug/zovereign"
export IMAGE=zovereign:nu8-qa
docker build -t "$IMAGE" .
docker image inspect "$IMAGE" --format '{{range .Config.Env}}{{println .}}{{end}}' |
  grep -E '^(ZAKURA_VERSION|ZAKURA_DB_MAJOR|ZTREAMER_VERSION)='
```

Expect `1.9.3`, `35` and `v0.4.3-nu8`.
Stop at any unexpected failure.
Use the local image explicitly.
The candidate is excluded from stable promotion.

```bash
for suite in test_stack.py test_cli_progress.py; do
  docker run --rm -i --network none --entrypoint python3 \
    -e STACK_MODULE=/opt/zovereign/stack.py "$IMAGE" - -v < "tests/$suite" || break
done
python3 tests/test_cli_workflows.py -v
python3 tests/test_cli_connect.py -v
ZOVEREIGN_DOCKER_INTEGRATION=1 python3 tests/test_cli_docker.py -v
```

The first two suites check the supervisor and progress using small fixtures.
The CLI tests cover the runtime version contract, updates, TLS and access controls.
Install Caddy on Linux to include the real proxy test.
Review any skips.
