#!/usr/bin/env python3
"""Run zipherd against a Zovereign node in wallet server mode, on the node host.

Creates a throwaway zipherd wallet next to the node, waits until it has synced,
asks it for an address and balances, and with --restart restarts the node to
prove that zipherd follows the new cookie. Removes only the zipherd container
and the work directory this run created; the node and its volumes are untouched.
Files owned by the zipherd image's user are handled through short containers of
the node's own runtime image, so the script needs no root. It must run on the
Docker host: zipherd shares that host's network and the work directory.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

ZIPHERD_USER = 65532


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args, capture=True):
    result = subprocess.run(args, text=True, capture_output=capture)
    if result.returncode:
        raise RuntimeError(f"{' '.join(args[:4])} failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout


def zovereign_command(args):
    base = [args.zovereign, "--json"] + (["--testnet"] if args.testnet else [])
    if args.context:
        base += ["--context", args.context]
    if args.config_dir:
        base += ["--config-dir", str(args.config_dir)]
    return base


def zovereign(args, *command):
    return json.loads(run(*zovereign_command(args), *command))


def docker(args):
    """The Docker command for the installation's context: --context, else the one saved with it."""
    return ["docker", "--context", args.docker_context]


def require_local_docker(args):
    """zipherd reaches the node on 127.0.0.1 and mounts a local folder: both need this host's engine."""
    endpoint = json.loads(run(*docker(args), "context", "inspect"))[0]["Endpoints"]["docker"]["Host"]
    require(endpoint.startswith("unix://"),
            f"Run this script on the Docker host itself; the selected context uses {endpoint}")


def as_owner(args, image, workdir, *command):
    """Run a command on the work directory as root, inside the runtime image, without network."""
    return run(*docker(args), "run", "--rm", "--network", "none", "--entrypoint", command[0],
               "-v", f"{workdir}:/w", image, *command[1:])


def node_cookie_digest(args, image, volume):
    """A digest of the node's published cookie, so a restart can prove it changed without printing it."""
    secret = run(*docker(args), "run", "--rm", "--network", "none", "--entrypoint", "cat",
                 "-v", f"{volume}:/n:ro", image, "/n/.cookie")
    return hashlib.sha256(secret.strip().encode()).hexdigest()


def node_ready(args):
    """Whether zovereign health reports Ready; it exits nonzero until then."""
    result = subprocess.run([*zovereign_command(args), "health"], text=True, capture_output=True)
    try:
        return json.loads(result.stdout).get("ready") is True
    except ValueError:
        return False


def zipherd_rpc(port, cookie, method, *params):
    auth = base64.b64encode(cookie.encode()).decode()
    body = json.dumps({"jsonrpc": "1.0", "id": "acceptance", "method": method, "params": list(params)})
    request = Request(f"http://127.0.0.1:{port}/", data=body.encode(),
                      headers={"Content-Type": "application/json", "Authorization": f"Basic {auth}"})
    with urlopen(request, timeout=30) as response:
        reply = json.load(response)
    require(not reply.get("error"), f"zipherd {method} failed: {reply.get('error')}")
    return reply["result"]


def wait_synced(port, cookie, height, deadline, label):
    """Until zipherd has scanned to `height` with no sync warning."""
    last = None
    while time.monotonic() < deadline:
        try:
            info = zipherd_rpc(port, cookie, "getblockchaininfo")
            last = info
            if info["blocks"] >= height and not info.get("warnings"):
                return info
        except (OSError, URLError, RuntimeError, KeyError) as error:
            last = str(error)
        time.sleep(10)
    raise RuntimeError(f"zipherd did not sync {label}: last reply {last}")


def node_tip(args):
    status = zovereign(args, "status")
    height = (status.get("runtime") or {}).get("node", {}).get("blocks")
    require(isinstance(height, int) and height > 0, "The node has not reported a height yet")
    return height


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="zipherd image, e.g. zipherd:0.3.0 built as in docs/wallet-server.md")
    parser.add_argument("--testnet", action="store_true", help="Use the Testnet installation (recommended)")
    parser.add_argument("--zovereign", default="zovereign", help="Path to the zovereign CLI")
    parser.add_argument("--context", help="Docker context of the installation, as given to zovereign --context")
    parser.add_argument("--config-dir", type=Path, help="Zovereign config folder, as given to zovereign --config-dir")
    parser.add_argument("--workdir", type=Path, default=Path.home() / "zipherd-acceptance")
    parser.add_argument("--timeout", type=int, default=3600, help="Seconds allowed for each sync")
    parser.add_argument("--restart", action="store_true", help="Also restart the node and check zipherd recovers")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    args.workdir = args.workdir.resolve()
    require(not args.workdir.exists(), f"{args.workdir} exists; choose a new --workdir")
    status = zovereign(args, "status")
    args.docker_context = args.context or status["context"]
    require_local_docker(args)

    server = zovereign(args, "connect", "--device", "server")
    require(server.get("enabled") is True,
            "Turn on wallet server mode first: zovereign connect --device server, then update --accept")
    require(server.get("address_history", {}).get("ok") is True,
            f"Address history check failed: {server.get('address_history')}")
    port = 18282 if args.testnet else 8282
    report = {"node_rpc": server["node_rpc"], "cookie_volume": server["cookie_volume"], "image": args.image}

    runtime = status["image"]
    args.workdir.mkdir(mode=0o700, parents=True)
    container = f"zipherd-acceptance-{int(time.time())}"
    try:
        # zipherd init already asks the node for its tip, so the settings come first.
        config = args.workdir / "zipherd.toml"
        config.write_text("\n".join(server["zipherd_toml"]) + "\n")
        config.chmod(0o600)
        as_owner(args, runtime, args.workdir, "chown", "-R", f"{ZIPHERD_USER}:{ZIPHERD_USER}", "/w")
        passphrase = secrets.token_urlsafe(24)
        mounts = ["-v", f"{args.workdir}:/data", "-v", f"{server['cookie_volume']}:/node:ro"]
        init = subprocess.run([*docker(args), "run", "--rm", "--network", "host", "-e", "ZIPHERD_PASSPHRASE",
                               *mounts, args.image, "init"], text=True, capture_output=True,
                              env={**os.environ, "ZIPHERD_PASSPHRASE": passphrase})
        require(init.returncode == 0, f"zipherd init failed: {init.stderr.strip()}")
        run(*docker(args), "run", "-d", "--name", container, "--label", "io.zovereign.acceptance=1",
            "--stop-timeout", "120", "--network", "host", *mounts, args.image)
        cookie_file = f"/w/{'test' if args.testnet else 'main'}/.cookie"
        deadline = time.monotonic() + args.timeout
        cookie = None
        while cookie is None and time.monotonic() < deadline:
            try:
                cookie = as_owner(args, runtime, args.workdir, "cat", cookie_file).strip()
            except RuntimeError:
                time.sleep(2)
        require(cookie, "zipherd did not write its RPC cookie")
        info = wait_synced(port, cookie, node_tip(args) - 2, deadline, "on first start")
        report["synced_height"] = info["blocks"]
        address = zipherd_rpc(port, cookie, "getnewaddress")
        require(isinstance(address, str) and address.startswith("utest1" if args.testnet else "u1"),
                f"Unexpected address {address!r}")
        report["address"] = address
        balances = zipherd_rpc(port, cookie, "getbalances")
        require(isinstance(balances, dict) and "mine" in balances, f"Unexpected balances {balances!r}")
        report["balances"] = balances
        if args.restart:
            # A node restart writes a new cookie; zipherd must pick it up by itself.
            before = node_cookie_digest(args, runtime, server["cookie_volume"])
            # zipherd keeps scanning until the node stops, so compare with the node's own tip.
            # At most one block can arrive between this read and the stop; the second one
            # after it can only come from the restarted node, through the new cookie.
            stopped_near = node_tip(args)
            zovereign(args, "repair", "--action", "restart", "--yes")
            deadline = time.monotonic() + args.timeout
            while not node_ready(args):
                require(time.monotonic() < deadline, "The node did not become ready after the restart")
                time.sleep(15)
            require(node_cookie_digest(args, runtime, server["cookie_volume"]) != before,
                    "The node's cookie did not change across the restart, so it proves nothing")
            # Only blocks found after the restart show zipherd reading the node with the new cookie.
            info = wait_synced(port, cookie, max(node_tip(args) - 2, stopped_near + 2),
                               deadline, "after the node restart")
            report["node_tip_before_restart"] = stopped_near
            report["after_restart_height"] = info["blocks"]
            report["cookie_rotated"] = True
            require(isinstance(zipherd_rpc(port, cookie, "getnewaddress"), str),
                    "zipherd could not create an address after the node restart")
        report["passed"] = True
    finally:
        subprocess.run([*docker(args), "rm", "-f", container], capture_output=True)
        subprocess.run([*docker(args), "run", "--rm", "--network", "none", "--entrypoint", "find",
                        "-v", f"{args.workdir}:/w", runtime, "/w", "-mindepth", "1", "-delete"],
                       capture_output=True)
        shutil.rmtree(args.workdir, ignore_errors=True)
    text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
