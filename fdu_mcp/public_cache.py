"""Short-lived public notices only. Never store request arguments."""
import asyncio
from contextlib import asynccontextmanager, closing
import hashlib
import json
import os
import sqlite3
from time import time

NAMES = {"fudan_jw_notices", "fudan_school_notices"}
DATABASE = "public-notices-v1.sqlite3"
MAX_BYTES = 32768
MAX_KEYS = 24


def exchange(root, key, text=None, ttl=0, *, invalidate=False):
    name, args = key
    if name not in NAMES or not root.is_dir():
        return
    path = root / DATABASE
    digest = hashlib.sha256((name + args).encode()).hexdigest()
    now = time()
    if invalidate:
        if path.is_file():
            with closing(sqlite3.connect(path, timeout=.05)) as db, db:
                db.execute("DELETE FROM cache WHERE digest=?", (digest,))
        return
    if text is None:
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.05)) as db:
                row = db.execute("SELECT body FROM cache WHERE digest=? AND expires>? AND expires<=?",
                                 (digest, now, now+ttl)).fetchone()
                if row:
                    data = json.loads(row[0])
                    if isinstance(data, dict) and data.get("status")=="ok" and data.get("fetched_at"):
                        return row[0], data
        return
    if len(text.encode()) > MAX_BYTES:
        return
    with closing(sqlite3.connect(path, timeout=.05)) as db, db:
        db.execute("PRAGMA max_page_count=384")
        db.execute("CREATE TABLE IF NOT EXISTS cache(digest TEXT PRIMARY KEY, expires REAL, body TEXT)")
        db.execute("DELETE FROM cache WHERE expires<=?", (now,))
        db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)",(digest, now+ttl, text))
        db.execute("DELETE FROM cache WHERE rowid IN (SELECT rowid FROM cache ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
                   (MAX_KEYS,))


@asynccontextmanager
async def notice_slot(root):
    """Bound public network work across Linux stdio processes. No daemon or polling at idle."""
    if os.name != "posix" or not root.is_dir():
        yield
        return
    import fcntl
    guard = None
    try:
        while guard is None:
            for index in range(2):
                try:
                    candidate = (root / f"notice-{index}.lock").open("a+b")
                except OSError:
                    yield
                    return
                try:
                    fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    candidate.close()
                except OSError:
                    candidate.close()
                    yield
                    return
                else:
                    guard = candidate
                    break
            if guard is None:
                await asyncio.sleep(.1)
        yield
    finally:
        if guard is not None:
            guard.close()
