"""Drive one Regtest CLI command on a controlling TTY for wallet_payments_regtest.mjs."""
import json
import os
from pathlib import Path
import sys

from wallet_cli_linux import WalletCLI, confirm_disposable_backup

request = json.load(sys.stdin)
case = WalletCLI()
case.root = Path(os.environ["ZOVEREIGN_TEST_PROFILES"])
case.binary = Path(os.environ["ZOVEREIGN_TEST_BINARY"]).resolve()
password = request.get("password", "disposable regtest password")
answers = [("Wallet encryption passphrase: ", password)]
reviews = []
args = request["args"]
if args[0] in ("init", "restore"):
    answers.append(("Confirm wallet encryption passphrase: ", password))
    if args[0] == "init":
        answers.append(("confirm your backup: ", confirm_disposable_backup))
    elif "--backup" in args:
        answers.append(("Original backup passphrase: ", request.get("backupPassword", "disposable regtest password")))
    else:
        answers.append(("English recovery phrase: ", "abandon " * 23 + "art"))
if "--memo" in args:
    answers.append(("Private memo: ", request["memo"]))
if "decision" in request:
    def review(screen):
        text = screen.decode().replace("\r\n", "\n")
        start = text.index("{")
        reviews.append(json.JSONDecoder().raw_decode(text[start:])[0])
        return request["decision"]
    answers.append(("press Enter to cancel: ", review))
value = case.run_wallet(request.get("profile", "payer"), args, answers, success=request.get("success", True),
                        interrupt_review=request.get("crash", False))
print(json.dumps({"value": value, "reviews": reviews}))
