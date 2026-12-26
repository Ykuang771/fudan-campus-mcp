"""Bounded local diagnostics. Never store URLs, inputs, response bodies or exceptions."""
from collections import defaultdict
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil
from pathlib import Path
import sqlite3
from time import monotonic

from . import parsers

JOURNAL = "performance-v2.sqlite3"
MAX_EVENTS = 2000


@dataclass
class Activity:
    launches: int = 0
    browser: bool = False
    requests: int = 0
    network_ms: int = 0
    login_ms: int = 0


activity = ContextVar("mcp_activity", default=None)


@contextmanager
def measure(login=False):
    stats = activity.get()
    start = monotonic()
    try:
        yield
    finally:
        if stats is not None:
            elapsed = round((monotonic() - start) * 1000)
            if login:
                stats.login_ms += elapsed
            else:
                stats.requests += 1
                stats.network_ms += elapsed


def record(root, event):
    if not root.is_dir():
        return
    with closing(sqlite3.connect(root / JOURNAL, timeout=.1)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS calls(
            id INTEGER PRIMARY KEY, tool TEXT, at TEXT, status TEXT, ms INTEGER,
            queue INTEGER, bytes INTEGER, mode TEXT, launches INTEGER,
            requests INTEGER, network INTEGER, login INTEGER)""")
        row_id = db.execute("INSERT INTO calls VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)", event).lastrowid
        if row_id > MAX_EVENTS:
            db.execute("DELETE FROM calls WHERE id <= ?", (row_id - MAX_EVENTS,))
        if row_id % 64 == 1:
            db.execute("DELETE FROM calls WHERE at < ?", (cutoff(30),))


def cutoff(days):
    return (datetime.now(parsers.TZ) - timedelta(days=days)).isoformat(timespec="seconds")


def history(root, days=None):
    path = root / JOURNAL
    if not path.exists():
        return {}
    rows = defaultdict(list)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
        for row in db.execute("""SELECT tool,at,status,ms,queue,bytes,mode,launches,requests,network,login
                                FROM calls WHERE at>=? ORDER BY id DESC""", (cutoff(days or 30),)):
            rows[row[0]].append(row)
    result = {}
    for name, events in rows.items():
        last = events[0]
        live = [r for r in events if r[6] not in ("cache", "shared_cache", "joined", "queue")]
        success = ("ok", "empty")
        info = dict(zip(("at","status","ms","queue_ms","bytes","mode"), last[1:7]))
        info.update(calls=len(events), mean_ms=round(sum(r[3] for r in events)/len(events)),
                    errors=sum(r[2] not in (*success, "partial", "invalid_input") for r in events),
                    last_ok=next((r[1] for r in events if r[2] in success and r[6] not in
                                  ("cache","shared_cache","joined")), None))
        if days:
            timings = sorted(max(0, r[3]-r[4]) for r in live)
            hits = sum(r[6] in ("cache","shared_cache") for r in events)
            info.update(live_calls=len(live), cache_hits=hits, cache_pct=round(100*hits/len(events),1),
                        joined=sum(r[6]=="joined" for r in events),
                        partial=sum(r[2]=="partial" for r in events),
                        invalid=sum(r[2]=="invalid_input" for r in events),
                        queue_max_ms=max(r[4] for r in events), max_bytes=max(r[5] for r in events),
                        browser_launches=sum(r[7] for r in events),
                        http_calls=sum(r[6]=="http" for r in live),
                        tracked_requests=sum(r[8] for r in events),
                        tracked_network_ms=sum(r[9] for r in events),
                        tracked_login_ms=sum(r[10] for r in events),
                        last_error=next(({"status":r[2],"at":r[1]} for r in events
                                         if r[2] not in (*success,"partial","invalid_input")),None))
            if timings:
                info.update(p50_ms=timings[ceil(len(timings)*.5)-1],
                            p95_ms=timings[ceil(len(timings)*.95)-1], max_ms=timings[-1])
        result[name] = info
    return result


def cgroup_memory_kib():
    """Only report this service cgroup, never the whole host."""
    try:
        path = Path("/proc/self/cgroup").read_text().split("0::/",1)[1].splitlines()[0]
        if path.endswith(".service"):
            return int((Path("/sys/fs/cgroup") / path / "memory.current").read_text()) // 1024
    except (OSError, IndexError, ValueError):
        pass
    return None
