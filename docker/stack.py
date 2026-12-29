#!/usr/bin/env python3
"""Bootstrap and supervise a self-contained Zakura + ztreamer stack."""

import base64
from collections import deque
import ctypes
import ctypes.util
import fcntl
import hashlib
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tarfile
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen


ZAKURA_MANIFEST = "https://zakura.valargroup.dev/mainnet/snapshots.json"
ZTREAMER_SNAPSHOT = "https://snapshot.ztreamer.sh/mainnet"
ZTREAMER_CACHE_DIR = "ztreamer-cache"
ZTREAMER_STAGING_DIR = ".staging-import"
ZTREAMER_PRESTAGE_WORKERS = 8
ZTREAMER_EXTRACT_HEADROOM_FACTOR = 1.25
ZTREAMER_DISK_PROBE_BYTES = 64 * 1024 * 1024
ZTREAMER_EARLY_LAUNCH_ETA_SECONDS = 180.0
ZTREAMER_MIN_SYNC_SAMPLES = 2
DEFER_FSYNC_AUTO_THRESHOLD_SECONDS = 0.020
ZTREAMER_MANIFEST_RE = re.compile(r"^manifests/[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}Z\.json$")
ZTREAMER_RANGE_RE = re.compile(r"^ranges/[0-9]+-[0-9a-f]{8}\.bin$")
HTTP_USER_AGENT = "zovereign/1.11"
RPC_URL = "http://127.0.0.1:8232"
# Wallet server mode: Zakura's cookie, and the copy published for wallet servers.
WALLET_RPC_DIR = Path("/wallet-rpc")
COOKIE_NAME = ".cookie"
RUNTIME_UID = 10001
ZAKURA_WARMUP_POLL_SECONDS = 0.5
ZAKURA_WARMUP_WINDOW = 30.0
ZAKURA_POLL_SECONDS = 2
ZAKURA_PROGRESS_INTERVAL = 5
ZAKURA_LOG_INTERVAL = 30
INITIAL_HEALTH_DELAY = 1
STARTUP_HEALTH_INTERVAL = 2
STEADY_HEALTH_INTERVAL = 30
DEFAULT_DOWNLOAD_WORKERS = 8
MAX_DOWNLOAD_WORKERS = 16
DEFAULT_DOWNLOAD_CHUNK_MIB = 128
DOWNLOAD_BUFFER_BYTES = 1024 * 1024
DOWNLOAD_CONNECT_TIMEOUT = 20
DOWNLOAD_READ_TIMEOUT = 60
TAIL_WINDOW_BYTES = 2 * 1024**3
TAIL_CHUNK_BYTES = 64 * 1024 * 1024
FRONTIER_STALL_HEDGE_SECONDS = 5.0
STRAGGLER_HEDGE_SECONDS = 15.0
MIRROR_MAX_COOLDOWN_SECONDS = 30.0
HASH_CACHE_BYTES = 512 * 1024 * 1024
DIRECT_STREAM_WINDOW_BYTES = 1024 * 1024 * 1024
HASH_READ_BYTES = 8 * 1024 * 1024
EXTRACTOR_QUEUE_BYTES = 64 * 1024 * 1024
LINUX_F_SETPIPE_SZ = 1031
STREAM_PIPE_BYTES = 1024 * 1024
CHECKPOINT_BYTES = 2 * 1024**3
SPARSE_PUNCH_BYTES = 16 * 1024 * 1024
SPARSE_PUNCH_ALIGN = 4096
FALLOC_FL_KEEP_SIZE = 0x01
FALLOC_FL_PUNCH_HOLE = 0x02
PROGRESS_UPDATE_INTERVAL = 1.0
CHILDREN = set()
CHILDREN_LOCK = threading.Lock()
LOG_LOCK = threading.Lock()
VOLUME_LOCK = None
STATUS_ROOT = None
PROGRESS = {}
PROGRESS_LOCK = threading.Lock()
_TEMP_SEQ = 0
_TEMP_SEQ_LOCK = threading.Lock()


class StackError(Exception):
    pass


class Shutdown(BaseException):
    pass


class RpcUnavailable(StackError):
    """The node RPC is not answering yet, so a check cannot run."""


def log(message):
    with LOG_LOCK:
        sys.stdout.write(f"[zovereign] {message}\n")
        sys.stdout.flush()


def positive_int(value, name, minimum=1):
    if not re.fullmatch(r"[0-9]+", str(value)) or int(value) < minimum:
        raise StackError(f"{name} must be an integer >= {minimum}")
    return int(value)


def wallet_limits():
    def configured(name, fallback):
        value = os.environ.get(name)
        if value is None:
            return fallback
        if not re.fullmatch(r"[0-9]+", value) or not (1 <= int(value) <= 4096):
            raise StackError(f"{name} must be an integer from 1 through 4096")
        return int(value)

    total = configured("ZOVEREIGN_MAX_ACTIVE_RPCS", 32)
    scans = configured("ZOVEREIGN_MAX_BLOCK_SCANS", 4)
    if scans >= total:
        raise StackError(
            "ZOVEREIGN_MAX_BLOCK_SCANS must be below ZOVEREIGN_MAX_ACTIVE_RPCS "
            "to leave room for other wallet requests"
        )
    return total, scans


def replica_source(value):
    if value.startswith(("http://", "https://")):
        parsed = urlparse(value)
        if parsed.netloc:
            return value
        raise StackError("ZTREAMER_REPLICATE_FROM URL must include a host")
    if "/" not in value and ":" in value:
        host, port = value.rsplit(":", 1)
        if host and re.fullmatch(r"[0-9]+", port) and 1 <= int(port) <= 65535:
            return value
    raise StackError("ZTREAMER_REPLICATE_FROM must be an http(s) URL or host:port")


def ztreamer_options():
    args = []
    source = os.environ.get("ZTREAMER_REPLICATE_FROM", "").strip()
    if source:
        args.extend(["--replicate-from", replica_source(source)])
    key = os.environ.get("ZTREAMER_SNAPSHOT_KEY", "").strip()
    if key:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", key):
            raise StackError("ZTREAMER_SNAPSHOT_KEY must be a 64-character hex Ed25519 public key")
        args.extend(["--snapshot-key", key])
    map_size = os.environ.get("ZTREAMER_INDEX_MAP_SIZE", "").strip()
    if map_size:
        args.extend(["--index-map-size", str(positive_int(map_size, "ZTREAMER_INDEX_MAP_SIZE"))])
    return args


def spawn(args, **kwargs):
    process = subprocess.Popen(args, start_new_session=True, **kwargs)
    with CHILDREN_LOCK:
        CHILDREN.add(process)
    return process


def stop(process, grace=90):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError) as signal_error:
            # A short-lived child can disappear after poll but before killpg.
            # Only ignore a signal error when wait proves the child has exited.
            try:
                process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                raise signal_error
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
    with CHILDREN_LOCK:
        CHILDREN.discard(process)


def command(args, capture=False, timeout=None, **kwargs):
    process = spawn(args, stdout=subprocess.PIPE if capture else None, **kwargs)
    try:
        output, _ = process.communicate(timeout=timeout)
        if process.returncode:
            raise StackError(f"{Path(args[0]).name} exited with status {process.returncode}")
        return output
    finally:
        stop(process, grace=5)


def shutdown(_number, _frame):
    raise Shutdown()


def _next_temp_path(path):
    global _TEMP_SEQ
    with _TEMP_SEQ_LOCK:
        _TEMP_SEQ += 1
        seq = _TEMP_SEQ
    return path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}-{seq}")


def write_json(path, value, fsync=True):
    temporary = _next_temp_path(path)
    try:
        with temporary.open("w") as output:
            json.dump(value, output, indent=2)
            output.write("\n")
            output.flush()
            if fsync:
                os.fsync(output.fileno())
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def progress(phase, service=None, **fields):
    """Publish progress for CLI/desktop readers without fsync stalls; probes never write it."""
    if STATUS_ROOT is None:
        return
    with PROGRESS_LOCK:
        PROGRESS.clear()
        PROGRESS.update(schema_version=1, phase=phase, service=service,
                        updated_at=int(time.time()), **fields)
        snapshot = dict(PROGRESS)
        root = STATUS_ROOT
        if root is None:
            return
        try:
            write_json(root / "status.json", snapshot, fsync=False)
        except OSError as error:
            log(f"Could not publish progress: {error}")


def status(root):
    """Observe an existing installation without starting bootstrap or daemons."""
    path = root / "status.json"
    result = json.loads(path.read_text()) if path.is_file() else {
        "schema_version": 1, "phase": "unknown", "message": "No progress recorded yet"
    }
    if result.get("phase") == "downloading":
        # A stalled range leaves the last completed range on disk. Its speed is stale.
        if time.time() - result.get("updated_at", 0) > 60:
            result.pop("bytes_per_second", None)
            result.pop("eta_seconds", None)
    if result.get("phase") in ("starting", "syncing") and result.get("service") == "ztreamer":
        index_height = ztreamer_index_height()
        if index_height is not None:
            result["wallet_server_height"] = index_height
    if result.get("phase") != "ready":
        prestage_meta = root / "bootstrap" / ZTREAMER_CACHE_DIR / ".progress.json"
        if prestage_meta.is_file():
            try:
                prestage_info = json.loads(prestage_meta.read_text())
                if isinstance(prestage_info.get("cached_bytes"), int):
                    result["ztreamer_cached_bytes"] = prestage_info["cached_bytes"]
                if isinstance(prestage_info.get("total_bytes"), int) and prestage_info["total_bytes"] > 0:
                    result["ztreamer_total_bytes"] = prestage_info["total_bytes"]
            except (OSError, ValueError):
                pass
    disk = shutil.disk_usage(root)
    result["storage"] = {"used_bytes": disk.used, "free_bytes": disk.free, "total_bytes": disk.total}
    try:
        node = blockchain_info()
        result["node"] = {key: node.get(key) for key in ("blocks", "estimatedheight", "bestblockhash", "pruned", "chain")}
    except (OSError, ValueError, StackError) as error:
        result["node_error"] = str(error)
    if "node" in result:
        try:
            light = grpc("GetLightdInfo")
        except (OSError, ValueError, StackError, subprocess.SubprocessError):
            light = {}
        result["consensus"] = consensus(node, light)
    return result


def ztreamer_index_height():
    """Read the local durable-index gauge; metrics are optional during startup."""
    try:
        with urlopen("http://127.0.0.1:9999/metrics", timeout=1) as response:
            height = None
            for line in response.read(1024 * 1024).splitlines():
                # Match the complete metric name and skip quoted label values (including spaces
                # and escaped quotes). An optional Prometheus sample timestamp follows the value.
                sample = re.fullmatch(
                    rb'ztreamer_index_durable_block_height(?:\{(?:[^"{}]|"(?:[^"\\]|\\.)*")*\})?'
                    rb'[ \t]+([^ \t]+)(?:[ \t]+-?[0-9]+)?', line.strip())
                if sample is None:
                    continue
                try:
                    value = float(sample[1])
                except ValueError:
                    continue
                if value.is_integer() and 0 <= value <= 0xffffffff:
                    if height is not None and height != int(value):
                        return None  # The additional series do not identify one index height.
                    height = int(value)
            return height
    except (HTTPException, OSError, ValueError):
        pass
    return None


def download_estimate(new_bytes, remaining_bytes, elapsed):
    """Average verified throughput since this process started downloading."""
    if elapsed < 1 or new_bytes <= 0 or remaining_bytes <= 0:
        return {}
    rate = new_bytes / elapsed
    return {"bytes_per_second": max(1, round(rate)), "eta_seconds": math.ceil(remaining_bytes / rate)}


def http_url(value):
    if not isinstance(value, str) or urlparse(value).scheme not in ("https", "http"):
        raise StackError("Snapshot URLs must use HTTP or HTTPS")
    return value


def fetch_json(url):
    # curl also works with publishers that reject Python's default HTTP client.
    return json.loads(command([
        "curl", "--fail", "--location", "--silent", "--show-error",
        "--proto", "=http,https", "--proto-redir", "=http,https",
        "--connect-timeout", "20", "--max-time", "120", "--retry", "3", url,
    ], capture=True))


def validate_snapshot(kind, item):
    validate_archive(kind, item, int(os.environ.get("ZAKURA_DB_MAJOR", "35")))


def snapshot_urls(item):
    primary = http_url(item.get("url"))
    raw_urls = item.get("urls")
    ordered = []
    if raw_urls is not None:
        if not isinstance(raw_urls, list):
            raise StackError("Zakura snapshot urls must be a list of HTTP or HTTPS URLs")
        for candidate in raw_urls:
            validated = http_url(candidate)
            if validated not in ordered:
                ordered.append(validated)
    if primary not in ordered:
        ordered.append(primary)
    return ordered


def validate_archive(kind, item, expected_major):
    if kind != "zakura":
        raise StackError(f"Unsupported snapshot kind: {kind}")
    if not isinstance(item, dict) or item.get("network") != "mainnet":
        raise StackError(f"{kind} snapshot must be for mainnet")
    if not isinstance(item.get("sha256"), str) or not re.fullmatch(r"[0-9a-fA-F]{64}", item["sha256"]):
        raise StackError(f"{kind} snapshot must have a SHA-256 checksum")
    snapshot_urls(item)
    positive_int(item.get("size"), f"{kind} snapshot size")
    if item.get("snapshot_kind") != "archive" or item.get("db_major") != expected_major:
        raise StackError("Zakura snapshot must be an archive with the image's supported database major")


def choose_snapshot(kind, manifest_url):
    if kind != "zakura":
        raise StackError(f"Unsupported snapshot kind: {kind}")
    manifest = fetch_json(http_url(manifest_url))
    if not isinstance(manifest, list):
        raise StackError("Zakura manifest must contain a snapshot list")
    supported_major = int(os.environ.get("ZAKURA_DB_MAJOR", "35"))
    candidates = [entry for entry in manifest if isinstance(entry, dict)
                  and entry.get("network") == "mainnet"
                  and entry.get("snapshot_kind") == "archive"
                  and entry.get("db_major") == supported_major]
    if not candidates:
        raise StackError(
            f"No compatible mainnet archive for database major {supported_major} in the Zakura manifest; "
            "use a compatible snapshot catalog or a reviewed runtime upgrade")
    # A publisher's latest archive can require a newer database format.
    # Rank compatible entries by chain height rather than catalog order or roles.
    item = max(candidates, key=lambda entry: positive_int(
        entry.get("height"), "Zakura snapshot height", minimum=0)).copy()
    item["size"] = item.get("size_bytes")
    validate_snapshot(kind, item)
    log(f"Selected Zakura mainnet archive at height {item['height']} for database major {item['db_major']}")
    item["manifest_url"] = manifest_url
    return item


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as archive:
        while chunk := archive.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def ranges_metadata_path(archive):
    base = archive.name.removesuffix(".part").removesuffix(".tar.zst")
    return archive.with_name(f"{base}.ranges.json")


def merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def sparse_reclaim_enabled():
    value = os.environ.get("ZOVEREIGN_SPARSE_RECLAIM", "").strip()
    if value not in ("", "0", "1"):
        raise StackError("ZOVEREIGN_SPARSE_RECLAIM must be 0 or 1")
    return value == "1"


def direct_stream_enabled():
    value = os.environ.get("ZOVEREIGN_DIRECT_STREAM", "").strip()
    if value not in ("", "0", "1"):
        raise StackError("ZOVEREIGN_DIRECT_STREAM must be 0 or 1")
    return value == "1"


def defer_import_fsync_mode():
    value = os.environ.get("ZOVEREIGN_DEFER_IMPORT_FSYNC", "").strip().lower()
    if value not in ("", "0", "1", "auto"):
        raise StackError("ZOVEREIGN_DEFER_IMPORT_FSYNC must be 0 or 1 (or auto)")
    return value


def probe_fsync_median_seconds(directory, samples=5):
    """Measure median 4 KiB write + fdatasync latency in `directory`."""
    probe_path = Path(directory) / f".fsync-probe.{os.getpid()}.tmp"
    sync_fn = getattr(os, "fdatasync", os.fsync)
    payload = b"\x5a" * 4096
    durations = []
    fd = os.open(probe_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        for idx in range(samples):
            t0 = time.perf_counter()
            os.pwrite(fd, payload, idx * 4096)
            sync_fn(fd)
            durations.append(max(0.0, time.perf_counter() - t0))
    finally:
        os.close(fd)
        probe_path.unlink(missing_ok=True)
    durations.sort()
    return durations[len(durations) // 2]


def defer_import_fsync_enabled(probe_dir=None, auto_probe_allowed=True):
    mode = defer_import_fsync_mode()
    if mode == "0":
        return False
    if mode == "1":
        return True
    if probe_dir is None or (mode == "" and not auto_probe_allowed):
        return False
    try:
        median_s = probe_fsync_median_seconds(probe_dir)
    except OSError:
        return False
    if median_s >= DEFER_FSYNC_AUTO_THRESHOLD_SECONDS:
        log(
            f"Detected high storage fsync latency ({median_s * 1000:.1f} ms median >= "
            f"{DEFER_FSYNC_AUTO_THRESHOLD_SECONDS * 1000:.0f} ms); enabling staged Ztreamer import"
        )
        return True
    return False


_LIBC_FALLOCATE = None
_LIBC_FALLOCATE_PROBED = False
_LIBC_SYNCFS = None
_LIBC_SYNCFS_PROBED = False


def sync_filesystem(path):
    """Flush dirty filesystem buffers for `path` (Linux syncfs, falling back to directory fsync)."""
    global _LIBC_SYNCFS, _LIBC_SYNCFS_PROBED
    if sys.platform == "linux" and not _LIBC_SYNCFS_PROBED:
        _LIBC_SYNCFS_PROBED = True
        try:
            libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
            fn = getattr(libc, "syncfs", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_int]
                fn.restype = ctypes.c_int
                _LIBC_SYNCFS = fn
        except OSError:
            _LIBC_SYNCFS = None
    fd = os.open(path, os.O_RDONLY)
    try:
        if _LIBC_SYNCFS is not None and _LIBC_SYNCFS(fd) == 0:
            return
        os.fsync(fd)
    finally:
        os.close(fd)


def punch_archive_hole(fd, offset, length):
    """Deallocate [offset, offset + length) blocks in fd while preserving st_size (Linux)."""
    global _LIBC_FALLOCATE, _LIBC_FALLOCATE_PROBED
    if length <= 0 or sys.platform != "linux":
        return False
    if not _LIBC_FALLOCATE_PROBED:
        _LIBC_FALLOCATE_PROBED = True
        try:
            libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
            fn = getattr(libc, "fallocate64", getattr(libc, "fallocate", None))
            if fn is not None:
                fn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64]
                fn.restype = ctypes.c_int
                _LIBC_FALLOCATE = fn
        except OSError:
            _LIBC_FALLOCATE = None
    if _LIBC_FALLOCATE is None:
        return False
    return _LIBC_FALLOCATE(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, offset, length) == 0


def load_completed_intervals(archive, size):
    meta = ranges_metadata_path(archive)
    actual_size = archive.stat().st_size if archive.exists() else 0
    if actual_size > size:
        raise StackError(f"Cached archive is larger than its manifest: {archive}")
    if meta.exists():
        saved = json.loads(meta.read_text())
        if not isinstance(saved, dict) or saved.get("size") != size or not isinstance(saved.get("intervals"), list):
            raise StackError(f"Corrupt range progress metadata: {meta}")
        punched_until = saved.get("punched_until", 0)
        if not isinstance(punched_until, int) or isinstance(punched_until, bool) or not (0 <= punched_until <= size):
            raise StackError(f"Invalid sparse progress metadata: {meta}")
        if punched_until > 0:
            log(f"Discarding partially hole-punched {archive.name}; restarting streaming restore from byte 0")
            archive.unlink(missing_ok=True)
            meta.unlink(missing_ok=True)
            return []
        raw = []
        for pair in saved["intervals"]:
            if (not isinstance(pair, list) or len(pair) != 2
                    or not all(isinstance(v, int) and not isinstance(v, bool) for v in pair)):
                raise StackError(f"Invalid interval in range metadata: {meta}")
            start, end = pair
            if start < 0 or end > size or start >= end:
                raise StackError(f"Out-of-bounds interval in range metadata: {meta}")
            if start < actual_size:
                raw.append([start, min(end, actual_size)])
        return merge_intervals(raw)
    return [[0, actual_size]] if actual_size > 0 else []


def missing_chunks(size, completed, chunk_bytes, tail_window=None, tail_chunk_bytes=None):
    tail_win = TAIL_WINDOW_BYTES if tail_window is None else tail_window
    tail_step = min(chunk_bytes, TAIL_CHUNK_BYTES if tail_chunk_bytes is None else tail_chunk_bytes)
    tail_boundary = max(0, size - tail_win) if tail_step < chunk_bytes else size

    def step_at(offset):
        if offset >= tail_boundary:
            return tail_step
        # Do not let a bulk chunk cross far past tail_boundary when subdividing the tail.
        return min(chunk_bytes, max(tail_step, tail_boundary - offset))

    chunks = []
    cursor = 0
    for start, end in completed:
        while cursor < start:
            chunk_end = min(cursor + step_at(cursor), start)
            chunks.append((cursor, chunk_end - 1))
            cursor = chunk_end
        cursor = max(cursor, end)
    while cursor < size:
        chunk_end = min(cursor + step_at(cursor), size)
        chunks.append((cursor, chunk_end - 1))
        cursor = chunk_end
    return chunks


def persist_intervals(archive_fd, meta_path, size, completed, truncate=False, punched_until=0):
    high_water = completed[-1][1] if completed else 0
    if archive_fd is not None:
        if truncate and os.fstat(archive_fd).st_size > high_water:
            os.ftruncate(archive_fd, high_water)
        os.fsync(archive_fd)
    if punched_until == 0 and truncate and (not completed or (len(completed) == 1 and completed[0][0] == 0)):
        meta_path.unlink(missing_ok=True)
    else:
        payload = {"size": size, "intervals": completed}
        if punched_until > 0:
            payload["punched_until"] = punched_until
        write_json(meta_path, payload)


def validate_http_range_response(status_code, content_range, content_length, start, end, total_size):
    expected = end - start + 1
    full_archive = start == 0 and end + 1 == total_size
    if status_code == 206:
        match = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+)", (content_range or "").strip(), re.I)
        if not match or tuple(map(int, match.groups())) != (start, end, total_size):
            raise StackError("Publisher returned an incorrect HTTP byte range or size")
    elif status_code == 200 and full_archive and not content_range:
        pass
    elif status_code in (416,) or 400 <= status_code < 600:
        raise StackError(f"Publisher returned HTTP {status_code} for bytes={start}-{end}")
    else:
        raise StackError("Publisher returned an incorrect HTTP byte range or size")
    if content_length is not None:
        try:
            declared = int(content_length.strip())
        except ValueError as err:
            raise StackError("Publisher returned an invalid Content-Length header") from err
        if declared != expected:
            raise StackError("Publisher returned an incorrect HTTP byte range or size")


class MirrorPool:
    """Throughput-weighted mirror selector with automatic error cooldown and failover."""

    def __init__(self, urls):
        self.urls = list(urls)
        self.lock = threading.Lock()
        self.stats = {
            url: {"ewma_bps": None, "inflight": 0, "failures": 0, "cooldown_until": 0.0}
            for url in self.urls
        }
        self._rr = 0

    def acquire(self, prefer_different_from=None):
        now = time.monotonic()
        with self.lock:
            candidates = [u for u in self.urls if u != prefer_different_from] or list(self.urls)
            healthy = [u for u in candidates if self.stats[u]["cooldown_until"] <= now]
            pool = healthy if healthy else candidates
            unprobed = [u for u in pool if self.stats[u]["ewma_bps"] is None and self.stats[u]["inflight"] == 0]
            if unprobed:
                chosen = unprobed[self._rr % len(unprobed)]
                self._rr += 1
            elif healthy:
                def score(url):
                    st = self.stats[url]
                    base = st["ewma_bps"] if st["ewma_bps"] is not None else 50 * 1024 * 1024
                    return base / (st["inflight"] + 1)

                # Rotate tie-breaking order so equal-rate mirrors stripe evenly.
                rotated = pool[self._rr % len(pool):] + pool[:self._rr % len(pool)]
                self._rr += 1
                chosen = max(rotated, key=score)
            else:
                chosen = min(pool, key=lambda u: self.stats[u]["cooldown_until"])
            self.stats[chosen]["inflight"] += 1
            return chosen

    def release_success(self, url, num_bytes, elapsed):
        rate = num_bytes / max(elapsed, 1e-3)
        with self.lock:
            st = self.stats[url]
            st["inflight"] = max(0, st["inflight"] - 1)
            st["failures"] = 0
            st["cooldown_until"] = 0.0
            st["ewma_bps"] = rate if st["ewma_bps"] is None else (0.7 * st["ewma_bps"] + 0.3 * rate)

    def release_failure(self, url):
        now = time.monotonic()
        with self.lock:
            st = self.stats[url]
            st["inflight"] = max(0, st["inflight"] - 1)
            st["failures"] += 1
            if len(self.urls) > 1:
                cooldown = min(MIRROR_MAX_COOLDOWN_SECONDS, 0.5 * (2 ** min(st["failures"], 6)))
                st["cooldown_until"] = now + cooldown

    def release_cancel(self, url):
        with self.lock:
            st = self.stats[url]
            st["inflight"] = max(0, st["inflight"] - 1)


class PersistentRangeClient:
    """Reusable HTTP/1.1 keep-alive range client per worker with instant socket abort."""

    def __init__(self, connect_timeout=DOWNLOAD_CONNECT_TIMEOUT, read_timeout=DOWNLOAD_READ_TIMEOUT):
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.ssl_ctx = None
        self._lock = threading.Lock()
        self._conns = {}
        self._active_conn = None
        self._aborted = False

    def _get_connection(self, scheme, netloc, force_new=False):
        key = (scheme, netloc)
        with self._lock:
            if self._aborted:
                raise StackError("Download interrupted")
            existing = self._conns.pop(key, None)
        if existing is not None:
            if not force_new and getattr(existing, "sock", None) is not None:
                with self._lock:
                    self._active_conn = existing
                return existing, True
            self._safe_close_conn(existing)
        if scheme == "https":
            with self._lock:
                if self.ssl_ctx is None:
                    self.ssl_ctx = ssl.create_default_context()
                ssl_ctx = self.ssl_ctx
            conn = HTTPSConnection(netloc, timeout=self.connect_timeout, context=ssl_ctx)
        else:
            conn = HTTPConnection(netloc, timeout=self.connect_timeout)
        with self._lock:
            if self._aborted:
                self._safe_close_conn(conn)
                raise StackError("Download interrupted")
            self._active_conn = conn
        return conn, False

    def _return_connection(self, scheme, netloc, conn, reusable):
        with self._lock:
            if self._active_conn is conn:
                self._active_conn = None
            if not reusable or self._aborted or getattr(conn, "sock", None) is None:
                should_close = True
            else:
                old = self._conns.get((scheme, netloc))
                if old is not None and old is not conn:
                    self._safe_close_conn(old)
                self._conns[(scheme, netloc)] = conn
                should_close = False
        if should_close:
            self._safe_close_conn(conn)

    @staticmethod
    def _safe_close_conn(conn):
        try:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            conn.close()
        except OSError:
            pass

    def abort(self):
        with self._lock:
            self._aborted = True
            active = self._active_conn
            self._active_conn = None
            pooled = list(self._conns.values())
            self._conns.clear()
        if active is not None:
            self._safe_close_conn(active)
        for conn in pooled:
            self._safe_close_conn(conn)

    def close(self):
        with self._lock:
            active = self._active_conn
            self._active_conn = None
            pooled = list(self._conns.values())
            self._conns.clear()
        if active is not None:
            try:
                active.close()
            except OSError:
                pass
        for conn in pooled:
            try:
                conn.close()
            except OSError:
                pass

    def stream_range(self, url, start, end, total_size, stop_event, on_chunk):
        expected = end - start + 1
        current_url = http_url(url)
        for _redirect_hop in range(6):
            parsed = urlparse(current_url)
            scheme = parsed.scheme.lower()
            netloc = parsed.netloc
            req_target = parsed.path or "/"
            if parsed.query:
                req_target = f"{req_target}?{parsed.query}"

            # If a pooled keep-alive socket was closed while idle, reconnect once transparently.
            for reuse_try in range(2):
                if stop_event.is_set():
                    raise StackError("Download interrupted")
                conn, was_reused = self._get_connection(scheme, netloc, force_new=(reuse_try == 1))
                reusable = False
                redirect_next = None
                written = 0
                try:
                    headers = {
                        "Range": f"bytes={start}-{end}",
                        "Connection": "keep-alive",
                        "User-Agent": HTTP_USER_AGENT,
                        "Accept": "*/*",
                    }
                    conn.request("GET", req_target, headers=headers)
                    if getattr(conn, "sock", None) is not None:
                        conn.sock.settimeout(self.read_timeout)
                    resp = conn.getresponse()
                    status_code = resp.status
                    location = resp.getheader("Location")
                    if status_code in (301, 302, 303, 307, 308) and location:
                        resp.read()
                        reusable = not resp.will_close
                        redirect_next = http_url(urljoin(current_url, location))
                    else:
                        validate_http_range_response(
                            status_code,
                            resp.getheader("Content-Range"),
                            resp.getheader("Content-Length"),
                            start,
                            end,
                            total_size,
                        )
                        while True:
                            if stop_event.is_set() or self._aborted:
                                raise StackError("Download interrupted")
                            buf = resp.read(DOWNLOAD_BUFFER_BYTES)
                            if not buf:
                                break
                            if written + len(buf) > expected:
                                raise StackError("Publisher returned an incorrect HTTP byte range or size")
                            on_chunk(buf, written)
                            written += len(buf)
                        if written != expected:
                            raise StackError("Publisher returned a truncated HTTP byte range")
                        # Touch 0-byte read so http.client marks the response complete for keep-alive reuse.
                        resp.read(0)
                        reusable = not resp.will_close
                except (HTTPException, OSError) as net_err:
                    if was_reused and reuse_try == 0 and written == 0 and not stop_event.is_set() and not self._aborted:
                        self._return_connection(scheme, netloc, conn, False)
                        continue
                    raise StackError(f"HTTP range request failed for bytes={start}-{end}: {net_err}") from net_err
                finally:
                    self._return_connection(scheme, netloc, conn, reusable)

                if redirect_next is not None:
                    current_url = redirect_next
                    break
                return
        raise StackError("Too many HTTP redirects while downloading snapshot range")


def pwrite_all(fd, data, offset):
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.pwrite(fd, view[written:], offset + written)


def download(
    item,
    archive,
    chunk_bytes,
    reserve_bytes,
    workers=1,
    stream_extractor=None,
    reclaim_archive=False,
    prestager=None,
    direct_stream=False,
):
    """Write verified HTTP ranges directly via pwrite; retain completed ranges across restarts.

    When `stream_extractor` is supplied and ranges remain to download, contiguous ordered bytes are
    simultaneously hashed and piped through `zstd -d | zovereign-extract` into the staging directory.
    When `direct_stream` is True, ordered ranges stream through a bounded in-memory reorder window
    without writing `.part` to disk (restarting from byte 0 if interrupted).
    Returns True if `stream_extractor` already extracted and validated the archive during download.
    """
    if direct_stream and stream_extractor is None:
        raise StackError("Direct streaming restore requires a stream extractor")
    size = int(item["size"])
    mirrors = MirrorPool(snapshot_urls(item))
    meta_path = ranges_metadata_path(archive)
    if direct_stream:
        archive.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        completed = []
    else:
        completed = load_completed_intervals(archive, size)
    committed_bytes = sum(end - start for start, end in completed)
    if shutil.disk_usage(archive.parent).free < size - committed_bytes + reserve_bytes:
        raise StackError("Insufficient free disk for the archive and reserve; use a larger data volume")
    workers = positive_int(workers, "DOWNLOAD_WORKERS")
    if workers > MAX_DOWNLOAD_WORKERS:
        raise StackError(f"DOWNLOAD_WORKERS must not exceed {MAX_DOWNLOAD_WORKERS}")
    for pattern in (".range-*", ".headers-*"):
        for stale in archive.parent.glob(archive.name + pattern):
            stale.unlink(missing_ok=True)
    todo = deque(missing_chunks(size, completed, chunk_bytes))
    service = archive.name.split(".")[0]
    display_name = f"{service}.tar.zst (direct stream)" if direct_stream else archive.name
    mode_note = "single-write direct stream" if direct_stream else "resuming stored progress"
    progress("downloading", service, completed_bytes=committed_bytes, total_bytes=size)
    log(
        f"Downloading {display_name}: {committed_bytes:,}/{size:,} bytes "
        f"({mode_note}; {workers} connections across {len(mirrors.urls)} mirror(s))"
    )
    actual_sha256 = None
    stream_extracted = False
    if todo:
        initial_committed = committed_bytes
        inflight_bytes = 0
        bytes_since_checkpoint = 0
        last_progress_at = 0.0
        started_at = time.monotonic()
        state_lock = threading.RLock()
        hash_cond = threading.Condition(state_lock)
        stop_event = threading.Event()
        active_clients = {}
        inflight_ranges = {}
        claimed_winners = set()
        ready_ram_ranges = {}
        ram_budget_used = 0
        hashed_offset = 0
        punched_until = 0
        prestage_started = False
        workers_finished = False
        digest = hashlib.sha256()
        first_error = None
        extract_error = None
        extract_lock = threading.Lock()
        extract_cond = threading.Condition(extract_lock)
        extract_queue = deque()
        extract_queued_bytes = 0
        hasher_finished = False
        threads = []
        hasher_thread = None
        extractor_thread = None
        pool_size = min(workers, max(len(todo), min(workers, 2) if len(mirrors.urls) > 1 else len(todo)))
        archive_fd = None if direct_stream else os.open(archive, os.O_RDWR | os.O_CREAT, 0o644)
        if not direct_stream:
            # Record verified intervals before any out-of-order pwrite extends the file length.
            write_json(meta_path, {"size": size, "intervals": completed})
        if stream_extractor is not None:
            stream_extractor.start()

        def claim_progress_snapshot(force=False):
            nonlocal last_progress_at
            now = time.monotonic()
            if not force and now - last_progress_at < PROGRESS_UPDATE_INTERVAL:
                return None
            done = min(size, committed_bytes + inflight_bytes)
            estimate = download_estimate(done - initial_committed, size - done, now - started_at)
            last_progress_at = now
            return done, estimate

        def emit_progress_snapshot(snapshot):
            if snapshot is not None:
                done, estimate = snapshot
                progress("downloading", service, completed_bytes=done, total_bytes=size, **estimate)

        def evict_farther_ready_ram_locked(min_evict_above, needed_bytes):
            """Free cached RAM from already-persisted higher-offset chunks so a nearer chunk fits."""
            nonlocal ram_budget_used
            if ram_budget_used + needed_bytes <= HASH_CACHE_BYTES:
                return True
            evictable = sorted((s for s in ready_ram_ranges if s > min_evict_above), reverse=True)
            freed = 0
            available = HASH_CACHE_BYTES - ram_budget_used
            if available + sum(ready_ram_ranges[s][0] - s for s in evictable) < needed_bytes:
                return False
            for hi_start in evictable:
                hi_end, _ = ready_ram_ranges.pop(hi_start)
                span = hi_end - hi_start
                ram_budget_used = max(0, ram_budget_used - span)
                freed += span
                if ram_budget_used + needed_bytes <= HASH_CACHE_BYTES:
                    return True
            return ram_budget_used + needed_bytes <= HASH_CACHE_BYTES

        def record_chunk_written(start, buf, mem_chunks, mem_bytes):
            """Update live byte progress and prioritize contiguous-window RAM caching for inline SHA-256."""
            nonlocal inflight_bytes, ram_budget_used
            length = len(buf)
            with state_lock:
                inflight_bytes = max(0, inflight_bytes + length)
                pending_progress = claim_progress_snapshot(force=False)
                if direct_stream:
                    if mem_chunks is not None:
                        ram_budget_used += length
                        mem_bytes += length
                        mem_chunks.append(buf)
                elif mem_chunks is not None:
                    in_window = hashed_offset <= start < hashed_offset + max(HASH_CACHE_BYTES, 1)
                    if in_window and evict_farther_ready_ram_locked(start, length):
                        ram_budget_used += length
                        mem_bytes += length
                        mem_chunks.append(buf)
                    else:
                        ram_budget_used = max(0, ram_budget_used - mem_bytes)
                        mem_bytes = 0
                        mem_chunks = None
            emit_progress_snapshot(pending_progress)
            return mem_chunks, mem_bytes

        def release_attempt_state(written_bytes, mem_bytes):
            nonlocal inflight_bytes, ram_budget_used
            if written_bytes == 0 and mem_bytes == 0:
                return
            with state_lock:
                inflight_bytes = max(0, inflight_bytes - written_bytes)
                ram_budget_used = max(0, ram_budget_used - mem_bytes)
                pending_progress = claim_progress_snapshot(force=False)
            emit_progress_snapshot(pending_progress)

        def maybe_reclaim_punched(new_offset):
            nonlocal punched_until
            if direct_stream or not reclaim_archive or stream_extractor is None or extract_error is not None:
                return
            if new_offset - punched_until < SPARSE_PUNCH_BYTES:
                return
            punch_target = (new_offset // SPARSE_PUNCH_ALIGN) * SPARSE_PUNCH_ALIGN
            if punch_target <= punched_until:
                return
            with hash_cond:
                intervals_snapshot = [list(pair) for pair in completed]
            # Persist `punched_until` before punching holes so an unexpected crash can never
            # mistake deallocated zero blocks for verified archive bytes on restart.
            persist_intervals(
                archive_fd,
                meta_path,
                size,
                intervals_snapshot,
                truncate=False,
                punched_until=punch_target,
            )
            if punch_archive_hole(archive_fd, punched_until, punch_target - punched_until):
                punched_until = punch_target

        def abort_all_clients():
            with state_lock:
                clients = list(active_clients.values())
            for client in clients:
                client.abort()

        def enqueue_for_extractor(buf, end_off, committed_snap, notify_prestage):
            nonlocal extract_queued_bytes
            if stream_extractor is None:
                return
            length = len(buf)
            with extract_cond:
                while (
                    extract_queued_bytes >= EXTRACTOR_QUEUE_BYTES
                    and extract_error is None
                    and not stop_event.is_set()
                ):
                    extract_cond.wait(timeout=0.2)
                if extract_error is not None or stop_event.is_set():
                    return
                extract_queue.append((buf, end_off, committed_snap, notify_prestage))
                extract_queued_bytes += length
                extract_cond.notify_all()

        def extractor_feeder():
            nonlocal extract_error, first_error, extract_queued_bytes
            try:
                while not stop_event.is_set():
                    item_to_feed = None
                    with extract_cond:
                        while not extract_queue and not hasher_finished and not stop_event.is_set():
                            extract_cond.wait(timeout=0.2)
                        if stop_event.is_set():
                            return
                        if extract_queue:
                            item_to_feed = extract_queue.popleft()
                        elif hasher_finished:
                            return
                    buf, end_off, committed_snap, notify_prestage = item_to_feed
                    stream_extractor.write(buf)
                    with extract_cond:
                        extract_queued_bytes = max(0, extract_queued_bytes - len(buf))
                        extract_cond.notify_all()
                    if notify_prestage:
                        prestager.update_extraction_progress(
                            compressed_bytes_fed=end_off,
                            archive_bytes_written=committed_snap,
                        )
                    maybe_reclaim_punched(end_off)
            except BaseException as err:
                with extract_cond:
                    extract_error = err
                    extract_queue.clear()
                    extract_queued_bytes = 0
                    extract_cond.notify_all()
                should_abort = False
                with hash_cond:
                    all_downloaded = committed_bytes == size
                    if not all_downloaded:
                        if first_error is None:
                            first_error = err
                        stop_event.set()
                        should_abort = True
                        hash_cond.notify_all()
                if should_abort:
                    abort_all_clients()

        def hasher():
            nonlocal hashed_offset, ram_budget_used, first_error, hasher_finished
            try:
                while not stop_event.is_set() and hashed_offset < size:
                    ram_entry = None
                    pread_end = 0
                    with hash_cond:
                        for stale_start in [s for s in ready_ram_ranges if s < hashed_offset]:
                            stale_end, _ = ready_ram_ranges.pop(stale_start)
                            ram_budget_used = max(0, ram_budget_used - (stale_end - stale_start))
                        contiguous_end = completed[0][1] if completed and completed[0][0] == 0 else 0
                        if hashed_offset in ready_ram_ranges:
                            ram_entry = ready_ram_ranges.pop(hashed_offset)
                        elif contiguous_end > hashed_offset:
                            next_ram = min((s for s in ready_ram_ranges if s > hashed_offset), default=contiguous_end)
                            pread_end = min(contiguous_end, next_ram, hashed_offset + HASH_READ_BYTES)
                        else:
                            if workers_finished:
                                break
                            hash_cond.wait(timeout=0.2)
                            continue
                    if ram_entry is not None:
                        end_off, chunks = ram_entry
                        cursor_off = hashed_offset
                        with hash_cond:
                            committed_snap = committed_bytes
                            notify_prestage = prestager is not None and prestage_started
                        for idx, buf in enumerate(chunks):
                            if stop_event.is_set():
                                return
                            digest.update(buf)
                            cursor_off += len(buf)
                            is_last = idx + 1 == len(chunks)
                            enqueue_for_extractor(buf, cursor_off, committed_snap, notify_prestage and is_last)
                            if stop_event.is_set():
                                return
                        with hash_cond:
                            ram_budget_used = max(0, ram_budget_used - (end_off - hashed_offset))
                            hashed_offset = end_off
                            hash_cond.notify_all()
                        if stream_extractor is None:
                            maybe_reclaim_punched(end_off)
                    elif pread_end > hashed_offset:
                        if direct_stream or archive_fd is None:
                            raise StackError("Direct streaming restore lost an in-memory range before hashing")
                        data = os.pread(archive_fd, pread_end - hashed_offset, hashed_offset)
                        if not data:
                            raise StackError(f"Unexpected end of archive while hashing {archive}")
                        digest.update(data)
                        if stop_event.is_set():
                            return
                        with hash_cond:
                            hashed_offset += len(data)
                            new_off = hashed_offset
                            committed_snap = committed_bytes
                            notify_prestage = prestager is not None and prestage_started
                        enqueue_for_extractor(data, new_off, committed_snap, notify_prestage)
                        if stream_extractor is None:
                            maybe_reclaim_punched(new_off)
            except BaseException as error:
                with hash_cond:
                    if first_error is None:
                        first_error = error
                    stop_event.set()
                    hash_cond.notify_all()
                abort_all_clients()
            finally:
                with extract_cond:
                    hasher_finished = True
                    extract_cond.notify_all()

        def commit_finished_range(cur_start, cur_end, expected, written_direct, mem_chunks, mem_bytes, buffered_hedged=None):
            nonlocal inflight_bytes, completed, committed_bytes, ram_budget_used, bytes_since_checkpoint
            loser_client = None
            checkpoint_snapshot = None
            with hash_cond:
                if (cur_start, cur_end) in claimed_winners:
                    return None
                claimed_winners.add((cur_start, cur_end))
                tracker = inflight_ranges.pop((cur_start, cur_end), None)
                if tracker is not None:
                    tracker["done"] = True
                    loser_client = (
                        tracker["hedge_client"]
                        if buffered_hedged is None
                        else tracker["primary_client"]
                    )
            if buffered_hedged is not None:
                if not direct_stream:
                    offset_cursor = cur_start
                    for piece in buffered_hedged:
                        pwrite_all(archive_fd, piece, offset_cursor)
                        offset_cursor += len(piece)
                mem_chunks = buffered_hedged
                mem_bytes = expected
            with hash_cond:
                inflight_bytes = max(0, inflight_bytes - written_direct)
                completed = merge_intervals(completed + [[cur_start, cur_end + 1]])
                committed_bytes = sum(hi - lo for lo, hi in completed)
                if direct_stream:
                    if cur_start >= hashed_offset:
                        if buffered_hedged is not None:
                            ram_budget_used += expected
                        ready_ram_ranges[cur_start] = (cur_end + 1, mem_chunks)
                    elif buffered_hedged is None:
                        ram_budget_used = max(0, ram_budget_used - mem_bytes)
                else:
                    in_window = hashed_offset <= cur_start < hashed_offset + max(HASH_CACHE_BYTES, 1)
                    if buffered_hedged is not None:
                        if in_window and evict_farther_ready_ram_locked(cur_start, expected):
                            ram_budget_used += expected
                            ready_ram_ranges[cur_start] = (cur_end + 1, buffered_hedged)
                    elif mem_chunks is not None and mem_bytes == expected and cur_start >= hashed_offset:
                        ready_ram_ranges[cur_start] = (cur_end + 1, mem_chunks)
                    else:
                        ram_budget_used = max(0, ram_budget_used - mem_bytes)
                bytes_since_checkpoint += expected
                pending_progress = claim_progress_snapshot(force=True)
                done_now = committed_bytes
                if not direct_stream and bytes_since_checkpoint >= CHECKPOINT_BYTES:
                    bytes_since_checkpoint = 0
                    checkpoint_snapshot = [list(pair) for pair in completed]
                hash_cond.notify_all()
            emit_progress_snapshot(pending_progress)
            if loser_client is not None:
                loser_client.abort()
            log(f"{display_name}: {done_now:,}/{size:,} bytes ({done_now * 100 // size}%)")
            if checkpoint_snapshot is not None:
                persist_intervals(
                    archive_fd,
                    meta_path,
                    size,
                    checkpoint_snapshot,
                    truncate=False,
                    punched_until=punched_until,
                )
            return done_now

        def worker(worker_id):
            nonlocal first_error, prestage_started
            client = PersistentRangeClient()
            with state_lock:
                active_clients[worker_id] = client
            try:
                while not stop_event.is_set():
                    claimed = None
                    hedge_target = None
                    wait_seconds = None
                    trigger_prestage = False
                    now = time.monotonic()
                    hedge_max_bytes = max(chunk_bytes, TAIL_CHUNK_BYTES)
                    throttled_on_window = False
                    direct_window = max(DIRECT_STREAM_WINDOW_BYTES, chunk_bytes)
                    with hash_cond:
                        frontier_offset = completed[0][1] if completed and completed[0][0] == 0 else 0
                        total_new = max(0, committed_bytes - initial_committed)
                        avg_worker_bps = (
                            total_new / (max(now - started_at, 1e-3) * max(1, pool_size))
                            if now - started_at >= 1.0 and total_new > 0
                            else 0.0
                        )
                        if todo and (pool_size >= 3 or len(mirrors.urls) > 1):
                            stall_limit = min(FRONTIER_STALL_HEDGE_SECONDS, STRAGGLER_HEDGE_SECONDS)
                            frontier_candidates = [
                                (rng, info)
                                for rng, info in inflight_ranges.items()
                                if rng[0] <= frontier_offset <= rng[1]
                                and not info["done"]
                                and not info["hedged"]
                                and (rng[1] - rng[0] + 1) <= hedge_max_bytes
                            ]
                            if frontier_candidates:
                                f_rng, f_info = frontier_candidates[0]
                                f_span = f_rng[1] - f_rng[0] + 1
                                since_byte = now - f_info["last_chunk_at"]
                                elapsed_f = now - f_info["started_at"]
                                ahead_bytes = sum(hi - lo for lo, hi in completed if lo > f_rng[1])
                                f_bps = f_info["bytes_received"] / max(elapsed_f, 1e-3)
                                stalled = since_byte >= stall_limit
                                trailing = (
                                    ahead_bytes >= max(f_span * 2, min(HASH_CACHE_BYTES // 2, size // 2))
                                    and elapsed_f >= stall_limit
                                    and f_info["bytes_received"] < f_span // 2
                                    and (avg_worker_bps <= 0.0 or f_bps < 0.25 * avg_worker_bps)
                                )
                                if stalled or trailing:
                                    f_info["hedged"] = True
                                    hedge_client = PersistentRangeClient()
                                    f_info["hedge_client"] = hedge_client
                                    active_clients[f"hedge-{worker_id}"] = hedge_client
                                    hedge_target = (f_rng[0], f_rng[1], f_info["mirror"], hedge_client)
                        if hedge_target is None and todo:
                            if direct_stream and todo[0][0] >= hashed_offset + direct_window:
                                throttled_on_window = True
                            else:
                                claimed = todo.popleft()
                        if not todo and prestager is not None and not prestage_started:
                            prestage_started = True
                            trigger_prestage = (hashed_offset, committed_bytes)
                        if claimed is None and hedge_target is None:
                            if throttled_on_window:
                                wait_seconds = 0.05
                                hash_cond.wait(timeout=wait_seconds)
                            else:
                                candidates = [
                                    (rng, info)
                                    for rng, info in inflight_ranges.items()
                                    if not info["done"]
                                    and not info["hedged"]
                                    and (rng[1] - rng[0] + 1) <= hedge_max_bytes
                                ]
                                if not candidates:
                                    return
                                oldest_rng, oldest_info = min(candidates, key=lambda pair: pair[1]["started_at"])
                                elapsed_inflight = now - oldest_info["started_at"]
                                oldest_since_byte = now - oldest_info["last_chunk_at"]
                                oldest_bps = oldest_info["bytes_received"] / max(elapsed_inflight, 1e-3)
                                effective_hedge_wait = (
                                    min(FRONTIER_STALL_HEDGE_SECONDS, STRAGGLER_HEDGE_SECONDS)
                                    if oldest_rng[0] <= frontier_offset <= oldest_rng[1]
                                    else STRAGGLER_HEDGE_SECONDS
                                )
                                should_tail_hedge = oldest_since_byte >= effective_hedge_wait or (
                                    elapsed_inflight >= STRAGGLER_HEDGE_SECONDS
                                    and (
                                        len(mirrors.urls) > 1
                                        or avg_worker_bps <= 0.0
                                        or oldest_bps < 0.5 * avg_worker_bps
                                    )
                                )
                                if should_tail_hedge:
                                    oldest_info["hedged"] = True
                                    hedge_client = PersistentRangeClient()
                                    oldest_info["hedge_client"] = hedge_client
                                    active_clients[f"hedge-{worker_id}"] = hedge_client
                                    hedge_target = (oldest_rng[0], oldest_rng[1], oldest_info["mirror"], hedge_client)
                                else:
                                    remaining_wait = effective_hedge_wait - oldest_since_byte
                                    if remaining_wait <= 0:
                                        remaining_wait = max(0.2, STRAGGLER_HEDGE_SECONDS - elapsed_inflight)
                                    wait_seconds = min(0.2, max(0.01, remaining_wait))
                                    hash_cond.wait(timeout=wait_seconds)
                    if trigger_prestage:
                        fed_now, written_now = trigger_prestage
                        prestager.begin_during_extraction(
                            size,
                            compressed_bytes_fed=fed_now,
                            archive_bytes_written=written_now,
                            reclaim_archive=(reclaim_archive or direct_stream),
                        )
                    if wait_seconds is not None:
                        continue

                    if hedge_target is not None:
                        h_start, h_end, primary_mirror, hedge_client = hedge_target
                        h_expected = h_end - h_start + 1
                        mirror_url = mirrors.acquire(prefer_different_from=primary_mirror)
                        t0 = time.monotonic()
                        pieces = []
                        try:
                            hedge_client.stream_range(
                                mirror_url,
                                h_start,
                                h_end,
                                size,
                                stop_event,
                                lambda buf, _off: pieces.append(buf),
                            )
                            mirrors.release_success(mirror_url, h_expected, time.monotonic() - t0)
                            commit_finished_range(
                                h_start, h_end, h_expected, 0, None, 0, buffered_hedged=pieces
                            )
                        except BaseException:
                            with hash_cond:
                                trk = inflight_ranges.get((h_start, h_end))
                                already_done = (
                                    (h_start, h_end) in claimed_winners
                                    or trk is None
                                    or trk["done"]
                                )
                                if not already_done and trk is not None and trk.get("hedge_client") is hedge_client:
                                    trk["hedged"] = False
                                    trk["hedge_client"] = None
                            if already_done or stop_event.is_set():
                                mirrors.release_cancel(mirror_url)
                            else:
                                mirrors.release_failure(mirror_url)
                        finally:
                            with state_lock:
                                active_clients.pop(f"hedge-{worker_id}", None)
                            hedge_client.close()
                        continue

                    cur_start, cur_end = claimed
                    expected = cur_end - cur_start + 1
                    last_failed_mirror = None
                    for attempt in range(1, 6):
                        if stop_event.is_set():
                            return
                        with hash_cond:
                            tracker = inflight_ranges.get((cur_start, cur_end))
                            if (cur_start, cur_end) in claimed_winners or (tracker is not None and tracker["done"]):
                                break
                        range_client = PersistentRangeClient() if attempt > 1 else client
                        try:
                            if attempt > 1:
                                with state_lock:
                                    active_clients[f"retry-{worker_id}"] = range_client
                            mirror_url = mirrors.acquire(prefer_different_from=last_failed_mirror)
                            already_completed = False
                            with hash_cond:
                                tracker = inflight_ranges.get((cur_start, cur_end))
                                if (cur_start, cur_end) in claimed_winners or (tracker is not None and tracker["done"]):
                                    already_completed = True
                                else:
                                    started_now = time.monotonic()
                                    if tracker is None:
                                        inflight_ranges[(cur_start, cur_end)] = {
                                            "started_at": started_now,
                                            "last_chunk_at": started_now,
                                            "bytes_received": 0,
                                            "hedged": False,
                                            "done": False,
                                            "mirror": mirror_url,
                                            "primary_client": range_client,
                                            "hedge_client": None,
                                        }
                                    else:
                                        tracker["last_chunk_at"] = started_now
                                        tracker["bytes_received"] = 0
                                        tracker["mirror"] = mirror_url
                                        tracker["primary_client"] = range_client
                            if already_completed:
                                mirrors.release_cancel(mirror_url)
                                break
                            written = 0
                            mem_chunks = []
                            mem_bytes = 0
                            t0 = time.monotonic()
                            try:
                                def on_chunk(buf, rel_offset):
                                    nonlocal written, mem_chunks, mem_bytes
                                    with state_lock:
                                        if (cur_start, cur_end) in claimed_winners:
                                            raise StackError("Range completed by hedged sibling")
                                        trk = inflight_ranges.get((cur_start, cur_end))
                                        if trk is None or trk["done"]:
                                            raise StackError("Range completed by hedged sibling")
                                        trk["bytes_received"] += len(buf)
                                        trk["last_chunk_at"] = time.monotonic()
                                    if not direct_stream:
                                        pwrite_all(archive_fd, buf, cur_start + rel_offset)
                                    written += len(buf)
                                    mem_chunks, mem_bytes = record_chunk_written(
                                        cur_start, buf, mem_chunks, mem_bytes
                                    )

                                range_client.stream_range(mirror_url, cur_start, cur_end, size, stop_event, on_chunk)
                                mirrors.release_success(mirror_url, expected, time.monotonic() - t0)
                                committed_now = commit_finished_range(
                                    cur_start, cur_end, expected, written, mem_chunks, mem_bytes
                                )
                                if committed_now is None:
                                    release_attempt_state(written, mem_bytes)
                                mem_chunks = None
                                mem_bytes = 0
                                break
                            except BaseException as error:
                                release_attempt_state(written, mem_bytes)
                                with hash_cond:
                                    trk = inflight_ranges.get((cur_start, cur_end))
                                    already_done = (
                                        (cur_start, cur_end) in claimed_winners
                                        or trk is None
                                        or trk["done"]
                                    )
                                if already_done:
                                    mirrors.release_cancel(mirror_url)
                                    break
                                mirrors.release_failure(mirror_url)
                                last_failed_mirror = mirror_url
                                if not isinstance(error, StackError):
                                    with hash_cond:
                                        inflight_ranges.pop((cur_start, cur_end), None)
                                        if first_error is None:
                                            first_error = error
                                        stop_event.set()
                                        hash_cond.notify_all()
                                    abort_all_clients()
                                    return
                                if stop_event.is_set():
                                    with hash_cond:
                                        inflight_ranges.pop((cur_start, cur_end), None)
                                        hash_cond.notify_all()
                                    return
                                if attempt == 5:
                                    with hash_cond:
                                        inflight_ranges.pop((cur_start, cur_end), None)
                                        if first_error is None:
                                            first_error = error
                                        stop_event.set()
                                        hash_cond.notify_all()
                                    abort_all_clients()
                                    return
                                log(f"Retrying range {cur_start}-{cur_end}, attempt {attempt + 1}/5")
                                time.sleep(min(attempt * 2, 10))
                        finally:
                            if attempt > 1:
                                with state_lock:
                                    active_clients.pop(f"retry-{worker_id}", None)
                                range_client.close()
            finally:
                with state_lock:
                    active_clients.pop(worker_id, None)
                client.close()

        discard_corrupt_partial = False
        try:
            if stream_extractor is not None:
                extractor_thread = threading.Thread(target=extractor_feeder, daemon=True)
                extractor_thread.start()
            hasher_thread = threading.Thread(target=hasher, daemon=True)
            hasher_thread.start()
            for idx in range(pool_size):
                thread = threading.Thread(target=worker, args=(idx,), daemon=True)
                threads.append(thread)
                thread.start()
            for thread in threads:
                while thread.is_alive():
                    thread.join(timeout=0.1)
            with hash_cond:
                workers_finished = True
                hash_cond.notify_all()
            if first_error is not None:
                if extract_error is first_error and str(first_error) == "Zstandard archive decompression failed":
                    discard_corrupt_partial = True
                raise first_error
            progress("verifying", service, total_bytes=size)
            log(f"Verifying SHA-256 of {display_name}")
            while hasher_thread.is_alive():
                hasher_thread.join(timeout=0.1)
            if extractor_thread is not None:
                while extractor_thread.is_alive():
                    extractor_thread.join(timeout=0.1)
            if first_error is not None:
                if extract_error is first_error and str(first_error) == "Zstandard archive decompression failed":
                    discard_corrupt_partial = True
                raise first_error
            if hashed_offset != size:
                raise StackError(f"Incomplete SHA-256 verification ({hashed_offset}/{size} bytes)")
            actual_sha256 = digest.hexdigest()
        finally:
            stop_event.set()
            with hash_cond:
                workers_finished = True
                hash_cond.notify_all()
            with extract_cond:
                hasher_finished = True
                extract_cond.notify_all()
            abort_all_clients()
            for thread in threads:
                thread.join(timeout=5)
            if hasher_thread is not None:
                hasher_thread.join(timeout=5)
            if extractor_thread is not None:
                extractor_thread.join(timeout=5)
            if archive_fd is not None:
                try:
                    persist_intervals(
                        archive_fd,
                        meta_path,
                        size,
                        completed,
                        truncate=True,
                        punched_until=punched_until,
                    )
                finally:
                    os.close(archive_fd)
            if discard_corrupt_partial:
                archive.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
        stream_extracted = stream_extractor is not None
    else:
        meta_path.unlink(missing_ok=True)
        progress("verifying", service, total_bytes=size)
        log(f"Verifying SHA-256 of {archive.name}")
        actual_sha256 = sha256(archive)
    if actual_sha256 != item["sha256"].lower():
        if stream_extractor is not None:
            stream_extractor.abort()
        archive.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        raise StackError("Snapshot checksum mismatch; discarded the corrupt archive")
    if stream_extracted:
        if extract_error is not None:
            stream_extractor.abort()
            raise extract_error
        progress("restoring", service)
        log(f"Finalizing streamed {service} archive extraction")
        stream_extractor.finish()
    return stream_extracted


def valid_database(kind, path, major=None):
    if kind != "zakura":
        raise StackError(f"Unsupported snapshot kind: {kind}")
    major = major or int(os.environ.get("ZAKURA_DB_MAJOR", "35"))
    database = path / "state" / f"v{major}" / "mainnet"
    if not (database / "CURRENT").is_file() or not any(database.glob("MANIFEST-*")):
        return False
    # A native v32 migration keeps genesis in RocksDB and starts its first jar at 1.
    # Continue recognizing the previously accepted block-zero layout as well.
    segments = (database / "static_files").glob("static_file_transactions_[01]_[0-9]*.conf")
    return any(all(segment.with_suffix(ext).is_file() for ext in ("", ".off", ".blk", ".sum"))
               for segment in segments)


def network():
    name = os.environ.get("ZOVEREIGN_NETWORK", "mainnet")
    if name not in ("mainnet", "testnet"):
        raise StackError("Select mainnet or testnet")
    return name


def check_volume(root):
    """Validate before chown, progress writes or launching either service."""
    tag = root / ".network.json"
    selected = network()
    if tag.exists():
        if json.loads(tag.read_text()) != {"network": selected}:
            raise StackError("Data volume belongs to another network. Use a separate empty volume.")
    elif selected == "testnet" and any(root.iterdir()):
        raise StackError("Testnet requires an empty or identified Testnet volume")
    if any(p.name != selected for p in (root / "zakura/state").glob("v[0-9]*/*") if p.is_dir()):
        raise StackError("Found a database for another network")
    if selected == "testnet":
        if (root / "zakura/.bootstrap.json").exists() or any(os.getenv(k) for k in
                ("ZAKURA_SNAPSHOT_MANIFEST", "ZTREAMER_REPLICATE_FROM", "ZTREAMER_SNAPSHOT_KEY")):
            raise StackError("Public Testnet uses peer sync and its own local index only")


def verify_database(target, major):
    state = target / "state"
    db = state / f"v{major}/mainnet"
    if set(state.glob("v[0-9]*/mainnet")) != {db} or not valid_database("zakura", target, major):
        raise StackError(f"Expected one complete format-{major} mainnet database with static transaction files")
    current = (db / "CURRENT").read_text().strip()
    if (not re.fullmatch(r"MANIFEST-[0-9]+", current) or not (db / current).is_file()
            or (db / "version").read_text().strip() != f"{major}.0.0"
            or not (db / "IDENTITY").read_bytes().strip()):
        raise StackError(f"Incomplete format-{major} database. Check version, identity and manifest.")


def validate_installed_database(kind, target, item):
    # The marker describes the download. It must never be rewritten on migration.
    major = int(os.environ.get("ZAKURA_DB_MAJOR", "35"))
    original = item.get("db_major") if isinstance(item, dict) else None
    if original == major:
        validate_snapshot(kind, item)
        if not valid_database(kind, target):
            raise StackError(f"Previously bootstrapped {kind} database is incomplete; refusing to replace it")
        return
    if original not in (30, 32) or major not in (32, 35):
        raise StackError("Unsupported snapshot provenance or database major")
    validate_archive(kind, item, original)
    if major == 35 and not (target / "state/v35/mainnet").exists():
        # Only a sealed offline copy may enter Zakura's native conversion path.
        seal = target.parent / ".migration-35.json"
        if not seal.is_file() or json.loads(seal.read_text()) != {"source": 32, "marker": sha256(target / ".bootstrap.json")}:
            raise StackError("Unsupported database major. Use zovereign migrate --check for an existing format-32 volume.")
        major = 32
    verify_database(target, major)


def migration(source, destination, copy=False):
    """Only the destination is writable. Never copy a running RocksDB database."""
    check_volume(source)
    if network() != "mainnet" or any(destination.iterdir()):
        raise StackError("Migration requires an empty, separate destination volume and Mainnet")
    marker = source / "zakura/.bootstrap.json"
    item = json.loads(marker.read_text())
    if not isinstance(item, dict) or item.get("db_major") not in (30, 32):
        raise StackError("Expected a format-30 or format-32 archive marker")
    validate_archive("zakura", item, item["db_major"])
    verify_database(source / "zakura", 32)
    if not (source / ".stack.lock").is_file():
        raise StackError("Missing supervisor lock file. Verify the source installation.")
    if not (source / "ztreamer-index/data.mdb").is_file() or not (source / "ztreamer-index/data.mdb").stat().st_size:
        raise StackError("Missing Ztreamer index. Check index mount or rebuild it separately.")
    size = int(subprocess.check_output(["du", "-s", "-B1", str(source)]).split()[0])
    required = size + 20 * 1024**3
    free = shutil.disk_usage(destination).free
    report = {"source_bytes": size, "required_bytes": required, "available_bytes": free,
              "source_format": 32, "target_format": 35, "snapshot_format": item["db_major"],
              "sufficient_space": free >= required}
    if not copy:
        return report
    if free < required:
        raise StackError(f"Migration needs {required} bytes, only {free} available. Source retained.")
    with (source / ".stack.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        subprocess.run(["cp", "-a", "--sparse=always", f"{source}/.", str(destination)], check=True)
        verify_database(destination / "zakura", 32)
        if sha256(marker) != sha256(destination / "zakura/.bootstrap.json"):
            raise StackError("Copy failed marker verification")
        subprocess.run(["sync", "-f", str(destination)], check=True)
        write_json(destination / ".migration-35.json", {"source": 32, "marker": sha256(marker)})
        subprocess.run(["sync", "-f", str(destination)], check=True)
    return report


def try_enlarge_pipe(pipe_obj, target_bytes=STREAM_PIPE_BYTES):
    """Best-effort enlarge a Linux anonymous pipe buffer (ignoring EPERM/EINVAL)."""
    if sys.platform != "linux" or pipe_obj is None:
        return
    try:
        fd = pipe_obj.fileno()
    except (OSError, ValueError):
        return
    size = target_bytes
    while size >= 131072:
        try:
            fcntl.fcntl(fd, LINUX_F_SETPIPE_SZ, size)
            return
        except OSError:
            size //= 2


class StreamExtractor:
    """Stream compressed .tar.zst chunks directly into zstd and validated tar extraction."""

    def __init__(self, kind, destination, reserve_bytes):
        if kind != "zakura":
            raise StackError(f"Unsupported snapshot kind: {kind}")
        self.kind = kind
        self.destination = Path(destination)
        self.reserve_bytes = reserve_bytes
        self.allowed = "state"
        self.extractor = None
        self.decompressor = None
        self.helper = None
        self.fallback_thread = None
        self.fallback_error = None
        self.started = False

    def start(self):
        if self.started:
            return
        self.started = True
        self.extractor = shutil.which("zovereign-extract")
        self.decompressor = spawn(
            ["zstd", "--decompress", "--stdout"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try_enlarge_pipe(self.decompressor.stdin)
        try_enlarge_pipe(self.decompressor.stdout)
        try:
            if self.extractor:
                self.helper = spawn(
                    [self.extractor, str(self.destination), self.allowed, str(self.reserve_bytes)],
                    stdin=self.decompressor.stdout,
                    stderr=subprocess.PIPE,
                )
                self.decompressor.stdout.close()
            else:
                self.fallback_thread = threading.Thread(target=self._run_tarfile_fallback, daemon=True)
                self.fallback_thread.start()
        except BaseException:
            self.abort()
            raise

    def _run_tarfile_fallback(self):
        try:
            with tarfile.open(fileobj=self.decompressor.stdout, mode="r|") as contents:
                for member in contents:
                    name = PurePosixPath(member.name)
                    if name.is_absolute() or ".." in name.parts or (name.parts and name.parts[0] != self.allowed):
                        raise StackError(f"Unexpected archive path: {member.name}")
                    if not (member.isdir() or member.isfile()):
                        raise StackError(f"Links and special files are not allowed: {member.name}")
                    if member.isfile() and shutil.disk_usage(self.destination).free < member.size + self.reserve_bytes:
                        raise StackError("Insufficient free disk to extract snapshot; downloaded archive retained")
                    contents.extract(member, path=self.destination, filter="data")
            # Drain any tar padding so zstd can validate the entire compressed frame.
            while self.decompressor.stdout.read(1024 * 1024):
                pass
        except BaseException as error:
            self.fallback_error = error
        finally:
            try:
                self.decompressor.stdout.close()
            except OSError:
                pass

    def write(self, data):
        if not data:
            return
        if not self.started:
            self.start()
        if self.helper is not None and self.helper.poll() is not None and self.helper.returncode != 0:
            self._raise_pipeline_failure()
        if self.fallback_error is not None:
            self._raise_pipeline_failure()
        try:
            self.decompressor.stdin.write(data)
        except (BrokenPipeError, OSError):
            self._raise_pipeline_failure()

    def _close_stdin(self):
        if self.decompressor is not None and self.decompressor.stdin is not None and not self.decompressor.stdin.closed:
            try:
                self.decompressor.stdin.close()
            except (BrokenPipeError, OSError):
                pass

    def _raise_pipeline_failure(self):
        self._close_stdin()
        if self.helper is not None:
            try:
                _, stderr = self.helper.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                stop(self.helper, grace=2)
                stderr = b""
            detail = stderr.decode("utf-8", errors="replace").strip()
            if not detail or detail.startswith(("Truncated tar", "Unexpected end of tar")):
                try:
                    if self.decompressor.wait(timeout=2) > 0:
                        raise StackError("Zstandard archive decompression failed")
                except subprocess.TimeoutExpired:
                    pass
            raise StackError(detail or f"zovereign-extract exited with status {self.helper.returncode}")
        if self.fallback_thread is not None:
            self.fallback_thread.join(timeout=5)
        if isinstance(self.fallback_error, StackError):
            raise self.fallback_error
        try:
            if self.decompressor is not None and self.decompressor.wait(timeout=2) != 0:
                raise StackError("Zstandard archive decompression failed")
        except subprocess.TimeoutExpired:
            pass
        if self.fallback_error is not None:
            raise StackError(f"Snapshot archive extraction failed: {self.fallback_error}")
        raise StackError("Zstandard archive decompression failed")

    def finish(self):
        if not self.started:
            raise StackError("Stream extractor was not started")
        self._close_stdin()
        if self.helper is not None:
            _, stderr = self.helper.communicate()
            if self.helper.returncode != 0:
                detail = stderr.decode("utf-8", errors="replace").strip()
                if not detail or detail.startswith(("Truncated tar", "Unexpected end of tar")):
                    try:
                        if self.decompressor.wait(timeout=2) > 0:
                            raise StackError("Zstandard archive decompression failed")
                    except subprocess.TimeoutExpired:
                        pass
                raise StackError(detail or f"zovereign-extract exited with status {self.helper.returncode}")
            if self.decompressor.wait() != 0:
                raise StackError("Zstandard archive decompression failed")
        else:
            if self.fallback_thread is not None:
                self.fallback_thread.join()
            if isinstance(self.fallback_error, StackError):
                raise self.fallback_error
            if self.decompressor.wait() != 0:
                raise StackError("Zstandard archive decompression failed")
            if self.fallback_error is not None:
                raise StackError(f"Snapshot archive extraction failed: {self.fallback_error}")
        if not valid_database(self.kind, self.destination):
            raise StackError(f"Archive does not contain the expected {self.kind} mainnet database")

    def abort(self):
        self._close_stdin()
        if self.helper is not None:
            stop(self.helper, grace=5)
            if self.helper.stderr is not None and not self.helper.stderr.closed:
                self.helper.stderr.close()
            self.helper = None
        if self.decompressor is not None:
            if self.decompressor.stdout is not None and not self.decompressor.stdout.closed:
                try:
                    self.decompressor.stdout.close()
                except OSError:
                    pass
            stop(self.decompressor, grace=5)
            if self.decompressor.stderr is not None and not self.decompressor.stderr.closed:
                self.decompressor.stderr.close()
            self.decompressor = None
        if self.fallback_thread is not None:
            self.fallback_thread.join(timeout=3)
            self.fallback_thread = None


def extract(kind, archive, destination, reserve_bytes, prestager=None):
    """Accept regular database files/directories only, inside a staging tree."""
    stream = StreamExtractor(kind, destination, reserve_bytes)
    stream.start()
    fed_bytes = 0
    try:
        with Path(archive).open("rb") as source:
            while chunk := source.read(HASH_READ_BYTES):
                stream.write(chunk)
                fed_bytes += len(chunk)
                if prestager is not None:
                    prestager.update_extraction_progress(compressed_bytes_fed=fed_bytes)
        stream.finish()
    finally:
        stream.abort()


def is_valid_ztreamer_rel_path(rel_path):
    return (
        rel_path == "latest.json"
        or bool(ZTREAMER_MANIFEST_RE.fullmatch(rel_path))
        or (rel_path.endswith(".sig") and bool(ZTREAMER_MANIFEST_RE.fullmatch(rel_path[:-4])))
        or bool(ZTREAMER_RANGE_RE.fullmatch(rel_path))
    )


def override_replicate_from(extra_args, loopback_url):
    filtered = []
    skip_next = False
    for token in extra_args:
        if skip_next:
            skip_next = False
            continue
        if token == "--replicate-from":
            skip_next = True
            continue
        filtered.append(token)
    return ["--replicate-from", loopback_url, *filtered]


def is_loopback_http_url(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


class KeepAliveHttpFetcher:
    """Per-worker persistent HTTP/1.1 connection for small signed snapshot blobs."""

    def __init__(self, base_url, timeout=30):
        parsed = urlparse(base_url.rstrip("/"))
        self.scheme = parsed.scheme
        self.netloc = parsed.netloc
        self.base_path = parsed.path.rstrip("/")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.ssl_ctx = ssl.create_default_context() if self.scheme == "https" else None
        self.conn = None

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None

    def _connect(self):
        self.close()
        if self.scheme == "https":
            self.conn = HTTPSConnection(self.netloc, timeout=self.timeout, context=self.ssl_ctx)
        else:
            self.conn = HTTPConnection(self.netloc, timeout=self.timeout)
        return self.conn

    def fetch_bytes(self, rel_path, stop_event, max_bytes=256 * 1024 * 1024):
        req_path = f"{self.base_path}/{rel_path}" if self.base_path else f"/{rel_path}"
        for attempt in range(2):
            conn = self.conn or self._connect()
            try:
                conn.request("GET", req_path, headers={"Connection": "keep-alive", "User-Agent": HTTP_USER_AGENT})
                resp = conn.getresponse()
                status_code = resp.status
                location = resp.getheader("Location")
                if status_code in (301, 302, 303, 307, 308) and location:
                    resp.read()
                    target_url = http_url(urljoin(f"{self.base_url}/", location))
                    with urlopen(Request(target_url, headers={"User-Agent": HTTP_USER_AGENT}), timeout=self.timeout) as redirected:
                        return self._read_stream(redirected, stop_event, max_bytes)
                if status_code != 200:
                    resp.read()
                    raise StackError(f"HTTP {status_code} for {rel_path}")
                data = self._read_stream(resp, stop_event, max_bytes)
                if (resp.getheader("Connection") or "").lower() == "close":
                    self.close()
                return data
            except (HTTPException, OSError) as error:
                self.close()
                if attempt == 1 or stop_event.is_set():
                    raise StackError(f"Snapshot fetch failed for {rel_path}: {error}") from error
        raise StackError(f"Snapshot fetch failed for {rel_path}")

    @staticmethod
    def _read_stream(stream, stop_event, max_bytes):
        chunks = []
        total = 0
        while True:
            if stop_event.is_set():
                raise StackError("Snapshot pre-staging stopped")
            piece = stream.read(65536)
            if not piece:
                break
            total += len(piece)
            if total > max_bytes:
                raise StackError("Snapshot object exceeded maximum size")
            chunks.append(piece)
        return b"".join(chunks)


class PrestageHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = True


def parse_ztreamer_sealed_height(raw_bytes):
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    latest = parsed.get("latest")
    if not isinstance(latest, dict):
        return None
    sealed = latest.get("sealed_through")
    if isinstance(sealed, int) and not isinstance(sealed, bool) and 0 <= sealed <= 0xFFFFFFFF:
        return sealed
    return None


class ZtreamerPrestage:
    """Background signed-snapshot pre-fetcher and read-through loopback HTTP cache for ztreamerd."""

    def __init__(self, root, upstream_base, reserve_bytes, workers=ZTREAMER_PRESTAGE_WORKERS):
        self.root = root
        self.cache_dir = root / "bootstrap" / ZTREAMER_CACHE_DIR
        self.upstream_base = upstream_base.rstrip("/")
        self.reserve_bytes = reserve_bytes
        self.workers = max(1, min(int(workers), ZTREAMER_PRESTAGE_WORKERS))
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.prefetch_paused = False
        self.extract_active = False
        self.extract_total_compressed = 0
        self.extract_fed_compressed = 0
        self.extract_archive_written = 0
        self.extract_reclaim_archive = False
        self.cached_free_bytes = 0
        self.last_disk_probe_at = 0.0
        self.bytes_since_disk_probe = ZTREAMER_DISK_PROBE_BYTES
        self.cached_bytes = 0
        self.total_bytes = 0
        self.cached_blobs = 0
        self.total_blobs = 0
        self.cache_hits = 0
        self.cache_misses = 0
        self.sealed_through = None
        self.last_progress_write = 0.0
        self.inflight = {}
        self.started = False
        self.coordinator_thread = None
        self.worker_threads = []
        self.server = None
        self.server_thread = None
        self.loopback_url = None

    def start_server(self):
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        (self.cache_dir / "manifests").mkdir(exist_ok=True)
        (self.cache_dir / "ranges").mkdir(exist_ok=True)
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if not path.startswith("/snapshot/"):
                    self.send_error(404)
                    return
                rel_path = path.removeprefix("/snapshot/")
                if not is_valid_ztreamer_rel_path(rel_path):
                    self.send_error(404)
                    return
                inflight_event = owner.get_inflight_event(rel_path)
                if inflight_event is not None:
                    inflight_event.wait(timeout=30)
                if self._serve_cached(rel_path):
                    owner.record_served(hit=True)
                    return
                owner.record_served(hit=False)
                self._proxy_upstream(rel_path)

            def _serve_cached(self, rel_path):
                target = owner.cache_dir / rel_path
                try:
                    handle = target.open("rb")
                except FileNotFoundError:
                    return False
                with handle:
                    total = os.fstat(handle.fileno()).st_size
                    range_header = self.headers.get("Range")
                    start, end = 0, total - 1
                    partial = False
                    if range_header:
                        match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header.strip())
                        if not match:
                            self._send_range_not_satisfiable(total)
                            return True
                        start = int(match.group(1))
                        end = int(match.group(2)) if match.group(2) else total - 1
                        end = min(end, total - 1)
                        if start >= total or start > end:
                            self._send_range_not_satisfiable(total)
                            return True
                        partial = True
                        handle.seek(start)
                    length = (end - start + 1) if total > 0 else 0
                    self.send_response(206 if partial else 200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Accept-Ranges", "bytes")
                    if partial:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(length))
                    self.end_headers()
                    self.wfile.flush()
                    offset = start
                    remaining = length
                    if remaining > 0 and sys.platform == "linux" and hasattr(os, "sendfile"):
                        try:
                            sock_fd = self.connection.fileno()
                            in_fd = handle.fileno()
                            while remaining > 0:
                                sent = os.sendfile(sock_fd, in_fd, offset, min(16 * 1024 * 1024, remaining))
                                if sent == 0:
                                    break
                                offset += sent
                                remaining -= sent
                        except (BrokenPipeError, ConnectionResetError):
                            return True
                        except OSError:
                            pass
                        if remaining > 0:
                            handle.seek(offset)
                    while remaining > 0:
                        chunk = handle.read(min(262144, remaining))
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            break
                        remaining -= len(chunk)
                return True

            def _send_range_not_satisfiable(self, total):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _proxy_upstream(self, rel_path):
                range_header = self.headers.get("Range")
                headers = {"User-Agent": HTTP_USER_AGENT}
                if range_header:
                    headers["Range"] = range_header
                upstream_url = f"{owner.upstream_base}/{rel_path}"
                try:
                    with urlopen(Request(upstream_url, headers=headers), timeout=30) as response:
                        status_code = response.status
                        content_len = response.headers.get("Content-Length")
                        content_range = response.headers.get("Content-Range")
                        cache_meta = (
                            not range_header
                            and status_code == 200
                            and (rel_path == "latest.json" or rel_path.startswith("manifests/"))
                        )
                        collected = [] if cache_meta else None
                        self.send_response(status_code)
                        self.send_header("Content-Type", "application/octet-stream")
                        if content_range:
                            self.send_header("Content-Range", content_range)
                        if content_len is not None:
                            self.send_header("Content-Length", content_len)
                        else:
                            self.close_connection = True
                            self.send_header("Connection", "close")
                        self.end_headers()
                        while True:
                            chunk = response.read(65536)
                            if not chunk:
                                break
                            if collected is not None:
                                collected.append(chunk)
                            self.wfile.write(chunk)
                        if collected is not None:
                            owner.atomic_store(rel_path, b"".join(collected))
                except HTTPError as http_err:
                    try:
                        self.send_response(http_err.code)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    finally:
                        http_err.close()
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                except OSError:
                    self.close_connection = True
                    try:
                        self.send_error(502)
                    except OSError:
                        pass

            def log_message(self, *_args):
                pass

        self.server = PrestageHTTPServer(("127.0.0.1", 0), Handler)
        self.loopback_url = f"http://127.0.0.1:{self.server.server_port}/snapshot"
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
        )
        self.server_thread.start()

    def _remaining_extraction_headroom_locked(self):
        if not self.extract_active:
            return 0
        rem_archive = (
            0
            if self.extract_reclaim_archive
            else max(0, self.extract_total_compressed - self.extract_archive_written)
        )
        rem_extract = int(
            max(0, self.extract_total_compressed - self.extract_fed_compressed)
            * ZTREAMER_EXTRACT_HEADROOM_FACTOR
        )
        return rem_archive + rem_extract

    def begin_during_extraction(
        self,
        compressed_archive_bytes,
        compressed_bytes_fed=0,
        archive_bytes_written=None,
        reclaim_archive=False,
    ):
        free_now = shutil.disk_usage(self.cache_dir).free
        written_archive = compressed_archive_bytes if archive_bytes_written is None else archive_bytes_written
        with self.lock:
            self.extract_active = True
            self.extract_total_compressed = max(0, int(compressed_archive_bytes))
            self.extract_fed_compressed = max(0, int(compressed_bytes_fed))
            self.extract_archive_written = max(0, int(written_archive))
            self.extract_reclaim_archive = bool(reclaim_archive)
            self.cached_free_bytes = free_now
            self.last_disk_probe_at = time.monotonic()
            self.bytes_since_disk_probe = 0
        self._ensure_prefetch_started()

    def update_extraction_progress(self, compressed_bytes_fed=None, archive_bytes_written=None):
        should_wake = False
        with self.lock:
            if not self.extract_active:
                return
            prev_headroom = self._remaining_extraction_headroom_locked()
            if compressed_bytes_fed is not None:
                self.extract_fed_compressed = max(self.extract_fed_compressed, int(compressed_bytes_fed))
            if archive_bytes_written is not None:
                self.extract_archive_written = max(self.extract_archive_written, int(archive_bytes_written))
            new_headroom = self._remaining_extraction_headroom_locked()
            if new_headroom < prev_headroom and self.cached_free_bytes >= self.reserve_bytes + new_headroom:
                should_wake = True
        if should_wake:
            self.wake_event.set()

    def notify_extraction_complete(self):
        with self.lock:
            self.extract_active = False
            self.bytes_since_disk_probe = ZTREAMER_DISK_PROBE_BYTES
        self.wake_event.set()
        self._ensure_prefetch_started()

    def handoff_to_consumer(self):
        with self.lock:
            self.prefetch_paused = True
        self.wake_event.set()

    def _ensure_prefetch_started(self):
        with self.lock:
            if self.started or self.stop_event.is_set():
                return
            self.started = True
            self.coordinator_thread = threading.Thread(target=self._coordinate_prefetch, daemon=True)
            self.coordinator_thread.start()

    def get_inflight_event(self, rel_path):
        with self.lock:
            return self.inflight.get(rel_path)

    def record_served(self, hit):
        with self.lock:
            if hit:
                self.cache_hits += 1
            else:
                self.cache_misses += 1

    def cached_summary(self):
        with self.lock:
            mib = self.cached_bytes // (1024 * 1024)
            return f"{self.cached_blobs}/{self.total_blobs} ranges, {mib:,} MiB pre-staged"

    def target_sealed_height(self):
        with self.lock:
            if self.sealed_through is not None:
                return self.sealed_through
        try:
            raw = (self.cache_dir / "latest.json").read_bytes()
        except OSError:
            return None
        sealed = parse_ztreamer_sealed_height(raw)
        if sealed is not None:
            with self.lock:
                self.sealed_through = sealed
        return sealed

    def atomic_store(self, rel_path, data):
        target = self.cache_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.tmp-{threading.get_ident()}")
        try:
            with tmp.open("wb") as handle:
                handle.write(data)
            os.replace(tmp, target)
            if rel_path == "latest.json":
                sealed = parse_ztreamer_sealed_height(data)
                if sealed is not None:
                    with self.lock:
                        self.sealed_through = sealed
        except OSError:
            tmp.unlink(missing_ok=True)

    def _write_progress(self, force=False):
        now = time.monotonic()
        with self.lock:
            if not force and now - self.last_progress_write < 2.0:
                return
            self.last_progress_write = now
            payload = {
                "cached_bytes": self.cached_bytes,
                "total_bytes": self.total_bytes,
                "cached_blobs": self.cached_blobs,
                "total_blobs": self.total_blobs,
            }
        try:
            write_json(self.cache_dir / ".progress.json", payload, fsync=False)
        except OSError:
            pass

    def _reserve_disk_for_blob(self, blob_len):
        """Return True if writing `blob_len` respects remaining extraction headroom + DISK_RESERVE_GIB."""
        probe_needed = False
        now = time.monotonic()
        with self.lock:
            required = blob_len + self.reserve_bytes + self._remaining_extraction_headroom_locked()
            if self.bytes_since_disk_probe >= ZTREAMER_DISK_PROBE_BYTES or (
                self.cached_free_bytes < required and now - self.last_disk_probe_at >= 0.25
            ):
                probe_needed = True
        if probe_needed:
            try:
                free_now = shutil.disk_usage(self.cache_dir).free
            except OSError:
                return False
            with self.lock:
                self.cached_free_bytes = free_now
                self.last_disk_probe_at = time.monotonic()
                self.bytes_since_disk_probe = 0
        with self.lock:
            required = blob_len + self.reserve_bytes + self._remaining_extraction_headroom_locked()
            if self.cached_free_bytes < required:
                return False
            self.cached_free_bytes = max(0, self.cached_free_bytes - blob_len)
            self.bytes_since_disk_probe += blob_len
            return True

    def _refund_disk_reservation(self, blob_len):
        with self.lock:
            self.cached_free_bytes += blob_len

    def _load_or_fetch_manifest(self, fetcher):
        latest_file = self.cache_dir / "latest.json"
        for attempt in range(3):
            if self.stop_event.is_set() or self.prefetch_paused:
                return None
            try:
                if latest_file.is_file():
                    raw_latest = latest_file.read_bytes()
                else:
                    raw_latest = fetcher.fetch_bytes("latest.json", self.stop_event, max_bytes=1024 * 1024)
                parsed_latest = json.loads(raw_latest.decode("utf-8"))
                manifest_rel = parsed_latest.get("latest", {}).get("manifest")
                if not isinstance(manifest_rel, str) or not ZTREAMER_MANIFEST_RE.fullmatch(manifest_rel):
                    raise StackError("Invalid manifest path in Ztreamer latest.json")
                sealed = parse_ztreamer_sealed_height(raw_latest)
                if sealed is not None:
                    with self.lock:
                        self.sealed_through = sealed
                sig_rel = f"{manifest_rel}.sig"
                sig_file = self.cache_dir / sig_rel
                manifest_file = self.cache_dir / manifest_rel
                raw_sig = (
                    sig_file.read_bytes()
                    if sig_file.is_file()
                    else fetcher.fetch_bytes(sig_rel, self.stop_event, max_bytes=1024 * 1024)
                )
                raw_manifest = (
                    manifest_file.read_bytes()
                    if manifest_file.is_file()
                    else fetcher.fetch_bytes(manifest_rel, self.stop_event, max_bytes=64 * 1024 * 1024)
                )
                manifest_obj = json.loads(raw_manifest.decode("utf-8"))
                entries = manifest_obj.get("entries")
                if not isinstance(entries, list):
                    raise StackError("Invalid entries in Ztreamer manifest")
                if not latest_file.is_file():
                    self.atomic_store("latest.json", raw_latest)
                if not sig_file.is_file():
                    self.atomic_store(sig_rel, raw_sig)
                if not manifest_file.is_file():
                    self.atomic_store(manifest_rel, raw_manifest)
                return entries
            except (OSError, ValueError, StackError):
                # If a previously cached latest.json expired upstream, clear it before retrying.
                with self.lock:
                    self.sealed_through = None
                if latest_file.is_file():
                    latest_file.unlink(missing_ok=True)
                if attempt == 2 or self.stop_event.is_set():
                    return None
                self.wake_event.wait(timeout=min(2.0, 0.5 * (2**attempt)))
                self.wake_event.clear()
        return None

    def _coordinate_prefetch(self):
        fetcher = KeepAliveHttpFetcher(self.upstream_base)
        try:
            entries = self._load_or_fetch_manifest(fetcher)
        finally:
            fetcher.close()
        if not entries:
            return

        todo = deque()
        already_bytes = 0
        already_blobs = 0
        total_bytes = 0
        valid_total = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            start_h = entry.get("start_height")
            digest = entry.get("blob_digest")
            blob_len = entry.get("blob_len")
            if (
                not isinstance(start_h, int)
                or isinstance(start_h, bool)
                or not (0 <= start_h <= 0xFFFFFFFF)
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)
                or not isinstance(blob_len, int)
                or isinstance(blob_len, bool)
                or not (1 <= blob_len <= 256 * 1024 * 1024)
            ):
                continue
            rel_path = f"ranges/{start_h}-{digest[:8].lower()}.bin"
            valid_total += 1
            total_bytes += blob_len
            cached_path = self.cache_dir / rel_path
            try:
                if cached_path.is_file() and cached_path.stat().st_size == blob_len:
                    already_bytes += blob_len
                    already_blobs += 1
                    continue
            except OSError:
                pass
            todo.append((rel_path, blob_len))

        with self.lock:
            self.total_bytes = total_bytes
            self.total_blobs = valid_total
            self.cached_bytes = already_bytes
            self.cached_blobs = already_blobs
        self._write_progress(force=True)
        if not todo or self.stop_event.is_set() or self.prefetch_paused:
            return

        log(
            f"Pre-staging Ztreamer signed snapshot in background "
            f"({already_blobs}/{valid_total} ranges cached, {total_bytes // (1024 * 1024):,} MiB total)"
        )

        queue_lock = threading.Lock()

        def worker():
            worker_fetcher = KeepAliveHttpFetcher(self.upstream_base)
            try:
                while not self.stop_event.is_set():
                    with self.lock:
                        if self.prefetch_paused:
                            return
                    with queue_lock:
                        if not todo:
                            return
                        rel_path, blob_len = todo[0]
                        if not self._reserve_disk_for_blob(blob_len):
                            item = None
                        else:
                            item = todo.popleft()
                    if item is None:
                        with self.lock:
                            still_extracting = self.extract_active
                            paused = self.prefetch_paused
                        if paused or not still_extracting:
                            # If extraction is already over and disk is still below reserve, stop caching.
                            return
                        self.wake_event.wait(timeout=0.5)
                        self.wake_event.clear()
                        continue

                    done_event = threading.Event()
                    with self.lock:
                        self.inflight[rel_path] = done_event
                    succeeded = False
                    try:
                        target = self.cache_dir / rel_path
                        if target.is_file() and target.stat().st_size == blob_len:
                            succeeded = True
                        else:
                            data = worker_fetcher.fetch_bytes(rel_path, self.stop_event, max_bytes=blob_len)
                            if len(data) != blob_len:
                                raise StackError(f"Unexpected length for {rel_path}")
                            self.atomic_store(rel_path, data)
                            succeeded = True
                        with self.lock:
                            self.cached_bytes += blob_len
                            self.cached_blobs += 1
                        self._write_progress(force=False)
                    except (OSError, StackError):
                        pass
                    finally:
                        if not succeeded:
                            self._refund_disk_reservation(blob_len)
                        with self.lock:
                            self.inflight.pop(rel_path, None)
                        done_event.set()
            finally:
                worker_fetcher.close()

        worker_count = min(self.workers, len(todo))
        threads = [threading.Thread(target=worker, daemon=True) for _ in range(worker_count)]
        with self.lock:
            self.worker_threads = threads
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self._write_progress(force=True)

    def close(self, remove_cache=False):
        self.stop_event.set()
        with self.lock:
            self.prefetch_paused = True
            threads = list(self.worker_threads)
            coord = self.coordinator_thread
        self.wake_event.set()
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except OSError:
                pass
            self.server = None
        if self.server_thread is not None:
            self.server_thread.join(timeout=3)
            self.server_thread = None
        if coord is not None and coord.is_alive():
            coord.join(timeout=3)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=3)
        self.loopback_url = None
        if remove_cache and self.cache_dir.exists():
            shutil.rmtree(self.cache_dir, ignore_errors=True)


def create_ztreamer_prestage(root, reserve_bytes):
    cache_dir = root / "bootstrap" / ZTREAMER_CACHE_DIR
    toggle = os.environ.get("ZTREAMER_PRESTAGE", "").strip()
    if toggle not in ("", "0", "1"):
        raise StackError("ZTREAMER_PRESTAGE must be 0 or 1")
    if toggle == "0" or network() != "mainnet":
        return None
    index_data = root / "ztreamer-index" / "data.mdb"
    if index_data.is_file() and index_data.stat().st_size > 0:
        if cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)
        return None
    configured = os.environ.get("ZTREAMER_REPLICATE_FROM", "").strip()
    if configured:
        validated = replica_source(configured)
        if not validated.startswith(("http://", "https://")):
            if cache_dir.exists():
                shutil.rmtree(cache_dir, ignore_errors=True)
            return None
        upstream = validated
    else:
        zakura_manifest = os.environ.get("ZAKURA_SNAPSHOT_MANIFEST", ZAKURA_MANIFEST)
        if is_loopback_http_url(zakura_manifest):
            return None
        upstream = ZTREAMER_SNAPSHOT
    workers = min(
        ZTREAMER_PRESTAGE_WORKERS,
        positive_int(os.environ.get("DOWNLOAD_WORKERS", str(DEFAULT_DOWNLOAD_WORKERS)), "DOWNLOAD_WORKERS"),
    )
    prestager = ZtreamerPrestage(root, upstream, reserve_bytes, workers=workers)
    try:
        prestager.start_server()
    except OSError as error:
        log(f"Ztreamer snapshot pre-stage cache unavailable ({error}); using direct upstream replication")
        prestager.close(remove_cache=False)
        return None
    return prestager


def bootstrap(kind, root, manifest_url, chunk_bytes, reserve_bytes, prestager=None, async_cleanup=False):
    progress("checking_database", kind)
    target = root / kind
    marker = target / ".bootstrap.json"
    cache = root / "bootstrap"
    archive = cache / f"{kind}.tar.zst.part"
    reclaim_archive_path = cache / f".{kind}.reclaim"
    descriptor = cache / f"{kind}.json"
    staging = cache / f"{kind}.restore"
    ranges_meta = ranges_metadata_path(archive)
    reclaim_archive_path.unlink(missing_ok=True)
    if marker.is_file():
        validate_installed_database(kind, target, json.loads(marker.read_text()))
        archive.unlink(missing_ok=True)
        descriptor.unlink(missing_ok=True)
        ranges_meta.unlink(missing_ok=True)
        log(f"Reusing existing {kind} database; no snapshot download")
        if prestager is not None:
            prestager.notify_extraction_complete()
        return None
    if target.exists():
        if any(target.iterdir()):
            raise StackError(f"{target} contains unrecognized data; refusing to overwrite it")
        target.rmdir()
    if descriptor.exists():
        item = json.loads(descriptor.read_text())
        validate_snapshot(kind, item)
        if item.get("manifest_url") != manifest_url:
            raise StackError(f"{kind} has an unfinished download from another manifest; clear its bootstrap cache to switch")
    else:
        if archive.exists() or ranges_meta.exists():
            raise StackError(f"{archive} has no pinned manifest; refusing to mix snapshots")
        item = choose_snapshot(kind, manifest_url)
        write_json(descriptor, item)
    workers = positive_int(os.environ.get("DOWNLOAD_WORKERS", str(DEFAULT_DOWNLOAD_WORKERS)), "DOWNLOAD_WORKERS")
    direct = direct_stream_enabled()
    reclaim = False if direct else sparse_reclaim_enabled()
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()
    stream_extractor = StreamExtractor(kind, staging, reserve_bytes)
    try:
        already_complete_part = (
            direct
            and archive.exists()
            and not ranges_meta.exists()
            and archive.stat().st_size == int(item["size"])
        )
        stream_extracted = download(
            item,
            archive,
            chunk_bytes,
            reserve_bytes,
            workers=workers,
            stream_extractor=stream_extractor,
            reclaim_archive=reclaim,
            prestager=prestager,
            direct_stream=(direct and not already_complete_part),
        )
        if not stream_extracted:
            if prestager is not None:
                prestager.begin_during_extraction(archive.stat().st_size)
            progress("restoring", kind)
            log(f"Extracting verified {kind} archive")
            extract(kind, archive, staging, reserve_bytes, prestager=prestager)
        write_json(staging / ".bootstrap.json", item)
        staging.rename(target)
        fsync_directory(root)
    finally:
        stream_extractor.abort()
        if staging.exists():
            shutil.rmtree(staging)

    descriptor.unlink(missing_ok=True)
    ranges_meta.unlink(missing_ok=True)
    if not async_cleanup:
        archive.unlink(missing_ok=True)
        try:
            sync_filesystem(target)
        except OSError:
            pass
        if prestager is not None:
            prestager.notify_extraction_complete()
        log(f"{kind} bootstrap complete; compressed download removed")
        return None

    if archive.exists():
        try:
            archive.replace(reclaim_archive_path)
        except OSError:
            reclaim_archive_path = archive

    def finish_cleanup():
        try:
            reclaim_archive_path.unlink(missing_ok=True)
        except OSError:
            pass
        if prestager is not None:
            prestager.notify_extraction_complete()
        try:
            sync_filesystem(target)
        except OSError:
            pass
        log(f"{kind} bootstrap complete; compressed download removed")

    cleanup_thread = threading.Thread(target=finish_cleanup, daemon=True)
    cleanup_thread.start()
    return cleanup_thread


def wallet_rpc():
    """Whether wallet server mode is on: authenticated RPC published for wallet servers."""
    value = os.environ.get("ZOVEREIGN_WALLET_RPC", "")
    if value not in ("", "0", "1"):
        raise StackError("ZOVEREIGN_WALLET_RPC must be 0 or 1")
    return value == "1"


def wallet_rpc_group():
    return positive_int(os.environ.get("ZOVEREIGN_WALLET_RPC_GROUP", "65532"), "ZOVEREIGN_WALLET_RPC_GROUP", minimum=0)


def cookie_path(root=None):
    return Path(root or os.environ.get("DATA_DIR", "/data")) / "rpc" / COOKIE_NAME


def rpc(method, params=(), timeout=5):
    headers = {"Content-Type": "application/json"}
    if wallet_rpc():
        try:
            secret = cookie_path().read_text().strip()
        except FileNotFoundError as error:
            # Zakura writes a new cookie once its RPC is up; until then it is just starting.
            raise StackError("Zakura RPC is starting: its cookie is not written yet") from error
        except OSError as error:
            raise StackError(f"Zakura RPC cookie unavailable: {error}") from error
        headers["Authorization"] = "Basic " + base64.b64encode(secret.encode()).decode()
    request = Request(RPC_URL, data=json.dumps({"jsonrpc": "2.0", "id": "zovereign", "method": method,
                                                "params": list(params)}).encode(), headers=headers)
    with urlopen(request, timeout=timeout) as response:
        reply = json.load(response)
    if reply.get("error"):
        message = reply["error"].get("message") if isinstance(reply["error"], dict) else reply["error"]
        raise StackError(f"Zakura RPC {method} failed: {message}")
    return reply.get("result")


def blockchain_info():
    info = rpc("getblockchaininfo")
    if not isinstance(info, dict):
        raise StackError("Zakura RPC returned an error")
    if info.get("chain") != network().removesuffix("net") or info.get("pruned") is not False:
        raise StackError(f"The bundled node must serve {network()} in archive mode")
    return info


def near_tip(info):
    return int(info.get("blocks", 0)) > 0 and int(info.get("estimatedheight", 2**32)) - int(info["blocks"]) <= 5


def ztreamer_ready_to_start(info, prestager=None, sync_rate_bps=0.0, progress_samples=0):
    if near_tip(info):
        return True
    if prestager is None:
        return False
    sealed_height = prestager.target_sealed_height()
    blocks = int(info.get("blocks", 0))
    if sealed_height is None or blocks <= 0:
        return False
    if blocks >= sealed_height:
        return True
    if progress_samples >= ZTREAMER_MIN_SYNC_SAMPLES and sync_rate_bps > 0:
        projected_eta = (sealed_height - blocks) / sync_rate_bps
        return projected_eta <= ZTREAMER_EARLY_LAUNCH_ETA_SECONDS
    return False


def grpc(method, data=None):
    # The probe stays on loopback; external clients must validate the server certificate.
    transport = "-insecure" if os.environ.get("TLS_CERT") else "-plaintext"
    args = ["grpcurl", transport, "-max-time", "5"]
    if method == "GetLightdInfo":
        args.append("-emit-defaults")
    if data is not None:
        args.extend(["-d", json.dumps(data)])
    args.extend(["127.0.0.1:9067", f"cash.z.wallet.sdk.rpc.CompactTxStreamer/{method}"])
    return json.loads(command(args, capture=True, timeout=8, stderr=subprocess.DEVNULL))


NU8_TESTNET = 4_726_000


def consensus(info, light):
    """Compare branches at the wallet height, including the activation boundary."""
    tip = int(info["blocks"])
    height = int(light.get("blockHeight") or 0)
    upgrades = sorted((int(v["activationheight"]), k.lower(), v["name"])
                      for k, v in info.get("upgrades", {}).items() if v.get("activationheight") is not None)
    active = next((u for u in reversed(upgrades) if u[0] <= tip), None)
    upcoming = next((u for u in upgrades if u[0] > tip), None)
    branch = info.get("consensus", {}).get("chaintip", "").lower()
    result = {"state": "unknown", "active": active[2] if active else None, "branch": branch or None,
              "next": upcoming[2] if upcoming else None, "activation_height": upcoming[0] if upcoming else None,
              "wallet_height": height or None, "pq_transparent": light.get("pqTransparentSupport"),
              "pq_compact": light.get("pqCompactSupport")}

    def state(name, reason):
        return {**result, "state": name, "reason": reason}

    if light and light.get("chainName") != info["chain"]:
        return state("incompatible", "Wrong wallet server network. Check the selected profile.")
    if network() == "testnet" and upgrades and (NU8_TESTNET, "42e13092", "NU8") not in upgrades:
        return state("incompatible", "Unexpected public Testnet NU8 activation. Check the runtime versions.")
    if not height or not branch or not light.get("consensusBranchId"):
        return state("unknown", "Consensus metadata unavailable")
    if abs(height - tip) > 1:
        return state("catching_up", "Wallet server is catching up. Run status --watch.")
    if active and active[1] != branch:
        return state("incompatible", "Zakura branch disagrees with its upgrade schedule. Check the runtime versions.")
    expected = next((u[1] for u in reversed(upgrades) if u[0] <= height), None)
    if height == tip:
        expected = branch
    if not expected:
        return state("unknown", "Cannot compare branches at the same height")
    if light["consensusBranchId"].lower() != expected:
        return state("incompatible", "Zakura and Ztreamer disagree on the consensus branch. Check the runtime versions.")
    future = next((u for u in upgrades if u[0] > height), None)
    if "upgradeHeight" in light and upgrades:
        if int(light["upgradeHeight"]) != (future[0] if future else 0) or (
                future and light.get("upgradeName", "").upper() != future[2].upper()):
            return state("incompatible", "Zakura and Ztreamer disagree on the next activation. Check the runtime versions.")
    elif future or not upgrades:
        return state("unknown", "Upgrade metadata unavailable")
    return state("matched", "Node and wallet server agree")


def transparent_outputs(height):
    """Transparent addresses paid in block `height`, each with the paying txid.

    Ordinary payments come first: coinbase outputs usually pay busy mining pool
    addresses, whose full history can exceed the node's response size limit.
    """
    block = rpc("getblock", [str(height), 1])
    txids = (block or {}).get("tx", [])
    seen = set()
    for txid in txids[1:5] + txids[:1]:
        tx = rpc("getrawtransaction", [txid, 1])
        for vout in (tx or {}).get("vout", []):
            key = vout.get("scriptPubKey") or {}
            addresses = key.get("addresses") or ([key["address"]] if key.get("address") else [])
            if addresses and float(vout.get("value", 0)) > 0 and addresses[0] not in seen:
                seen.add(addresses[0])
                yield addresses[0], txid


def too_big(error):
    """Zakura refuses replies over its size limit; the index answered, the address is just busy."""
    return "too big" in str(error).lower()


def check_address(address, txid, height):
    """Each address index method must return what block `height` shows for this address."""
    txids = rpc("getaddresstxids", [{"addresses": [address], "start": height, "end": height}])
    if not isinstance(txids, list) or txid not in txids:
        raise StackError(f"The address index is missing transaction {txid} at height {height}")
    balance = rpc("getaddressbalance", [{"addresses": [address]}])
    if not isinstance(balance, dict) or int(balance.get("received", 0)) <= 0:
        raise StackError(f"The address index reports no received funds for a paid address at height {height}")
    if not isinstance(rpc("getaddressutxos", [{"addresses": [address]}]), list):
        raise StackError("The node did not return unspent outputs from the address index")


def address_history():
    """Check the transparent address index against the node's own blocks.

    An empty reply can also mean a missing index, so each sample must return the
    transaction that the block itself shows paying that address.
    """
    try:
        tip = int(blockchain_info()["blocks"])
    except (OSError, ValueError, KeyError, StackError) as error:
        raise RpcUnavailable(f"Zakura RPC unavailable: {error}") from error
    checked = []
    for fraction in (0.2, 0.45, 0.7, 0.95):
        start = max(1, int(tip * fraction))
        sample = None
        for height in range(start, max(0, start - 50), -1):
            for address, txid in transparent_outputs(height):
                try:
                    check_address(address, txid, height)
                except StackError as error:
                    if too_big(error):
                        continue
                    raise
                sample = {"height": height, "address": address, "txid": txid}
                break
            if sample:
                break
        else:
            raise StackError(f"No checkable transparent output found in the 50 blocks below height {start}")
        checked.append(sample)
    return {"ok": True, "tip": tip, "checked": checked}


def prepare_wallet_rpc():
    """Give the cookie volume to the runtime user and the wallet server group (as root)."""
    if not WALLET_RPC_DIR.is_dir():
        raise StackError(f"Wallet server mode needs the cookie volume mounted at {WALLET_RPC_DIR}")
    group = wallet_rpc_group()
    if os.getuid() == 0:
        os.chown(WALLET_RPC_DIR, RUNTIME_UID, group)
        # setgid: the published cookie inherits the wallet server group.
        os.chmod(WALLET_RPC_DIR, 0o2750)
    for stale in WALLET_RPC_DIR.glob(f"{COOKIE_NAME}*"):
        stale.unlink()


def publish_cookie():
    """Copy Zakura's owner-only cookie for wallet servers, readable by the volume's group.

    Zakura writes a new cookie at every start, so the copy follows it.
    """
    secret = cookie_path().read_bytes()
    target = WALLET_RPC_DIR / COOKIE_NAME
    try:
        if target.read_bytes() == secret:
            return False
    except OSError:
        pass
    temporary = WALLET_RPC_DIR / f"{COOKIE_NAME}.tmp"
    temporary.unlink(missing_ok=True)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    try:
        os.write(fd, secret)
        os.fchmod(fd, 0o640)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, target)
    log(f"Published the node RPC cookie for wallet servers at {target}")
    return True


def health():
    info = blockchain_info()
    if not near_tip(info):
        raise StackError("Zakura is catching up to the network")
    lightd = grpc("GetLightdInfo")
    if lightd.get("chainName") != info["chain"]:
        raise StackError("Ztreamer did not confirm the selected network")
    readiness = consensus(info, lightd)
    if readiness["state"] in ("incompatible", "catching_up"):
        raise StackError(readiness["reason"])
    height = max(1, int(info["blocks"]) - 1)
    block = grpc("GetBlock", {"height": height})
    if int(block.get("height", -1)) != height:
        raise StackError("ztreamer has not caught up to the bundled node")
    return height


def zakura_environment(root):
    # Zakura treats every ZAKURA_* variable as config. Wrapper metadata and
    # snapshot URLs use the same prefix but are not native section__key settings.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("ZAKURA_") or "__" in key}
    # Keep the bundled node's RPC private and prevent accidental network/state overrides.
    env.update({
        "ZAKURA_NETWORK__NETWORK": network().capitalize(), "ZAKURA_NETWORK__LISTEN_ADDR": "0.0.0.0:8233",
        "ZAKURA_NETWORK__IDENTITY_DIR": str(root / "identity"),
        "ZAKURA_RPC__LISTEN_ADDR": "127.0.0.1:8232", "ZAKURA_RPC__ENABLE_COOKIE_AUTH": "false",
        "ZAKURA_RPC__COOKIE_DIR": str(cookie_path(root).parent),
        "ZAKURA_STATE__CACHE_DIR": str(root / "zakura"), "ZAKURA_STATE__STORAGE_MODE": "archive",
        "ZAKURA_STATE__EPHEMERAL": "false", "ZAKURA_TRACING__USE_COLOR": "false",
    })
    if wallet_rpc():
        # Docker publishes only the container interface, and the CLI binds that to
        # the host's loopback. Every method then requires Zakura's cookie.
        env.update({"ZAKURA_RPC__LISTEN_ADDR": "0.0.0.0:8232", "ZAKURA_RPC__ENABLE_COOKIE_AUTH": "true"})
    return env


def ztreamer_command(root, max_rpcs, max_scans, extra_args=(), index_dir=None, index_only=False):
    tls_cert = os.environ.get("TLS_CERT")
    tls_key = os.environ.get("TLS_KEY")
    if bool(tls_cert) != bool(tls_key):
        raise StackError("Set both TLS_CERT and TLS_KEY, or neither")
    target_index = root / "ztreamer-index" if index_dir is None else Path(index_dir)
    args = [
        "ztreamerd",
        "--remote-rpc", RPC_URL,
        "--index-dir", str(target_index),
        "--grpc-listen", "0.0.0.0:9067",
        "--metrics-listen", "127.0.0.1:9999",
        "--grpc-max-concurrent-streams", str(max_rpcs),
        "--max-concurrent-blockrange", str(max_scans),
        "--log-format", "text",
        *extra_args,
    ]
    if index_only:
        args.append("--index-only")
    if tls_cert:
        args.extend(["--tls-cert", tls_cert, "--tls-key", tls_key])
    if wallet_rpc():
        args.extend(["--remote-rpc-cookie", str(cookie_path(root))])
    return args


def fsync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def promote_staged_ztreamer_index(index_dir, staged_index):
    staged_mdb = staged_index / "data.mdb"
    if not staged_mdb.is_file() or staged_mdb.stat().st_size == 0:
        raise StackError("Staged Ztreamer import exited without a valid data.mdb")
    with staged_mdb.open("r+b") as handle:
        os.fsync(handle.fileno())
    fsync_directory(staged_index)
    os.replace(staged_mdb, index_dir / "data.mdb")
    shutil.rmtree(staged_index)
    fsync_directory(index_dir)


def wait_for_zakura_height(zakura, target_height, waiting_since, timeout):
    next_progress = time.monotonic()
    next_log = next_progress
    while True:
        if zakura.poll() is not None:
            raise StackError(f"Zakura exited during startup ({zakura.returncode})")
        try:
            info = blockchain_info()
            if wallet_rpc():
                publish_cookie()
            blocks = int(info.get("blocks", 0))
            if near_tip(info) or blocks >= target_height:
                return info
            status_msg = f"Zakura catch-up: height {blocks}, target snapshot {target_height}"
        except (OSError, ValueError, StackError) as error:
            status_msg = f"Waiting for Zakura RPC: {error}"
        now = time.monotonic()
        if now >= next_progress:
            progress("syncing", "zakura", message=status_msg)
            next_progress = now + ZAKURA_PROGRESS_INTERVAL
        if now >= next_log:
            log(status_msg)
            next_log = now + ZAKURA_LOG_INTERVAL
        if now - waiting_since > timeout:
            raise StackError("Zakura did not reach RPC readiness before RPC_READY_TIMEOUT")
        time.sleep(ZAKURA_POLL_SECONDS)


def supervise(root, max_rpcs, max_scans, extra_args=(), prestager=None, cleanup_task=None):
    try:
        return _supervise_inner(
            root,
            max_rpcs,
            max_scans,
            extra_args=extra_args,
            prestager=prestager,
            cleanup_task=cleanup_task,
        )
    finally:
        if prestager is not None:
            prestager.close(remove_cache=False)


def _supervise_inner(root, max_rpcs, max_scans, extra_args=(), prestager=None, cleanup_task=None):
    if prestager is not None and cleanup_task is None:
        prestager.notify_extraction_complete()
    index_dir = root / "ztreamer-index"
    staging_candidate = index_dir / ZTREAMER_STAGING_DIR
    if staging_candidate.exists():
        shutil.rmtree(staging_candidate)
    fsync_mode = defer_import_fsync_mode()
    env = zakura_environment(root)
    if wallet_rpc():
        # A cookie from an earlier start is invalid; wait for Zakura's new one.
        cookie_path(root).parent.mkdir(mode=0o700, exist_ok=True)
        cookie_path(root).unlink(missing_ok=True)
        log("Starting Zakura; wallet server mode: RPC requires the cookie and is published on the host's loopback only")
    else:
        log("Starting Zakura; RPC is private at 127.0.0.1:8232")
    zakura = spawn(["zakurad", "start"], env=env)
    waiting_since = time.monotonic()
    next_progress = waiting_since
    next_log = waiting_since
    last_sync_phase = None
    zakura_at_tip = False
    first_sync_sample = None
    last_observed_blocks = None
    sync_progress_samples = 0
    sync_rate_bps = 0.0
    sealed_height = None
    early_unsealed_retry_allowed = False
    timeout = positive_int(os.environ.get("RPC_READY_TIMEOUT", "86400"), "RPC_READY_TIMEOUT")
    while True:
        if zakura.poll() is not None:
            raise StackError(f"Zakura exited during startup ({zakura.returncode})")
        try:
            info = blockchain_info()
            if wallet_rpc():
                publish_cookie()
            sample_time = time.monotonic()
            current_blocks = int(info.get("blocks", 0))
            if current_blocks > 0:
                if first_sync_sample is None or current_blocks < (last_observed_blocks or 0):
                    first_sync_sample = (sample_time, current_blocks)
                    sync_progress_samples = 0
                    sync_rate_bps = 0.0
                elif current_blocks > last_observed_blocks:
                    sync_progress_samples += 1
                    elapsed_sync = sample_time - first_sync_sample[0]
                    if elapsed_sync > 0:
                        sync_rate_bps = (current_blocks - first_sync_sample[1]) / elapsed_sync
                last_observed_blocks = current_blocks
            zakura_at_tip = near_tip(info)
            if ztreamer_ready_to_start(
                info,
                prestager,
                sync_rate_bps=sync_rate_bps,
                progress_samples=sync_progress_samples,
            ):
                if not zakura_at_tip:
                    sealed_height = prestager.target_sealed_height() if prestager is not None else None
                    if sealed_height is not None and current_blocks < sealed_height:
                        early_unsealed_retry_allowed = True
                        eta_s = (sealed_height - current_blocks) / sync_rate_bps
                        log(
                            f"Zakura height {current_blocks} advancing at {sync_rate_bps:.1f} blocks/s toward "
                            f"Ztreamer snapshot ({sealed_height}, ETA {eta_s:.0f}s); launching ztreamerd "
                            f"concurrently with Zakura catch-up (estimated tip {info.get('estimatedheight')})"
                        )
                    else:
                        log(
                            f"Zakura height {info['blocks']} covers Ztreamer snapshot "
                            f"({sealed_height}); launching ztreamerd concurrently "
                            f"with Zakura catch-up (estimated tip {info.get('estimatedheight')})"
                        )
                break
            sync_phase = "catch_up"
            sync_status = f"Zakura catch-up: height {info['blocks']}, estimated tip {info.get('estimatedheight')}"
        except (OSError, ValueError, StackError) as error:
            sync_phase = "waiting_rpc"
            sync_status = f"Waiting for Zakura RPC: {error}"
        now = time.monotonic()
        phase_changed = sync_phase != last_sync_phase
        if phase_changed or now >= next_progress:
            progress("syncing", "zakura", message=sync_status)
            next_progress = now + ZAKURA_PROGRESS_INTERVAL
        if phase_changed or now >= next_log:
            log(sync_status)
            next_log = now + ZAKURA_LOG_INTERVAL
        last_sync_phase = sync_phase
        if now - waiting_since > timeout:
            raise StackError("Zakura did not reach RPC readiness before RPC_READY_TIMEOUT")
        poll_delay = (
            ZAKURA_WARMUP_POLL_SECONDS
            if sync_phase == "waiting_rpc" and (now - waiting_since) < ZAKURA_WARMUP_WINDOW
            else ZAKURA_POLL_SECONDS
        )
        time.sleep(poll_delay)
    effective_extra = list(extra_args)
    if prestager is not None and prestager.loopback_url:
        # Keep background pre-staging active while ztreamerd imports so remaining ranges continue
        # caching ahead onto local storage once Zakura download bandwidth is free.
        effective_extra = override_replicate_from(effective_extra, prestager.loopback_url)
        log(f"Serving pre-staged Ztreamer snapshot cache via loopback ({prestager.cached_summary()})")
    index_data = index_dir / "data.mdb"
    has_existing_index = index_data.is_file() and index_data.stat().st_size > 0
    staged_index = None
    eatmydata_bin = None
    if network() == "mainnet" and not has_existing_index:
        eatmydata_bin = shutil.which("eatmydata")
        if fsync_mode == "1" and not eatmydata_bin:
            log("ZOVEREIGN_DEFER_IMPORT_FSYNC=1 requested, but eatmydata is not installed; using synchronous LMDB writes")
        elif eatmydata_bin and defer_import_fsync_enabled(
            probe_dir=index_dir,
            auto_probe_allowed=prestager is not None,
        ):
            staged_index = staging_candidate
            staged_index.mkdir(parents=True, exist_ok=True)
    args = ztreamer_command(
        root,
        max_rpcs,
        max_scans,
        effective_extra,
        index_dir=staged_index,
        index_only=staged_index is not None,
    )
    if staged_index is not None:
        args = [eatmydata_bin, *args]
        log("Staging initial Ztreamer snapshot import with deferred fsync (--index-only)")
    progress("starting", "ztreamer")
    log(f"Starting ztreamerd against the bundled {network()} Zakura RPC")
    ztreamer = spawn(args)
    log("Both processes started; Docker health becomes healthy when compact blocks can be served near the node tip")
    next_health = time.monotonic() + INITIAL_HEALTH_DELAY
    while True:
        if zakura.poll() is not None:
            raise StackError("Zakura exited; stopping the other service so Docker can restart the complete stack")
        ztreamer_rc = ztreamer.poll()
        if ztreamer_rc is not None:
            if staged_index is not None and ztreamer_rc == 0:
                stop(ztreamer)
                log("Flushing staged Ztreamer index and restarting ztreamerd with synchronous LMDB durability")
                promote_staged_ztreamer_index(index_dir, staged_index)
                staged_index = None
                early_unsealed_retry_allowed = False
                durable_args = ztreamer_command(root, max_rpcs, max_scans, effective_extra)
                progress("starting", "ztreamer")
                ztreamer = spawn(durable_args)
                next_health = time.monotonic() + INITIAL_HEALTH_DELAY
                continue
            if early_unsealed_retry_allowed and sealed_height is not None:
                current_height = 0
                try:
                    current_height = int(blockchain_info().get("blocks", 0))
                except (OSError, ValueError, StackError):
                    pass
                if current_height < sealed_height:
                    early_unsealed_retry_allowed = False
                    stop(ztreamer)
                    log(
                        f"ztreamerd exited ({ztreamer_rc}) while Zakura height {current_height} is below "
                        f"Ztreamer snapshot ({sealed_height}); waiting for Zakura catch-up before resuming import"
                    )
                    wait_for_zakura_height(zakura, sealed_height, waiting_since, timeout)
                    respawn_args = ztreamer_command(
                        root,
                        max_rpcs,
                        max_scans,
                        effective_extra,
                        index_dir=staged_index,
                        index_only=staged_index is not None,
                    )
                    if staged_index is not None:
                        respawn_args = [eatmydata_bin, *respawn_args]
                    progress("starting", "ztreamer")
                    log(f"Resuming ztreamerd once Zakura covered Ztreamer snapshot ({sealed_height})")
                    ztreamer = spawn(respawn_args)
                    next_health = time.monotonic() + INITIAL_HEALTH_DELAY
                    continue
            raise StackError("ztreamerd exited; stopping the other service so Docker can restart the complete stack")
        now = time.monotonic()
        if not zakura_at_tip and now - waiting_since > timeout:
            try:
                zakura_at_tip = near_tip(blockchain_info())
            except (OSError, ValueError, StackError):
                pass
            if not zakura_at_tip:
                raise StackError("Zakura did not reach RPC readiness before RPC_READY_TIMEOUT")
        if now >= next_health:
            if staged_index is not None:
                try:
                    if wallet_rpc():
                        publish_cookie()
                except (OSError, StackError):
                    pass
                progress("syncing", "ztreamer", message="Staging initial Ztreamer snapshot import")
                interval = STARTUP_HEALTH_INTERVAL
            else:
                try:
                    if wallet_rpc():
                        publish_cookie()
                    served = health()
                    zakura_at_tip = True
                    early_unsealed_retry_allowed = False
                    if cleanup_task is not None:
                        cleanup_task.join()
                        cleanup_task = None
                    if prestager is not None:
                        prestager.close(remove_cache=True)
                        prestager = None
                    progress("ready", compact_block_height=served)
                    interval = STEADY_HEALTH_INTERVAL
                except (OSError, ValueError, StackError) as error:
                    progress("syncing", "ztreamer", message=str(error))
                    interval = STARTUP_HEALTH_INTERVAL
            next_health = time.monotonic() + interval
        sleep_cap = 0.2 if staged_index is not None else 1.0
        time.sleep(min(sleep_cap, max(0.05, next_health - time.monotonic())))


def run():
    global VOLUME_LOCK, STATUS_ROOT
    root = Path(os.environ.get("DATA_DIR", "/data")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    check_volume(root)
    cache = root / "bootstrap"
    cache.mkdir(exist_ok=True)
    index_dir = root / "ztreamer-index"
    index_dir.mkdir(exist_ok=True)
    if wallet_rpc():
        wallet_rpc_group()
        prepare_wallet_rpc()
    if os.getuid() == 0:
        for path in (root, cache, index_dir):
            os.chown(path, 10001, 10001)
        os.setgroups([])
        os.setgid(10001)
        os.setuid(10001)
    max_rpcs, max_scans = wallet_limits()
    extra_args = ztreamer_options()
    VOLUME_LOCK = (root / ".stack.lock").open("a")
    try:
        fcntl.flock(VOLUME_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise StackError("Another stack is already using this data volume") from error
    # Close the race between two first starts selecting different networks.
    if (root / ".network.json").exists():
        check_volume(root)
    else:
        write_json(root / ".network.json", {"network": network()})
    STATUS_ROOT = root
    progress("initializing")
    chunk_bytes = positive_int(
        os.environ.get("DOWNLOAD_CHUNK_MIB", str(DEFAULT_DOWNLOAD_CHUNK_MIB)),
        "DOWNLOAD_CHUNK_MIB",
    ) * 1024 * 1024
    reserve_bytes = positive_int(os.environ.get("DISK_RESERVE_GIB", "20"), "DISK_RESERVE_GIB", minimum=0) * 1024**3
    positive_int(os.environ.get("RPC_READY_TIMEOUT", "86400"), "RPC_READY_TIMEOUT")
    sparse_reclaim_enabled()
    direct_stream_enabled()
    defer_import_fsync_enabled()
    certificate, key = os.environ.get("TLS_CERT"), os.environ.get("TLS_KEY")
    if bool(certificate) != bool(key):
        raise StackError("Set both TLS_CERT and TLS_KEY, or neither")
    if certificate and not all(Path(path).is_file() and os.access(path, os.R_OK) for path in (certificate, key)):
        raise StackError("TLS certificate and key must be readable by UID 10001")
    legacy = root / "lightwalletd"
    if legacy.exists():
        log(f"Preserving existing legacy directory {legacy}; remove it manually once ztreamer is healthy")
    prestager = create_ztreamer_prestage(root, reserve_bytes) if network() == "mainnet" else None
    cleanup_task = None
    try:
        if network() == "mainnet":
            cleanup_task = bootstrap(
                "zakura",
                root,
                os.environ.get("ZAKURA_SNAPSHOT_MANIFEST", ZAKURA_MANIFEST),
                chunk_bytes,
                reserve_bytes,
                prestager=prestager,
                async_cleanup=True,
            )
        else:
            log("Public Testnet: syncing from peers, without Mainnet snapshots")
        supervise(root, max_rpcs, max_scans, extra_args, prestager=prestager, cleanup_task=cleanup_task)
    finally:
        if cleanup_task is not None:
            cleanup_task.join(timeout=15)
        if prestager is not None:
            prestager.close(remove_cache=False)


def main():
    mode = sys.argv[1] if len(sys.argv) == 2 else ""
    if mode not in ("run", "health", "status", "address-history"):
        print("usage: stack.py run|health|status|address-history", file=sys.stderr)
        return 2
    if mode == "address-history":
        try:
            print(json.dumps(address_history()))
            return 0
        except RpcUnavailable as error:
            print(json.dumps({"ok": False, "pending": True, "error": str(error)}))
            return 1
        except (StackError, OSError, ValueError, KeyError, TypeError) as error:
            print(json.dumps({"ok": False, "error": str(error)}))
            return 1
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        if mode == "status":
            print(json.dumps(status(Path(os.environ.get("DATA_DIR", "/data")))))
        elif mode == "health":
            log(f"Healthy: compact block {health()} served through the bundled node")
        else:
            run()
        return 0
    except Shutdown:
        progress("stopped", message="Services stopped; persistent data retained")
        log("Stopping; persistent databases and completed download ranges are retained")
        return 0
    except (StackError, OSError, ValueError, tarfile.TarError) as error:
        progress("error", message=str(error))
        log(f"ERROR: {error}")
        return 1
    finally:
        # Signal both services together before waiting for their database flushes.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        with CHILDREN_LOCK:
            active_children = list(CHILDREN)
        for process in active_children:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        for process in active_children:
            stop(process)


if __name__ == "__main__":
    sys.exit(main())
