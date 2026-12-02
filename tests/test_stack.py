#!/usr/bin/env python3
"""Exercise bootstrap failure paths and the complete supervisor with small fixtures."""

from contextlib import ExitStack, contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import signal
import socket
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


MODULE = Path(os.environ.get("STACK_MODULE") or Path(__file__).resolve().parents[1] / "docker/stack.py")
spec = importlib.util.spec_from_file_location("stack", MODULE)
stack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stack)


def archive(entries):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as output:
        for name, data in entries.items():
            entry = tarfile.TarInfo(name)
            if isinstance(data, tarfile.TarInfo):
                entry = data
                output.addfile(entry)
            else:
                entry.size = len(data)
                output.addfile(entry, io.BytesIO(data))
    return subprocess.check_output(["zstd", "-q", "-c"], input=stream.getvalue())


@contextmanager
def publisher():
    state = {"files": {}, "requests": [], "truncate_once": False, "fail": False, "wrong_range": False, "ignore_range": False}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append((self.path, self.headers.get("Range")))
            if state["fail"]:
                self.send_error(503)
                return
            value = state["files"].get(self.path)
            if value is None:
                self.send_error(404)
                return
            total = len(value)
            offset, end = 0, total - 1
            byte_range = self.headers.get("Range")
            if state["ignore_range"]:
                byte_range = None
            if byte_range:
                offset, end = map(int, byte_range.removeprefix("bytes=").split("-"))
                end = min(end, total - 1)
            body = value[offset:end + 1]
            self.send_response(206 if byte_range else 200)
            if byte_range:
                returned_offset = offset + 1 if state["wrong_range"] else offset
                self.send_header("Content-Range", f"bytes {returned_offset}-{end}/{total}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if byte_range and state["truncate_once"]:
                state["truncate_once"] = False
                body = body[:len(body) // 2]
                self.close_connection = True
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_port}"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def fixtures(server):
    node = archive({"state/v32/mainnet/CURRENT": b"MANIFEST-000001\n",
                    "state/v32/mainnet/MANIFEST-000001": b"manifest",
                    "state/v32/mainnet/000001.sst": os.urandom(8192),
                    **{f"state/v32/mainnet/static_files/static_file_transactions_1_499999{ext}": b"fixture"
                       for ext in ("", ".conf", ".off", ".blk", ".sum")}})
    light = archive({"./db/main/blocks": os.urandom(8192), "./db/main/lengths": b"lengths"})
    node_info = {"network": "mainnet", "snapshot_kind": "archive", "roles": ["latest"], "height": 100,
                 "zakura_version": "1.9.0", "db_major": 32, "size_bytes": len(node),
                 "sha256": hashlib.sha256(node).hexdigest(), "url": server["url"] + "/node.tar.zst"}
    light_info = {"format_version": 1, "network": "mainnet", "lightwalletd_version": "v0.6.0",
                  "size": len(light), "sha256": hashlib.sha256(light).hexdigest(),
                  "snapshot_url": server["url"] + "/light.tar.zst"}
    server["files"].update({"/node.tar.zst": node, "/light.tar.zst": light,
                            "/node.json": json.dumps([node_info]).encode(),
                            "/light.json": json.dumps(light_info).encode()})


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "bootstrap").mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def test_selects_highest_compatible_archive_from_mixed_catalog(self):
        with publisher() as server:
            fixtures(server)
            item = json.loads(server["files"]["/node.json"])[0]
            older = {**item, "roles": ["monthly"], "height": "9",
                     "url": server["url"] + "/older.tar.zst"}
            newest = {**item, "roles": ["daily"], "height": "100"}
            incompatible = {**item, "db_major": 31, "zakura_version": "1.8.9", "height": 200}
            other_network = {**item, "network": "testnet", "height": 300}
            pruned = {**item, "snapshot_kind": "pruned", "height": 400}
            server["files"]["/node.json"] = json.dumps(
                [older, incompatible, None, newest, other_network, pruned]).encode()

            selected = stack.choose_snapshot("zakura", server["url"] + "/node.json")

            self.assertEqual(selected["url"], newest["url"])
            self.assertEqual(selected["height"], newest["height"])
            self.assertEqual(selected["manifest_url"], server["url"] + "/node.json")
            self.assertEqual(server["requests"], [("/node.json", None)])

    def test_bootstrap_restores_compatible_fallback_and_reuses_it_offline(self):
        with publisher() as server:
            fixtures(server)
            item = json.loads(server["files"]["/node.json"])[0]
            compatible = {**item, "roles": ["daily"], "zakura_version": "1.9.0-rc2"}
            incompatible = {**item, "db_major": 31, "zakura_version": "1.8.9", "height": 200,
                            "url": server["url"] + "/incompatible.tar.zst"}
            server["files"]["/node.json"] = json.dumps([incompatible, compatible]).encode()

            stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 2048, 0)

            marker = json.loads((self.root / "zakura/.bootstrap.json").read_text())
            self.assertEqual(marker["url"], compatible["url"])
            self.assertEqual(marker["zakura_version"], "1.9.0-rc2")
            self.assertEqual(marker["db_major"], 32)
            self.assertTrue(stack.valid_database("zakura", self.root / "zakura"))
            self.assertFalse(any(path == "/incompatible.tar.zst" for path, _ in server["requests"]))

            requests = list(server["requests"])
            server["fail"] = True
            stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 2048, 0)
            self.assertEqual(server["requests"], requests)

    def test_reuse_requires_v32_static_transaction_files(self):
        with publisher() as server:
            fixtures(server)
            url = server["url"] + "/node.json"
            stack.bootstrap("zakura", self.root, url, 65536, 0)
            segment = self.root / "zakura/state/v32/mainnet/static_files/static_file_transactions_1_499999"
            segment.unlink()
            server["requests"].clear()
            with self.assertRaisesRegex(stack.StackError, "incomplete"):
                stack.bootstrap("zakura", self.root, url, 65536, 0)
            self.assertTrue(segment.with_suffix(".off").is_file())
            self.assertEqual(server["requests"], [])

    def test_archive_requires_a_complete_first_transaction_segment(self):
        with publisher() as server:
            fixtures(server)
            stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 65536, 0)

        node = self.root / "zakura"
        files = node / "state/v32/mainnet/static_files"
        first = files / "static_file_transactions_1_499999"
        later = files / "static_file_transactions_500000_999999"
        extensions = ("", ".conf", ".off", ".blk", ".sum")
        for ext in extensions:
            later.with_suffix(ext).write_bytes(b"fixture")
        for ext in extensions:
            with self.subTest(missing=ext):
                part = first.with_suffix(ext)
                data = part.read_bytes()
                part.unlink()
                self.assertFalse(stack.valid_database("zakura", node))
                part.write_bytes(data)

        for ext in extensions:
            first.with_suffix(ext).rename(files / f"static_file_transactions_0_499999{ext}")
        self.assertTrue(stack.valid_database("zakura", node))

    def test_legacy_installation_is_preserved(self):
        with publisher() as server:
            fixtures(server)
            url = server["url"] + "/node.json"
            item = stack.choose_snapshot("zakura", url)
            target = self.root / "zakura"
            old_db = target / "state/v30/mainnet"
            old_db.mkdir(parents=True)
            (old_db / "CURRENT").write_text("MANIFEST-000001")
            marker = target / ".bootstrap.json"
            stack.write_json(marker, {**item, "db_major": 30, "zakura_version": "1.8.7"})
            original = marker.read_bytes()
            server["requests"].clear()
            with self.assertRaisesRegex(stack.StackError, "database major"):
                stack.bootstrap("zakura", self.root, url, 65536, 0)
            self.assertEqual(marker.read_bytes(), original)
            self.assertEqual((old_db / "CURRENT").read_text(), "MANIFEST-000001")
            self.assertEqual(server["requests"], [])

    def test_no_compatible_archive_fails_before_pinning_or_downloading(self):
        with publisher() as server:
            fixtures(server)
            item = json.loads(server["files"]["/node.json"])[0]
            server["files"]["/node.json"] = json.dumps([
                {**item, "db_major": 31},
                {**item, "network": "testnet"},
                {**item, "snapshot_kind": "pruned"},
                None,
            ]).encode()

            with self.assertRaisesRegex(stack.StackError, "No compatible mainnet archive.*database major 32"):
                stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 2048, 0)

            self.assertEqual(server["requests"], [("/node.json", None)])
            self.assertFalse((self.root / "bootstrap/zakura.json").exists())
            self.assertFalse((self.root / "bootstrap/zakura.tar.zst.part").exists())
            self.assertFalse((self.root / "zakura").exists())

    def test_selected_compatible_archive_still_requires_valid_metadata(self):
        with publisher() as server:
            fixtures(server)
            item = json.loads(server["files"]["/node.json"])[0]
            older = {**item, "roles": ["monthly"], "height": 90}
            for field, value, error in (
                ("height", None, "snapshot height"),
                ("height", -1, "snapshot height"),
                ("height", True, "snapshot height"),
                ("height", "invalid", "snapshot height"),
                ("sha256", "invalid", "SHA-256"),
                ("url", "file:///tmp/snapshot", "HTTP or HTTPS"),
                ("size_bytes", 0, "snapshot size"),
            ):
                with self.subTest(field=field, value=value):
                    invalid = {**item, "roles": ["daily"], field: value}
                    server["files"]["/node.json"] = json.dumps([older, invalid]).encode()
                    with self.assertRaisesRegex(stack.StackError, error):
                        stack.choose_snapshot("zakura", server["url"] + "/node.json")

            self.assertTrue(all(path == "/node.json" for path, _ in server["requests"]))

    def test_both_snapshots_restore_and_restart_offline(self):
        with publisher() as server:
            fixtures(server)
            for kind, name in (("zakura", "node"), ("lightwalletd", "light")):
                stack.bootstrap(kind, self.root, server["url"] + f"/{name}.json", 2048, 0)
                self.assertTrue(stack.valid_database(kind, self.root / kind))
                self.assertTrue((self.root / kind / ".bootstrap.json").is_file())
                self.assertFalse((self.root / "bootstrap" / f"{kind}.tar.zst.part").exists())
            count = len(server["requests"])
            server["fail"] = True
            for kind, name in (("zakura", "node"), ("lightwalletd", "light")):
                stack.bootstrap(kind, self.root, server["url"] + f"/{name}.json", 2048, 0)
            self.assertEqual(len(server["requests"]), count)

    def test_resumes_pinned_download_and_retries_truncated_ranges(self):
        with publisher() as server, patch.object(stack.time, "sleep"), patch.dict(os.environ, {"DOWNLOAD_WORKERS": "1"}):
            fixtures(server)
            manifest = server["url"] + "/node.json"
            item = stack.choose_snapshot("zakura", manifest)
            cache = self.root / "bootstrap"
            stack.write_json(cache / "zakura.json", item)
            (cache / "zakura.tar.zst.part").write_bytes(server["files"]["/node.tar.zst"][:2048])
            server["files"]["/node.json"] = b"[]"
            server["requests"].clear()
            server["truncate_once"] = True
            stack.bootstrap("zakura", self.root, manifest, 2048, 0)
            ranges = [value for path, value in server["requests"] if path == "/node.tar.zst"]
            self.assertEqual(ranges[0], "bytes=2048-4095")
            self.assertEqual(ranges[1], ranges[0])
            self.assertNotIn(("/node.json", None), server["requests"])
            self.assertTrue(stack.valid_database("zakura", self.root / "zakura"))

    def test_wrong_checksum_never_installs_database(self):
        with publisher() as server:
            fixtures(server)
            manifest = json.loads(server["files"]["/light.json"])
            manifest["sha256"] = "0" * 64
            server["files"]["/light.json"] = json.dumps(manifest).encode()
            with self.assertRaisesRegex(stack.StackError, "checksum mismatch"):
                stack.bootstrap("lightwalletd", self.root, server["url"] + "/light.json", 65536, 0)
            self.assertFalse((self.root / "lightwalletd").exists())
            self.assertFalse((self.root / "bootstrap/lightwalletd.tar.zst.part").exists())

    def test_parallel_ranges_commit_in_order_and_clean_prefetch_files(self):
        with publisher() as server:
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            source = self.root / "bootstrap/zakura.tar.zst.part"
            stack.download(item, source, 1024, 0, workers=3)
            self.assertEqual(source.read_bytes(), server["files"]["/node.tar.zst"])
            self.assertEqual(list(source.parent.glob(source.name + ".range-*")), [])
            self.assertEqual(len(stack.CHILDREN), 0)

    def test_incorrect_ranges_never_append_to_cached_archive(self):
        with publisher() as server, patch.object(stack.time, "sleep"):
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            source = self.root / "bootstrap/zakura.tar.zst.part"
            prefix = server["files"]["/node.tar.zst"][:2048]
            source.write_bytes(prefix)
            server["wrong_range"] = True
            with self.assertRaisesRegex(stack.StackError, "incorrect HTTP byte range"):
                stack.download(item, source, 2048, 0)
            self.assertEqual(source.read_bytes(), prefix)

    def test_disk_space_failure_prevents_archive_download(self):
        with publisher() as server:
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            with patch.object(stack.shutil, "disk_usage", return_value=type("Disk", (), {"free": 0})()):
                with self.assertRaisesRegex(stack.StackError, "Insufficient free disk"):
                    stack.download(item, self.root / "bootstrap/zakura.tar.zst.part", 2048, 0)
            self.assertFalse(any(path == "/node.tar.zst" for path, _ in server["requests"]))

    def test_server_ignoring_ranges_is_bounded_and_prefetch_is_cleaned(self):
        with publisher() as server, patch.object(stack.time, "sleep"):
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            source = self.root / "bootstrap/zakura.tar.zst.part"
            server["ignore_range"] = True
            with self.assertRaises(stack.StackError):
                stack.download(item, source, 1024, 0, workers=3)
            self.assertEqual(source.stat().st_size, 0)
            self.assertEqual(list(source.parent.glob(source.name + ".range-*")), [])
            self.assertEqual(len(stack.CHILDREN), 0)

    def test_version_and_network_mismatches_fail_before_archive_download(self):
        with publisher() as server:
            fixtures(server)
            for field, bad in (("lightwalletd_version", "v0.5.4"), ("network", "testnet")):
                manifest = json.loads(server["files"]["/light.json"])
                manifest[field] = bad
                server["files"]["/invalid.json"] = json.dumps(manifest).encode()
                with self.assertRaises(stack.StackError):
                    stack.choose_snapshot("lightwalletd", server["url"] + "/invalid.json")
            manifest = json.loads(server["files"]["/node.json"])
            manifest[0]["db_major"] = 31
            server["files"]["/invalid.json"] = json.dumps(manifest).encode()
            with self.assertRaisesRegex(stack.StackError, "database major"):
                stack.choose_snapshot("zakura", server["url"] + "/invalid.json")
            self.assertTrue(all(value is None for _, value in server["requests"]))

    def test_existing_unmanaged_data_is_preserved(self):
        target = self.root / "lightwalletd"
        target.mkdir()
        existing = target / "keep-me"
        existing.write_text("valuable data")
        with self.assertRaisesRegex(stack.StackError, "refusing to overwrite"):
            stack.bootstrap("lightwalletd", self.root, "http://unused", 4096, 0)
        self.assertEqual(existing.read_text(), "valuable data")

    def test_unsafe_tar_members_are_rejected(self):
        link = tarfile.TarInfo("db/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "../../escape"
        for entries in ({"../escape": b"bad"}, {"/tmp/escape": b"bad"}, {"db/link": link}):
            with self.subTest(entries=entries):
                source = self.root / "unsafe.tar.zst"
                source.write_bytes(archive(entries))
                staging = self.root / "staging"
                staging.mkdir(exist_ok=True)
                with self.assertRaises(stack.StackError):
                    stack.extract("lightwalletd", source, staging, 0)
                self.assertFalse((self.root / "escape").exists())

    def test_missing_database_cleans_staging_but_keeps_download(self):
        with publisher() as server:
            fixtures(server)
            body = archive({"db/main/other": b"not a database"})
            manifest = json.loads(server["files"]["/light.json"])
            manifest.update(size=len(body), sha256=hashlib.sha256(body).hexdigest())
            server["files"].update({"/light.tar.zst": body, "/light.json": json.dumps(manifest).encode()})
            with self.assertRaisesRegex(stack.StackError, "expected lightwalletd"):
                stack.bootstrap("lightwalletd", self.root, server["url"] + "/light.json", 65536, 0)
            self.assertFalse((self.root / "lightwalletd").exists())
            self.assertFalse((self.root / "bootstrap/lightwalletd.restore").exists())
            self.assertTrue((self.root / "bootstrap/lightwalletd.tar.zst.part").exists())

    def test_health_checks_rpc_and_real_compact_block_method(self):
        info = {"chain": "main", "pruned": False, "blocks": 100, "estimatedheight": 100}
        with patch.object(stack, "blockchain_info", return_value=info), patch.object(stack, "grpc", side_effect=[{"chainName": "main"}, {"height": "99"}]) as grpc:
            self.assertEqual(stack.health(), 99)
            self.assertEqual(grpc.call_args_list[-1].args, ("GetBlock", {"height": 99}))
        with patch.object(stack, "blockchain_info", return_value={**info, "estimatedheight": 200}), patch.object(stack, "grpc") as grpc:
            with self.assertRaisesRegex(stack.StackError, "catching up"):
                stack.health()
            grpc.assert_not_called()

    def test_local_tls_health_probe_uses_tls_transport(self):
        with patch.dict(os.environ, {"TLS_CERT": "/tls/fullchain.pem"}), patch.object(stack, "command", return_value=b'{"chainName":"main"}') as command:
            self.assertEqual(stack.grpc("GetLightdInfo")["chainName"], "main")
            args = command.call_args.args[0]
            self.assertIn("-insecure", args)
            self.assertNotIn("-plaintext", args)


FAKE_SERVICE = '''#!/usr/bin/env python3
from http.server import BaseHTTPRequestHandler, HTTPServer
import json, os, pathlib, signal, sys, time
name = pathlib.Path(sys.argv[0]).name
root = pathlib.Path(os.environ['DATA_DIR'])
def event(kind):
    with (root / 'events').open('a') as out:
        out.write(json.dumps({'name':name,'kind':kind,'pid':os.getpid(),'args':sys.argv[1:],
                              'rpc':os.environ.get('ZAKURA_RPC__LISTEN_ADDR'),'uid':os.getuid()})+'\\n')
def shutdown(*_args):
    event('stop')
    sys.exit(0)
signal.signal(signal.SIGTERM, shutdown)
event('start')
if name == 'zakurad':
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            body=json.dumps({'result':{'chain':'main','pruned':False,'blocks':100,'estimatedheight':100}}).encode()
            self.send_response(200); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
        def log_message(self,*_args): pass
    HTTPServer(('127.0.0.1',8232),Handler).serve_forever()
else:
    while True: time.sleep(1)
'''


@unittest.skipUnless(shutil.which("zakurad"), "requires the real Zakura binary in the runtime image")
class RealBinaryTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("lightwalletd"), "requires packaged runtime")
    def test_invalid_wallet_limits_stop_before_bootstrap(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = subprocess.run(
                [sys.executable, str(MODULE), "run"], text=True, capture_output=True, timeout=10,
                env={**os.environ, "DATA_DIR": temporary,
                     "ZOVEREIGN_MAX_ACTIVE_RPCS": "4", "ZOVEREIGN_MAX_BLOCK_SCANS": "4"})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ZOVEREIGN_MAX_BLOCK_SCANS must be below", result.stderr + result.stdout)
            self.assertEqual(list((root / "bootstrap").iterdir()), [])

    @unittest.skipUnless(shutil.which("lightwalletd") and shutil.which("grpcurl"), "requires packaged runtime")
    def test_wallet_limits_on_both_transports(self):
        for transport, server_flag in [("-plaintext", "--no-tls-very-insecure"),
                                       ("-insecure", "--gen-cert-very-insecure")]:
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
                # Both real services are reachable only on loopback inside the disposable test runtime.
                with socket.socket() as first, socket.socket() as second:
                    first.bind(("127.0.0.1", 0))
                    second.bind(("127.0.0.1", 0))
                    endpoint = f"127.0.0.1:{first.getsockname()[1]}"
                    metrics = f"127.0.0.1:{second.getsockname()[1]}"
                server = subprocess.Popen([
                    "lightwalletd", "--darkside-very-insecure", server_flag, "--log-level=5",
                    f"--data-dir={tmp}", f"--log-file={tmp}/lightd.log", f"--grpc-bind-addr={endpoint}",
                    f"--http-bind-addr={metrics}"], start_new_session=True, stdout=subprocess.DEVNULL,
                    env={**os.environ, "ZOVEREIGN_MAX_ACTIVE_RPCS": "3", "ZOVEREIGN_MAX_BLOCK_SCANS": "1"})
                cleanup.callback(stack.stop, server, grace=5)
                service = "cash.z.wallet.sdk.rpc."
                base = ["grpcurl", transport, "-max-time", "5"]
                proto = str(Path(tmp) / "wallet.pb")
                for _ in range(100):
                    self.assertIsNone(server.poll(), "lightwalletd failed to start")
                    desc = subprocess.run([*base, "-protoset-out", proto, endpoint, "describe",
                                           service + "CompactTxStreamer"], capture_output=True)
                    if desc.returncode == 0:
                        break
                    time.sleep(.05)
                self.assertEqual(desc.returncode, 0, desc.stderr)
                for method, data in [("Reset", {"saplingActivation": 1, "branchID": "76b809bb", "chainName": "main"}),
                                     ("StageBlocksCreate", {"height": 1, "count": 6, "nonce": 1}),
                                     ("ApplyStaged", {"height": 6})]:
                    result = subprocess.run([*base, "-d", json.dumps(data), endpoint,
                                             service + "DarksideStreamer/" + method], capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                client = [*base, "-protoset", proto]
                def rpc(method, data=None, verbose=False):
                    return subprocess.run([*client, *(["-v"] if verbose else []), "-d", json.dumps(data or {}),
                                           endpoint, service + "CompactTxStreamer/" + method],
                                          text=True, capture_output=True, timeout=8)

                def hold_request():
                    child = subprocess.Popen(["grpcurl", transport, "-protoset", proto, "-d", "@", endpoint,
                                              service + "CompactTxStreamer/GetTaddressBalanceStream"],
                                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                             start_new_session=True)
                    cleanup.callback(child.stdin.close)
                    cleanup.callback(stack.stop, child, grace=2)
                    child.stdin.write(json.dumps({"address": "t" + "1" * 34}).encode() + b"\n")
                    child.stdin.flush()
                    return child

                held = [hold_request() for _ in range(3)]
                # Allow every stream to enter its handler before probing for overload.
                for _ in range(100):
                    if Path(tmp, "lightd.log").read_text().count("gRPC GetTaddressBalanceStream(") >= 3:
                        break
                    self.assertTrue(all(child.poll() is None for child in held))
                    time.sleep(.05)
                result = rpc("GetLightdInfo")
                self.assertIn("ResourceExhausted", result.stderr)
                # Close one stream. The other two stay active while a wallet catches up.
                held[0].stdin.close()
                held[0].wait(timeout=5)
                result = rpc("GetLightdInfo", verbose=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("x-zovereign-max-active-rpcs: 3", result.stdout.lower())
                self.assertIn("x-zovereign-max-block-scans: 1", result.stdout.lower())
                result = rpc("GetBlockRange", {"start": {"height": 1}, "end": {"height": 6}})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([int(n) for n in re.findall(r'"height":\s*"(\d+)"', result.stdout)],
                                 list(range(1, 7)))

    def test_wrapper_environment_does_not_break_zakura_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "offline.toml"
            config.write_text("[network]\ninitial_mainnet_peers = []\n")
            output_path = root / "node.log"
            with patch.dict(os.environ, {"ZAKURA_DB_MAJOR": "32", "ZAKURA_VERSION": "1.9.0", "ZAKURA_SNAPSHOT_MANIFEST": "http://example.invalid/snapshots.json"}):
                env = stack.zakura_environment(root)
            with output_path.open("w") as output:
                process = subprocess.Popen(["zakurad", "--config", str(config), "start"], env=env,
                                           stdout=output, stderr=subprocess.STDOUT)
                try:
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
                    else:
                        self.fail(output_path.read_text())
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            self.assertNotIn("Configuration error", output_path.read_text())

    @unittest.skipUnless(shutil.which("lightwalletd") and os.getuid() == 0, "requires runtime image and root to select UID 10001")
    def test_real_lightwalletd_can_log_after_privilege_drop(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            root.chmod(0o755)
            data = root / "data"
            data.mkdir()
            os.chown(data, 10001, 10001)
            code = '''
import sys, time
sys.path.insert(0, sys.argv[1])
import stack
process = stack.start_lightwalletd([
    'lightwalletd', '--darkside-very-insecure', '--no-tls-very-insecure',
    '--grpc-bind-addr=127.0.0.1:0', '--http-bind-addr=127.0.0.1:0',
    '--data-dir=' + sys.argv[2], '--log-file=/dev/stdout', '--log-level=4'])
try:
    time.sleep(3)
    assert process.poll() is None, 'real lightwalletd exited during startup'
finally:
    stack.stop(process, grace=5)
    for thread in stack.LOG_THREADS: thread.join(timeout=2)
'''
            result = subprocess.run([sys.executable, "-c", code, str(MODULE.parent), str(data)],
                                    user=10001, group=10001, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout.decode())
            self.assertIn(b"Starting lightwalletd process", result.stdout)


class SupervisorTests(unittest.TestCase):
    def test_bootstrap_shutdown_restart_and_child_failure(self):
        with tempfile.TemporaryDirectory() as temporary, publisher() as server:
            fixtures(server)
            base = Path(temporary)
            base.chmod(0o755)
            binaries = base / "bin"
            binaries.mkdir()
            for name in ("zakurad", "lightwalletd"):
                path = binaries / name
                path.write_text(FAKE_SERVICE)
                path.chmod(0o755)
            data = base / "data"
            env = {**os.environ, "PATH": str(binaries) + ":" + os.environ["PATH"], "DATA_DIR": str(data),
                   "ZAKURA_SNAPSHOT_MANIFEST": server["url"] + "/node.json",
                   "LIGHTWALLETD_SNAPSHOT_MANIFEST": server["url"] + "/light.json",
                   "DISK_RESERVE_GIB": "0", "RPC_READY_TIMEOUT": "20"}
            log_file = base / "output.log"

            def events():
                path = data / "events"
                return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

            def wait_for(predicate):
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if predicate():
                        return
                    time.sleep(0.1)
                self.fail(log_file.read_text())

            with log_file.open("w") as output:
                process = subprocess.Popen([sys.executable, str(MODULE), "run"], env=env, stdout=output, stderr=output)
                try:
                    wait_for(lambda: any(item["name"] == "lightwalletd" and item["kind"] == "start" for item in events()))
                    started = [item for item in events() if item["kind"] == "start"]
                    self.assertEqual([item["name"] for item in started], ["zakurad", "lightwalletd"])
                    self.assertEqual(started[0]["rpc"], "127.0.0.1:8232")
                    self.assertNotEqual(started[0]["uid"], 0)
                    second = subprocess.run([sys.executable, str(MODULE), "run"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)
                    self.assertEqual(second.returncode, 1)
                    self.assertIn(b"Another stack is already using this data volume", second.stdout)
                    process.send_signal(signal.SIGTERM)
                    self.assertEqual(process.wait(timeout=15), 0)
                    self.assertEqual(sum(item["kind"] == "stop" for item in events()), 2)
                    requests = len(server["requests"])
                    server["fail"] = True
                    process = subprocess.Popen([sys.executable, str(MODULE), "run"], env=env, stdout=output, stderr=output)
                    wait_for(lambda: sum(item["name"] == "lightwalletd" and item["kind"] == "start" for item in events()) == 2)
                    self.assertEqual(len(server["requests"]), requests)
                    child = [item for item in events() if item["name"] == "lightwalletd" and item["kind"] == "start"][-1]
                    os.kill(child["pid"], signal.SIGTERM)
                    self.assertEqual(process.wait(timeout=15), 1)
                    self.assertEqual(sum(item["name"] == "zakurad" and item["kind"] == "stop" for item in events()), 2)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=15)


if __name__ == "__main__":
    unittest.main(verbosity=2)
