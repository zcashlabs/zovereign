# Test the wallet on macOS and Linux

Use this six-step walkthrough on the computer that runs the wallet, either macOS or Linux. Steps 2 and 3 verify the wallet against your own healthy mainnet node. Steps 5 and 6 use disposable Regtest coins. Only the node host needs space for the full mainnet chain. To verify both wallet platforms against one node, run the sequence once on each wallet computer. Each run creates its own wallet and compares its address before and after recovery.

## 1. Build the native CLI and wallet helper

Start in the repository root in **Terminal 1** and keep this terminal for all six steps. Use Git, a C compiler, stable Rust/Cargo, Node.js 22 with npm, Python 3, curl, shasum and tar. See the [wallet helper guide](../wallet.md#install-the-wallet-helper) for installation prerequisites.

| Wallet host | Native helper and database lock | Needed for the Regtest steps |
| --- | --- | --- |
| macOS | Apple Silicon or Intel with the system `/usr/bin/perl`. On Apple Silicon, `uname -m` should print `arm64`. | The test chain runs natively via `thus-spoke-zakura` (`ths`). |
| Linux | AMD64 or ARM64 with glibc and `/usr/bin/flock` from util-linux. | A local Docker engine accessible to the user running the tests. |

```sh
export ZOVEREIGN_TEST_BINARY="$PWD/target/debug/zovereign"
WALLET_QA=$(mktemp -d "${TMPDIR:-/tmp}/zovereign-wallet.XXXXXXXX")
export ZOVEREIGN_DEV_WALLET_BUNDLE="$WALLET_QA/bundle"
export ZOVEREIGN_TEST_WALLET_BUNDLE="$ZOVEREIGN_DEV_WALLET_BUNDLE"

(
  set -eu
  case "$(uname -s)/$(uname -m)" in
    Darwin/arm64) platform=darwin-arm64 ;;
    Darwin/x86_64) platform=darwin-amd64 ;;
    Linux/aarch64|Linux/arm64) platform=linux-arm64 ;;
    Linux/x86_64) platform=linux-amd64 ;;
    *) echo "Unsupported wallet platform" >&2; exit 1 ;;
  esac
  env -u ZOVEREIGN_RELEASE_VERSION cargo build --locked --bin zovereign --target-dir target
  sh scripts/build-wallet-helper.sh "$platform" dev "$WALLET_QA"
  mkdir "$ZOVEREIGN_TEST_WALLET_BUNDLE"
  tar -xzf "$WALLET_QA/zovereign-wallet-dev-$platform.tar.gz" -C "$ZOVEREIGN_TEST_WALLET_BUNDLE"
  "$ZOVEREIGN_TEST_WALLET_BUNDLE/bin/node" --version
  "$ZOVEREIGN_TEST_BINARY" wallet --help
)
```

**Pass when** the helper prints `v22.23.4` and the CLI lists `init`, `sync`, `send` and `restore`. The build checks the pinned SDK’s NU7 activation boundaries. [SDK correction](https://github.com/zcashlabs/zcashjs/pull/41)

## 2. Reach your own mainnet node

On the node host, confirm `zovereign health` reports `ready: true`. Choose the route for your setup. The default wallet server port on the node host is `9067`. Substitute your published wallet port if it differs.

**On the node host**, set the endpoint in Terminal 1.

```sh
export WALLET_ENDPOINT=http://127.0.0.1:9067
```

**On a separate wallet computer** (macOS or Linux), open **Terminal 2** on the wallet computer. Replace `user@your-node` with your SSH login.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:19068:127.0.0.1:9067 user@your-node
```

Leave Terminal 2 open through step 3. A quiet terminal after login is normal. In **Terminal 1**, set the endpoint to the local end of the tunnel.

```sh
export WALLET_ENDPOINT=http://127.0.0.1:19068
```

**For either route**, test that exact address from Terminal 1.

```sh
echo "$WALLET_ENDPOINT"
"$ZOVEREIGN_TEST_BINARY" --json connect --test "$WALLET_ENDPOINT"
```

**Pass when** the result shows `"ready":true`, `"chain":"main"` and a recent `compact_block_height`. If SSH reports `Address already in use`, choose a free local port and replace `19068` in **both** the tunnel and the export. Repeat the probe. Use the same endpoint in step 3.

## 3. Sync and restore a Mac or Linux wallet on mainnet

In Terminal 1, run the wallet test against the address that passed step 2.

```sh
ZOVEREIGN_WALLET_TEST_ENDPOINT="${WALLET_ENDPOINT:?Set and verify the endpoint in step 2}" \
  python3 tests/wallet_cli_linux.py WalletCLI.test_new_account_and_recovery -v
```

**Pass when** the named test shows `ok`, followed by `Ran 1 test` and `OK`. It creates a temporary unfunded wallet, syncs through your node, restores its encrypted backup, syncs again and compares the receiving addresses. The historical `_linux.py` filename also runs the native Mac CLI. If `init` reports `TRANSPORT_ERROR`, check that the tunnel is still open and repeat the step 2 probe in the same terminal. Once this passes, you can close the tunnel with Ctrl+C in Terminal 2.

## 4. Check encrypted storage and installation

```sh
python3 tests/wallet_helper_linux.py -v
python3 tests/wallet_cli_linux.py \
  WalletCLI.test_encrypted_backup_restore_and_reopen \
  WalletCLI.test_viewing_key_cannot_sign -v
python3 tests/test_cli_installer.py -v
```

**Pass when** each suite ends in `OK`. The tests reject a second database writer, reopen after a forced exit, reject a wrong key, restore an encrypted backup and refuse a watch-only payment. Installer fixtures check platform selection and release asset verification. The production signed-release test normally skips in a local checkout.

<a id="send-and-receive-between-two-local-wallets"></a>

## 5. Test funded payments and recovery on Regtest

Run the automated suite to start a private test chain and fund a disposable wallet. Both platforms exercise the same wallet commands against a local Regtest chain.

```sh
sh scripts/test-wallet-payments.sh
```

| Wallet action | What the suite verifies |
| --- | --- |
| Receive a shielded payment | A second wallet creates its own address. After mining and syncing, its balance increases by the exact payment and the sender pays the amount plus the reviewed fee. |
| Spend the received funds | The recipient sends some funds back. Both wallets record each transfer once, with the same transaction ID and mined height and the correct balance change. |
| Recover a funded wallet | Two fresh profiles restore the same encrypted backup. One scans from the original birthday and one performs a full scan. Each must recover the same address, remaining balance and both mined transaction IDs. |
| Review and validate a send | The suite checks the memo and payment output, cancellation, an unfunded spend, invalid decimal precision, ambiguous payment URIs, and a repeated request ID. |
| Shield and recover interrupted payments | Transparent funds are shielded, an unsigned proposal is abandoned after interruption, and an explicit retry submits the original bytes after a lost reply. The suite also checks the receipt after a chain reorganization. |

**Pass when** both recovery lines (`--birthday` and `--full-scan`) appear, followed by `Passed two-wallet send and receive` and `Passed chain reorganization`. Wait for the script to exit successfully.

<a id="run-the-wallet-commands-by-hand-on-regtest"></a>

## 6. Use two wallets by hand on Regtest

From Terminal 1, start a fresh interactive chain.

```sh
sh scripts/test-wallet-payments.sh --interactive
```

Wait for the `wallet-regtest>` prompt. The shell contains the real CLI, a helper configured for this Regtest, and two empty wallet directories. Run the following wallet commands one at a time in that shell. All coins, profiles and backups in the shell are disposable. Use test passphrases and phrases only.

**1. Check the network and create two wallets.** The functions below call the CLI with the corresponding profile. The last function extracts an address from its JSON output.

```bash
set -o pipefail
alice() { zovereign --json wallet --wallet-dir "$ALICE" "$@"; }
bob() { zovereign --json wallet --wallet-dir "$BOB" "$@"; }
chain() { ths --name "$REGTEST_NAME" "$@"; }
address_of() { "$@" | python3 -c 'import json,sys; print(json.load(sys.stdin)["address"])'; }

chain status
alice init --endpoint "$ENDPOINT"
BIRTHDAY=$(bob init --endpoint "$ENDPOINT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["birthday"])')
echo "Bob's birthday height: $BIRTHDAY"
A=$(address_of alice address)
B=$(address_of bob address)
test "$A" != "$B" && echo "Two distinct receiving addresses"
```

`chain status` must show `network=regtest`. The current CLI has a hardcoded “Connected to mainnet” message during initialization, including when driven by this Regtest-only helper. Check that Bob’s birthday height printed as a number. The shell keeps it for the restore test. Re-enter each disposable recovery phrase at the private prompt.

**2. Fund Alice, then check both balances.**

```bash
chain faucet "$A" --amount 0.05
chain mine 5 && chain wait
alice sync
bob sync
alice balance
bob balance
```

Manual mining is enabled. If the faucet prints a txid and then reports `pending (broadcast)`, run the mine command next. Avoid requesting a second payment. Expect Alice to hold 5,000,000 zatoshis and Bob to hold zero. Mining before syncing moves the chain past both wallets' birthdays. An unavailable amount differs from a confirmed zero.

**3. Check cancellation, then pay Bob.**

```bash
alice send "$B" 0.002
```

Press Enter at the approval prompt to cancel. The result should report an abandoned payment. Run the next send, enter a test memo, review the amount and fee, and type `approve`. Save the operation ID shown in the result.

```bash
alice send "$B" 0.002 --memo
chain mine 5 && chain wait
alice sync
bob sync
alice balance
bob balance
alice history
bob history
read -rp "Alice's send operation ID: " SEND_ID
alice resume "$SEND_ID"
```

Bob should have 200,000 zatoshis. Alice's balance should have fallen by exactly 200,000 zatoshis plus the reviewed fee. Find one entry with the same txid and mined height in each history. The memo is visible in the sender's review; the history command returns transaction summaries. The receipt from `resume` should say `mined`.

**4. Spend the received funds.**

```bash
bob send "$A" 0.0005
chain mine 5 && chain wait
bob sync
alice sync
bob balance
alice balance
```

Approve this send. Alice should gain 50,000 zatoshis, and Bob should spend 50,000 plus his reviewed fee. A second invocation of `bob balance` reopens the wallet.

**5. Receive transparent funds and shield them.**

```bash
T=$(address_of alice address --transparent)
chain faucet "$T" --amount 0.01
chain mine 5 && chain wait
alice sync
alice balance
alice shield
chain mine 5 && chain wait
alice sync
alice balance
alice history
```

Before shielding, verify that the transparent balance increased by 1,000,000 zatoshis. Approve the shielding proposal. After mining and syncing, the eligible transparent balance should be zero and the shielded balance should reflect the transfer less its fee.

**6. Restore Bob and check failure handling.**

```bash
recovered() { zovereign --json wallet --wallet-dir "$PWD/recovered-bob" "$@"; }
recovered restore --endpoint "$ENDPOINT" --birthday "$BIRTHDAY" --backup "$BOB/profile/recovery.age"
recovered sync
test "$(address_of recovered address)" = "$B" && echo "Recovered Bob's address"
recovered balance
recovered history
```

Choose a passphrase for the restored wallet. At the original backup passphrase prompt, enter the passphrase chosen during `bob init`. To also test an unknown birthday, repeat the restore in a different empty wallet directory with `--full-scan` in place of `--birthday "$BIRTHDAY"`, then sync and compare the same results. Expect the same remaining balance and both txids after the scan. For negative tests, try `bob balance` with a wrong passphrase, then `bob send "$A" 1` with the correct passphrase. Both should fail; a subsequent sync and balance should show the original funds. Type `exit` to stop the chain and discard the test profiles. The automated suite separately exercises lost submission replies, exact-byte retries and chain reorganizations.

## Additional wallet checks

For an independent mainnet balance comparison, reopen the connection from step 2 and sync an independent wallet for a test account. Record its fully scanned mainnet height, display block hash and total zatoshis. Use that account's original birthday and supply its viewing key at the hidden prompt. The following test scans to that exact block, closes the helper, reads the balance from a fresh process, and checks both totals.

```sh
python3 tests/wallet_sync_acceptance.py --bundle "$ZOVEREIGN_TEST_WALLET_BUNDLE" \
  --endpoint "$WALLET_ENDPOINT" --birthday "$BIRTHDAY" \
  --height "$HEIGHT" --hash "$BLOCK_HASH" --expected-zat "$TOTAL_ZAT"
```

On 2026-11-27 a Linux ARM64 run scanned the public ZIP 316 test account from block 3,617,351 through 3,617,366, reopened it in a fresh helper process, and matched the independent wallet at block hash `0000000000f4bfa8712da9fcf53b6165ad081c091c5a132f1892e21ec3e16990`. Both reported zero zatoshis. This fixture exercises scan and reopen. An independent mainnet comparison of nonzero amounts requires a funded account. [Independent reference wallet revision](https://github.com/zcash/zcash-devtool/tree/9311181c2f5f1822775872f483e40bb0161e56bb)

To exercise a wallet database upgrade, build two test versions in a separate Cargo target directory. The test verifies that a failed unlock preserves the working database and that a successful upgrade reopens a private copy with the same balance.

```bash
(
  set -e
  stage=$(mktemp -d)
  export CARGO_TARGET_DIR="$stage/target"
  for version in 0.0.1 0.0.2; do
    ZOVEREIGN_RELEASE_VERSION="$version" cargo build --locked --bin zovereign
    cp "$CARGO_TARGET_DIR/debug/zovereign" "$stage/wallet-cli-$version"
  done
  ZOVEREIGN_TEST_WALLET_PREVIOUS="$stage/wallet-cli-0.0.1" \
  ZOVEREIGN_TEST_WALLET_NEXT="$stage/wallet-cli-0.0.2" \
    python3 tests/wallet_cli_linux.py WalletCLI.test_upgrade_reopens_private_copy -v
)
```
