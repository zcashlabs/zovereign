"""Exercise the bundled Node.js runtime, real wallet WASM and encrypted SQLite offline."""

import fcntl
import json
import os
from pathlib import Path
import secrets
import select
import subprocess
import tempfile
import unittest


# Published ZIP 316 test vector. Never use this account for funds.
PUBLIC_VIEWING_KEY = (
    "uview1qtdjghnl06nh4tuypvextrazr9uxes52h64wgh7xkwpf5ahvugkaevdswnryh83fwevdwr905f"
    "9gqgm7vx70q7p8grl6cj99zmhjmn7phge5qmp97fy04544kcey9m48yyrdqakl86azp44jmweyn9yy70"
    "qhjp0rdyq0j34umhahesy6tsu78syu2s92gwcgexkk53qktsk4cuk85maezc0xqrx2ky779mgx047206"
    "wnq9vs4jvquf6z79v4d86x0hn2gfj3pe7nhusw5n4ryq3u4urs2k9d0y4lnhxzrdvhsgext5vc26fgt7"
    "zpr67vgdn9rlgnv9mkcnnj8pcxe70z4ktvef7mfp235frwavsp49pf0gcz0yxjhdgw3tf9l2eq6pm3vc"
    "h44xtu3nsdwr6nfuus7887r2hdfrsny40sjx74cc5k500x009q0gv222af5plg7acngnc96apy696q3f"
    "yr34zgk6lfey0948tkrkn7cyr6v5e8"
)


class EncryptedWallet(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.db = Path(self.root.name, "wallet")
        self.key = secrets.token_hex(32)
        self.bundle = Path(os.environ["ZOVEREIGN_TEST_WALLET_BUNDLE"]).resolve()

    def request(self, action, *, fails=False, **fields):
        request = dict(protocol=1, action=action, db=str(self.db), key=self.key,
                       endpoint="http://127.0.0.1:1")
        request.update(fields)
        run = subprocess.run([self.bundle / "bin/node", self.bundle / "dist/helper.js"],
                             input=json.dumps(request), capture_output=True,
                             text=True, timeout=120)
        events = [json.loads(line) for line in run.stdout.splitlines()]
        self.assertTrue(events, run.stderr)
        self.assertEqual(events[-1]["type"], "error" if fails else "result", events)
        self.assertEqual(run.returncode == 0, not fails)
        return events[-1]["data"]

    def test_crashed_owner_releases_encrypted_database(self):
        account = self.request("restore", secret="abandon " * 23 + "art")
        original = self.request("probe")
        # Open the encrypted database with the shipped SDK in a separate process.
        hold = """
const {createWalletClient} = await import(process.argv[2]);
import { readFileSync } from 'node:fs';
const {path, key} = JSON.parse(readFileSync(0, 'utf8'));
const wallet = await createWalletClient('http://127.0.0.1:1', {network: 'mainnet',
  storage: {kind: 'node-filesystem', path, encryptionKey: Buffer.from(key, 'hex')}});
await wallet.accounts.list();
console.log('locked');
setInterval(() => {}, 60000);
"""
        holder = Path(self.root.name, "hold.mjs")
        holder.write_text(hold)
        sdk = self.bundle / "node_modules/@zcashlabs/zcash.js/dist/src/index.js"
        with subprocess.Popen([self.bundle / "bin/node", holder, sdk.as_uri()],
                              cwd=self.bundle, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as owner:
            try:
                owner.stdin.write(json.dumps({"path": str(self.db), "key": self.key}))
                owner.stdin.close()
                self.assertTrue(select.select([owner.stdout], [], [], 30)[0])
                self.assertEqual(owner.stdout.readline().strip(), "locked")
                # The CLI uses the same kernel lock before copying a database for an upgrade.
                with (self.db / "owner.lock").open("r+b") as fd:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(self.request("restore", fails=True, secret="abandon " * 23 + "art"),
                                 "STORAGE_BUSY")
            finally:
                owner.kill()
                owner.wait(timeout=10)
        self.assertEqual(self.request("probe"), original)
        self.assertEqual(original["account"]["id"], account["id"])
        self.assertEqual(self.request("balance", fails=True, key=secrets.token_hex(32)),
                         "STORAGE_KEY_MISMATCH")

    def test_watch_only_reopen(self):
        # Public mainnet vector from zcash/zcash-test-vectors, unified_full_viewing_keys.json.
        account = self.request("watch", secret=PUBLIC_VIEWING_KEY)
        self.assertTrue(account["viewOnly"])
        reopened = self.request("probe")["account"]
        self.assertEqual(reopened["id"], account["id"])
        self.assertFalse(reopened["signerAttached"])

    def test_reopen(self):
        # Public BIP39 zero-entropy test vector. Never use it for funds.
        phrase = "abandon " * 23 + "art"
        account = self.request("restore", secret=phrase)
        self.assertFalse(account["viewOnly"])
        probe = self.request("probe")
        self.assertEqual(probe["account"]["id"], account["id"])
        self.assertFalse(probe["account"]["signerAttached"])
        self.assertEqual(self.request("balance")["amounts"], probe["amounts"])
        self.assertEqual(self.request("history")["items"], [])
        self.assertEqual(self.request("balance", fails=True, key=secrets.token_hex(32)),
                         "STORAGE_KEY_MISMATCH")
        self.assertEqual(self.request("probe"), probe)


if __name__ == "__main__":
    unittest.main()
