#!/usr/bin/env python3
"""Opt-in acceptance check for a running real-mainnet deployment (no fixtures)."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time


PROBE = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, '/opt/zovereign')
import stack
root = Path(os.environ.get('DATA_DIR', '/data'))
index_dir = root / 'ztreamer-index'
node = stack.blockchain_info()
wallet = stack.grpc('GetLightdInfo')
print(json.dumps({
    'database_version': (root / 'zakura/state/v35/mainnet/version').read_text().strip(),
    'consensus': stack.consensus(node, wallet),
    'node': node,
    'ztreamer': wallet,
    'served_compact_block': stack.health(),
    'snapshots': {'zakura': json.loads((root / 'zakura' / '.bootstrap.json').read_text())},
    'ztreamer_index_files': sorted(path.name for path in index_dir.iterdir()) if index_dir.is_dir() else [],
    'leftover_archives': [str(path) for path in (root / 'bootstrap').iterdir()
                         if '.tar.zst' in path.name or path.name.endswith('.restore')]
}))
"""


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def inspect(container):
    return json.loads(docker("inspect", container))[0]


def wait_healthy(container, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = inspect(container)
        state = item["State"]
        if state["Status"] != "running":
            raise RuntimeError(f"Container is {state['Status']}")
        health = state.get("Health", {}).get("Status", "missing")
        if health == "healthy":
            return item
        recent = docker("logs", "--tail", "1", container)
        print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}: {health}; {recent}", flush=True)
        time.sleep(30)
    raise RuntimeError("Timed out waiting for mainnet readiness")


def probe(container):
    result = json.loads(docker("exec", container, "python3", "-c", PROBE))
    if result["database_version"] != "35.0.0" or result["consensus"]["state"] != "matched":
        raise RuntimeError("Verify the converted archive and node/wallet consensus before acceptance")
    if result["node"]["blocks"] > 3728739:
        raise RuntimeError("This release has exceeded its Mainnet support window")
    if result["leftover_archives"]:
        raise RuntimeError(f"Bootstrap artifacts were not removed: {result['leftover_archives']}")
    if result["node"]["blocks"] < int(result["snapshots"]["zakura"]["height"]):
        raise RuntimeError("Node tip is below its imported snapshot height")
    if "data.mdb" not in result["ztreamer_index_files"]:
        raise RuntimeError(f"ztreamer LMDB index is missing data.mdb: {result['ztreamer_index_files']}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", default="zovereign")
    parser.add_argument("--wait", type=int, default=86400, help="Seconds to allow for the initial bootstrap")
    parser.add_argument("--restart", action="store_true", help="Restart the container and prove databases are reused")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    before = wait_healthy(args.container, args.wait)
    if before.get("RestartCount", 0):
        raise RuntimeError("Container had unexpected automatic restarts during bootstrap")
    wallet_server = "ZOVEREIGN_WALLET_RPC=1" in before["Config"]["Env"]
    for binding in before["HostConfig"]["PortBindings"].get("8232/tcp") or []:
        # Only wallet server mode publishes the RPC, and only on the host's loopback.
        if not wallet_server or binding.get("HostIp") not in ("127.0.0.1", "::1"):
            raise RuntimeError("Node RPC is published outside the container")
    report = {"checked_at": datetime.now(timezone.utc).isoformat(), "image": before["Image"],
              "container": args.container, "before_restart": probe(args.container)}
    initial_logs = docker("logs", args.container)
    report["ztreamer_import_messages"] = [line for line in initial_logs.splitlines()
                                          if "import" in line.lower() and "ztreamer" in line.lower()]
    if args.restart:
        since = datetime.now(timezone.utc).isoformat()
        print("Application checks passed; restarting the container to verify persistent state", flush=True)
        docker("restart", "--time", "120", args.container)
        wait_healthy(args.container, 1200)
        report["after_restart"] = probe(args.container)
        if report["after_restart"]["snapshots"] != report["before_restart"]["snapshots"]:
            raise RuntimeError("Snapshot provenance changed across restart")
        logs = docker("logs", "--since", since, args.container)
        if "Downloading " in logs or "Reusing existing zakura database" not in logs:
            raise RuntimeError("Restart did not reuse the bootstrapped Zakura database")
        if report["after_restart"]["node"]["blocks"] < report["before_restart"]["node"]["blocks"] - 1:
            raise RuntimeError("Node height regressed across restart")
        report["restart_without_download"] = True
    report["passed"] = True
    rendered = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(rendered + "\n")
    print(rendered, flush=True)


if __name__ == "__main__":
    main()
