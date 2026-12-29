"""Independent last-minute check. Only previously armed reservations may be submitted."""
import argparse
import asyncio
from contextlib import closing
from dataclasses import dataclass
import json
import os
import sqlite3

from . import auto_cancel as ac
from .paths import state_dir

WINDOW = 60
QUIET = 15  # Longer than the primary's ten-second submission timeout.
MARGIN = 3


@dataclass(frozen=True)
class Job:
    key: str
    source: str
    fingerprint: str
    deadline: int

    def within(self, at):
        return (not ac.protected(at)
                and self.deadline - WINDOW <= at.timestamp() < self.deadline - MARGIN)


def due(db, at):
    # Check only the local ledger on idle ticks. Older installations have no queue.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fallbacks'").fetchone():
        return []
    tick = int(at.timestamp()) // 60 * 60
    return [Job(*row) for row in db.execute("""
        SELECT f.key,f.source,f.fingerprint,f.deadline FROM fallbacks f
        LEFT JOIN attempts a ON a.key=f.key
        WHERE f.outcome IS NULL AND f.deadline>? AND f.deadline<?
          AND (a.key IS NULL OR (a.outcome IN ('unknown','rejected','skipped') AND a.sent<f.deadline-?))
        ORDER BY f.deadline""", (at.timestamp()+MARGIN, tick+60+WINDOW, WINDOW))]


def ready_at(db, job):
    row = db.execute("""SELECT f.outcome,a.sent,a.outcome,c.state FROM fallbacks f
                        LEFT JOIN attempts a ON a.key=f.key
                        LEFT JOIN checks c ON c.source=f.source
                        WHERE f.key=? AND f.fingerprint=? AND f.deadline=? AND f.source=?""",
                     (job.key, job.fingerprint, job.deadline, job.source)).fetchone()
    if not row or row[0] is not None or row[3] in ac.PAUSED:
        return None
    start = job.deadline - WINDOW
    if row[1] is None:
        return start
    if row[1] >= start or row[2] not in {"unknown", "rejected", "skipped"}:
        return None
    return max(start, row[1] + QUIET)


def claim(db, job, clock):
    # One transaction fences both the main worker and other fallback processes.
    # Never hold a database lock during school requests.
    with db:
        db.execute("BEGIN IMMEDIATE")
        earliest = ready_at(db, job)
        at = clock()
        if earliest is None or at.timestamp() < earliest or not job.within(at):
            return False
        sent = int(at.timestamp())
        db.execute("""UPDATE fallbacks SET sent=?, outcome='unknown',
                      prior=(SELECT outcome FROM attempts WHERE key=?) WHERE key=?""",
                   (sent, job.key, job.key))
        # Primary may have failed before it could submit anything.
        db.execute("INSERT OR IGNORE INTO attempts VALUES(?,?,?,'unknown')", (job.key, job.source, sent))
        return True


def finish(db, job, result, *, claimed=False):
    with db:
        if claimed:
            db.execute("UPDATE fallbacks SET outcome=? WHERE key=?", (result, job.key))
            # Keep original attempt time. Do not overwrite a late positive receipt.
            db.execute("UPDATE attempts SET outcome=? WHERE key=? AND outcome!='cancelled'", (result, job.key))
        else:
            db.execute("UPDATE fallbacks SET outcome=? WHERE key=? AND outcome IS NULL", (result, job.key))
    return result


async def verify(root, db, job, clock):
    path = root / ac.SESSIONS[job.source]
    version = ac.stamp(path)
    if not version:
        return finish(db, job, "unverified")
    async with ac.school(root, job.source, web_only=True) as (read, submit):
        for _ in range(2):
            if not job.within(clock()) or ac.stamp(path) != version:
                return finish(db, job, "unverified")
            matches = [t for t in await read() if t.key == job.key]
            if len(matches) != 1 or matches[0].fingerprint != job.fingerprint:
                return finish(db, job, "not_eligible")
        target = matches[0]
        if ac.stamp(path) != version or not target.in_window(clock()):
            return finish(db, job, "unverified")
        if not claim(db, job, clock):
            return "skipped"
        if ac.stamp(path) != version or not job.within(clock()):
            return finish(db, job, "skipped", claimed=True)
        try:
            async with asyncio.timeout(min(10, job.deadline - clock().timestamp())):
                result = "cancelled" if await submit(target) else "rejected"
        except Exception:
            result = "unknown"
        return finish(db, job, result, claimed=True)


async def handle(root, db, job, *, clock=ac.now, sleep=asyncio.sleep):
    while True:
        earliest = ready_at(db, job)
        if earliest is None:
            return "skipped"
        delay = earliest - clock().timestamp()
        if delay <= 0:
            break
        await sleep(delay)
    if not job.within(clock()):
        return "skipped"
    try:
        async with asyncio.timeout(job.deadline - clock().timestamp()):
            return await verify(root, db, job, clock)
    except Exception:
        # Browser teardown can fail after the server replied. Preserve any receipt.
        row = db.execute("SELECT outcome FROM fallbacks WHERE key=?", (job.key,)).fetchone()
        if row and row[0] is not None:
            return row[0]
        return finish(db, job, "unverified")


async def run(root, apply):
    at = ac.now()
    path = root / ac.DB
    if ac.protected(at) or not path.is_file():
        return 0
    mode = "rw" if apply else "ro"
    with closing(sqlite3.connect(path.as_uri()+"?mode="+mode, uri=True, timeout=1)) as db:
        jobs = due(db, at)
        if not apply:
            print(json.dumps({"fallback_due": len(jobs)}))
            return 0
        if not jobs:
            return 0

        async def check(source):
            failed = False
            for job in jobs:
                if job.source == source:
                    result = await handle(root, db, job, clock=ac.now)
                    print(json.dumps({"source": source, "fallback": result}), flush=True)
                    failed |= result in {"rejected", "unknown", "unverified"}
            return failed

        # Serialize venue pages and keep slow venue loads off the seat check.
        return int(any(await asyncio.gather(*(check(source) for source in ac.SESSIONS))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Enable verified last-minute cancellation")
    args = parser.parse_args()
    os.umask(0o077)
    return asyncio.run(run(state_dir(), args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
