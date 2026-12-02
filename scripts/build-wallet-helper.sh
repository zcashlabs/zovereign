#!/bin/sh
# Build a wallet release bundle outside the checkout. Requires npm and Node on the build host.
set -eu
[ "$#" -eq 3 ] || { echo 'Usage: build-wallet-helper.sh linux-amd64|linux-arm64|darwin-amd64|darwin-arm64 VERSION OUTPUT_DIRECTORY' >&2; exit 1; }
case "$1" in
  linux-amd64) arch=x64; digest=1805bcd35e6815559bd2eb97db438d3fdb0eb3a5e6a977b7c1badca76337e9ce ;;
  linux-arm64) arch=arm64; digest=6287aa46b6c375d816e63ae66d024fbbfd70404825aabdfdf898a970871d2f4b ;;
  darwin-amd64) arch=x64; digest=efcc2b0db6f94bf53eddb038fe2b370277a042bd29e4f19b8f8e23598795b819 ;;
  darwin-arm64) arch=arm64; digest=c9e1dbc748b33ed2d14f42445191ecaf14c56259c7a9a26d0042c49ec2b66428 ;;
  *) exit 2 ;;
esac
os=${1%-*}
case "$os" in
  linux) suffix=tar.xz ;;
  darwin) suffix=tar.gz ;;
esac
case "$2" in ''|*[!a-zA-Z0-9.-]*) exit 2 ;; esac
src=$(CDPATH='' cd -- "$(dirname -- "$0")/../wallet-helper" && pwd)
mkdir -p "$3"
out=$(cd "$3" && pwd)
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
cd "$stage"
mkdir bundle
cp "$src"/package*.json "$src"/tsconfig.json "$src"/*.ts "$src"/build-sdk.mjs bundle/
cd bundle
npm ci --ignore-scripts --no-audit --no-fund
./node_modules/.bin/tsc
npm prune --omit=dev --ignore-scripts --no-audit --no-fund
node build-sdk.mjs
rm -- *.ts tsconfig.json build-sdk.mjs
# npm's executable links aren't used by the runtime.
find node_modules -type d -name .bin -prune -exec rm -rf {} +
runtime="node-v22.23.4-$os-$arch"
curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
  "https://nodejs.org/dist/v22.23.4/$runtime.$suffix" -o "../$runtime.$suffix"
actual=$(shasum -a 256 "../$runtime.$suffix" | cut -d' ' -f1)
[ "$actual" = "$digest" ] || { echo 'Node checksum mismatch' >&2; exit 1; }
tar -xf "../$runtime.$suffix" --strip-components=1 "$runtime/bin/node" "$runtime/LICENSE"
printf '%s\n' "$2" > VERSION
COPYFILE_DISABLE=1 tar -czf "$out/zovereign-wallet-$2-$1.tar.gz" bin LICENSE VERSION dist package*.json node_modules
