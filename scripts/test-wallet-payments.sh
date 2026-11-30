#!/bin/sh
# Install disposable Regtest tools in a temporary directory and run the funded suite on loopback.
set -eu
mode=automated
if [ "$#" -ne 0 ]; then
    [ "$#" -eq 1 ] && [ "$1" = "--interactive" ] || { echo "Usage: $0 [--interactive]" >&2; exit 2; }
    [ -t 0 ] && [ -t 1 ] || { echo "Interactive wallet testing needs a terminal." >&2; exit 2; }
    mode=interactive
    set -- -it
fi
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
: "${ZOVEREIGN_TEST_WALLET_BUNDLE:?Set this to an extracted Linux wallet helper bundle}"
cli=${ZOVEREIGN_TEST_BINARY:-$root/target/debug/zovereign}
[ -x "$cli" ] || { echo "Missing Linux CLI: $cli" >&2; exit 1; }
bundle=$(cd "$ZOVEREIGN_TEST_WALLET_BUNDLE" && pwd)
[ -x "$bundle/bin/node" ] && [ -s "$bundle/dist/service.js" ] || {
    echo "Incomplete Linux wallet helper in $bundle. Extract the built wallet archive before running this test." >&2
    exit 1
}
bin_dir=$(cd "$(dirname "$cli")" && pwd)
case "$(uname -m)" in
    x86_64|amd64) arch=x86_64; platform=linux/amd64
        launcher_hash=5007e257683f71a91190bf2def01662f16e11254cfcf3974d3e736272c9bf33e
        runtime_hash=7c8e7911a50e499ab70d1f0071877cca77b8274afa5b3011d04f6c6efa3bd1b8 ;;
    aarch64|arm64) arch=aarch64; platform=linux/arm64
        launcher_hash=2f8dc99d82d113faee7c7921c485032e661e9702a67d5f23a8a2cd33212876a7
        runtime_hash=85cfd1dd7a254f6c42d707855efee47c3f6c135d328b96f8dfd17756dc0e4c9e ;;
    *) echo 'Use an AMD64 or ARM64 Linux binary and matching Docker engine.' >&2; exit 1 ;;
esac
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
for component in ths ths-runtime; do
    archive="$component-$arch-unknown-linux-gnu.tar.gz"
    expected=$launcher_hash
    [ "$component" = ths ] || expected=$runtime_hash
    curl -fsSL --proto '=https' --proto-redir '=https' \
        "https://github.com/zcashlabs/thus-spoke-zakura/releases/download/v0.5.0/$archive" -o "$stage/$archive"
    actual=$(shasum -a 256 "$stage/$archive")
    [ "${actual%% *}" = "$expected" ] || { echo "Checksum mismatch for $component" >&2; exit 1; }
    tar -xzf "$stage/$archive" -C "$stage"
done
# Exercise the same lightwalletd that ships in Zovereign, including its scan-start behavior.
docker build --platform "$platform" --target wallet-test-binary \
    --output "type=local,dest=$stage/wallet-runtime" "$root"
mv "$stage/wallet-runtime/lightwalletd" "$stage/ths-runtime/bin/lightwalletd"
# This Regtest node waits for seed DNS before starting its RPC service. Keep all seed traffic local.
docker run --rm "$@" --network none \
    --add-host dnsseed.testnet.z.cash:127.0.0.2 --add-host testnet.seeder.zfnd.org:127.0.0.2 \
    --add-host testnet.seeder.shieldedinfra.net:127.0.0.2 \
    --mount "type=bind,src=$bin_dir/$(basename "$cli"),dst=/test/zovereign,readonly" \
    --mount "type=bind,src=$root/tests,dst=/tests,readonly" \
    --mount "type=bind,src=$bundle,dst=/bundle,readonly" \
    --mount "type=bind,src=$stage,dst=/tools,readonly" \
    -e ZOVEREIGN_WALLET_TEST_MODE="$mode" -e ZOVEREIGN_TEST_BINARY=/test/zovereign -e ZOVEREIGN_TEST_WALLET_BUNDLE=/bundle \
    -e THS_BINARY=/tools/ths -e THS_RUNTIME_DIR=/tools/ths-runtime \
    python:3.13-slim-trixie@sha256:7249d5587b78209a006dc4a3b5340678f84ea729239193aa559962cd8c1fce50 \
    /bundle/bin/node /tests/wallet_payments_regtest.mjs
