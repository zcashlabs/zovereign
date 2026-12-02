"""Opt-in native SDK acceptance with a known chain point and an independent wallet total."""

import argparse
from getpass import getpass
import json
from pathlib import Path
import secrets
import subprocess
import tempfile

from wallet_helper_linux import PUBLIC_VIEWING_KEY


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True, type=Path)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--birthday", required=True, type=int)
    parser.add_argument("--height", required=True, type=int)
    parser.add_argument("--hash", required=True)
    parser.add_argument("--expected-zat", type=int, help="Total from another wallet for the same account and block")
    parser.add_argument("--public-test-key", action="store_true", help="Use the published disposable ZIP 316 test vector")
    args = parser.parse_args()
    if args.birthday > args.height:
        parser.error("The birthday must be at or before the target block")
    if args.expected_zat is None and not args.public_test_key:
        parser.error("Supply the independently measured total for acceptance")
    if not args.endpoint.startswith(("https://", "http://127.0.0.1:", "http://[::1]:")):
        parser.error("Use a TLS endpoint or a numeric loopback URL")
    bundle = args.bundle.resolve()
    viewing_key = PUBLIC_VIEWING_KEY if args.public_test_key else getpass("Test account unified full viewing key: ")
    key = secrets.token_hex(32)
    with tempfile.TemporaryDirectory() as temp:
        def invoke(action, **fields):
            request = dict(protocol=1, action=action, db=str(Path(temp, "db")), key=key,
                           endpoint=args.endpoint, **fields)
            child = subprocess.run([bundle / "bin/node", bundle / "dist/helper.js"],
                                   input=json.dumps(request), capture_output=True, text=True)
            messages = [json.loads(line) for line in child.stdout.splitlines()]
            if child.returncode or not messages or messages[-1]["type"] != "result":
                code = messages[-1]["data"] if messages and messages[-1]["type"] == "error" else "no result"
                raise RuntimeError(f"{action} failed ({code})")
            return messages[-1]["data"]

        opened = invoke("watch", secret=viewing_key, birthday=args.birthday)
        assert opened["viewOnly"]
        synced = invoke("sync", height=args.height, hash=args.hash)
        assert synced["target"] == {"height": args.height, "hash": args.hash}
        balance = invoke("balance")
        assert balance["accountId"] == opened["id"]
        for observed in (synced["balance"], balance):
            assert observed["scan"]["fullyScannedHeight"] == args.height
            assert observed["amounts"] is not None
        total = int(balance["amounts"]["total"])
        assert total == int(synced["balance"]["amounts"]["total"])
        if args.expected_zat is not None:
            assert total == args.expected_zat, "Independent wallet total differs"
        print(json.dumps({"height": args.height, "hash": args.hash, "reopened": True,
                          "independent_balance_checked": args.expected_zat is not None}))


if __name__ == "__main__":
    main()
