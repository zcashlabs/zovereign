#!/usr/bin/env python3
"""Exercise bootstrap failure paths and the complete supervisor with small fixtures."""

import atexit
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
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


def ensure_native_extractor():
    """Compile docker/extract.rs for local host test runs when not already in the container PATH."""
    existing = shutil.which("zovereign-extract")
    if existing:
        return Path(existing)
    source = MODULE.parent / "extract.rs"
    rustc = shutil.which("rustc")
    if not source.is_file() or not rustc:
        return None
    build_dir = tempfile.TemporaryDirectory()
    atexit.register(build_dir.cleanup)
    binary = Path(build_dir.name) / "zovereign-extract"
    subprocess.run(
        [rustc, "--edition=2021", "-D", "warnings", "-C", "opt-level=2", str(source), "-o", str(binary)],
        check=True,
    )
    os.environ["PATH"] = f"{build_dir.name}{os.pathsep}{os.environ.get('PATH', '')}"
    return binary


NATIVE_EXTRACTOR = ensure_native_extractor()


def archive(entries, tar_format=tarfile.DEFAULT_FORMAT):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tar_format) as output:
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
    state = {"files": {}, "requests": [], "user_agents": [], "reject_default_python_ua": False,
             "truncate_once": False, "fail": False, "wrong_range": False,
             "ignore_range": False, "fail_ranges": set(), "hold_range": None, "hold_entered": threading.Event(),
             "hold_release": threading.Event()}
    request_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            byte_range = self.headers.get("Range")
            user_agent = self.headers.get("User-Agent")
            with request_lock:
                state["requests"].append((self.path, byte_range))
                state["user_agents"].append((self.path, user_agent))
            if state["reject_default_python_ua"] and (not user_agent or user_agent.startswith("Python-urllib")):
                self.send_error(403)
                return
            if state["fail"] or byte_range in state["fail_ranges"]:
                self.send_error(503)
                return
            if byte_range and byte_range == state["hold_range"]:
                state["hold_entered"].set()
                state["hold_release"].wait(timeout=10)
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
    node = archive({"state/v35/mainnet/CURRENT": b"MANIFEST-000001\n",
                    "state/v35/mainnet/MANIFEST-000001": b"manifest",
                    "state/v35/mainnet/000001.sst": os.urandom(8192),
                    **{f"state/v35/mainnet/static_files/static_file_transactions_1_499999{ext}": b"fixture"
                       for ext in ("", ".conf", ".off", ".blk", ".sum")}})
    node_info = {"network": "mainnet", "snapshot_kind": "archive", "roles": ["latest"], "height": 100,
                 "zakura_version": "1.9.3", "db_major": 35, "size_bytes": len(node),
                 "sha256": hashlib.sha256(node).hexdigest(), "url": server["url"] + "/node.tar.zst"}
    server["files"].update({"/node.tar.zst": node,
                            "/node.json": json.dumps([node_info]).encode()})


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "bootstrap").mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def migration_source(self, original):
        target = self.root / "zakura"
        db = target / "state/v32/mainnet"
        jars = db / "static_files"
        jars.mkdir(parents=True)
        for name, content in (("CURRENT", "MANIFEST-000004\n"), ("IDENTITY", "test-db"),
                              ("version", "32.0.0"), ("MANIFEST-000004", "manifest")):
            (db / name).write_text(content)
        for ext in ("", ".conf", ".off", ".blk", ".sum"):
            (jars / f"static_file_transactions_1_499999{ext}").write_bytes(b"fixture")
        (self.root / ".stack.lock").touch()
        (self.root / "ztreamer-index").mkdir()
        (self.root / "ztreamer-index/data.mdb").write_bytes(b"test index")
        (self.root / "identity").mkdir()
        (self.root / "identity/node").write_bytes(b"node identity")
        stack.write_json(target / ".bootstrap.json", {"network": "mainnet", "snapshot_kind": "archive",
                         "db_major": original, "sha256": "a"*64, "size": 100, "url": "https://example.invalid/original"})
        return db

    def test_old_marker_is_not_a_migration_request(self):
        db = self.migration_source(30)
        marker = self.root / "zakura/.bootstrap.json"
        original = marker.read_bytes()
        with patch.dict(os.environ, {"ZAKURA_DB_MAJOR": "32"}):
            stack.bootstrap("zakura", self.root, "invalid", 100, 0)
            (db / "CURRENT").write_text("MANIFEST-999999")
            with self.assertRaises(stack.StackError):
                stack.bootstrap("zakura", self.root, "invalid", 100, 0)
        self.assertEqual(original, marker.read_bytes())
        with self.assertRaisesRegex(stack.StackError, "migrate"):
            stack.bootstrap("zakura", self.root, "invalid", 100, 0)

    @unittest.skipUnless(sys.platform == "linux", "GNU cp and du run in the Linux runtime")
    def test_copy_migrate_and_reopen_both_provenances(self):
        self.migration_source(32)
        marker = self.root / "zakura/.bootstrap.json"
        for original in (30, 32):
            stack.write_json(marker, {**json.loads(marker.read_text()), "db_major": original})
            with tempfile.TemporaryDirectory() as temp, patch.object(stack.shutil, "disk_usage") as usage:
                dest = Path(temp)
                usage.return_value.free = 1
                self.assertFalse(stack.migration(self.root, dest)["sufficient_space"])
                with self.assertRaisesRegex(stack.StackError, "needs"):
                    stack.migration(self.root, dest, True)
                self.assertFalse(list(dest.iterdir()))
                usage.return_value.free = 30*1024**3
                with patch.object(stack.subprocess, "run", side_effect=OSError("interruption")), \
                        patch.object(stack.subprocess, "check_output", return_value=b"1024"):
                    with self.assertRaisesRegex(OSError, "interruption"):
                        stack.migration(self.root, dest, True)
                self.assertFalse((dest / ".migration-35.json").exists())
                stack.migration(self.root, dest, True)
                stack.bootstrap("zakura", dest, "invalid", 100, 0)
                # Simulate Zakura's native directory move, not a real chain conversion.
                new = dest / "zakura/state/v35/mainnet"
                new.parent.mkdir()
                (dest / "zakura/state/v32/mainnet").rename(new)
                (new / "version").write_text("35.0.0")
                stack.bootstrap("zakura", dest, "invalid", 100, 0)
                self.assertEqual((dest / "zakura/.bootstrap.json").read_bytes(), marker.read_bytes())
                self.assertEqual((dest / "identity/node").read_bytes(), b"node identity")
                self.assertEqual((dest / "ztreamer-index/data.mdb").read_bytes(), b"test index")
                self.assertTrue((self.root / "zakura/state/v32/mainnet").is_dir())
                with patch.dict(os.environ, {"ZAKURA_DB_MAJOR":"32"}), self.assertRaises(stack.StackError):
                    stack.bootstrap("zakura", dest, "invalid", 100, 0)

    def test_network_isolation_before_writes(self):
        with patch.dict(os.environ, {"ZOVEREIGN_NETWORK": "testnet"}, clear=True):
            with self.assertRaisesRegex(stack.StackError, "empty"):
                stack.check_volume(self.root)
            self.assertFalse((self.root / ".network.json").exists())
            (self.root / "bootstrap").rmdir()
            stack.check_volume(self.root)
            self.assertEqual(stack.zakura_environment(self.root)["ZAKURA_NETWORK__NETWORK"], "Testnet")
            stack.write_json(self.root / ".network.json", {"network":"testnet"})
            stack.check_volume(self.root)
            with patch.dict(os.environ, {"ZTREAMER_REPLICATE_FROM":"https://snapshot.ztreamer.sh/mainnet"}):
                with self.assertRaises(stack.StackError):
                    stack.check_volume(self.root)
        with self.assertRaisesRegex(stack.StackError, "another network"):
            stack.check_volume(self.root)

    def test_consensus_at_activation_and_capability_flags(self):
        node = {"chain": "test", "blocks": 4726000, "estimatedheight": 4726000,
                "consensus": {"chaintip": "42e13092"},
                "upgrades": {"77190ad9": {"name":"NU7", "activationheight":4000000},
                             "42e13092": {"name":"NU8", "activationheight":4726000}}}
        light = {"chainName":"test", "blockHeight":"4725999", "consensusBranchId":"77190ad9",
                 "upgradeName":"NU8", "upgradeHeight":"4726000",
                 "pqTransparentSupport": True, "pqCompactSupport": False}
        with patch.dict(os.environ, {"ZOVEREIGN_NETWORK":"testnet"}):
            result = stack.consensus(node, light)
            self.assertEqual(result["state"], "matched")
            self.assertTrue(result["pq_transparent"])
            self.assertFalse(result["pq_compact"])
            self.assertIsNone(stack.consensus(node, {})["pq_transparent"])
            self.assertEqual(stack.consensus(node, {})["state"], "unknown")
            for key, value in (("consensusBranchId", "42e13092"), ("chainName","main"), ("upgradeHeight","4726001")):
                with patch.object(stack, "blockchain_info", return_value=node), \
                        patch.object(stack, "grpc", return_value={**light, key:value}):
                    with self.assertRaises(stack.StackError):
                        stack.health()
            self.assertEqual(stack.consensus(node, {**light, "blockHeight":4725000})["state"], "catching_up")
            at = {**light, "blockHeight":4726000, "consensusBranchId":"42e13092", "upgradeName":"", "upgradeHeight":"0"}
            self.assertEqual(stack.consensus(node, at)["state"], "matched")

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
            compatible = {**item, "roles": ["daily"], "zakura_version": "1.9.3-rc2"}
            incompatible = {**item, "db_major": 31, "zakura_version": "1.8.9", "height": 200,
                            "url": server["url"] + "/incompatible.tar.zst"}
            server["files"]["/node.json"] = json.dumps([incompatible, compatible]).encode()

            stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 2048, 0)

            marker = json.loads((self.root / "zakura/.bootstrap.json").read_text())
            self.assertEqual(marker["url"], compatible["url"])
            self.assertEqual(marker["zakura_version"], "1.9.3-rc2")
            self.assertEqual(marker["db_major"], 35)
            self.assertTrue(stack.valid_database("zakura", self.root / "zakura"))
            self.assertFalse(any(path == "/incompatible.tar.zst" for path, _ in server["requests"]))

            requests = list(server["requests"])
            server["fail"] = True
            stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 2048, 0)
            self.assertEqual(server["requests"], requests)

    def test_reuse_requires_v35_static_transaction_files(self):
        with publisher() as server:
            fixtures(server)
            url = server["url"] + "/node.json"
            stack.bootstrap("zakura", self.root, url, 65536, 0)
            segment = self.root / "zakura/state/v35/mainnet/static_files/static_file_transactions_1_499999"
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
        files = node / "state/v35/mainnet/static_files"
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

            with self.assertRaisesRegex(stack.StackError, "No compatible mainnet archive.*database major 35"):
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

    def test_zakura_snapshot_restores_and_restarts_offline(self):
        with publisher() as server:
            fixtures(server)
            stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 2048, 0)
            self.assertTrue(stack.valid_database("zakura", self.root / "zakura"))
            self.assertTrue((self.root / "zakura/.bootstrap.json").is_file())
            self.assertFalse((self.root / "bootstrap/zakura.tar.zst.part").exists())
            count = len(server["requests"])
            server["fail"] = True
            stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 2048, 0)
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
            manifest = json.loads(server["files"]["/node.json"])
            manifest[0]["sha256"] = "0" * 64
            server["files"]["/node.json"] = json.dumps(manifest).encode()
            with self.assertRaisesRegex(stack.StackError, "checksum mismatch"):
                stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 65536, 0)
            self.assertFalse((self.root / "zakura").exists())
            self.assertFalse((self.root / "bootstrap/zakura.tar.zst.part").exists())

    def test_parallel_ranges_commit_in_order_and_clean_prefetch_files(self):
        with publisher() as server:
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            source = self.root / "bootstrap/zakura.tar.zst.part"
            stack.download(item, source, 1024, 0, workers=3)
            self.assertEqual(source.read_bytes(), server["files"]["/node.tar.zst"])
            self.assertEqual(list(source.parent.glob(source.name + ".range-*")), [])
            self.assertEqual(list(source.parent.glob(source.name + ".headers-*")), [])
            self.assertFalse(stack.ranges_metadata_path(source).exists())
            self.assertEqual(len(stack.CHILDREN), 0)

    def test_work_stealing_completes_later_ranges_while_early_range_is_slow(self):
        with publisher() as server:
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            source = self.root / "bootstrap/zakura.tar.zst.part"
            server["hold_range"] = "bytes=0-1023"

            def release_once_later_ranges_finish():
                self.assertTrue(server["hold_entered"].wait(timeout=5))
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    requested = {rng for path, rng in server["requests"] if path == "/node.tar.zst"}
                    # With workers=2, a FIFO queue could never advance past bytes=1024-2047 while
                    # bytes=0-1023 is held; work-stealing pulls subsequent ranges immediately.
                    if {"bytes=1024-2047", "bytes=2048-3071", "bytes=3072-4095"}.issubset(requested):
                        server["hold_release"].set()
                        return
                    time.sleep(0.02)
                server["hold_release"].set()
                self.fail(f"Sibling worker stalled on head-of-line range: {server['requests']}")

            watcher = threading.Thread(target=release_once_later_ranges_finish, daemon=True)
            watcher.start()
            stack.download(item, source, 1024, 0, workers=2)
            watcher.join(timeout=5)
            self.assertEqual(source.read_bytes(), server["files"]["/node.tar.zst"])
            self.assertFalse(stack.ranges_metadata_path(source).exists())
            self.assertEqual(len(stack.CHILDREN), 0)

    def test_interrupted_out_of_order_ranges_persist_and_resume_only_gaps(self):
        real_sleep = time.sleep
        with publisher() as server, patch.object(stack.time, "sleep", side_effect=lambda _: real_sleep(0.01)):
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            source = self.root / "bootstrap/zakura.tar.zst.part"
            meta = stack.ranges_metadata_path(source)
            # Fail the first and fourth chunks while letting the remaining three chunks succeed out of order.
            server["fail_ranges"] = {"bytes=0-2047", "bytes=6144-8191"}
            with self.assertRaises(stack.StackError):
                stack.download(item, source, 2048, 0, workers=5)
            self.assertTrue(meta.is_file())
            saved = json.loads(meta.read_text())
            self.assertEqual(saved["intervals"], [[2048, 6144], [8192, len(server["files"]["/node.tar.zst"])]])

            # Resume: only the two missing gaps may be requested over HTTP.
            server["fail_ranges"].clear()
            server["requests"].clear()
            stack.download(item, source, 2048, 0, workers=5)
            resumed_ranges = {rng for path, rng in server["requests"] if path == "/node.tar.zst"}
            self.assertEqual(resumed_ranges, {"bytes=0-2047", "bytes=6144-8191"})
            self.assertEqual(source.read_bytes(), server["files"]["/node.tar.zst"])
            self.assertFalse(meta.exists())

    def test_crash_mid_pwrite_re_downloads_uncheckpointed_bytes_on_resume(self):
        with publisher() as server:
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            source = self.root / "bootstrap/zakura.tar.zst.part"
            meta = stack.ranges_metadata_path(source)
            expected = server["files"]["/node.tar.zst"]
            # Simulate SIGKILL/power-loss after [0, 2048) committed while an out-of-order worker
            # had extended the file to 6,000 bytes with unverified partial bytes.
            source.write_bytes(expected[:2048] + b"\xff" * 3952)
            stack.write_json(meta, {"size": len(expected), "intervals": [[0, 2048]]})
            server["requests"].clear()

            stack.download(item, source, 2048, 0, workers=4)

            self.assertNotIn(("/node.tar.zst", "bytes=0-2047"), server["requests"])
            self.assertEqual(source.read_bytes(), expected)
            self.assertFalse(meta.exists())

    def test_download_worker_bounds_and_default_eight_workers(self):
        with publisher() as server:
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            source = self.root / "bootstrap/zakura.tar.zst.part"
            for bad in (0, -1, 17):
                with self.subTest(workers=bad), self.assertRaisesRegex(stack.StackError, "DOWNLOAD_WORKERS"):
                    stack.download(item, source, 2048, 0, workers=bad)
            stack.download(item, source, 2048, 0, workers=16)
            self.assertEqual(source.read_bytes(), server["files"]["/node.tar.zst"])
            self.assertEqual(stack.DEFAULT_DOWNLOAD_WORKERS, 8)
            self.assertEqual(stack.DEFAULT_DOWNLOAD_CHUNK_MIB, 128)

    def test_persistent_http11_connections_reuse_single_socket_and_follow_redirects_without_subprocesses(self):
        payload = os.urandom(32768)
        observed_connections = []
        redirect_hits = []
        obs_lock = threading.Lock()

        class KeepAliveRangeHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path == "/redirect.tar.zst":
                    with obs_lock:
                        redirect_hits.append(self.headers.get("Range"))
                    self.send_response(302)
                    self.send_header("Location", "/target.tar.zst")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path != "/target.tar.zst":
                    self.send_error(404)
                    return
                rng = self.headers.get("Range", "")
                start, end = map(int, rng.removeprefix("bytes=").split("-"))
                end = min(end, len(payload) - 1)
                body = payload[start:end + 1]
                with obs_lock:
                    observed_connections.append((self.client_address[1], rng))
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveRangeHandler)
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            direct_item = {
                "network": "mainnet",
                "snapshot_kind": "archive",
                "db_major": 35,
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "url": f"{base}/target.tar.zst",
            }
            target_part = self.root / "bootstrap/direct.tar.zst.part"
            with patch.object(stack, "spawn", side_effect=AssertionError("download() must not spawn curl")):
                stack.download(direct_item, target_part, 4096, 0, workers=1)
            self.assertEqual(target_part.read_bytes(), payload)
            self.assertEqual(len(observed_connections), 8)
            unique_client_ports = {port for port, _ in observed_connections}
            self.assertEqual(len(unique_client_ports), 1, f"expected 1 persistent TCP socket, saw {unique_client_ports}")

            # Verify HTTP 302 redirects preserve Range headers and reuse connections cleanly.
            observed_connections.clear()
            redirect_item = {**direct_item, "url": f"{base}/redirect.tar.zst"}
            redirect_part = self.root / "bootstrap/redirected.tar.zst.part"
            with patch.object(stack, "spawn", side_effect=AssertionError("download() must not spawn curl")):
                stack.download(redirect_item, redirect_part, 8192, 0, workers=1)
            self.assertEqual(redirect_part.read_bytes(), payload)
            self.assertEqual(len(redirect_hits), 4)
        finally:
            srv.shutdown()
            srv.server_close()
            srv_thread.join()

    def test_tail_chunk_subdivision_and_straggler_hedging(self):
        # Verify final tail window subdivides into finer chunks while bulk prefix uses full chunks.
        chunks = stack.missing_chunks(
            size=100 * 1024,
            completed=[],
            chunk_bytes=32 * 1024,
            tail_window=36 * 1024,
            tail_chunk_bytes=8 * 1024,
        )
        self.assertEqual(
            chunks,
            [
                (0, 32767),
                (32768, 65535),
                (65536, 73727),
                (73728, 81919),
                (81920, 90111),
                (90112, 98303),
                (98304, 102399),
            ],
        )

        # Straggler hedging: slow_server holds the final chunk; idle sibling hedges via fast_server
        # after STRAGGLER_HEDGE_SECONDS and aborts the stalled socket immediately.
        with publisher() as slow_server, publisher() as fast_server:
            fixtures(slow_server)
            expected = slow_server["files"]["/node.tar.zst"]
            fast_server["files"]["/node.tar.zst"] = expected
            item = stack.choose_snapshot("zakura", slow_server["url"] + "/node.json")
            last_start = ((len(expected) - 1) // 4096) * 4096
            held_range = f"bytes={last_start}-{len(expected) - 1}"
            slow_server["hold_range"] = held_range
            item["urls"] = [
                slow_server["url"] + "/node.tar.zst",
                fast_server["url"] + "/node.tar.zst",
            ]
            part = self.root / "bootstrap/hedged.tar.zst.part"
            t0 = time.monotonic()
            try:
                with patch.object(stack, "STRAGGLER_HEDGE_SECONDS", 0.08):
                    stack.download(item, part, 4096, 0, workers=2)
            finally:
                slow_server["hold_release"].set()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 3.0)
            self.assertEqual(part.read_bytes(), expected)
            fast_ranges = {rng for path, rng in fast_server["requests"] if path == "/node.tar.zst"}
            self.assertIn(held_range, fast_ranges)

        # Mid-download frontier hedging + single-winner arbitration: chunk 0 stalls on slow_server
        # while chunks 1..7 still remain in todo; sibling worker hedges chunk 0 mid-download via
        # fast_server without waiting for todo to empty, and late duplicate completion is ignored.
        with publisher() as slow_server, publisher() as fast_server:
            big_archive = archive({
                "state/v35/mainnet/CURRENT": b"MANIFEST-000001\n",
                "state/v35/mainnet/MANIFEST-000001": b"manifest",
                "state/v35/mainnet/000001.sst": os.urandom(32 * 1024),
                **{
                    f"state/v35/mainnet/static_files/static_file_transactions_1_499999{ext}": b"fixture"
                    for ext in ("", ".conf", ".off", ".blk", ".sum")
                },
            })
            node_info = {
                "network": "mainnet",
                "snapshot_kind": "archive",
                "roles": ["latest"],
                "height": 100,
                "zakura_version": "1.11.0",
                "db_major": 35,
                "size_bytes": len(big_archive),
                "sha256": hashlib.sha256(big_archive).hexdigest(),
                "url": slow_server["url"] + "/big.tar.zst",
                "urls": [
                    slow_server["url"] + "/big.tar.zst",
                    fast_server["url"] + "/big.tar.zst",
                ],
            }
            slow_server["files"].update({"/big.tar.zst": big_archive, "/big.json": json.dumps([node_info]).encode()})
            fast_server["files"]["/big.tar.zst"] = big_archive
            slow_server["hold_range"] = "bytes=0-2047"
            item = stack.choose_snapshot("zakura", slow_server["url"] + "/big.json")
            frontier_part = self.root / "bootstrap/frontier-hedged.tar.zst.part"
            frontier_staging = self.root / "bootstrap/frontier-restore"
            frontier_staging.mkdir()
            extractor = stack.StreamExtractor("zakura", frontier_staging, 0)
            t0 = time.monotonic()
            try:
                # Cap HASH_CACHE_BYTES to 2 chunks (4096 B) to simultaneously exercise contiguous-window
                # RAM admission + eviction of farther out-of-order chunks + decoupled extractor feeder.
                with patch.object(stack, "FRONTIER_STALL_HEDGE_SECONDS", 0.05), \
                        patch.object(stack, "HASH_CACHE_BYTES", 4096):
                    extracted = stack.download(
                        item,
                        frontier_part,
                        2048,
                        0,
                        workers=2,
                        stream_extractor=extractor,
                    )
            finally:
                slow_server["hold_release"].set()
                extractor.abort()
            self.assertTrue(extracted)
            self.assertLess(time.monotonic() - t0, 3.0)
            self.assertEqual(frontier_part.read_bytes(), big_archive)
            self.assertTrue(stack.valid_database("zakura", frontier_staging))
            fast_frontier_ranges = {rng for path, rng in fast_server["requests"] if path == "/big.tar.zst"}
            self.assertIn("bytes=0-2047", fast_frontier_ranges)

        # Retry + concurrent hedge completion race: primary worker fails attempt 1 with HTTP 503
        # on flaky_server and enters retry attempt 2 while a sibling worker hedges chunk 0 via
        # fast_server (completing both during retry backoff AND during MirrorPool.acquire on
        # attempt > 1). Regression test for nested state_lock/hash_cond self-deadlock.
        with publisher() as flaky_server, publisher() as fast_server:
            fixtures(flaky_server)
            expected = flaky_server["files"]["/node.tar.zst"]
            fast_server["files"]["/node.tar.zst"] = expected
            flaky_server["fail_ranges"] = {"bytes=0-2047"}
            item = stack.choose_snapshot("zakura", flaky_server["url"] + "/node.json")
            item["urls"] = [
                flaky_server["url"] + "/node.tar.zst",
                fast_server["url"] + "/node.tar.zst",
            ]
            real_sleep = time.sleep
            retry_entering_acquire = threading.Event()
            hedge_committed = threading.Event()
            original_acquire = stack.MirrorPool.acquire
            original_release_cancel = stack.MirrorPool.release_cancel
            cancel_calls = []

            def synced_acquire(pool_self, prefer_different_from=None):
                if prefer_different_from == flaky_server["url"] + "/node.tar.zst" and not retry_entering_acquire.is_set():
                    # Pause primary worker's attempt 2 inside acquire() until the hedged sibling
                    # finishes chunk 0, forcing attempt > 1 into the post-acquire already_completed path.
                    retry_entering_acquire.set()
                    hedge_committed.wait(timeout=2.0)
                return original_acquire(pool_self, prefer_different_from=prefer_different_from)

            def spy_release_cancel(pool_self, url):
                cancel_calls.append(url)
                return original_release_cancel(pool_self, url)

            orig_pwrite = stack.pwrite_all

            def notify_when_chunk0_written(fd, data, offset):
                res = orig_pwrite(fd, data, offset)
                if offset == 0:
                    real_sleep(0.02)
                    hedge_committed.set()
                return res

            race_part = self.root / "bootstrap/retry-hedge-race.tar.zst.part"
            t0 = time.monotonic()
            with patch.object(stack, "FRONTIER_STALL_HEDGE_SECONDS", 0.02), \
                    patch.object(stack, "STRAGGLER_HEDGE_SECONDS", 0.02), \
                    patch.object(stack.time, "sleep", side_effect=lambda _: real_sleep(0.005)), \
                    patch.object(stack.MirrorPool, "acquire", autospec=True, side_effect=synced_acquire), \
                    patch.object(stack.MirrorPool, "release_cancel", autospec=True, side_effect=spy_release_cancel), \
                    patch.object(stack, "pwrite_all", side_effect=notify_when_chunk0_written):
                stack.download(item, race_part, 2048, 0, workers=3)
            self.assertLess(time.monotonic() - t0, 3.0)
            self.assertEqual(race_part.read_bytes(), expected)
            self.assertGreaterEqual(len(cancel_calls), 1)

    def test_contiguous_ram_priority_evicts_far_chunks_and_pipe_enlargement_handles_eperm(self):
        # Verify try_enlarge_pipe falls back through halving sizes and ignores EPERM gracefully.
        if sys.platform == "linux":
            fcntl_calls = []

            def fake_fcntl(fd, cmd, arg=0):
                fcntl_calls.append((cmd, arg))
                if arg > 262144:
                    raise PermissionError(1, "Operation not permitted")
                return arg

            r_fd, w_fd = os.pipe()
            try:
                with os.fdopen(w_fd, "wb") as w_pipe, patch.object(stack.fcntl, "fcntl", side_effect=fake_fcntl):
                    stack.try_enlarge_pipe(w_pipe, target_bytes=1048576)
            finally:
                os.close(r_fd)
            self.assertEqual(
                fcntl_calls,
                [
                    (stack.LINUX_F_SETPIPE_SZ, 1048576),
                    (stack.LINUX_F_SETPIPE_SZ, 524288),
                    (stack.LINUX_F_SETPIPE_SZ, 262144),
                ],
            )

        # Verify contiguous-window RAM priority: hold chunk 0 until chunks 1 and 2 finish and fill
        # HASH_CACHE_BYTES (4096 B), then release chunk 0 and confirm chunk 0 evicts chunk 2 from
        # ready_ram_ranges so offset 0 is hashed directly from RAM (0 pread calls at offset 0).
        with publisher() as server:
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            source = self.root / "bootstrap/priority-ram.tar.zst.part"
            server["hold_range"] = "bytes=0-2047"
            pread_offsets = []
            real_pread = os.pread

            def spy_pread(fd, count, offset):
                pread_offsets.append(offset)
                return real_pread(fd, count, offset)

            def release_after_later_chunks():
                self.assertTrue(server["hold_entered"].wait(timeout=5))
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    reqs = {rng for p, rng in server["requests"] if p == "/node.tar.zst"}
                    if {"bytes=2048-4095", "bytes=4096-6143"}.issubset(reqs):
                        time.sleep(0.03)
                        server["hold_release"].set()
                        return
                    time.sleep(0.01)
                server["hold_release"].set()

            helper = threading.Thread(target=release_after_later_chunks, daemon=True)
            helper.start()
            with patch.object(stack, "HASH_CACHE_BYTES", 4096), \
                    patch.object(stack.os, "pread", side_effect=spy_pread):
                stack.download(item, source, 2048, 0, workers=3)
            helper.join(timeout=5)
            self.assertEqual(source.read_bytes(), server["files"]["/node.tar.zst"])
            self.assertNotIn(0, pread_offsets, f"frontier chunk 0 should stay in RAM via eviction, saw pread at {pread_offsets}")

    def test_multi_mirror_striping_validation_and_automatic_503_failover(self):
        with publisher() as mirror_a, publisher() as mirror_b:
            fixtures(mirror_a)
            expected = mirror_a["files"]["/node.tar.zst"]
            mirror_b["files"]["/node.tar.zst"] = expected

            # Invalid urls field in manifest must be rejected before downloading.
            base_entry = json.loads(mirror_a["files"]["/node.json"])[0]
            for bad_urls in ("not-a-list", ["ftp://invalid.example/a.tar.zst"]):
                mirror_a["files"]["/bad.json"] = json.dumps([{**base_entry, "urls": bad_urls}]).encode()
                with self.assertRaises(stack.StackError):
                    stack.choose_snapshot("zakura", mirror_a["url"] + "/bad.json")

            # Healthy mirrors: ranges stripe across both mirrors.
            multi_entry = {
                **base_entry,
                "urls": [
                    mirror_a["url"] + "/node.tar.zst",
                    mirror_b["url"] + "/node.tar.zst",
                ],
            }
            mirror_a["files"]["/multi.json"] = json.dumps([multi_entry]).encode()
            item = stack.choose_snapshot("zakura", mirror_a["url"] + "/multi.json")
            mirror_a["requests"].clear()
            mirror_b["requests"].clear()
            part_striped = self.root / "bootstrap/striped.tar.zst.part"
            stack.download(item, part_striped, 1024, 0, workers=4)
            self.assertEqual(part_striped.read_bytes(), expected)
            self.assertGreater(len([r for p, r in mirror_a["requests"] if p == "/node.tar.zst"]), 0)
            self.assertGreater(len([r for p, r in mirror_b["requests"] if p == "/node.tar.zst"]), 0)

            # Failover: mirror_a returns 503 for all range requests; mirror_b serves everything cleanly.
            mirror_a["fail"] = True
            mirror_b["requests"].clear()
            part_failover = self.root / "bootstrap/failover.tar.zst.part"
            with patch.object(stack.time, "sleep"):
                stack.download(item, part_failover, 2048, 0, workers=3)
            self.assertEqual(part_failover.read_bytes(), expected)
            self.assertGreater(len([r for p, r in mirror_b["requests"] if p == "/node.tar.zst"]), 0)

    def test_fresh_download_computes_sha256_inline_without_disk_reread(self):
        with publisher() as server:
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            source = self.root / "bootstrap/zakura.tar.zst.part"
            with patch.object(stack, "sha256", side_effect=AssertionError("full-file sha256 must not run")), \
                    patch.object(stack.os, "pread", wraps=os.pread) as pread_spy:
                stack.download(item, source, 1024, 0, workers=4)
            self.assertEqual(pread_spy.call_count, 0)
            self.assertEqual(source.read_bytes(), server["files"]["/node.tar.zst"])

    def test_resumed_and_budget_exceeded_ranges_overlap_pread_and_catch_corruption(self):
        with publisher() as server:
            fixtures(server)
            item = stack.choose_snapshot("zakura", server["url"] + "/node.json")
            expected = server["files"]["/node.tar.zst"]
            source = self.root / "bootstrap/zakura.tar.zst.part"
            meta = stack.ranges_metadata_path(source)
            # Pre-populate two non-adjacent intervals on disk; cap RAM cache to 1 chunk (2048 B)
            # so out-of-order chunks beyond the RAM budget also exercise os.pread fallback.
            seeded = bytearray(len(expected))
            seeded[:2048] = expected[:2048]
            seeded[4096:6144] = expected[4096:6144]
            source.write_bytes(bytes(seeded))
            stack.write_json(meta, {"size": len(expected), "intervals": [[0, 2048], [4096, 6144]]})
            with patch.object(stack, "HASH_CACHE_BYTES", 2048), \
                    patch.object(stack, "sha256", side_effect=AssertionError("full-file sha256 must not run")), \
                    patch.object(stack.os, "pread", wraps=os.pread) as pread_spy:
                stack.download(item, source, 2048, 0, workers=4)
            self.assertGreater(pread_spy.call_count, 0)
            self.assertEqual(source.read_bytes(), expected)
            self.assertFalse(meta.exists())

            # A single flipped bit in a pre-existing resumed prefix must fail verification and clean up.
            corrupt = bytearray(expected[:2048])
            corrupt[17] ^= 0x01
            source.write_bytes(bytes(corrupt))
            with patch.object(stack, "sha256", side_effect=AssertionError("full-file sha256 must not run")):
                with self.assertRaisesRegex(stack.StackError, "checksum mismatch"):
                    stack.download(item, source, 2048, 0, workers=4)
            self.assertFalse(source.exists())
            self.assertFalse(meta.exists())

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
            for field, bad in (("db_major", 31), ("network", "testnet"), ("snapshot_kind", "pruned")):
                manifest = json.loads(server["files"]["/node.json"])
                manifest[0][field] = bad
                server["files"]["/invalid.json"] = json.dumps(manifest).encode()
                with self.assertRaises(stack.StackError):
                    stack.choose_snapshot("zakura", server["url"] + "/invalid.json")
            self.assertTrue(all(value is None for _, value in server["requests"]))

    def test_existing_unmanaged_data_is_preserved(self):
        target = self.root / "zakura"
        target.mkdir()
        existing = target / "keep-me"
        existing.write_text("valuable data")
        with self.assertRaisesRegex(stack.StackError, "refusing to overwrite"):
            stack.bootstrap("zakura", self.root, "http://unused", 4096, 0)
        self.assertEqual(existing.read_text(), "valuable data")

    def test_unsafe_tar_members_are_rejected(self):
        symlink = tarfile.TarInfo("state/symlink")
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = "../../escape"
        hardlink = tarfile.TarInfo("state/hardlink")
        hardlink.type = tarfile.LNKTYPE
        hardlink.linkname = "state/v35/mainnet/CURRENT"
        fifo = tarfile.TarInfo("state/fifo")
        fifo.type = tarfile.FIFOTYPE
        chardev = tarfile.TarInfo("state/chardev")
        chardev.type = tarfile.CHRTYPE
        blkdev = tarfile.TarInfo("state/blkdev")
        blkdev.type = tarfile.BLKTYPE
        unsafe_cases = (
            {"../escape": b"bad"},
            {"./../escape": b"bad"},
            {"state/../../escape": b"bad"},
            {"/tmp/escape": b"bad"},
            {"db/other": b"bad"},
            {"./db/other": b"bad"},
            {"state/symlink": symlink},
            {"state/hardlink": hardlink},
            {"state/fifo": fifo},
            {"state/chardev": chardev},
            {"state/blkdev": blkdev},
        )
        for use_native in (True, False):
            for idx, entries in enumerate(unsafe_cases):
                with self.subTest(native=use_native, case=idx):
                    source = self.root / f"unsafe-{use_native}-{idx}.tar.zst"
                    source.write_bytes(archive(entries))
                    staging = self.root / f"staging-{use_native}-{idx}"
                    staging.mkdir()
                    patcher = (
                        contextmanager(lambda: (yield))()
                        if use_native
                        else patch.object(stack.shutil, "which", return_value=None)
                    )
                    with patcher, self.assertRaises(stack.StackError):
                        stack.extract("zakura", source, staging, 0)
                    self.assertFalse((self.root / "escape").exists())
                    self.assertEqual(len(stack.CHILDREN), 0)

    def test_native_extractor_handles_pax_long_paths_docker_cp_roots_and_strips_suid(self):
        if os.environ.get("STACK_MODULE"):
            self.assertEqual(shutil.which("zovereign-extract"), "/usr/local/bin/zovereign-extract")
        else:
            self.assertIsNotNone(shutil.which("zovereign-extract"))
        version_out = subprocess.check_output(["zovereign-extract", "--version"], text=True).strip()
        self.assertTrue(version_out.startswith("zovereign-extract "))

        long_dir = "state/v35/mainnet/" + ("segment_" * 20) + "deep"
        long_file = f"{long_dir}/" + ("a" * 110) + ".sst"
        large_payload = os.urandom(5 * 1024 * 1024 + 321)  # Crosses the 4 MiB streaming buffer boundary.

        for fmt_name, tar_format in (("pax", tarfile.PAX_FORMAT), ("gnu", tarfile.GNU_FORMAT), ("ustar", tarfile.USTAR_FORMAT)):
            if fmt_name == "ustar":
                entry_path = "state/v35/mainnet/" + ("p" * 110) + "/" + ("f" * 80) + ".sst"
            else:
                entry_path = long_file
            with self.subTest(format=fmt_name):
                raw_tar = io.BytesIO()
                with tarfile.open(fileobj=raw_tar, mode="w", format=tar_format) as tf:
                    root_dir = tarfile.TarInfo("./")
                    root_dir.type = tarfile.DIRTYPE
                    root_dir.mode = 0o755
                    tf.addfile(root_dir)

                    base_entries = {
                        "./state/v35/mainnet/CURRENT": b"MANIFEST-000001\n",
                        "state/v35/mainnet/MANIFEST-000001": b"manifest",
                        entry_path: large_payload,
                        **{
                            f"./state/v35/mainnet/static_files/static_file_transactions_1_499999{ext}": b"fixture"
                            for ext in ("", ".conf", ".off", ".blk", ".sum")
                        },
                    }
                    for name, payload in base_entries.items():
                        info = tarfile.TarInfo(name)
                        info.size = len(payload)
                        info.mode = 0o6755  # Include setuid + setgid + sticky bits to verify stripping.
                        if tar_format == tarfile.PAX_FORMAT:
                            info.pax_headers["SCHILY.xattr.user.test"] = "ok"
                        tf.addfile(info, io.BytesIO(payload))

                compressed = subprocess.check_output(["zstd", "-q", "-c"], input=raw_tar.getvalue())
                source = self.root / f"valid-{fmt_name}.tar.zst"
                source.write_bytes(compressed)
                staging = self.root / f"restore-{fmt_name}"
                staging.mkdir()
                stack.extract("zakura", source, staging, 0)
                self.assertTrue(stack.valid_database("zakura", staging))
                extracted = staging / entry_path
                self.assertEqual(extracted.read_bytes(), large_payload)
                self.assertEqual(extracted.stat().st_mode & 0o7000, 0)

    def test_native_extractor_parses_over_8gib_pax_and_gnu_base256_sizes_and_corrupt_streams(self):
        self.assertIsNotNone(shutil.which("zovereign-extract"))
        ten_gib = 10 * 1024**3  # Exceeds the 8 GiB - 1 (077777777777) octal ustar limit.

        def single_header_tar(tar_format):
            buf = bytearray()
            info = tarfile.TarInfo("state/v35/mainnet/static_files/static_file_transactions_1_499999")
            info.size = ten_gib
            info.mode = 0o644
            buf.extend(info.tobuf(tar_format))
            return bytes(buf)

        for fmt_name, tar_format in (("pax", tarfile.PAX_FORMAT), ("gnu_base256", tarfile.GNU_FORMAT)):
            with self.subTest(over_8gib_format=fmt_name):
                staging = self.root / f"large-{fmt_name}"
                staging.mkdir()
                free_now = shutil.disk_usage(staging).free
                # Leave 5 GiB of headroom above reserve_bytes: a truncated 32-bit/0-byte size would
                # pass the reserve check, whereas the true 10 GiB header size must trip it immediately.
                reserve = max(0, free_now - 5 * 1024**3)
                compressed = subprocess.check_output(["zstd", "-q", "-c"], input=single_header_tar(tar_format))
                source = self.root / f"ten-gib-{fmt_name}.tar.zst"
                source.write_bytes(compressed)
                with self.assertRaisesRegex(stack.StackError, "Insufficient free disk to extract snapshot"):
                    stack.extract("zakura", source, staging, reserve)

        # Corrupt tar header checksum must be rejected.
        valid_tar = bytearray()
        with tarfile.open(fileobj=io.BytesIO(), mode="w") as _:
            info = tarfile.TarInfo("state/v35/mainnet/CURRENT")
            payload = b"MANIFEST-000001\n"
            info.size = len(payload)
            valid_tar.extend(info.tobuf(tarfile.USTAR_FORMAT))
            valid_tar.extend(payload.ljust(512, b"\0"))
            valid_tar.extend(b"\0" * 1024)
        corrupt_tar = bytearray(valid_tar)
        corrupt_tar[0] ^= 0x01
        corrupt_src = self.root / "corrupt-header.tar.zst"
        corrupt_src.write_bytes(subprocess.check_output(["zstd", "-q", "-c"], input=bytes(corrupt_tar)))
        staging_corrupt = self.root / "staging-corrupt"
        staging_corrupt.mkdir()
        with self.assertRaisesRegex(stack.StackError, "checksum"):
            stack.extract("zakura", corrupt_src, staging_corrupt, 0)

        # Corrupt zstd frame trailer after valid tar end-of-archive blocks must fail decompression.
        good_zst = bytearray(subprocess.check_output(["zstd", "--check", "-q", "-c"], input=bytes(valid_tar)))
        good_zst[-1] ^= 0xFF
        bad_zst_src = self.root / "corrupt-trailer.tar.zst"
        bad_zst_src.write_bytes(bytes(good_zst))
        staging_bad_zst = self.root / "staging-bad-zst"
        staging_bad_zst.mkdir()
        with self.assertRaisesRegex(stack.StackError, "Zstandard archive decompression failed"):
            stack.extract("zakura", bad_zst_src, staging_bad_zst, 0)

    def test_extraction_disk_reserve_exhaustion_cleans_staging_and_retains_archive(self):
        with publisher() as server:
            # Highly compressible 128 KiB payload (<1 KiB compressed) so download() passes
            # the compressed-size disk check while extract() trips on uncompressed size + reserve.
            compressible = archive({
                "state/v35/mainnet/CURRENT": b"MANIFEST-000001\n",
                "state/v35/mainnet/MANIFEST-000001": b"manifest",
                "state/v35/mainnet/000001.sst": b"Z" * (128 * 1024),
                **{
                    f"state/v35/mainnet/static_files/static_file_transactions_1_499999{ext}": b"fixture"
                    for ext in ("", ".conf", ".off", ".blk", ".sum")
                },
            })
            node_info = {
                "network": "mainnet",
                "snapshot_kind": "archive",
                "roles": ["latest"],
                "height": 100,
                "zakura_version": "1.9.3",
                "db_major": 35,
                "size_bytes": len(compressible),
                "sha256": hashlib.sha256(compressible).hexdigest(),
                "url": server["url"] + "/node.tar.zst",
            }
            server["files"].update({
                "/node.tar.zst": compressible,
                "/node.json": json.dumps([node_info]).encode(),
            })
            free_now = shutil.disk_usage(self.root).free
            reserve = free_now - len(compressible) - 16 * 1024
            with self.assertRaisesRegex(stack.StackError, "Insufficient free disk to extract snapshot"):
                stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 65536, reserve)
            self.assertFalse((self.root / "zakura").exists())
            self.assertFalse((self.root / "bootstrap/zakura.restore").exists())
            self.assertTrue((self.root / "bootstrap/zakura.tar.zst.part").is_file())
            self.assertEqual((self.root / "bootstrap/zakura.tar.zst.part").read_bytes(), compressible)

    def test_missing_database_cleans_staging_but_keeps_download(self):
        with publisher() as server:
            fixtures(server)
            body = archive({"state/v35/mainnet/other": b"not a database"})
            manifest = json.loads(server["files"]["/node.json"])
            manifest[0].update(size_bytes=len(body), sha256=hashlib.sha256(body).hexdigest())
            server["files"].update({"/node.tar.zst": body, "/node.json": json.dumps(manifest).encode()})
            with self.assertRaisesRegex(stack.StackError, "expected zakura"):
                stack.bootstrap("zakura", self.root, server["url"] + "/node.json", 65536, 0)
            self.assertFalse((self.root / "zakura").exists())
            self.assertFalse((self.root / "bootstrap/zakura.restore").exists())
            self.assertTrue((self.root / "bootstrap/zakura.tar.zst.part").exists())

    def test_bootstrap_streams_extraction_during_download_without_post_download_extract_pass(self):
        for use_native in (True, False):
            with self.subTest(native=use_native), tempfile.TemporaryDirectory() as temp_dir, publisher() as server:
                root = Path(temp_dir)
                (root / "bootstrap").mkdir()
                fixtures(server)
                which_patch = (
                    contextmanager(lambda: (yield))()
                    if use_native
                    else patch.object(stack.shutil, "which", return_value=None)
                )
                with which_patch, \
                        patch.object(stack, "extract", side_effect=AssertionError("post-download extract() must not run")), \
                        patch.object(stack, "sha256", side_effect=AssertionError("full-file sha256() must not run")), \
                        patch.object(stack.os, "pread", wraps=os.pread) as pread_spy:
                    stack.bootstrap("zakura", root, server["url"] + "/node.json", 1024, 0)
                self.assertEqual(pread_spy.call_count, 0)
                self.assertTrue(stack.valid_database("zakura", root / "zakura"))
                self.assertFalse((root / "bootstrap/zakura.tar.zst.part").exists())
                self.assertFalse((root / "bootstrap/zakura.restore").exists())
                self.assertEqual(len(stack.CHILDREN), 0)

    def test_streaming_bootstrap_resumes_out_of_order_intervals_and_retries_retained_archive(self):
        with publisher() as server:
            fixtures(server)
            manifest_url = server["url"] + "/node.json"
            item = stack.choose_snapshot("zakura", manifest_url)
            expected = server["files"]["/node.tar.zst"]
            cache = self.root / "bootstrap"
            part = cache / "zakura.tar.zst.part"
            meta = stack.ranges_metadata_path(part)

            # Seed two non-adjacent verified intervals [0, 2048) and [4096, 6144) on disk.
            seeded = bytearray(len(expected))
            seeded[:2048] = expected[:2048]
            seeded[4096:6144] = expected[4096:6144]
            part.write_bytes(bytes(seeded))
            stack.write_json(cache / "zakura.json", item)
            stack.write_json(meta, {"size": len(expected), "intervals": [[0, 2048], [4096, 6144]]})
            server["requests"].clear()

            with patch.object(stack, "extract", side_effect=AssertionError("post-download extract() must not run")):
                stack.bootstrap("zakura", self.root, manifest_url, 2048, 0)

            fetched_ranges = {rng for path, rng in server["requests"] if path == "/node.tar.zst"}
            self.assertNotIn("bytes=0-2047", fetched_ranges)
            self.assertNotIn("bytes=4096-6143", fetched_ranges)
            self.assertIn("bytes=2048-4095", fetched_ranges)
            self.assertTrue(stack.valid_database("zakura", self.root / "zakura"))

        # Also verify that if a previous run retained 100% of `.part` after an extraction failure,
        # the next bootstrap() extracts the retained `.part` offline with zero HTTP range requests.
        with tempfile.TemporaryDirectory() as temp_dir, publisher() as server:
            root = Path(temp_dir)
            cache = root / "bootstrap"
            cache.mkdir()
            fixtures(server)
            manifest_url = server["url"] + "/node.json"
            item = stack.choose_snapshot("zakura", manifest_url)
            stack.write_json(cache / "zakura.json", item)
            (cache / "zakura.tar.zst.part").write_bytes(server["files"]["/node.tar.zst"])
            server["requests"].clear()
            server["fail"] = True
            stack.bootstrap("zakura", root, manifest_url, 2048, 0)
            self.assertEqual(server["requests"], [])
            self.assertTrue(stack.valid_database("zakura", root / "zakura"))

    def test_streaming_bootstrap_aborts_on_unsafe_tar_and_self_heals_corrupt_partial_prefix(self):
        with publisher() as server:
            unsafe_body = archive({"../escape": b"bad", "state/v35/mainnet/pad": os.urandom(32768)})
            info = {
                "network": "mainnet",
                "snapshot_kind": "archive",
                "roles": ["latest"],
                "height": 100,
                "zakura_version": "1.10.0",
                "db_major": 35,
                "size_bytes": len(unsafe_body),
                "sha256": hashlib.sha256(unsafe_body).hexdigest(),
                "url": server["url"] + "/unsafe.tar.zst",
            }
            server["files"].update({"/unsafe.tar.zst": unsafe_body, "/unsafe.json": json.dumps([info]).encode()})
            with self.assertRaisesRegex(stack.StackError, "Unexpected archive path"):
                stack.bootstrap("zakura", self.root, server["url"] + "/unsafe.json", 4096, 0)
            self.assertFalse((self.root / "zakura").exists())
            self.assertFalse((self.root / "bootstrap/zakura.restore").exists())
            self.assertFalse((self.root / "escape").exists())
            self.assertEqual(len(stack.CHILDREN), 0)

        # Corrupt partial prefix on disk is discarded (via SHA-256 mismatch or mid-stream zstd
        # abort when later ranges are still in flight) and self-heals on retry.
        for hold_tail in (False, True):
            with self.subTest(hold_tail=hold_tail), tempfile.TemporaryDirectory() as temp_dir, publisher() as server:
                root = Path(temp_dir)
                cache = root / "bootstrap"
                cache.mkdir()
                big_valid = archive({
                    "state/v35/mainnet/CURRENT": b"MANIFEST-000001\n",
                    "state/v35/mainnet/MANIFEST-000001": b"manifest",
                    "state/v35/mainnet/000001.sst": os.urandom(256 * 1024),
                    **{
                        f"state/v35/mainnet/static_files/static_file_transactions_1_499999{ext}": b"fixture"
                        for ext in ("", ".conf", ".off", ".blk", ".sum")
                    },
                })
                manifest_entry = {
                    "network": "mainnet",
                    "snapshot_kind": "archive",
                    "roles": ["latest"],
                    "height": 100,
                    "zakura_version": "1.10.0",
                    "db_major": 35,
                    "size_bytes": len(big_valid),
                    "sha256": hashlib.sha256(big_valid).hexdigest(),
                    "url": server["url"] + "/big.tar.zst",
                }
                server["files"].update({
                    "/big.tar.zst": big_valid,
                    "/big.json": json.dumps([manifest_entry]).encode(),
                })
                manifest_url = server["url"] + "/big.json"
                item = stack.choose_snapshot("zakura", manifest_url)
                stack.write_json(cache / "zakura.json", item)
                (cache / "zakura.tar.zst.part").write_bytes(b"not-valid-zstd-magic" * 8000)
                if hold_tail:
                    last_start = (len(big_valid) // 32768) * 32768
                    if last_start == len(big_valid):
                        last_start -= 32768
                    server["hold_range"] = f"bytes={last_start}-{len(big_valid) - 1}"
                try:
                    with self.assertRaisesRegex(
                        stack.StackError,
                        "checksum mismatch|Zstandard archive decompression failed",
                    ):
                        stack.bootstrap("zakura", root, manifest_url, 32768, 0)
                finally:
                    server["hold_range"] = None
                    server["hold_release"].set()
                self.assertFalse((cache / "zakura.tar.zst.part").exists())
                self.assertFalse((root / "zakura").exists())

                # Immediate retry downloads fresh bytes and succeeds cleanly.
                stack.bootstrap("zakura", root, manifest_url, 32768, 0)
                self.assertTrue(stack.valid_database("zakura", root / "zakura"))

    @unittest.skipUnless(sys.platform == "linux", "FALLOC_FL_PUNCH_HOLE runs on Linux filesystems")
    def test_sparse_reclaim_punches_holes_during_streaming_and_resets_if_interrupted(self):
        for bad_val in ("yes", "2"):
            with patch.dict(os.environ, {"ZOVEREIGN_SPARSE_RECLAIM": bad_val}):
                with self.assertRaisesRegex(stack.StackError, "ZOVEREIGN_SPARSE_RECLAIM"):
                    stack.sparse_reclaim_enabled()

        sst_payload = os.urandom(192 * 1024)
        large_archive = archive({
            "state/v35/mainnet/CURRENT": b"MANIFEST-000001\n",
            "state/v35/mainnet/MANIFEST-000001": b"manifest",
            "state/v35/mainnet/000001.sst": sst_payload,
            **{
                f"state/v35/mainnet/static_files/static_file_transactions_1_499999{ext}": b"fixture"
                for ext in ("", ".conf", ".off", ".blk", ".sum")
            },
        })

        with publisher() as server:
            info = {
                "network": "mainnet",
                "snapshot_kind": "archive",
                "roles": ["latest"],
                "height": 100,
                "zakura_version": "1.10.0",
                "db_major": 35,
                "size_bytes": len(large_archive),
                "sha256": hashlib.sha256(large_archive).hexdigest(),
                "url": server["url"] + "/large.tar.zst",
            }
            server["files"].update({"/large.tar.zst": large_archive, "/large.json": json.dumps([info]).encode()})
            punch_results = []
            real_punch = stack.punch_archive_hole

            def record_punch(fd, offset, length):
                res = real_punch(fd, offset, length)
                punch_results.append((offset, length, res, os.fstat(fd).st_blocks))
                return res

            with patch.dict(os.environ, {"ZOVEREIGN_SPARSE_RECLAIM": "1"}), \
                    patch.object(stack, "SPARSE_PUNCH_BYTES", 16384), \
                    patch.object(stack, "punch_archive_hole", side_effect=record_punch):
                stack.bootstrap("zakura", self.root, server["url"] + "/large.json", 16384, 0)

            self.assertGreater(len(punch_results), 4)
            self.assertTrue(all(ok for _, _, ok, _ in punch_results))
            self.assertEqual((self.root / "zakura/state/v35/mainnet/000001.sst").read_bytes(), sst_payload)
            self.assertFalse((self.root / "bootstrap/zakura.tar.zst.part").exists())
            self.assertFalse((self.root / "bootstrap/zakura.ranges.json").exists())

            # Interrupted sparse run records `punched_until` and cleanly restarts from byte 0 on retry.
            real_sleep = time.sleep
            with tempfile.TemporaryDirectory() as temp_dir, \
                    patch.dict(os.environ, {"ZOVEREIGN_SPARSE_RECLAIM": "1", "DOWNLOAD_WORKERS": "1"}), \
                    patch.object(stack, "SPARSE_PUNCH_BYTES", 16384), \
                    patch.object(stack.time, "sleep", side_effect=lambda _: real_sleep(0.01)):
                root2 = Path(temp_dir)
                (root2 / "bootstrap").mkdir()
                last_start = (len(large_archive) // 16384) * 16384
                if last_start == len(large_archive):
                    last_start -= 16384
                fail_rng = f"bytes={last_start}-{len(large_archive) - 1}"
                server["fail_ranges"] = {fail_rng}
                with self.assertRaises(stack.StackError):
                    stack.bootstrap("zakura", root2, server["url"] + "/large.json", 16384, 0)
                meta_file = root2 / "bootstrap/zakura.ranges.json"
                self.assertTrue(meta_file.is_file())
                self.assertGreater(json.loads(meta_file.read_text()).get("punched_until", 0), 0)

                server["fail_ranges"].clear()
                stack.bootstrap("zakura", root2, server["url"] + "/large.json", 16384, 0)
                self.assertEqual((root2 / "zakura/state/v35/mainnet/000001.sst").read_bytes(), sst_payload)
                self.assertFalse(meta_file.exists())

    def test_direct_stream_single_write_backpressure_checksum_gate_and_interruption_recovery(self):
        for bad_val in ("yes", "2"):
            with patch.dict(os.environ, {"ZOVEREIGN_DIRECT_STREAM": bad_val}):
                with self.assertRaisesRegex(stack.StackError, "ZOVEREIGN_DIRECT_STREAM"):
                    stack.direct_stream_enabled()

        sst_payload = os.urandom(32 * 1024)
        valid_archive = archive({
            "state/v35/mainnet/CURRENT": b"MANIFEST-000001\n",
            "state/v35/mainnet/MANIFEST-000001": b"manifest",
            "state/v35/mainnet/000001.sst": sst_payload,
            **{
                f"state/v35/mainnet/static_files/static_file_transactions_1_499999{ext}": b"fixture"
                for ext in ("", ".conf", ".off", ".blk", ".sum")
            },
        })

        with publisher() as server:
            manifest_entry = {
                "network": "mainnet",
                "snapshot_kind": "archive",
                "roles": ["latest"],
                "height": 100,
                "zakura_version": "1.11.0",
                "db_major": 35,
                "size_bytes": len(valid_archive),
                "sha256": hashlib.sha256(valid_archive).hexdigest(),
                "url": server["url"] + "/direct.tar.zst",
            }
            server["files"].update({
                "/direct.tar.zst": valid_archive,
                "/direct.json": json.dumps([manifest_entry]).encode(),
            })

            # 1. Out-of-order backpressure + zero .part disk writes + full database install:
            # Cap DIRECT_STREAM_WINDOW_BYTES to 4096 B (2 chunks of 2048 B) with 4 workers while
            # holding chunk 0; workers must throttle at the 4096 B window (never requesting >= 4096)
            # until chunk 0 is released, and pwrite_all/pread must never run.
            server["hold_range"] = "bytes=0-2047"
            throttled_snapshot = []

            def inspect_backpressure_and_release():
                self.assertTrue(server["hold_entered"].wait(timeout=5))
                time.sleep(0.1)
                reqs = [rng for p, rng in server["requests"] if p == "/direct.tar.zst" and rng]
                throttled_snapshot.extend(reqs)
                server["hold_release"].set()

            inspector = threading.Thread(target=inspect_backpressure_and_release, daemon=True)
            inspector.start()
            with patch.dict(os.environ, {"ZOVEREIGN_DIRECT_STREAM": "1", "DOWNLOAD_WORKERS": "4"}), \
                    patch.object(stack, "DIRECT_STREAM_WINDOW_BYTES", 4096), \
                    patch.object(stack, "pwrite_all", side_effect=AssertionError("direct stream must not pwrite .part")), \
                    patch.object(stack.os, "pread", side_effect=AssertionError("direct stream must not pread .part")):
                stack.bootstrap("zakura", self.root, server["url"] + "/direct.json", 2048, 0)
            inspector.join(timeout=5)

            # While chunk 0 (0-2047) was held, only chunks within [0, 4096) (0-2047 and 2048-4095) were allowed!
            for rng in throttled_snapshot:
                start_off = int(rng.removeprefix("bytes=").split("-")[0])
                self.assertLess(start_off, 4096, f"worker bypassed direct-stream window backpressure: {throttled_snapshot}")
            self.assertEqual((self.root / "zakura/state/v35/mainnet/000001.sst").read_bytes(), sst_payload)
            self.assertFalse((self.root / "bootstrap/zakura.tar.zst.part").exists())
            self.assertFalse((self.root / "bootstrap/zakura.ranges.json").exists())

            # 2. Checksum mismatch gate: even after streaming into zakura.restore, a wrong manifest SHA-256
            # must abort before staging.rename(target) and wipe zakura.restore completely.
            server["hold_range"] = None
            bad_entry = {**manifest_entry, "sha256": "f" * 64}
            server["files"]["/bad-direct.json"] = json.dumps([bad_entry]).encode()
            with tempfile.TemporaryDirectory() as bad_tmp, \
                    patch.dict(os.environ, {"ZOVEREIGN_DIRECT_STREAM": "1"}):
                bad_root = Path(bad_tmp)
                (bad_root / "bootstrap").mkdir()
                with self.assertRaisesRegex(stack.StackError, "checksum mismatch"):
                    stack.bootstrap("zakura", bad_root, server["url"] + "/bad-direct.json", 4096, 0)
                self.assertFalse((bad_root / "zakura").exists())
                self.assertFalse((bad_root / "bootstrap/zakura.restore").exists())
                self.assertFalse((bad_root / "bootstrap/zakura.tar.zst.part").exists())

            # 3. Mid-stream interruption discards zakura.restore and cleanly restarts from byte 0 on retry.
            real_sleep = time.sleep
            with tempfile.TemporaryDirectory() as retry_tmp, \
                    patch.dict(os.environ, {"ZOVEREIGN_DIRECT_STREAM": "1", "DOWNLOAD_WORKERS": "2"}), \
                    patch.object(stack.time, "sleep", side_effect=lambda _: real_sleep(0.01)):
                retry_root = Path(retry_tmp)
                (retry_root / "bootstrap").mkdir()
                server["fail_ranges"] = {"bytes=4096-8191"}
                with self.assertRaises(stack.StackError):
                    stack.bootstrap("zakura", retry_root, server["url"] + "/direct.json", 4096, 0)
                self.assertFalse((retry_root / "zakura").exists())
                self.assertFalse((retry_root / "bootstrap/zakura.restore").exists())
                self.assertFalse((retry_root / "bootstrap/zakura.tar.zst.part").exists())

                server["fail_ranges"].clear()
                stack.bootstrap("zakura", retry_root, server["url"] + "/direct.json", 4096, 0)
                self.assertEqual((retry_root / "zakura/state/v35/mainnet/000001.sst").read_bytes(), sst_payload)

    def test_wallet_limits_and_ztreamer_options_validate_inputs(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(stack.wallet_limits(), (32, 4))
            self.assertEqual(stack.ztreamer_options(), [])
        with patch.dict(os.environ, {
            "ZOVEREIGN_MAX_ACTIVE_RPCS": "64",
            "ZOVEREIGN_MAX_BLOCK_SCANS": "8",
            "ZTREAMER_REPLICATE_FROM": "https://mirror.example/mainnet",
            "ZTREAMER_SNAPSHOT_KEY": "a" * 64,
            "ZTREAMER_INDEX_MAP_SIZE": "68719476736",
        }, clear=True):
            self.assertEqual(stack.wallet_limits(), (64, 8))
            self.assertEqual(stack.ztreamer_options(), [
                "--replicate-from", "https://mirror.example/mainnet",
                "--snapshot-key", "a" * 64,
                "--index-map-size", "68719476736",
            ])
        with patch.dict(os.environ, {"ZTREAMER_REPLICATE_FROM": "peer.example:9067"}, clear=True):
            self.assertEqual(stack.ztreamer_options(), ["--replicate-from", "peer.example:9067"])
        for bad_env in (
            {"ZOVEREIGN_MAX_ACTIVE_RPCS": "4", "ZOVEREIGN_MAX_BLOCK_SCANS": "4"},
            {"ZOVEREIGN_MAX_ACTIVE_RPCS": "0"},
            {"ZOVEREIGN_MAX_ACTIVE_RPCS": "4097"},
            {"ZOVEREIGN_MAX_BLOCK_SCANS": "0"},
        ):
            with self.subTest(bad_env=bad_env), patch.dict(os.environ, bad_env, clear=True):
                with self.assertRaises(stack.StackError):
                    stack.wallet_limits()
        for bad_opt in (
            {"ZTREAMER_REPLICATE_FROM": "peer-without-port"},
            {"ZTREAMER_REPLICATE_FROM": "peer:9067/path"},
            {"ZTREAMER_SNAPSHOT_KEY": "not-hex"},
            {"ZTREAMER_INDEX_MAP_SIZE": "0"},
        ):
            with self.subTest(bad_opt=bad_opt), patch.dict(os.environ, bad_opt, clear=True):
                with self.assertRaises(stack.StackError):
                    stack.ztreamer_options()

    def test_ztreamer_command_builds_plaintext_and_tls_invocations(self):
        with patch.dict(os.environ, {}, clear=True):
            args = stack.ztreamer_command(self.root, 32, 4, ["--replicate-from", "https://snapshot.ztreamer.sh/mainnet"])
            self.assertEqual(args[:15], [
                "ztreamerd",
                "--remote-rpc", "http://127.0.0.1:8232",
                "--index-dir", str(self.root / "ztreamer-index"),
                "--grpc-listen", "0.0.0.0:9067",
                "--metrics-listen", "127.0.0.1:9999",
                "--grpc-max-concurrent-streams", "32",
                "--max-concurrent-blockrange", "4",
                "--log-format", "text",
            ])
            self.assertNotIn("--tls-cert", args)
        with patch.dict(os.environ, {"TLS_CERT": "/tls/cert.pem", "TLS_KEY": "/tls/key.pem"}, clear=True):
            args = stack.ztreamer_command(self.root, 16, 2)
            self.assertIn("--tls-cert", args)
            self.assertIn("/tls/cert.pem", args)
            self.assertIn("--tls-key", args)
            self.assertIn("/tls/key.pem", args)

    def test_invalid_wallet_limits_stop_before_bootstrap(self):
        result = subprocess.run(
            [sys.executable, str(MODULE), "run"], text=True, capture_output=True, timeout=10,
            env={**os.environ, "DATA_DIR": str(self.root),
                 "ZOVEREIGN_MAX_ACTIVE_RPCS": "4", "ZOVEREIGN_MAX_BLOCK_SCANS": "4"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ZOVEREIGN_MAX_BLOCK_SCANS must be below", result.stderr + result.stdout)
        self.assertEqual(list((self.root / "bootstrap").iterdir()), [])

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


class WalletServerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.cookies = self.root / "wallet-rpc"
        self.cookies.mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def test_mode_is_off_by_default_and_validated(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(stack.wallet_rpc())
            env = stack.zakura_environment(self.root)
            self.assertEqual(env["ZAKURA_RPC__LISTEN_ADDR"], "127.0.0.1:8232")
            self.assertEqual(env["ZAKURA_RPC__ENABLE_COOKIE_AUTH"], "false")
            self.assertNotIn("--remote-rpc-cookie", stack.ztreamer_command(self.root, 32, 4))
        for value in ("yes", "true", "2"):
            with self.subTest(value=value), patch.dict(os.environ, {"ZOVEREIGN_WALLET_RPC": value}, clear=True):
                with self.assertRaises(stack.StackError):
                    stack.wallet_rpc()
        with patch.dict(os.environ, {"ZOVEREIGN_WALLET_RPC_GROUP": "staff"}, clear=True):
            with self.assertRaises(stack.StackError):
                stack.wallet_rpc_group()

    def test_mode_requires_the_cookie_on_every_rpc_listener_and_client(self):
        with patch.dict(os.environ, {"ZOVEREIGN_WALLET_RPC": "1", "ZAKURA_RPC__ENABLE_COOKIE_AUTH": "false"}, clear=True):
            env = stack.zakura_environment(self.root)
            self.assertEqual(env["ZAKURA_RPC__LISTEN_ADDR"], "0.0.0.0:8232")
            self.assertEqual(env["ZAKURA_RPC__ENABLE_COOKIE_AUTH"], "true")
            self.assertEqual(env["ZAKURA_RPC__COOKIE_DIR"], str(self.root / "rpc"))
            args = stack.ztreamer_command(self.root, 32, 4)
            self.assertEqual(args[args.index("--remote-rpc-cookie") + 1], str(self.root / "rpc" / ".cookie"))

    def test_rpc_sends_the_cookie_only_in_wallet_server_mode(self):
        (self.root / "rpc").mkdir()
        (self.root / "rpc" / ".cookie").write_text("__cookie__:secret\n")
        sent = []

        def answer(request, timeout):
            sent.append(request)
            return io.BytesIO(b'{"result":{"chain":"main","pruned":false,"blocks":1}}')

        for mode, expected in (("1", "Basic X19jb29raWVfXzpzZWNyZXQ="), ("", None)):
            with self.subTest(mode=mode), patch.dict(os.environ, {"DATA_DIR": str(self.root), "ZOVEREIGN_WALLET_RPC": mode}, clear=True), \
                    patch.object(stack, "urlopen", side_effect=answer):
                stack.blockchain_info()
                self.assertEqual(sent[-1].get_header("Authorization"), expected)
        (self.root / "rpc" / ".cookie").unlink()
        with patch.dict(os.environ, {"DATA_DIR": str(self.root), "ZOVEREIGN_WALLET_RPC": "1"}, clear=True), \
                patch.object(stack, "urlopen") as never:
            # Zakura writes its cookie only once its RPC is up: report a start, not an error.
            with self.assertRaisesRegex(stack.StackError, "Zakura RPC is starting"):
                stack.blockchain_info()
            never.assert_not_called()

    def test_cookie_copy_is_group_readable_atomic_and_follows_rotation(self):
        (self.root / "rpc").mkdir()
        cookie = self.root / "rpc" / ".cookie"
        cookie.write_text("__cookie__:first")
        cookie.chmod(0o600)
        (self.cookies / ".cookie").write_text("stale")
        (self.cookies / ".cookie.tmp").write_text("partial")
        with patch.dict(os.environ, {"DATA_DIR": str(self.root), "ZOVEREIGN_WALLET_RPC": "1"}, clear=True), \
                patch.object(stack, "WALLET_RPC_DIR", self.cookies):
            stack.prepare_wallet_rpc()
            self.assertEqual(list(self.cookies.iterdir()), [])
            self.assertTrue(stack.publish_cookie())
            published = self.cookies / ".cookie"
            self.assertEqual(published.read_text(), "__cookie__:first")
            self.assertEqual(published.stat().st_mode & 0o777, 0o640)
            self.assertFalse(stack.publish_cookie())
            cookie.write_text("__cookie__:second")
            self.assertTrue(stack.publish_cookie())
            self.assertEqual(published.read_text(), "__cookie__:second")
            self.assertEqual(sorted(path.name for path in self.cookies.iterdir()), [".cookie"])
        with patch.object(stack, "WALLET_RPC_DIR", self.root / "missing"):
            with self.assertRaisesRegex(stack.StackError, "cookie volume"):
                stack.prepare_wallet_rpc()


class AddressHistoryTests(unittest.TestCase):
    def test_rpc_names_the_failing_method(self):
        reply = io.BytesIO(b'{"error":{"code":-8,"message":"Response is too big"}}')
        with patch.object(stack, "urlopen", return_value=reply):
            with self.assertRaisesRegex(stack.StackError, "getaddressutxos failed: Response is too big"):
                stack.rpc("getaddressutxos", [{"addresses": ["t1"]}])
        self.assertTrue(stack.too_big(stack.StackError("Zakura RPC getaddressutxos failed: Response is too big")))

    def fake_chain(self, txids=None, received=50000, busy=()):
        def rpc(method, params=()):
            if method == "getblockchaininfo":
                return {"chain": "main", "pruned": False, "blocks": 1000}
            if method == "getblock":
                return {"tx": [f"coinbase-{params[0]}", f"payment-{params[0]}"]}
            if method == "getrawtransaction":
                return {"vout": [{"value": 0, "scriptPubKey": {}},
                                 {"value": 3.125, "scriptPubKey": {"addresses": [f"t1-{params[0]}"]}}]}
            if method == "getaddresstxids":
                height = params[0]["start"]
                return [f"coinbase-{height}", f"payment-{height}"] if txids is None else txids
            if method == "getaddressbalance":
                return {"balance": 0, "received": received}
            if method == "getaddressutxos":
                if params[0]["addresses"][0] in busy:
                    raise stack.StackError("Zakura RPC getaddressutxos failed: Response is too big")
                return []
            raise AssertionError(method)
        return rpc

    def test_address_history_matches_each_sample_against_the_block_itself(self):
        with patch.object(stack, "rpc", side_effect=self.fake_chain()):
            report = stack.address_history()
        self.assertTrue(report["ok"])
        self.assertEqual([item["height"] for item in report["checked"]], [200, 450, 700, 950])
        # Ordinary payments first: coinbase usually pays a busy mining pool address.
        self.assertEqual(report["checked"][0], {"height": 200, "address": "t1-payment-200", "txid": "payment-200"})

    def test_address_history_skips_addresses_too_busy_for_one_reply(self):
        # The node refuses an oversized reply; that address proves nothing either way.
        busy = {f"t1-payment-{height}" for height in (200, 450, 700, 950)}
        with patch.object(stack, "rpc", side_effect=self.fake_chain(busy=busy)):
            report = stack.address_history()
        self.assertEqual(report["checked"][0], {"height": 200, "address": "t1-coinbase-200", "txid": "coinbase-200"})
        everything = {f"t1-{kind}-{height}" for kind in ("payment", "coinbase") for height in range(1, 1001)}
        with patch.object(stack, "rpc", side_effect=self.fake_chain(busy=everything)):
            with self.assertRaisesRegex(stack.StackError, "No checkable transparent output"):
                stack.address_history()

    def test_address_history_waits_for_the_node_instead_of_failing(self):
        with patch.object(stack, "rpc", side_effect=OSError("connection refused")):
            with self.assertRaises(stack.RpcUnavailable):
                stack.address_history()

    def test_address_history_rejects_an_empty_or_incomplete_index(self):
        for chain, message in ((self.fake_chain(txids=[]), "missing transaction"),
                               (self.fake_chain(txids=["unrelated"]), "missing transaction"),
                               (self.fake_chain(received=0), "no received funds")):
            with self.subTest(message=message), patch.object(stack, "rpc", side_effect=chain):
                with self.assertRaisesRegex(stack.StackError, message):
                    stack.address_history()


@unittest.skipUnless(shutil.which("zakurad"), "requires the real Zakura binary in the runtime image")
class RealBinaryTests(unittest.TestCase):
    def test_wrapper_environment_does_not_break_zakura_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "offline.toml"
            config.write_text("[network]\ninitial_mainnet_peers = []\n")
            output_path = root / "node.log"
            for wallet_rpc in ("", "1"):
                node = root / f"node-{wallet_rpc or 'private'}"
                node.mkdir()
                with self.subTest(wallet_rpc=wallet_rpc), patch.dict(os.environ, {
                        "ZAKURA_DB_MAJOR": "35", "ZAKURA_VERSION": "1.10.0", "ZOVEREIGN_WALLET_RPC": wallet_rpc,
                        "ZAKURA_SNAPSHOT_MANIFEST": "http://example.invalid/snapshots.json"}):
                    env = stack.zakura_environment(node)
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
                            if wallet_rpc:
                                # Cookie authentication writes Zakura's cookie where the stack reads it.
                                deadline = time.monotonic() + 20
                                while not stack.cookie_path(node).exists() and time.monotonic() < deadline:
                                    time.sleep(0.2)
                                self.assertTrue(stack.cookie_path(node).exists(), output_path.read_text())
                        finally:
                            process.terminate()
                            try:
                                process.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait()
                    self.assertNotIn("Configuration error", output_path.read_text())

    @unittest.skipUnless(shutil.which("ztreamerd"), "requires packaged runtime")
    def test_real_ztreamerd_flags_and_graceful_shutdown(self):
        version = subprocess.run(["ztreamerd", "--version"], text=True, capture_output=True, timeout=10)
        self.assertEqual(version.returncode, 0, version.stderr)
        self.assertIn("ztreamerd", version.stdout)
        help_out = subprocess.run(["ztreamerd", "--help"], text=True, capture_output=True, timeout=10)
        self.assertEqual(help_out.returncode, 0, help_out.stderr)
        self.assertIn("--index-only", help_out.stdout)
        if shutil.which("eatmydata"):
            wrapped = subprocess.run(["eatmydata", "ztreamerd", "--version"], text=True, capture_output=True, timeout=10)
            self.assertEqual(wrapped.returncode, 0, wrapped.stderr)
            self.assertIn("ztreamerd", wrapped.stdout)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            root.chmod(0o755)
            index_dir = root / "ztreamer-index"
            index_dir.mkdir()
            cookie = root / ".cookie"
            cookie.write_text("__cookie__:secret")
            if os.getuid() == 0:
                os.chown(index_dir, 10001, 10001)
                os.chown(cookie, 10001, 10001)
            with socket.socket() as unused_rpc, socket.socket() as grpc_sock, socket.socket() as metrics_sock:
                unused_rpc.bind(("127.0.0.1", 0))
                grpc_sock.bind(("127.0.0.1", 0))
                metrics_sock.bind(("127.0.0.1", 0))
                rpc_port = unused_rpc.getsockname()[1]
                grpc_port = grpc_sock.getsockname()[1]
                metrics_port = metrics_sock.getsockname()[1]
            kwargs = {"user": 10001, "group": 10001} if os.getuid() == 0 else {}
            process = subprocess.Popen([
                "ztreamerd",
                "--remote-rpc", f"http://127.0.0.1:{rpc_port}",
                "--index-dir", str(index_dir),
                "--grpc-listen", f"127.0.0.1:{grpc_port}",
                "--metrics-listen", f"127.0.0.1:{metrics_port}",
                "--grpc-max-concurrent-streams", "32",
                "--max-concurrent-blockrange", "4",
                "--log-format", "text",
                "--remote-rpc-cookie", str(cookie),
            ], start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kwargs)
            try:
                time.sleep(2)
                self.assertIsNone(process.poll(), "real ztreamerd exited while waiting for remote RPC")
            finally:
                process.terminate()
                output, _ = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, output.decode(errors="replace"))
            self.assertIn(b"using remote zakura", output)


class SupervisorTests(unittest.TestCase):
    def test_supervise_fast_readiness_polling_and_steady_state_backoff(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            clock = [0.0]
            progress_events = []
            logs = []
            health_times = []

            class FakeChild:
                def __init__(self, exit_after=None):
                    self.exit_after = exit_after

                def poll(self):
                    if self.exit_after is not None and clock[0] >= self.exit_after:
                        return 1
                    return None

            children = [FakeChild(), FakeChild(exit_after=76.0)]

            def fake_spawn(_args, **_kwargs):
                return children.pop(0)

            def fake_sleep(seconds):
                clock[0] += seconds

            def fake_progress(phase, service=None, **fields):
                progress_events.append((clock[0], phase, service, fields))

            def fake_log(message):
                logs.append((clock[0], message))

            def fake_blockchain_info():
                if clock[0] < 2.0:
                    raise OSError("connection refused")
                if clock[0] < 10.0:
                    return {"chain": "main", "pruned": False, "blocks": 100 + int(clock[0]), "estimatedheight": 200}
                return {"chain": "main", "pruned": False, "blocks": 200, "estimatedheight": 200}

            def fake_health():
                health_times.append(clock[0])
                if clock[0] in (11.0, 43.0):
                    raise stack.StackError("ztreamer has not caught up to the bundled node")
                return 199

            with patch.dict(os.environ, {}, clear=True), \
                    patch.object(stack.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(stack.time, "sleep", side_effect=fake_sleep), \
                    patch.object(stack, "spawn", side_effect=fake_spawn), \
                    patch.object(stack, "progress", side_effect=fake_progress), \
                    patch.object(stack, "log", side_effect=fake_log), \
                    patch.object(stack, "blockchain_info", side_effect=fake_blockchain_info), \
                    patch.object(stack, "health", side_effect=fake_health):
                with self.assertRaisesRegex(stack.StackError, "ztreamerd exited"):
                    stack.supervise(root, 32, 4)

            # Zakura startup reports immediately (even at monotonic == 0.0), updates immediately
            # on RPC -> catch-up transition (t=2s), refreshes status on the 5s cadence (t=8s),
            # and throttles catch-up logs rather than logging every 2s poll.
            zakura_sync = [(t, fields["message"]) for t, phase, svc, fields in progress_events
                           if phase == "syncing" and svc == "zakura"]
            self.assertEqual([t for t, _ in zakura_sync], [0.0, 2.0, 8.0])
            self.assertIn("Waiting for Zakura RPC", zakura_sync[0][1])
            self.assertIn("Zakura catch-up: height 102", zakura_sync[1][1])
            self.assertIn("Zakura catch-up: height 108", zakura_sync[2][1])
            zakura_logs = [t for t, msg in logs if "Zakura catch-up" in msg or "Waiting for Zakura RPC" in msg]
            self.assertEqual(zakura_logs, [0.0, 2.0])

            # Ztreamer spawns at t=10s ("starting" is not clobbered at t=10s), first probe runs at
            # t=11s (+1s), retries every 2s until ready at t=13s, backs off to 30s (t=43s), drops
            # back to 2s on transient failure (t=45s), and resumes 30s steady-state checks (t=75s).
            self.assertIn((10.0, "starting", "ztreamer", {}), progress_events)
            self.assertEqual(health_times, [11.0, 13.0, 43.0, 45.0, 75.0])
            ready_times = [t for t, phase, _svc, fields in progress_events
                           if phase == "ready" and fields.get("compact_block_height") == 199]
            self.assertEqual(ready_times, [13.0, 45.0, 75.0])

    def _populate_ztreamer_snapshot(self, server, prefix="/mainnet"):
        manifest_rel = "manifests/2026-12-21T040019Z.json"
        blobs = {}
        entries = []
        for idx, start_h in enumerate((0, 1000, 2000, 3000)):
            payload = (f"range-{start_h}-".encode() + bytes([(idx + 17) * 13 % 251]) * 4096)
            digest = hashlib.sha256(payload).hexdigest()
            rel_path = f"ranges/{start_h}-{digest[:8]}.bin"
            blobs[rel_path] = payload
            entries.append({
                "range_version": 1,
                "start_height": start_h,
                "end_height": start_h + 999,
                "blob_digest": digest,
                "blob_len": len(payload),
                "epoch_end": idx == 3,
            })
        raw_latest = json.dumps({
            "latest": {"manifest": manifest_rel, "sealed_through": 3999},
            "signature": "ab" * 64,
        }).encode()
        raw_manifest = json.dumps({
            "network": "Mainnet",
            "sealed_through": 3999,
            "manifest_version": 1,
            "entries": entries,
        }).encode()
        raw_sig = b"ed25519-sig-bytes"
        server["files"][f"{prefix}/latest.json"] = raw_latest
        server["files"][f"{prefix}/{manifest_rel}"] = raw_manifest
        server["files"][f"{prefix}/{manifest_rel}.sig"] = raw_sig
        for rel_path, payload in blobs.items():
            server["files"][f"{prefix}/{rel_path}"] = payload
        return manifest_rel, blobs, raw_latest, raw_manifest, raw_sig

    def test_ztreamer_prestage_eligibility_gates_and_replicate_override(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "bootstrap").mkdir()
            (root / "ztreamer-index").mkdir()

            # Peer host:port replication must never be intercepted by HTTP pre-staging.
            stale_cache = root / "bootstrap/ztreamer-cache"
            stale_cache.mkdir()
            (stale_cache / "latest.json").write_text("{}")
            with patch.dict(os.environ, {"ZTREAMER_REPLICATE_FROM": "peer.example:9067"}, clear=True):
                self.assertIsNone(stack.create_ztreamer_prestage(root, 0))
            self.assertFalse(stale_cache.exists())

            # Testnet never uses Mainnet snapshot pre-staging.
            with patch.dict(os.environ, {"ZOVEREIGN_NETWORK": "testnet"}, clear=True):
                self.assertIsNone(stack.create_ztreamer_prestage(root, 0))

            # An already-initialized LMDB index skips pre-staging and removes any leftover cache.
            stale_cache.mkdir()
            (stale_cache / "latest.json").write_text("{}")
            (root / "ztreamer-index/data.mdb").write_bytes(b"sealed-lmdb")
            with patch.dict(os.environ, {"ZTREAMER_REPLICATE_FROM": "https://snapshot.ztreamer.sh/mainnet"}, clear=True):
                self.assertIsNone(stack.create_ztreamer_prestage(root, 0))
            self.assertFalse(stale_cache.exists())

            # --replicate-from must appear exactly once when overriding a custom HTTP(S) snapshot mirror.
            replaced = stack.override_replicate_from(
                ["--replicate-from", "https://mirror.example/mainnet", "--snapshot-key", "a" * 64],
                "http://127.0.0.1:43210/snapshot",
            )
            self.assertEqual(
                replaced,
                ["--replicate-from", "http://127.0.0.1:43210/snapshot", "--snapshot-key", "a" * 64],
            )

    def test_ztreamer_prestage_defers_under_tight_extraction_disk_and_resumes_after_unlink(self):
        with tempfile.TemporaryDirectory() as temporary, publisher() as server:
            root = Path(temporary)
            (root / "bootstrap").mkdir()
            (root / "ztreamer-index").mkdir()
            manifest_rel, blobs, _, _, _ = self._populate_ztreamer_snapshot(server)
            free_now = shutil.disk_usage(root).free

            # Leave room for post-unlink caching (free_now - 1 MiB > reserve), while passing a large
            # compressed_archive_bytes to begin_during_extraction so extraction headroom surplus == 0.
            reserve = max(0, free_now - 64 * 1024 * 1024)
            with patch.dict(os.environ, {"ZTREAMER_REPLICATE_FROM": server["url"] + "/mainnet"}, clear=True):
                prestager = stack.create_ztreamer_prestage(root, reserve)
                self.assertIsNotNone(prestager)
                try:
                    prestager.begin_during_extraction(compressed_archive_bytes=free_now)
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if (prestager.cache_dir / manifest_rel).is_file():
                            break
                        time.sleep(0.05)
                    self.assertTrue((prestager.cache_dir / manifest_rel).is_file())
                    time.sleep(0.2)
                    # No range blobs may be written while extraction headroom is tight.
                    self.assertEqual(list((prestager.cache_dir / "ranges").glob("*.bin")), [])

                    # Simulate .part removal freeing headroom after extract() completes.
                    prestager.notify_extraction_complete()
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if len(list((prestager.cache_dir / "ranges").glob("*.bin"))) == len(blobs):
                            break
                        time.sleep(0.05)
                    for rel_path, expected in blobs.items():
                        self.assertEqual((prestager.cache_dir / rel_path).read_bytes(), expected)
                finally:
                    prestager.close(remove_cache=True)
            self.assertFalse((root / "bootstrap/ztreamer-cache").exists())

    def test_ztreamer_prestage_loopback_hits_range_requests_read_through_misses_and_ready_cleanup(self):
        from urllib.error import HTTPError as UrlHTTPError
        from urllib.request import Request as UrlRequest, urlopen as url_open

        with tempfile.TemporaryDirectory() as temporary, publisher() as server:
            root = Path(temporary)
            (root / "bootstrap").mkdir()
            (root / "ztreamer-index").mkdir()
            stack.STATUS_ROOT = root
            try:
                stack.progress("syncing", "zakura", message="catching up")
                manifest_rel, blobs, raw_latest, raw_manifest, _ = self._populate_ztreamer_snapshot(server)
                # Cloudflare rejects Python-urllib's default User-Agent with HTTP 403 Forbidden;
                # both background pre-staging and read-through cache misses must send HTTP_USER_AGENT.
                server["reject_default_python_ua"] = True
                blob_paths = sorted(blobs.keys())

                with patch.dict(os.environ, {"ZTREAMER_REPLICATE_FROM": server["url"] + "/mainnet"}, clear=True):
                    prestager = stack.create_ztreamer_prestage(root, 0)
                    self.assertIsNotNone(prestager)
                    try:
                        prestager.begin_during_extraction(compressed_archive_bytes=1024)
                        deadline = time.monotonic() + 5
                        while time.monotonic() < deadline:
                            if all((prestager.cache_dir / rel).is_file() for rel in blob_paths):
                                break
                            time.sleep(0.05)
                        for rel in blob_paths:
                            self.assertTrue((prestager.cache_dir / rel).is_file())

                        # Additive status telemetry must preserve primary phase/service unchanged.
                        with patch.object(stack, "blockchain_info", side_effect=OSError("starting")):
                            observed_status = stack.status(root)
                        self.assertEqual(observed_status["phase"], "syncing")
                        self.assertEqual(observed_status["service"], "zakura")
                        self.assertEqual(observed_status["ztreamer_cached_bytes"], sum(len(v) for v in blobs.values()))
                        self.assertEqual(observed_status["ztreamer_total_bytes"], sum(len(v) for v in blobs.values()))

                        # Handoff to ztreamerd and evict one cached blob to exercise read-through miss + Range.
                        prestager.handoff_to_consumer()
                        hit_rel = blob_paths[0]
                        miss_rel = blob_paths[-1]
                        (prestager.cache_dir / miss_rel).unlink()
                        server["requests"].clear()

                        # Cached metadata & blob must be served from local disk (0 upstream requests),
                        # supporting both HTTP 200 (offset 0) and HTTP 206 (Range: bytes=offset-).
                        with url_open(f"{prestager.loopback_url}/latest.json", timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertEqual(resp.read(), raw_latest)
                        with url_open(f"{prestager.loopback_url}/{manifest_rel}", timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertEqual(resp.read(), raw_manifest)
                        with url_open(f"{prestager.loopback_url}/{hit_rel}", timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertEqual(resp.read(), blobs[hit_rel])
                        with url_open(UrlRequest(f"{prestager.loopback_url}/{hit_rel}", headers={"Range": "bytes=12-"}), timeout=5) as resp:
                            self.assertEqual(resp.status, 206)
                            self.assertEqual(resp.read(), blobs[hit_rel][12:])
                        self.assertEqual(server["requests"], [])

                        # Uncached tail blob must transparently read through from upstream (both 200 and 206).
                        with url_open(f"{prestager.loopback_url}/{miss_rel}", timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertEqual(resp.read(), blobs[miss_rel])
                        with url_open(UrlRequest(f"{prestager.loopback_url}/{miss_rel}", headers={"Range": "bytes=8-31"}), timeout=5) as resp:
                            self.assertEqual(resp.status, 206)
                            self.assertEqual(resp.read(), blobs[miss_rel][8:32])
                        self.assertEqual(len([p for p, _ in server["requests"] if p.endswith(miss_rel)]), 2)
                        self.assertTrue(all(ua == stack.HTTP_USER_AGENT for _, ua in server["user_agents"]))

                        # Unsafe or unexpected paths on loopback server must return 404.
                        for bad_path in ("/snapshot/../latest.json", "/snapshot/ranges/../../etc/passwd", "/other/latest.json"):
                            with self.assertRaises(UrlHTTPError) as ctx:
                                url_open(f"http://127.0.0.1:{prestager.server.server_port}{bad_path}", timeout=5)
                            try:
                                self.assertEqual(ctx.exception.code, 404)
                            finally:
                                ctx.exception.close()

                        # Supervise wires --replicate-from to loopback and cleans up cache once health() is ready.
                        spawned_args = []
                        clock = [0.0]

                        class FakeChild:
                            def __init__(self, exit_after=None):
                                self.exit_after = exit_after

                            def poll(self):
                                return 1 if (self.exit_after is not None and clock[0] >= self.exit_after) else None

                        kids = [FakeChild(), FakeChild(exit_after=5.0)]

                        def fake_spawn(cmd_args, **_kw):
                            spawned_args.append(list(cmd_args))
                            return kids.pop(0)

                        with patch.object(stack.time, "monotonic", side_effect=lambda: clock[0]), \
                                patch.object(stack.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                                patch.object(stack, "spawn", side_effect=fake_spawn), \
                                patch.object(stack, "blockchain_info", return_value={"chain": "main", "pruned": False, "blocks": 200, "estimatedheight": 200}), \
                                patch.object(stack, "health", return_value=199):
                            with self.assertRaisesRegex(stack.StackError, "ztreamerd exited"):
                                stack.supervise(
                                    root, 32, 4,
                                    ["--replicate-from", server["url"] + "/mainnet"],
                                    prestager=prestager,
                                )

                        ztreamer_cmd = spawned_args[1]
                        self.assertEqual(ztreamer_cmd.count("--replicate-from"), 1)
                        repl_url = ztreamer_cmd[ztreamer_cmd.index("--replicate-from") + 1]
                        self.assertTrue(repl_url.startswith("http://127.0.0.1:"))
                        self.assertFalse((root / "bootstrap/ztreamer-cache").exists())
                        self.assertIsNone(prestager.loopback_url)
                    finally:
                        prestager.close(remove_cache=True)
            finally:
                stack.STATUS_ROOT = None

    def test_supervise_launches_ztreamerd_early_during_zakura_catchup_once_snapshot_covered(self):
        with tempfile.TemporaryDirectory() as temporary, publisher() as server:
            root = Path(temporary) / "data"
            wallet_cookies = Path(temporary) / "wallet-rpc"
            root.mkdir()
            wallet_cookies.mkdir()
            (root / "bootstrap").mkdir()
            (root / "ztreamer-index").mkdir()
            self._populate_ztreamer_snapshot(server)  # sealed_through == 3999

            env_vars = {
                "DATA_DIR": str(root),
                "ZTREAMER_REPLICATE_FROM": server["url"] + "/mainnet",
                "ZOVEREIGN_WALLET_RPC": "1",
                "RPC_READY_TIMEOUT": "20",
            }
            with patch.dict(os.environ, env_vars, clear=True), \
                    patch.object(stack, "WALLET_RPC_DIR", wallet_cookies):
                prestager = stack.create_ztreamer_prestage(root, 0)
                self.assertIsNotNone(prestager)
                try:
                    prestager.notify_extraction_complete()
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and prestager.target_sealed_height() is None:
                        time.sleep(0.05)
                    self.assertEqual(prestager.target_sealed_height(), 3999)

                    clock = [0.0]
                    spawned = []
                    progress_events = []

                    class FakeChild:
                        def __init__(self, exit_after=None):
                            self.exit_after = exit_after

                        def poll(self):
                            return 1 if (self.exit_after is not None and clock[0] >= self.exit_after) else None

                    kids = [FakeChild(), FakeChild(exit_after=10.0)]

                    def fake_spawn(cmd_args, **_kw):
                        spawned.append((clock[0], list(cmd_args)))
                        return kids.pop(0)

                    def fake_blockchain_info():
                        if clock[0] < 2.0:
                            raise OSError("connection refused")
                        (root / "rpc").mkdir(exist_ok=True)
                        secret = "__cookie__:rotated" if clock[0] >= 6.0 else "__cookie__:initial"
                        (root / "rpc" / ".cookie").write_text(secret)
                        if clock[0] < 4.0:
                            # 3500 < sealed_through (3999): must NOT launch ztreamerd yet.
                            return {"chain": "main", "pruned": False, "blocks": 3500, "estimatedheight": 10000}
                        if clock[0] < 9.0:
                            # 4000 >= sealed_through (3999), still 6000 blocks behind tip: launch ztreamerd now!
                            return {"chain": "main", "pruned": False, "blocks": 4000 + int(clock[0]), "estimatedheight": 10000}
                        return {"chain": "main", "pruned": False, "blocks": 9998, "estimatedheight": 10000}

                    def fake_grpc(method, data=None):
                        if method == "GetLightdInfo":
                            return {
                                "chainName": "main",
                                "blockHeight": 9998,
                                "consensusBranchId": "c8e71055",
                                "upgradeHeight": 0,
                            }
                        if method == "GetBlock":
                            return {"height": data["height"]}
                        raise AssertionError(method)

                    def fake_blockchain_info_with_upgrades():
                        base = fake_blockchain_info()
                        base["consensus"] = {"chaintip": "c8e71055"}
                        base["upgrades"] = {"c8e71055": {"name": "NU6", "activationheight": 1}}
                        return base

                    with patch.object(stack.time, "monotonic", side_effect=lambda: clock[0]), \
                            patch.object(stack.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                            patch.object(stack, "spawn", side_effect=fake_spawn), \
                            patch.object(stack, "progress", side_effect=lambda phase, svc=None, **f: progress_events.append((clock[0], phase, svc, f))), \
                            patch.object(stack, "blockchain_info", side_effect=fake_blockchain_info_with_upgrades), \
                            patch.object(stack, "grpc", side_effect=fake_grpc):
                        with self.assertRaisesRegex(stack.StackError, "ztreamerd exited"):
                            stack.supervise(
                                root, 32, 4,
                                ["--replicate-from", server["url"] + "/mainnet"],
                                prestager=prestager,
                            )

                    # Zakura spawned at t=0.0; ztreamerd held back at t=2.0 (3500 < 3999) and spawned
                    # early at t=4.0 (4004 >= 3999) despite Zakura still being ~6000 blocks behind tip.
                    self.assertEqual([t for t, _ in spawned], [0.0, 4.0])
                    self.assertIn("--remote-rpc-cookie", spawned[1][1])
                    # At t=5.0 and t=7.0, health() saw Zakura still catching up, so "ready" was gated
                    # until t=9.0 when both Zakura and Ztreamer reached live tip (9998/10000).
                    sync_ztreamer = [(t, f["message"]) for t, ph, svc, f in progress_events if ph == "syncing" and svc == "ztreamer"]
                    self.assertEqual([t for t, _ in sync_ztreamer], [5.0, 7.0])
                    self.assertTrue(all(msg == "Zakura is catching up to the network" for _, msg in sync_ztreamer))
                    ready_events = [(t, f["compact_block_height"]) for t, ph, _svc, f in progress_events if ph == "ready"]
                    self.assertEqual(ready_events, [(9.0, 9997)])
                    # Wallet cookie rotated during concurrent catch-up and prestage cache cleaned on ready.
                    self.assertEqual((wallet_cookies / ".cookie").read_text(), "__cookie__:rotated")
                    self.assertFalse((root / "bootstrap/ztreamer-cache").exists())
                finally:
                    prestager.close(remove_cache=True)

            # If Zakura launches ztreamerd early and then stalls below near_tip past RPC_READY_TIMEOUT,
            # supervise() must still enforce RPC_READY_TIMEOUT.
            with patch.dict(os.environ, {"DATA_DIR": str(root), "RPC_READY_TIMEOUT": "6"}, clear=True):
                (root / "bootstrap").mkdir(exist_ok=True)
                stale_prestage = stack.ZtreamerPrestage(root, server["url"] + "/mainnet", 0)
                stale_prestage.sealed_through = 3999
                clock = [0.0]

                class NeverExits:
                    def poll(self):
                        return None

                try:
                    with patch.object(stack.time, "monotonic", side_effect=lambda: clock[0]), \
                            patch.object(stack.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                            patch.object(stack, "spawn", side_effect=lambda *_a, **_k: NeverExits()), \
                            patch.object(stack, "blockchain_info", return_value={"chain": "main", "pruned": False, "blocks": 4100, "estimatedheight": 10000}):
                        with self.assertRaisesRegex(stack.StackError, "RPC_READY_TIMEOUT"):
                            stack.supervise(root, 32, 4, prestager=stale_prestage)
                finally:
                    stale_prestage.close(remove_cache=True)

    def test_defer_import_fsync_stages_eatmydata_flushes_and_restarts_durable_ztreamerd(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "bootstrap").mkdir()
            index_dir = root / "ztreamer-index"
            index_dir.mkdir()

            with patch.dict(os.environ, {"ZOVEREIGN_DEFER_IMPORT_FSYNC": "maybe"}, clear=True):
                with self.assertRaisesRegex(stack.StackError, "ZOVEREIGN_DEFER_IMPORT_FSYNC must be 0 or 1"):
                    stack.defer_import_fsync_enabled()

            # Any leftover staging directory from an interrupted run is wiped on startup.
            leftover = index_dir / stack.ZTREAMER_STAGING_DIR
            leftover.mkdir()
            (leftover / "data.mdb").write_bytes(b"torn-unflushed")

            clock = [0.0]
            spawned = []
            stopped = []
            progress_events = []

            class FakeChild:
                def __init__(self, label, exit_after=None, exit_code=1):
                    self.label = label
                    self.exit_after = exit_after
                    self.exit_code = exit_code
                    self.returncode = None

                def poll(self):
                    if self.exit_after is not None and clock[0] >= self.exit_after:
                        self.returncode = self.exit_code
                        return self.exit_code
                    return None

            children = [
                FakeChild("zakura"),
                FakeChild("ztreamer-staged", exit_after=1.0, exit_code=0),
                FakeChild("ztreamer-durable", exit_after=4.0, exit_code=1),
            ]

            def fake_spawn(cmd_args, **_kw):
                child = children.pop(0)
                spawned.append((clock[0], list(cmd_args), child.label))
                if child.label == "ztreamer-staged":
                    # Simulate LMDB writing data.mdb and lock.mdb inside .staging-import.
                    staged_path = Path(cmd_args[cmd_args.index("--index-dir") + 1])
                    (staged_path / "data.mdb").write_bytes(b"sealed-lmdb-snapshot-bytes")
                    (staged_path / "lock.mdb").write_bytes(b"temp-lock-table")
                    self.assertFalse((index_dir / "data.mdb").exists())
                elif child.label == "ztreamer-durable":
                    # Canonical data.mdb must already be promoted and staging removed before durable spawn.
                    self.assertEqual((index_dir / "data.mdb").read_bytes(), b"sealed-lmdb-snapshot-bytes")
                    self.assertFalse((index_dir / stack.ZTREAMER_STAGING_DIR).exists())
                return child

            def fake_stop(proc, grace=90):
                stopped.append((clock[0], proc.label, grace))

            with patch.dict(os.environ, {"DATA_DIR": str(root), "ZOVEREIGN_DEFER_IMPORT_FSYNC": "1"}, clear=True), \
                    patch.object(stack.shutil, "which", side_effect=lambda name: "/usr/bin/eatmydata" if name == "eatmydata" else shutil.which(name)), \
                    patch.object(stack.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(stack.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                    patch.object(stack, "spawn", side_effect=fake_spawn), \
                    patch.object(stack, "stop", side_effect=fake_stop), \
                    patch.object(stack, "progress", side_effect=lambda phase, svc=None, **f: progress_events.append((clock[0], phase, svc, f))), \
                    patch.object(stack, "blockchain_info", return_value={"chain": "main", "pruned": False, "blocks": 500, "estimatedheight": 500}), \
                    patch.object(stack, "health", return_value=499):
                with self.assertRaisesRegex(stack.StackError, "ztreamerd exited"):
                    stack.supervise(root, 32, 4)

            self.assertEqual([label for _, _, label in spawned], ["zakura", "ztreamer-staged", "ztreamer-durable"])
            staged_cmd = spawned[1][1]
            durable_cmd = spawned[2][1]
            self.assertEqual(staged_cmd[0], "/usr/bin/eatmydata")
            self.assertEqual(staged_cmd[1], "ztreamerd")
            self.assertIn("--index-only", staged_cmd)
            self.assertEqual(staged_cmd[staged_cmd.index("--index-dir") + 1], str(index_dir / stack.ZTREAMER_STAGING_DIR))
            self.assertEqual(durable_cmd[0], "ztreamerd")
            self.assertNotIn("/usr/bin/eatmydata", durable_cmd)
            self.assertNotIn("--index-only", durable_cmd)
            self.assertEqual(durable_cmd[durable_cmd.index("--index-dir") + 1], str(index_dir))
            self.assertEqual(stopped, [(1.0, "ztreamer-staged", 90)])
            # "ready" is NOT reported at t=1.0 during the eatmydata run — only at t=2.0 once
            # the durable non-eatmydata ztreamerd passes health().
            ready_times = [t for t, ph, _svc, _f in progress_events if ph == "ready"]
            self.assertEqual(ready_times, [2.0])

            # Subsequent restarts with an already-populated data.mdb skip staging/eatmydata completely.
            subsequent_spawns = []
            restart_kids = [FakeChild("zakura"), FakeChild("ztreamer-direct", exit_after=2.0)]
            clock[0] = 0.0
            with patch.dict(os.environ, {"DATA_DIR": str(root), "ZOVEREIGN_DEFER_IMPORT_FSYNC": "1"}, clear=True), \
                    patch.object(stack.shutil, "which", return_value="/usr/bin/eatmydata"), \
                    patch.object(stack.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(stack.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                    patch.object(stack, "spawn", side_effect=lambda cmd, **_kw: (subsequent_spawns.append(list(cmd)), restart_kids.pop(0))[1]), \
                    patch.object(stack, "blockchain_info", return_value={"chain": "main", "pruned": False, "blocks": 500, "estimatedheight": 500}), \
                    patch.object(stack, "health", return_value=499):
                with self.assertRaisesRegex(stack.StackError, "ztreamerd exited"):
                    stack.supervise(root, 32, 4)
            self.assertEqual(len(subsequent_spawns), 2)
            self.assertEqual(subsequent_spawns[1][0], "ztreamerd")
            self.assertEqual(subsequent_spawns[1][subsequent_spawns[1].index("--index-dir") + 1], str(index_dir))

    def test_bootstrap_shutdown_restart_and_child_failure(self):
        with tempfile.TemporaryDirectory() as temporary, publisher() as server:
            fixtures(server)
            base = Path(temporary)
            base.chmod(0o755)
            binaries = base / "bin"
            binaries.mkdir()
            for name in ("zakurad", "ztreamerd"):
                path = binaries / name
                path.write_text(FAKE_SERVICE)
                path.chmod(0o755)
            data = base / "data"
            legacy = data / "lightwalletd"
            legacy.mkdir(parents=True)
            (legacy / "keep").write_text("legacy-data")
            env = {**os.environ, "PATH": str(binaries) + ":" + os.environ["PATH"], "DATA_DIR": str(data),
                   "ZAKURA_SNAPSHOT_MANIFEST": server["url"] + "/node.json",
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
                    wait_for(lambda: any(item["name"] == "ztreamerd" and item["kind"] == "start" for item in events()))
                    started = [item for item in events() if item["kind"] == "start"]
                    self.assertEqual([item["name"] for item in started], ["zakurad", "ztreamerd"])
                    self.assertEqual(started[0]["rpc"], "127.0.0.1:8232")
                    self.assertNotEqual(started[0]["uid"], 0)
                    self.assertIn("--remote-rpc", started[1]["args"])
                    self.assertIn("http://127.0.0.1:8232", started[1]["args"])
                    self.assertIn("--grpc-max-concurrent-streams", started[1]["args"])
                    self.assertIn("32", started[1]["args"])
                    self.assertIn("--max-concurrent-blockrange", started[1]["args"])
                    self.assertIn("4", started[1]["args"])
                    self.assertTrue((data / "ztreamer-index").is_dir())
                    self.assertEqual((legacy / "keep").read_text(), "legacy-data")
                    second = subprocess.run([sys.executable, str(MODULE), "run"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)
                    self.assertEqual(second.returncode, 1)
                    self.assertIn(b"Another stack is already using this data volume", second.stdout)
                    process.send_signal(signal.SIGTERM)
                    self.assertEqual(process.wait(timeout=15), 0)
                    self.assertEqual(sum(item["kind"] == "stop" for item in events()), 2)
                    requests = len(server["requests"])
                    server["fail"] = True
                    process = subprocess.Popen([sys.executable, str(MODULE), "run"], env=env, stdout=output, stderr=output)
                    wait_for(lambda: sum(item["name"] == "ztreamerd" and item["kind"] == "start" for item in events()) == 2)
                    self.assertEqual(len(server["requests"]), requests)
                    self.assertEqual((legacy / "keep").read_text(), "legacy-data")
                    child = [item for item in events() if item["name"] == "ztreamerd" and item["kind"] == "start"][-1]
                    os.kill(child["pid"], signal.SIGTERM)
                    self.assertEqual(process.wait(timeout=15), 1)
                    self.assertEqual(sum(item["name"] == "zakurad" and item["kind"] == "stop" for item in events()), 2)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=15)

    def test_progress_skips_fsync_and_write_json_is_thread_safe(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fsync_fds = []
            real_fsync = os.fsync

            def track_fsync(fd):
                fsync_fds.append(fd)
                return real_fsync(fd)

            prev_status_root = stack.STATUS_ROOT
            stack.STATUS_ROOT = root
            try:
                with patch.object(stack.os, "fsync", side_effect=track_fsync):
                    stack.progress("downloading", "zakura", completed_bytes=512, total_bytes=1024)
                    self.assertEqual(len(fsync_fds), 0, "advisory status.json writes must not fsync")
                    durable = root / "checkpoint.json"
                    stack.write_json(durable, {"ok": True})
                    self.assertEqual(len(fsync_fds), 1, "durable checkpoints must still fsync")

                # Concurrent threads writing to the same path must never collide on a shared .tmp path.
                errors = []
                shared = root / "concurrent.json"

                def writer(worker_id):
                    try:
                        for step in range(25):
                            stack.write_json(shared, {"worker": worker_id, "step": step}, fsync=False)
                    except BaseException as err:
                        errors.append(err)

                workers = [threading.Thread(target=writer, args=(idx,)) for idx in range(6)]
                for thread in workers:
                    thread.start()
                for thread in workers:
                    thread.join()
                self.assertEqual(errors, [])
                self.assertIn("worker", json.loads(shared.read_text()))
                leftovers = [p.name for p in root.iterdir() if ".tmp" in p.name]
                self.assertEqual(leftovers, [])
            finally:
                stack.STATUS_ROOT = prev_status_root

    def test_async_bootstrap_cleanup_overlaps_archive_reclaim_and_joins_before_ready(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "bootstrap").mkdir(parents=True)
            with publisher() as server:
                fixtures(server)
                manifest_url = f"{server['url']}/node.json"

                sync_entered = threading.Event()
                allow_sync_finish = threading.Event()

                def slow_sync(_path):
                    sync_entered.set()
                    allow_sync_finish.wait(timeout=5)

                with patch.object(stack, "sync_filesystem", side_effect=slow_sync):
                    cleanup_task = stack.bootstrap("zakura", root, manifest_url, 2048, 0, async_cleanup=True)
                    self.assertIsNotNone(cleanup_task)
                    self.assertTrue(sync_entered.wait(timeout=3))
                    # Target database is already promoted and .tar.zst.part is gone while sync_filesystem runs.
                    self.assertTrue((root / "zakura/.bootstrap.json").is_file())
                    self.assertFalse((root / "bootstrap/zakura.tar.zst.part").exists())
                    self.assertTrue(cleanup_task.is_alive())
                    allow_sync_finish.set()
                    cleanup_task.join(timeout=5)
                    self.assertFalse(cleanup_task.is_alive())
                    self.assertEqual([p.name for p in (root / "bootstrap").iterdir()], [])

    def test_supervise_polls_zakura_rpc_at_subsecond_warmup_cadence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            clock = [0.0]
            sleeps = []

            class FakeChild:
                def __init__(self, code=None):
                    self.code = code

                def poll(self):
                    return self.code

            def fake_sleep(seconds):
                sleeps.append(seconds)
                clock[0] += seconds

            def fake_blockchain_info():
                if clock[0] < 1.5:
                    raise OSError("connection refused")
                return {"chain": "main", "pruned": False, "blocks": 200, "estimatedheight": 200}

            with patch.dict(os.environ, {}, clear=True), \
                    patch.object(stack.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(stack.time, "sleep", side_effect=fake_sleep), \
                    patch.object(stack, "spawn", side_effect=[FakeChild(None), FakeChild(1)]), \
                    patch.object(stack, "stop"), \
                    patch.object(stack, "progress"), \
                    patch.object(stack, "log"), \
                    patch.object(stack, "blockchain_info", side_effect=fake_blockchain_info):
                with self.assertRaisesRegex(stack.StackError, "ztreamerd exited"):
                    stack.supervise(root, 32, 4)

            # Warmup RPC connection-refused retries use 0.5s polls (reaching RPC ready at t=1.5s, not 2.0s).
            self.assertEqual(sleeps[:3], [0.5, 0.5, 0.5])
            self.assertEqual(clock[0], 1.5)

    def test_sync_rate_early_ztreamer_launch_and_epoch_preserving_stall_recovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "bootstrap").mkdir()
            (root / "ztreamer-index").mkdir()
            prestager = stack.ZtreamerPrestage(root, "https://snapshot.ztreamer.sh/mainnet", 0)
            prestager.sealed_through = 4000

            clock = [0.0]
            spawned = []
            stopped = []

            class FakeChild:
                def __init__(self, label, exit_at=None, exit_code=1):
                    self.label = label
                    self.exit_at = exit_at
                    self.exit_code = exit_code
                    self.returncode = None

                def poll(self):
                    if self.exit_at is not None and clock[0] >= self.exit_at:
                        self.returncode = self.exit_code
                        return self.exit_code
                    return None

            kids = [
                FakeChild("zakura"),
                FakeChild("ztreamer-early", exit_at=6.0, exit_code=1),
                FakeChild("ztreamer-resumed", exit_at=14.0, exit_code=1),
            ]

            def fake_spawn(cmd_args, **_kw):
                child = kids.pop(0)
                spawned.append((clock[0], child.label, list(cmd_args)))
                return child

            # At t=0: height 3000 (< 4000). At t=2: 3060 (+30 blk/s, sample 1).
            # At t=4: 3120 (+30 blk/s, sample 2 -> ETA ~29s <= 180s -> launches ztreamerd early!).
            # Then Zakura stalls at 3120 through t=8 while ztreamer-early exits(1) at t=6 (< 4000);
            # supervise() must NOT kill zakura, must wait until Zakura reaches 4005 at t=10, and
            # resume ztreamerd cleanly to reach ready at t=11.
            def fake_blockchain_info():
                if clock[0] < 2.0:
                    h = 3000
                elif clock[0] < 4.0:
                    h = 3060
                elif clock[0] < 10.0:
                    h = 3120
                else:
                    h = 9998
                return {
                    "chain": "main",
                    "pruned": False,
                    "blocks": h,
                    "estimatedheight": 10000,
                }

            def fake_health():
                if clock[0] < 10.0:
                    raise stack.StackError("Zakura is catching up to the network")
                return 9997

            with patch.dict(os.environ, {"DATA_DIR": str(root)}, clear=True), \
                    patch.object(stack.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(stack.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                    patch.object(stack, "spawn", side_effect=fake_spawn), \
                    patch.object(stack, "stop", side_effect=lambda p, grace=90: stopped.append((clock[0], p.label))), \
                    patch.object(stack, "progress"), \
                    patch.object(stack, "log"), \
                    patch.object(stack, "blockchain_info", side_effect=fake_blockchain_info), \
                    patch.object(stack, "health", side_effect=fake_health):
                with self.assertRaisesRegex(stack.StackError, "ztreamerd exited"):
                    stack.supervise(root, 32, 4, prestager=prestager)

            self.assertEqual([(t, label) for t, label, _ in spawned], [
                (0.0, "zakura"),
                (4.0, "ztreamer-early"),
                (10.0, "ztreamer-resumed"),
            ])
            self.assertEqual(stopped, [(6.0, "ztreamer-early")])

    def test_prestage_dynamic_headroom_sendfile_fallback_and_auto_defer_fsync(self):
        from urllib.request import Request as UrlRequest, urlopen as url_open

        with tempfile.TemporaryDirectory() as temporary, publisher() as server:
            root = Path(temporary)
            (root / "bootstrap").mkdir()
            index_dir = root / "ztreamer-index"
            index_dir.mkdir()
            manifest_rel, blobs, _, _, _ = self._populate_ztreamer_snapshot(server)
            free_now = shutil.disk_usage(root).free
            reserve = max(0, free_now - 64 * 1024 * 1024)

            with patch.dict(os.environ, {"ZTREAMER_REPLICATE_FROM": server["url"] + "/mainnet"}, clear=True):
                prestager = stack.create_ztreamer_prestage(root, reserve)
                self.assertIsNotNone(prestager)
                try:
                    # Initially 0 bytes extracted of a large archive -> headroom blocks blob caching.
                    prestager.begin_during_extraction(
                        compressed_archive_bytes=free_now,
                        compressed_bytes_fed=0,
                        archive_bytes_written=free_now,
                    )
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not (prestager.cache_dir / manifest_rel).is_file():
                        time.sleep(0.05)
                    time.sleep(0.15)
                    self.assertEqual(list((prestager.cache_dir / "ranges").glob("*.bin")), [])

                    # Once 99.99% of the archive is already extracted on disk, remaining headroom shrinks
                    # below the 64 MiB free margin and pre-staging unblocks BEFORE .part unlink!
                    prestager.update_extraction_progress(
                        compressed_bytes_fed=max(0, free_now - 1024 * 1024),
                        archive_bytes_written=free_now,
                    )
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if len(list((prestager.cache_dir / "ranges").glob("*.bin"))) == len(blobs):
                            break
                        time.sleep(0.05)
                    self.assertEqual(len(list((prestager.cache_dir / "ranges").glob("*.bin"))), len(blobs))

                    # Verify _serve_cached falls back cleanly when os.sendfile raises OSError (e.g. EINVAL).
                    hit_rel = sorted(blobs.keys())[0]
                    with patch.object(stack.os, "sendfile", side_effect=OSError(22, "Invalid argument")):
                        with url_open(UrlRequest(f"{prestager.loopback_url}/{hit_rel}", headers={"Range": "bytes=16-63"}), timeout=5) as resp:
                            self.assertEqual(resp.status, 206)
                            self.assertEqual(resp.read(), blobs[hit_rel][16:64])
                finally:
                    prestager.close(remove_cache=True)

            # Verify ZOVEREIGN_DEFER_IMPORT_FSYNC=auto / unset high-latency detection vs fast storage.
            with patch.dict(os.environ, {"ZOVEREIGN_DEFER_IMPORT_FSYNC": "auto"}, clear=True):
                with patch.object(stack, "probe_fsync_median_seconds", return_value=0.035):
                    self.assertTrue(stack.defer_import_fsync_enabled(probe_dir=index_dir))
                with patch.object(stack, "probe_fsync_median_seconds", return_value=0.002):
                    self.assertFalse(stack.defer_import_fsync_enabled(probe_dir=index_dir))
            with patch.dict(os.environ, {"ZOVEREIGN_DEFER_IMPORT_FSYNC": "0"}, clear=True):
                with patch.object(stack, "probe_fsync_median_seconds", return_value=0.050):
                    self.assertFalse(stack.defer_import_fsync_enabled(probe_dir=index_dir))


if __name__ == "__main__":
    unittest.main(verbosity=2)
