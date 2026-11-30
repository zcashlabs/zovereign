# Local wallet on Linux

The optional `zovereign wallet` commands use your lightwalletd endpoint to scan compact blocks locally. You can create or restore the first account of an English recovery phrase, import a unified full viewing key, see a shielded receiving address, and inspect balances and transactions. Phrase-backed wallets can also send ZEC and shield owned transparent funds. A viewing-key wallet can scan and inspect its account.

## First use

Already have a wallet app on the node host? Open its custom-server settings and follow [Connect a wallet](cli.md#wallet-on-the-node-host) to use your own node. The steps below create a wallet managed by the Linux CLI.

Use a release containing the wallet assets on Linux AMD64 or ARM64 with glibc and `/usr/bin/flock` (util-linux). Run these on the node host as the user who will own the wallet. Wait for `ready: true` before connecting. `connect` discovers the published port and saves the verified endpoint for this profile.

```sh
zovereign health
zovereign connect --device local
```

For a **new** wallet, run the following in a private terminal. For an existing CLI wallet, start with `zovereign wallet sync`.

```sh
zovereign wallet init
zovereign wallet sync
zovereign wallet address
zovereign wallet balance
zovereign wallet history
```

For a separate wallet directory, use the same path in `zovereign connect --device local --wallet-dir PATH` and `zovereign wallet --wallet-dir PATH sync`. A fresh profile without a saved endpoint defaults to `http://127.0.0.1:9067`. You can also supply a verified URL with `--endpoint` when creating, restoring, or importing a wallet.

The CLI installs the matching Linux helper on first use, verifying the same signed release manifest used for the CLI. The bundle includes Node.js and the Zcash SDK. A node-only installation never downloads it.

Use a strong wallet passphrase. Write down all 24 words privately and re-enter them to confirm the backup. Record the account birthday height printed at creation. Anyone with the phrase can control the account in a spending-capable wallet. The receive command returns the same shielded unified address after reopening or restoring. Balances are in zatoshis (100,000,000 per ZEC). Read the fully scanned height alongside the amount. An unavailable amount is reported as null. Run `wallet sync` to refresh local reads.

## Send and shield

Run `zovereign wallet sync` and check the scanned balance. For a payment to one address, enter the recipient and an exact decimal amount in ZEC. Add `--memo` for a private text prompt. A single-recipient `zcash:ADDRESS?amount=...&memo=...` URI is also supported with an optional unpadded base64url memo. Indexed recipients and other URI parameters are rejected.

```sh
zovereign wallet send "$RECIPIENT" 0.0125
zovereign wallet send "$RECIPIENT" 0.0125 --memo
zovereign wallet send "$PAYMENT_URI"
```

Look at **every output**, its receiver pool and amount, the change, fees, and expiry shown on your private terminal. Transparent recipients and amounts are public. Type `approve` to sign the exact proposal locally. Enter cancels and releases its locks. Payment approval always requires the terminal, including with `--yes` or `--json`. The final structured result includes the operation ID and the transaction IDs reported by the SDK. Submission and mining are separate events.

To shield a transparent deposit, obtain the wallet's public receiving address, sync after confirmations, then review the shielding proposal. Shielding links the transparent inputs on chain. Their earlier history and the amount entering the pool remain visible.

```sh
zovereign wallet address --transparent
zovereign wallet sync
zovereign wallet shield
```

Ordinary payments use the SDK's default Ironwood spending and change policy. Only `shield` enables owned transparent inputs. Both use ZIP 317 fees and require three confirmations under the bundled policy.

## An interrupted payment

Start with the operation journal. A timeout can mean that the node already accepted the transaction. The default `resume` invocation lists recorded operations. With a journal operation ID or transaction ID, it looks up the recorded transaction and checks the node when finalized bytes exist.

```sh
zovereign wallet resume
zovereign wallet resume "$OPERATION_ID"
zovereign wallet resume "$OPERATION_ID" --retry
zovereign wallet resume "$OPERATION_ID" --abandon
```

`--retry` requires a fresh observation, a retryable finalized transaction, and explicit approval. It can submit only the bytes retained under that operation. Transactions already observed in the mempool or chain require no resubmission. `--abandon` releases an unbuilt proposal after confirmation. A partially built operation without retryable bytes needs diagnosis. Keep the wallet database and its journal; a phrase restores account authority but does not recover submission attempts.

The CLI handles one unresolved payment at a time. Use `--request-id` with `send` or `shield` to give a single intent a stable identifier. After an interruption, use `resume` before creating another payment.

## Recovery and watch-only access

Start with an empty private directory for a second profile. Replace `$BIRTHDAY` with a block at or before the first relevant transaction. If the birthday is unknown, use `--full-scan` instead. A late birthday can omit older funds. The phrase flow supports account index zero and an empty BIP39 passphrase. The encryption passphrase is separate.

```sh
zovereign wallet --wallet-dir "$HOME/restored-wallet" restore --birthday "$BIRTHDAY"
zovereign wallet --wallet-dir "$HOME/view-wallet" watch --birthday "$BIRTHDAY"
zovereign wallet --wallet-dir "$HOME/view-wallet" sync
```

For example, run `zovereign wallet watch --birthday "$BIRTHDAY" --endpoint https://wallet.example:443` to use your own TLS endpoint. The CLI prompts privately for the phrase or **unified full viewing key**. The viewing key can reveal account activity and cannot authorize payments. Keep it private. The node receives the SDK's chain queries. Your recovery phrase and database key travel only through a local process pipe.

Wallet files live in `$XDG_DATA_HOME/zovereign/wallet` or `~/.local/share/zovereign/wallet`. The SDK encrypts the SQLite database and journal; Rust derives the key with Argon2id (64 MiB, three iterations, one lane, random 16-byte salt). A phrase-backed wallet also has `profile/recovery.age`, encrypted with the wallet passphrase using age's passphrase format. Back up the phrase or this file and its passphrase separately from the host. A watch-only profile can be recovered from its original viewing key.

```sh
zovereign wallet --wallet-dir "$HOME/restored-wallet" restore \
  --backup /path/to/recovery.age --birthday "$BIRTHDAY"
```

During the first wallet use after a release upgrade, the CLI locks and copies the closed database, opens the copy with the previous and new helpers, compares the stored account, scan state and amounts, and switches the active directory only after a match. The previous database stays in the private profile. Do not operate both copies independently. Node-container replacement does not move wallet files.

## Test a source build

On a Linux development host with Rust, npm, Node.js, curl, shasum, and tar, use an empty test directory. The helper pins Node 22.23.4 and the SDK 0.1.3 npm package. The build applies the upstream NU7 preset correction and checks both activation boundaries with the native codec. [SDK correction](https://github.com/zcashlabs/zcashjs/pull/41)

```sh
cargo build --locked --bin zovereign
case "$(uname -m)" in
  x86_64) platform=linux-amd64 ;;
  aarch64|arm64) platform=linux-arm64 ;;
  *) echo "Unsupported wallet architecture" >&2; exit 1 ;;
esac
stage=$(mktemp -d)
sh scripts/build-wallet-helper.sh "$platform" dev "$stage"
mkdir "$stage/bundle"
tar -xzf "$stage/zovereign-wallet-dev-$platform.tar.gz" -C "$stage/bundle"
export ZOVEREIGN_DEV_WALLET_BUNDLE="$stage/bundle"
export ZOVEREIGN_TEST_WALLET_BUNDLE="$stage/bundle"
python3 tests/wallet_helper_linux.py -v
python3 tests/wallet_cli_linux.py -v
```

Only a source build accepts the development bundle override. The offline tests exercise real encrypted storage, a process restart, watch-only import, wrong-key rejection and encrypted-phrase recovery. To exercise creation, address and recovery against your node with a disposable unfunded account:

```sh
ZOVEREIGN_WALLET_TEST_ENDPOINT=http://127.0.0.1:9067 \
  python3 tests/wallet_cli_linux.py WalletCLI.test_new_account_and_recovery -v
```

For a balance comparison, sync an independent wallet for a test account. Record its fully scanned mainnet height, display block hash and total zatoshis. Use that account's original birthday and supply its viewing key at the hidden prompt. The following test scans to that exact block, closes the helper, reads the balance from a fresh process, and checks both totals.

```sh
python3 tests/wallet_sync_acceptance.py --bundle "$stage/bundle" \
  --endpoint http://127.0.0.1:9067 --birthday "$BIRTHDAY" \
  --height "$HEIGHT" --hash "$BLOCK_HASH" --expected-zat "$TOTAL_ZAT"
```

On 2026-11-27 a Linux ARM64 run scanned the public ZIP 316 test account from block 3,617,351 through 3,617,366, reopened it in a fresh helper process, and matched the independent wallet at block hash `0000000000f4bfa8712da9fcf53b6165ad081c091c5a132f1892e21ec3e16990`. Both reported zero zatoshis. This fixture exercises scan and reopen. A funded account is still needed to qualify payment recognition and nonzero accounting. [Independent reference wallet revision](https://github.com/zcash/zcash-devtool/tree/9311181c2f5f1822775872f483e40bb0161e56bb)

### Send and receive between two local wallets

Use the Linux CLI and helper built above. This suite starts an isolated Regtest chain, creates temporary wallet profiles, and funds the payer with test coins. It builds the repository’s lightwalletd with Docker and runs it in the disposable chain. It can run alongside a mainnet node and also works on a host without one.

```sh
export ZOVEREIGN_TEST_BINARY="$PWD/target/debug/zovereign"
test -x "$ZOVEREIGN_TEST_WALLET_BUNDLE/bin/node" &&
  sh scripts/test-wallet-payments.sh
```

| Wallet action | What the suite verifies |
| --- | --- |
| Receive a shielded payment | A second wallet creates its own address. After mining and syncing, its balance increases by the exact payment and the sender pays the amount plus the reviewed fee. |
| Spend the received funds | The recipient sends some funds back. Both wallets record each transfer once, with the same transaction ID and mined height and the correct balance change. |
| Recover a funded wallet | Two fresh profiles restore the same encrypted backup. One scans from the original birthday and one performs a full scan. Each must recover the same address, remaining balance and both mined transaction IDs. |
| Review and validate a send | The suite checks the memo and payment output, cancellation, an unfunded spend, invalid decimal precision, ambiguous payment URIs, and a repeated request ID. |
| Shield and recover interrupted payments | Transparent funds are shielded, an unsigned proposal is abandoned after interruption, and an explicit retry submits the original bytes after a lost reply. The suite also checks the receipt after a chain reorganization. |

The two-wallet test prints `Passed two-wallet send and receive` when the funded restore succeeds. Wait for the final Regtest success line and exit status zero before recording the full suite as passed.

### Run the wallet commands by hand on Regtest

From the Linux checkout, set `ZOVEREIGN_TEST_BINARY` and `ZOVEREIGN_TEST_WALLET_BUNDLE` as above, then run:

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
bob init --endpoint "$ENDPOINT"
A=$(address_of alice address)
B=$(address_of bob address)
test "$A" != "$B" && echo "Two distinct receiving addresses"
```

`chain status` must show `network=regtest`. The current CLI has a hardcoded “Connected to mainnet” message during initialization, including when driven by this Regtest-only helper. Save Bob's **birthday height** from the successful init result for the restore test. Re-enter each disposable recovery phrase at the private prompt.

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
read -rp "Bob's birthday from init: " BIRTHDAY
recovered() { zovereign --json wallet --wallet-dir "$PWD/recovered-bob" "$@"; }
recovered restore --endpoint "$ENDPOINT" --birthday "$BIRTHDAY" --backup "$BOB/profile/recovery.age"
recovered sync
test "$(address_of recovered address)" = "$B" && echo "Recovered Bob's address"
recovered balance
recovered history
```

Choose a passphrase for the restored wallet. At the original backup passphrase prompt, enter the passphrase chosen during `bob init`. To also test an unknown birthday, repeat the restore in a different empty wallet directory with `--full-scan` in place of `--birthday "$BIRTHDAY"`, then sync and compare the same results. Expect the same remaining balance and both txids after the scan. For negative tests, try `bob balance` with a wrong passphrase, then `bob send "$A" 1` with the correct passphrase. Both should fail; a subsequent sync and balance should show the original funds. Type `exit` to stop the chain and discard the test profiles. The automated suite separately exercises lost submission replies, exact-byte retries and chain reorganizations.

**Other wallet checks on the Linux host.** After you exit the Regtest shell, the offline tests exercise wrong passwords, encrypted backup recovery, viewing-key imports, and refusals to spend from a watch-only account:

```sh
export ZOVEREIGN_DEV_WALLET_BUNDLE="$ZOVEREIGN_TEST_WALLET_BUNDLE"
python3 tests/wallet_helper_linux.py -v
python3 tests/wallet_cli_linux.py WalletCLI.test_encrypted_backup_restore_and_reopen WalletCLI.test_viewing_key_cannot_sign -v
```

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
