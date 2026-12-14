#!/usr/bin/env python3
"""Read-only public Testnet checks. Run on stdin inside the combined container."""
import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.request import Request, urlopen

sys.path.insert(0, "/opt/zovereign")
import stack


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def rpc(method, *params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    with urlopen(Request(stack.RPC_URL, data=body.encode(), headers={"Content-Type": "application/json"}),
                 timeout=30) as response:
        reply = json.load(response)
    require(not reply.get("error"), f"{method} failed: {reply.get('error')}")
    return reply["result"]


def raw(txid):
    return bytes.fromhex(rpc("getrawtransaction", txid, 0))


def check_v7(start, tip):
    for height in range(start, min(tip, start + 20) + 1):
        block = rpc("getblock", str(height), 1)
        for txid in block["tx"]:
            encoded = raw(txid)
            if int.from_bytes(encoded[:4], "little") & 0x7fffffff != 7:
                continue
            request = {"hash": base64.b64encode(bytes.fromhex(txid)[::-1]).decode()}
            response = stack.grpc("GetTransaction", request)
            require(base64.b64decode(response["data"]) == encoded and int(response["height"]) == height,
                    "Wallet transaction bytes or inclusion height differ from Zakura")
            return {"height": height, "txid": txid}
    raise RuntimeError("No v7 transaction in the selected range. Pass --v7-height with a known v7 block.")


def pq_history(address, receipt, spend):
    require(address.startswith("tutest1"), "Supply a public Testnet PQ address")
    require(receipt != spend, "Use distinct receipt and spend transaction IDs")
    expected = {raw(receipt), raw(spend)}
    # Bound the stream to a disposable QA address. An RPC error must never look like zero payments.
    request = {"address": address, "range": {"start": {"height": stack.NU8_TESTNET}}}
    transport = "-insecure" if os.environ.get("TLS_CERT") else "-plaintext"
    method = "cash.z.wallet.sdk.rpc.CompactTxStreamer/GetTaddressTransactions"
    result = subprocess.run(["grpcurl", transport, "-max-time", "30", "-d", json.dumps(request),
                             "127.0.0.1:9067", method], text=True, capture_output=True, timeout=35)
    if result.returncode:
        raise RuntimeError(f"PQ lookup failed: {result.stderr.strip()}")
    remaining = result.stdout.strip()
    require(remaining, "Lookup succeeded but this address has empty history")
    decoder = json.JSONDecoder()
    while remaining:
        record, offset = decoder.raw_decode(remaining)
        expected.discard(base64.b64decode(record["data"]))
        remaining = remaining[offset:].lstrip()
    require(not expected, "PQ lookup omitted a known receipt or spend")
    return "known receipt and spend verified"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--v7-height", type=int, default=stack.NU8_TESTNET)
    parser.add_argument("--pq", nargs=3, metavar=("ADDRESS", "RECEIPT_TXID", "SPEND_TXID"))
    args = parser.parse_args()
    require(stack.network() == "testnet", "Select the public Testnet container")
    stack.check_volume(Path("/data"))
    require(not (Path("/data/zakura/.bootstrap.json")).exists(), "Found Mainnet provenance")
    info = stack.blockchain_info()
    report = stack.consensus(info, stack.grpc("GetLightdInfo"))
    require(report["state"] == "matched", report["reason"])
    require(report["branch"] == "42e13092", "NU8 is not active at the tip")
    require(info["upgrades"]["42e13092"]["activationheight"] == 4726000, "Wrong NU8 height")
    report["served"] = stack.health()
    for height in (4725999, 4726000):
        block = stack.grpc("GetBlock", {"height": height})
        require(int(block["height"]) == height and
                base64.b64decode(block["hash"])[::-1].hex() == rpc("getblockhash", height),
                f"Compact block differs from Zakura at {height}")
    report["boundary"] = [4725999, 4726000]
    report["v7"] = check_v7(args.v7_height, info["blocks"])
    report["pq_history"] = "not tested"
    if args.pq:
        require(report["pq_transparent"] is True, "PQ lookups unsupported or capability unknown")
        report["pq_history"] = pq_history(*args.pq)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
