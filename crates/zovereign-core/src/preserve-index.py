"""Run inside the stopped installation's image with only its named data volume mounted."""
import fcntl
import json
import os
from pathlib import Path
import tempfile

root = Path("/data")
index = root / "ztreamer-index"
# The supervisor owns this same lock while either database is live.
with os.fdopen(os.open(root / ".stack.lock", os.O_RDWR | os.O_NOFOLLOW), "r+") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("Index repair: Another node is using this volume. Stop it before repairing the index.")
    if index.is_symlink() or not index.is_dir() or not any(index.iterdir()):
        raise SystemExit("Index repair: No populated Ztreamer index directory to preserve.")
    backup = Path(tempfile.mkdtemp(prefix="ztreamer-index-backup-", dir=root))
    try:
        # The empty, unique destination belongs to this invocation. Rename within /data
        # so a pre-existing index can retain its own owner and permissions.
        saved = index.replace(backup)
    except OSError:
        backup.rmdir()
        raise
    print(json.dumps({"preserved_index": str(saved), "next": "Run 'zovereign start' to rebuild the wallet index, then 'zovereign status --watch'."}))
