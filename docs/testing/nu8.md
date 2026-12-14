# Test the NU8 candidate on a node host

Use a Linux host or a Mac with Docker Desktop.
Run the CLI on the Docker host.
The first two sections leave an existing Mainnet container running.
Later sections migrate a separate copy of its data.

[Zakura 1.9.3](https://github.com/zakura-core/zakura/releases/tag/v1.9.3) supports Mainnet through **3,678,627**.
[Ztreamer v0.4.3-nu8](https://github.com/zcashlabs/ztreamer/releases/tag/v0.4.3-nu8) is a prerelease.
[ZIP 280](https://zips.z.cash/zip-0280) sets public Testnet activation at **4,726,000**, branch **42e13092**.
This candidate has no Mainnet NU8 activation.
Check the latest upstream release and live height before scheduling Mainnet downtime.
If the chain is at or beyond the support limit, keep the original data and stop before migrating.
A release cutoff and a network activation are different events.

## 1. Build and run the offline checks

Start in the root of this checkout with Docker, Rust, Python 3, OpenSSL and jq available.
Use Bash.
Pin your intended Docker context.
On Linux, a tmux session keeps long builds and copies attached after SSH drops.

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
ZOVEREIGN_MIGRATION_IMAGE="$IMAGE" python3 tests/test_migration_docker.py -v
```

The first two suites check the supervisor and progress using small fixtures.
The CLI tests cover cancellation, insufficient space, interrupted copy, support warnings, TLS and access controls.
Install Caddy on Linux to include the real proxy test.
Review any skips.
The last test uses disposable Docker volumes and a stopped, simulated old installation.
It verifies nested index copying and rollback.
Only the live Mainnet test proves native conversion.

## 2. Inspect an existing Mainnet installation

Find the profile that names the running combined container.
Use its existing configuration directory for all management commands.
Avoid operating two profiles for the same installation.

```bash
docker ps -a --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
find "${XDG_CONFIG_HOME:-$HOME/.config}" -name installation.json -type f \
  -exec jq -r '[input_filename,.context,.container,.volume] | @tsv' {} \;
read -r -p 'Mainnet configuration directory: ' MAIN_PROFILE
MAIN=$(jq -er .container "$MAIN_PROFILE/installation.json")
zv() { "$ZV" --context "$DOCKER_CONTEXT" --config-dir "$MAIN_PROFILE" "$@"; }
docker inspect "$MAIN" --format '{{json .Mounts}}' | jq .
zv
zv status
zv --json status | jq .readiness
zv health
zv doctor
zv update --check --local-image --image "$IMAGE"
```

For an unmanaged **combined** 1.9.0 / 32 / v0.2.0 container, use `zv adopt --container NAME` with a new profile first.
A separate lightwalletd node or a raw format-30 database is outside this procedure.

The 1.9.0 support limit is 3,660,343.
An expired node may have stopped.
An unknown height on a stopped node means no recent observation is available.
The monitor and intentional stop record the last observed height.
When the container exited with code 1, the CLI also checks its latest run for Zakura's exact halt message.
A matching message proves support was exceeded, even if no height was saved.
Warnings and unspecific crashes do not.
Missing capability fields mean unknown.
The normal update check must show `compatible: false` for a format change.
It must leave the node alone.

## 3. Check space before migrating Mainnet

Use a new, empty Docker volume.
It can be provisioned on a separate disk.
A second volume on the same filesystem does not add any capacity.
The preflight mounts both sides read-only, checks the original metadata and estimates the copy size plus 20 GiB of headroom.
It may take a few minutes.

```bash
COPY="zovereign-format35-$(date -u +%Y%m%d%H%M%S)"
docker volume create "$COPY"
zv --json migrate --check --image "$IMAGE" --volume "$COPY" | jq .
```

The command returns a nonzero status with a JSON report if space or the source image is missing.
Check `can_migrate` and `sufficient_space`.
**Stop here if `sufficient_space` is false.** Do not delete the old archive or bypass the check.
A snapshot marker of 30 is valid if the actual complete database is already format 32.
Keep an independent, consistent offline backup of the source volumes, original image and configuration.
Do not copy an open database.
Budget downtime for copying, conversion and catch-up.

### When Docker no longer has the original image

`update --check` can compare the versions recorded on the managed container.
`current_image_available: false` blocks a regular update.
The migration check can still inspect the volumes.
Restore the exact image from a trusted archive if available, then rerun the check.
Retagging another image cannot restore the recorded ID.

For a **stopped** container derived from a known base, you can supply that base by immutable digest as a configuration template.
Use this only when you can verify the original build and have an independent backup.
The CLI checks the version contract, inherited environment, entrypoint, command, health check and runtime settings.
It never starts the template or substitutes its ID for the old one.
If this check fails, keep the source intact.

```bash
read -r -p 'Verified original base image by digest: ' BASE
docker pull "$BASE"
zv --json migrate --check --image "$IMAGE" --volume "$COPY" --source-template "$BASE" | jq .
```

Require `can_migrate: true`.
Add the same `--source-template "$BASE"` option to the migration command in section 4.
A stopped source and its volumes can be restored on rollback, but the missing image cannot be recreated this way.
The CLI leaves the original stopped.
A migration still requires separate storage and a supported target release.

## 4. Migrate the copy and verify restart

Only proceed with a supported Mainnet runtime, adequate space, an independent backup and a maintenance window.
Typing anything other than `migrate` cancels before shutdown.
The CLI retains the old stopped container and original volumes.
It copies the index, including a separate nested volume, into the new volume and lets Zakura upgrade just that copy.

```bash
zv migrate --image "$IMAGE" --volume "$COPY"
zv status --watch
```

If the original was stopped the replacement is also stopped.
Run `zv start` first in that case.
Once healthy, stop the watch with Ctrl+C and run the following.
The acceptance script deliberately restarts the replacement.

```bash
zv health
zv doctor
docker exec "$MAIN" cat /data/zakura/state/v35/mainnet/version
docker exec "$MAIN" cat /data/zakura/.bootstrap.json | jq .db_major
zv connect --test http://127.0.0.1:9067
python3 tests/accept_mainnet.py --container "$MAIN" --restart --output "$HOME/nu8-mainnet.json"
jq -e '.passed and .restart_without_download and (.after_restart.consensus.state == "matched")' "$HOME/nu8-mainnet.json"
zv --json status | jq .readiness
```

Use your original wallet port if customized.
Expect 35.0.0, the unchanged snapshot marker, matched consensus and a recent compact block after restart.
Wait for another block and confirm the height advances.
If the copied index is incompatible, inspect logs first.
Follow [index repair](../cli.md#recover-a-confirmed-ztreamer-index-error) on the replacement only.
Rebuilding the index is separate from chain migration.

**Choose one outcome.** Keep the predecessor while testing.
After successful verification, `zv update --accept` removes only the old container and ends one-command rollback.
It does not delete the original volumes.
If a copy is interrupted or verification fails, use `zv repair --action rollback` to restore the retained container with its original volumes.
Wait for the copy helper to finish before rollback.
Retry with a fresh destination.
If the originals are lost, restore the consistent pre-upgrade backup to separate volumes and use the matching runtime.
Recovery preserves old data but cannot extend an expired binary's support window.
Never open a format-35 volume with 1.9.0.
