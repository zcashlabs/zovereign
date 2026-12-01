"""Drive the real Linux CLI's controlling TTY with a disposable published phrase."""

import errno
import json
import os
from pathlib import Path
import pty
import re
import select
import signal
import tempfile
import time
import unittest


def confirm_disposable_backup(screen):
    phrase = re.search(rb"in order:\r?\n([a-z]+(?: [a-z]+){23})\r?\n", screen)
    if not phrase:
        raise AssertionError("Missing 24-word backup prompt")
    return phrase.group(1).decode()


class WalletCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.binary = Path(os.environ.get("ZOVEREIGN_TEST_BINARY", "target/debug/zovereign")).resolve()

    def run_wallet(self, name, args, answers, *, success=True, interrupt_review=False):
        # A full operation journal can exceed a pipe's buffer before the child exits.
        output = tempfile.TemporaryFile(mode="w+")
        pid, terminal = pty.fork()
        if not pid:
            os.dup2(output.fileno(), 1)
            os.execv(self.binary, [str(self.binary), "--json", "wallet", "--wallet-dir",
                                   str(self.root / name), *args])
        buffer = b""
        deadline = time.monotonic() + 100
        try:
            while time.monotonic() < deadline:
                if not select.select([terminal], [], [], 1)[0]:
                    continue
                try:
                    data = os.read(terminal, 4096)
                except OSError as err:
                    if err.errno == errno.EIO:
                        break
                    raise
                if not data:
                    break
                buffer += data
                if answers and answers[0][0].encode() in buffer:
                    _, answer = answers.pop(0)
                    if callable(answer):
                        answer = answer(buffer)
                        if interrupt_review:
                            os.killpg(pid, signal.SIGKILL)
                            break
                    os.write(terminal, (answer + "\n").encode())
                    buffer = b""
            else:
                os.kill(pid, 9)
                self.fail("Wallet command timed out")
        finally:
            os.close(terminal)
            _, status = os.waitpid(pid, 0)
            with output:
                output.seek(0)
                stdout = output.read()
        if answers:
            message = json.loads(stdout).get("error", "") if stdout else "no CLI output"
            self.fail("Wallet stopped before completing its prompts: " + message)
        if interrupt_review:
            self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
            return None
        self.assertEqual(os.waitstatus_to_exitcode(status) == 0, success, stdout)
        if success:
            return json.loads(stdout)
        result = json.loads(stdout)
        self.assertIn("error", result)
        return result

    def test_viewing_key_cannot_sign(self):
        from wallet_helper_linux import PUBLIC_VIEWING_KEY

        password = "disposable view-only test passphrase"
        self.run_wallet("viewer", ["watch", "--full-scan"], [
            ("Wallet encryption passphrase: ", password), ("Confirm wallet encryption passphrase: ", password),
            ("Unified full viewing key: ", PUBLIC_VIEWING_KEY)])
        for args in (["shield", "--yes"], ["send", "unused", "1", "--yes"]):
            result = self.run_wallet("viewer", args, [("Wallet encryption passphrase: ", password)], success=False)
            self.assertIn("requires a phrase-backed wallet", result["error"])

    @unittest.skipUnless(os.environ.get("ZOVEREIGN_TEST_WALLET_NEXT"), "requires two versioned CLI builds")
    def test_upgrade_reopens_private_copy(self):
        self.binary = Path(os.environ["ZOVEREIGN_TEST_WALLET_PREVIOUS"])
        original_bundle = Path(os.environ["ZOVEREIGN_TEST_WALLET_BUNDLE"])
        wallet = self.root / "upgrade"
        wallet.mkdir(mode=0o700)
        root = wallet / "bundles"
        for version in ("0.0.1", "0.0.2"):
            bundle = root / version
            bundle.mkdir(parents=True)
            (bundle / "VERSION").write_text(f"v{version}\n")
            (bundle / "bin").symlink_to(original_bundle / "bin")
            (bundle / "dist").symlink_to(original_bundle / "dist")
        password = "Disposable wallet upgrade passphrase"
        self.run_wallet("upgrade", ["restore", "--full-scan"], [
            ("Wallet encryption passphrase: ", password), ("Confirm wallet encryption passphrase: ", password),
            ("English recovery phrase: ", "abandon " * 23 + "art")])
        meta = wallet / "profile/profile.json"
        old = json.loads(meta.read_text())
        self.assertEqual(old["version"], "0.0.1")
        self.binary = Path(os.environ["ZOVEREIGN_TEST_WALLET_NEXT"])
        def unlock(pwd):
            return [("Wallet encryption passphrase: ", pwd)]
        self.run_wallet("upgrade", ["balance"], unlock("incorrect"), success=False)
        self.assertEqual(json.loads(meta.read_text()), old)
        self.run_wallet("upgrade", ["balance"], unlock(password))
        new = json.loads(meta.read_text())
        self.assertEqual(new["version"], "0.0.2")
        self.assertNotEqual(old["database"], new["database"])
        self.assertTrue((meta.parent / old["database"]).is_dir())
        self.binary = Path(os.environ["ZOVEREIGN_TEST_WALLET_PREVIOUS"])
        self.run_wallet("upgrade", ["balance"], unlock(password), success=False)
        self.assertEqual(json.loads(meta.read_text()), new)

    @unittest.skipUnless(os.environ.get("ZOVEREIGN_WALLET_TEST_ENDPOINT"), "opt-in live node")
    def test_new_account_and_recovery(self):
        pwd = "Disposable testing passphrase"
        def create():
            return [("Wallet encryption passphrase: ", pwd), ("Confirm wallet encryption passphrase: ", pwd)]

        endpoint = ["--endpoint", os.environ["ZOVEREIGN_WALLET_TEST_ENDPOINT"]]
        original = self.run_wallet("new", ["init", *endpoint], create() + [("confirm your backup: ", confirm_disposable_backup)])
        def read(name, *args):
            return self.run_wallet(name, args, [("Wallet encryption passphrase: ", pwd)])
        read("new", "sync")
        address = read("new", "address")
        self.assertTrue(address["address"].startswith("u"))
        self.assertEqual(read("new", "address"), address)
        backup = self.root / "new/profile/recovery.age"
        self.run_wallet("copy", ["restore", *endpoint, "--birthday", str(original["birthday"]), "--backup", str(backup)],
                        create() + [("Original backup passphrase: ", pwd)])
        read("copy", "sync")
        self.assertEqual(read("copy", "address"), address)

    def test_encrypted_backup_restore_and_reopen(self):
        pwd = "Disposable testing passphrase"
        phrase = "abandon " * 23 + "art"
        def create():
            return [("Wallet encryption passphrase: ", pwd), ("Confirm wallet encryption passphrase: ", pwd)]
        offline = ["--full-scan", "--endpoint", "http://127.0.0.1:1"]
        original = self.run_wallet("original", ["restore", *offline], create() + [("English recovery phrase: ", phrase)])
        profile = self.root / "original/profile"
        self.assertEqual((profile / "recovery.age").stat().st_mode & 0o777, 0o600)
        self.assertNotIn(phrase.encode(), (profile / "recovery.age").read_bytes())
        self.assertFalse(original["viewOnly"])
        self.run_wallet("original", ["balance"], [("Wallet encryption passphrase: ", "incorrect")], success=False)
        balance = self.run_wallet("original", ["balance"], [("Wallet encryption passphrase: ", pwd)])
        self.assertEqual(balance["accountId"], original["id"])
        self.run_wallet("original", ["restore", *offline], [], success=False)
        restore = ["restore", *offline, "--backup", str(profile / "recovery.age")]
        for original_password in ("", "incorrect"):
            error = self.run_wallet("restored", restore, create() + [("Original backup passphrase: ", original_password)],
                                    success=False)
            self.assertIn("original backup passphrase", error["error"].lower())
            self.assertFalse((self.root / "restored/profile").exists())
        other = self.run_wallet("restored", restore, create() + [("Original backup passphrase: ", pwd)])
        self.assertEqual(other["birthday"], original["birthday"])
        self.assertFalse(other["viewOnly"])


if __name__ == "__main__":
    unittest.main()
