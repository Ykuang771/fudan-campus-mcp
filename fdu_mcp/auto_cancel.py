"""Once-per-minute scheduler for a single user's own reservations. Read-only by default."""
import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# School adapters are loaded on demand.
TZ = timezone(timedelta(hours=8))
LEAD = timedelta(minutes=2)
DB = "auto-cancel.sqlite3"
SESSIONS = {"library": "library-session.token", "venue": "venue-session.json"}
AUTH_ERRORS = {"login_required", "session_required"}
PAUSED = AUTH_ERRORS | {"renewing", "renewal_failed"}


def now():
    return datetime.now(TZ)


def protected(at):
    # Leave the booking worker alone, including its preheat and recovery margin.
    return (6, 54) <= (at.hour, at.minute) < (7, 7)


def number(x):
    if type(x) in (str, int) and re.fullmatch(r"[0-9]{1,20}", str(x)):
        return int(x)
    return None


def yes(x):
    return x is True or number(x) == 1


def no(x):
    return x is False or number(x) == 0


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d(:\d\d)?", value):
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=TZ)
    except ValueError:
        return None


@dataclass(frozen=True)
class Target:
    source: str
    order: int
    detail: int
    start: datetime
    end: datetime
    deadline: datetime
    resource: str

    @property
    def due(self):
        return self.deadline - LEAD

    def in_window(self, at):
        return not protected(at) and self.due <= at < self.deadline and at < self.end

    @property
    def key(self):
        # Never persist school IDs, identifiers of seats, names or contact information.
        return hashlib.sha256(f"{self.source}/{self.order}/{self.detail}".encode()).hexdigest()

    @property
    def fingerprint(self):
        fields = [self.key, self.start.isoformat(), self.end.isoformat(),
                  self.deadline.isoformat(), self.resource]
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def seat_minutes(rules):
    """The school's seat clause is relative to the START. The check-in grace is separate."""
    text = re.sub(r"\s+", "", rules.get("seat", "")) if isinstance(rules, dict) else ""
    found = re.findall(r"如需取消预约[，,]需在超过预约开始时间(\d{1,3})分钟前", text)
    if len(found) != 1 or not 2 <= int(found[0]) <= 180:
        raise ValueError("unrecognized seat cancellation rule")
    return int(found[0])


def unsigned_seat(row):
    # History events and signInTime veto an outdated list status.
    events = row.get("timelist")
    return (number(row.get("status")) in (1, 2, 9)
            and row.get("statusName") in {"待签到", "未签到", "已预约", "预约成功", "预约中"}
            and row.get("signInTime", "missing") in (None, "")
            and row.get("cancelTime", "missing") in (None, "")
            and isinstance(events, list)
            and all(isinstance(e, dict) and e.get("statusName") in {"预约", "预约成功"} for e in events)
            and ("oksign" not in row or yes(row["oksign"]))
            and (yes(row.get("cancel")) or
                 (number(row["status"]) == 9 and no(row.get("cancel")))))


def confirmed_seat(row, current):
    # The H5 home screen uses oksign for the cancellation button. History's
    # cancel can already be zero after status 2 -> 9 while that button is active.
    if not isinstance(current, list):
        raise ValueError("invalid current reservations")
    matching = [item for item in current if number(item.get("type")) == 1
                and number(item.get("id")) == number(row.get("id"))]
    if len(matching) != 1:
        return False
    item = matching[0]
    return (yes(item.get("oksign")) and no(item.get("signIn")) and no(item.get("signOut"))
            and no(item.get("flag_leave")) and number(item.get("status")) == number(row["status"])
            and item.get("statusName") == row["statusName"]
            and number(row.get("space")) is not None
            and number(item.get("space_id")) == number(row["space"])
            and str(item.get("spaceName")) == str(row.get("name"))
            and item.get("beginTime") == row.get("beginTime")
            and item.get("endTime") == row.get("endTime"))


def seat_targets(rows, minutes, current):
    for r in rows:
        if not unsigned_seat(r) or not confirmed_seat(r, current):
            continue
        start, end = timestamp(r.get("beginTime")), timestamp(r.get("endTime"))
        order = number(r.get("id"))
        if not order or not start or not end or start >= end or not r.get("name"):
            continue
        if (r.get("day") not in (start.strftime("%m-%d"), start.date().isoformat())
                or r.get("start") not in (start.strftime("%H:%M"), start.strftime("%H:%M:%S"))):
            continue
        deadline = start + timedelta(minutes=minutes)
        if deadline <= end:
            yield Target("library", order, 0, start, end, deadline,
                         str((r.get("space"), r.get("nameMerge"), r["name"])))


def venue_targets(rows):
    for r in rows:
        order = number(r.get("id"))
        info = r.get("appointment_time")
        if not (order and yes(r.get("is_creater")) and no(r.get("is_group"))
                and number(r.get("status")) == 3 and r.get("status_name") == "已预约"
                # Orders use 1 for awaiting check-in and 2 for checked in.
                # Periods have a separate 0/1 flag, checked below.
                and number(r.get("sign_status")) in (0, 1) and yes(r.get("is_cancel"))
                and isinstance(info, dict) and no(info.get("has_more"))):
            continue
        periods = [(day, p) for group in info["groups"] for day in group["dates"]
                   for p in day["periods"]]
        if len(periods) != number(info.get("period_count")):
            continue
        if len(periods) != 1 and not no(r.get("is_all_cancel")):
            continue
        parent = r.get("cancel_verdict")
        if (not isinstance(parent, dict) or not yes(parent.get("allowed"))
                or parent.get("status_name") != "已预约" or number(parent.get("status")) != 3):
            continue
        for day, p in periods:
            v = p.get("cancel_verdict")
            detail = number(p.get("detail_id"))
            if not (detail and no(p.get("sign_status")) and yes(p.get("can_cancel"))
                    and isinstance(v, dict) and yes(v.get("allowed"))
                    and number(v.get("status")) == 3 and v.get("status_name") == "已预约"):
                continue
            if len(periods) != 1 and any(not no(x.get("forced_all")) for x in (v, parent)):
                continue
            date = p.get("date") or day.get("date")
            if day.get("date") and day["date"] != date:
                continue
            start = timestamp(f"{date} {p.get('start_time')}")
            end = timestamp(f"{date} {p.get('end_time')}")
            limits = {number(x["limit_min"]) for x in (v, parent) if x.get("limit_min") is not None}
            if not start or not end or start >= end or None in limits or len(limits) > 1:
                continue
            # Official guide: withdraw before the start unless the order gives an earlier limit.
            if "limit_min" not in v:
                continue
            lead = next(iter(limits), 0)
            if lead <= 1440:
                yield Target("venue", order, detail, start, end, start - timedelta(minutes=lead),
                             str(p.get("resource_id")))


async def records(fetch):
    rows = []
    seen = set()
    for page in range(1, 11):
        data = await fetch(page)
        items = data["data"]
        total = number(data["total"])
        if (not isinstance(items, list) or total is None
                or number(data.get("current_page", data.get("page"))) != page):
            raise ValueError("invalid reservation page")
        for row in items:
            ident = number(row["id"])
            if not ident or ident in seen:
                raise ValueError("ambiguous order list")
            seen.add(ident)
        rows.extend(items)
        if len(rows) == total:
            return rows
        if not items or len(rows) > total:
            break
    raise ValueError("incomplete reservation list")


@asynccontextmanager
async def venue_page(root):
    """Final check and submission must share a live page. Renewal stays in renew_once."""
    from . import browser, runtime, venue
    with browser.profile_lock() as locked:
        if locked != root or (runtime.available_mib() or 0) < 450:
            raise browser.ProfileBusy()
        async with browser.browser(root, user_agent=venue.CHROME_UA, extra_args=venue.WAF_ARGS) as ctx:
            page = await ctx.new_page()
            try:
                await venue.ready(page, ctx, root, allow_login=False)
                yield page
            finally:
                await page.close()


@asynccontextmanager
async def school(root, source, *, web_only=False):
    if source == "library":
        from . import library
        token = library.load_token(root)
        if not token:
            raise library.login_required()
        async with library.http_session.direct_client(timeout=6) as client:
            minutes = None

            async def seats():
                nonlocal minutes
                # Avoid a second round trip after the final sign-in check.
                if minutes is not None:
                    minutes = seat_minutes(await library.read_api(client, token, library.RULES_PATH, {}))
                rows = await records(lambda page: library.read_api(
                    client, token, library.MY_SEAT_PATH, {"page": page, "limit": 100}))
                if not any(unsigned_seat(r) for r in rows):
                    return []
                if minutes is None:
                    minutes = seat_minutes(await library.read_api(client, token, library.RULES_PATH, {}))
                current = await library.read_api(client, token, library.CURRENT_PATH, {})
                return list(seat_targets(rows, minutes, current))

            async def release(t):
                return await library.cancel_seat(client, token, str(t.order))

            yield seats, release
    else:
        from . import venue
        async with AsyncExitStack() as stack:
            page = None
            # An independent fallback must not depend on the lightweight session.
            discovered = web_only

            async def read_from(client):
                async def fetch(n):
                    return venue.envelope(await venue.page_get(
                        client, f"{venue.APPOINTMENT_PATH}?p={n}&pageSize=50&type=0"))
                return list(venue_targets(await records(fetch)))

            async def appointments():
                nonlocal page, discovered
                if not discovered:
                    async with venue.lightweight(root, monitor=True) as client:
                        if client is None:
                            raise venue.login_required()
                        rows = await read_from(client)
                    discovered = True
                    return rows
                # Both fallback reads and the write share a fresh authenticated page.
                if page is None:
                    page = await stack.enter_async_context(venue_page(root))
                return await read_from(page)

            async def withdraw(t):
                if page is None:
                    raise RuntimeError("missing final venue check")
                target = venue.Appointment(id=str(t.order), periods=[
                    venue.Period(detail_id=t.detail, date=t.start.date().isoformat(),
                                 label=f"{t.start:%H:%M}-{t.end:%H:%M}", can_cancel=True)])
                result = await venue.cancel_details(page, target, [t.detail])
                if result.cancelled is None:
                    raise RuntimeError("unknown outcome")
                return result.cancelled

            yield appointments, withdraw


def setup(db, at):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS attempts(
            key TEXT PRIMARY KEY, source TEXT, sent INTEGER, outcome TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS checks(
            source TEXT PRIMARY KEY, checked INTEGER, state TEXT, pending INTEGER, next INTEGER, stamp INTEGER)""")
        db.execute("CREATE TABLE IF NOT EXISTS renewals(source TEXT PRIMARY KEY, started INTEGER)")
        db.execute("""CREATE TABLE IF NOT EXISTS fallbacks(
            key TEXT PRIMARY KEY, source TEXT NOT NULL, fingerprint TEXT NOT NULL,
            deadline INTEGER NOT NULL, sent INTEGER, outcome TEXT, prior TEXT)""")
        cutoff = int(at.timestamp()) - 7*86400
        db.execute("DELETE FROM attempts WHERE sent < ?", (cutoff,))
        db.execute("DELETE FROM fallbacks WHERE deadline < ?", (cutoff,))


def arm(db, pending, at):
    # Persist eligibility before the primary read/write can fail. Never adopt old
    # attempts on upgrade or silently retarget a changed reservation.
    with db:
        for t in pending:
            if (t.deadline <= at + timedelta(minutes=1) or t.due > at + timedelta(minutes=16)
                    or (t.source == "venue" and not number(t.resource))):
                continue
            db.execute("""INSERT OR IGNORE INTO fallbacks(key,source,fingerprint,deadline)
                          SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM attempts WHERE key=?)""",
                       (t.key, t.source, t.fingerprint, int(t.deadline.timestamp()), t.key))


def diagnostics(root):
    path = root / DB
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.1)) as db:
        out = {}
        has_fallback = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fallbacks'").fetchone()
        for src, checked, state, pending, next_at in db.execute(
                "SELECT source, checked, state, pending, next FROM checks"):
            last = db.execute("SELECT sent, outcome FROM attempts WHERE source=? ORDER BY sent DESC LIMIT 1",
                              (src,)).fetchone()
            out[src] = {"status": state, "checked": datetime.fromtimestamp(checked, TZ).isoformat(),
                        "eligible_at_scan": pending, "next_check": None if state in PAUSED else
                        datetime.fromtimestamp(next_at, TZ).isoformat()}
            if last:
                out[src].update(last_attempt=datetime.fromtimestamp(last[0], TZ).isoformat(), outcome=last[1])
            if has_fallback:
                row = db.execute("""SELECT deadline, sent, outcome, prior FROM fallbacks
                                    WHERE source=? AND outcome IS NOT NULL ORDER BY deadline DESC LIMIT 1""",
                                 (src,)).fetchone()
                if row:
                    out[src]["last_fallback"] = {
                        "deadline": datetime.fromtimestamp(row[0], TZ).isoformat(),
                        "claimed_at": datetime.fromtimestamp(row[1], TZ).isoformat() if row[1] else None,
                        "outcome": row[2], "primary_outcome": row[3]}
        return out


def claim(db, target, at):
    # Durable before dispatch, including on SIGKILL, network timeouts and restarts.
    with db:
        return db.execute("INSERT OR IGNORE INTO attempts VALUES(?,?,?,'unknown')",
                          (target.key, target.source, int(at.timestamp()))).rowcount == 1


async def process(read, submit, db, unchanged, *, clock=now, sleep=asyncio.sleep):
    candidates = sorted(await read(), key=lambda t: t.due)
    current = clock()
    pending = [t for t in candidates if t.deadline > current]
    if len({t.key for t in pending}) != len(pending):
        raise ValueError("repeated cancellation target")
    wake = current + timedelta(minutes=15)
    if db is None:
        return "preview", len(pending), wake
    if unchanged() and not protected(current):
        arm(db, pending, current)
    status = "ok"
    for target in pending:
        if db.execute("SELECT 1 FROM attempts WHERE key=?", (target.key,)).fetchone():
            continue
        if target.due >= current.replace(second=0, microsecond=0) + timedelta(minutes=1):
            wake = min(wake, target.due)
            continue
        delay = (target.due - clock()).total_seconds()
        if delay > 0:
            await sleep(delay)
        if not target.in_window(clock()) or not unchanged():
            continue
        # Last operation before claiming must be an independent school read.
        refreshed = [t for t in await read() if t.key == target.key]
        if refreshed != [target]:
            status = "changed"
            wake = min(wake, clock()+timedelta(minutes=1))
            continue
        at = clock()
        if not unchanged() or not target.in_window(at) or not claim(db, target, at):
            continue
        if not unchanged() or not target.in_window(clock()):
            outcome = "skipped"
        else:
            try:
                async with asyncio.timeout(10):
                    outcome = "cancelled" if await submit(target) else "rejected"
            except Exception:
                # No inline retry. Only a separately armed, reverified fallback can write.
                return "unknown", len(pending), wake
        with db:
            db.execute("UPDATE attempts SET outcome=? WHERE key=?", (outcome, target.key))
        status = outcome
    return status, len(pending), wake


def next_scan(source, at, wake):
    # Give a cold venue session one minute of headroom before the two-minute target.
    if source == "venue":
        advance = 1 if at.minute % 15 == 12 else (11-at.minute) % 15 + 1
        wake = min(wake, at+timedelta(minutes=advance))
    else:
        wake = min(wake, at+timedelta(minutes=5))
    return int(wake.timestamp()) // 60 * 60


def stamp(path):
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return 0


async def scan(root, source, db):
    at = now()
    path = root / SESSIONS[source]
    version = stamp(path)
    if db is not None:
        row = db.execute("SELECT state,next,stamp FROM checks WHERE source=?", (source,)).fetchone()
        if row and row[2] == version and (row[0] in PAUSED or at.timestamp() < row[1]):
            return
    pending = None
    wake = at+timedelta(minutes=1)
    try:
        if not version:
            state = "login_required"
        else:
            async with asyncio.timeout(90):
                async with school(root, source) as (read, submit):
                    state, pending, wake = await process(read, submit, db, lambda: stamp(path) == version)
    except Exception as exc:
        from .parsers import SourceError
        state = exc.status if isinstance(exc, SourceError) else "request_failed"
        if isinstance(exc, (ValueError, KeyError, TypeError, AttributeError)):
            state = "structure_changed"
        if getattr(exc, "status_code", None) in (403, 412):
            state = "session_required"
        if state == "structure_changed" or type(exc).__name__ == "RateLimited":
            wake = at+timedelta(minutes=15)
        elif db is not None and row and row[0] == "request_failed":
            wake = at+timedelta(minutes=5)
    print(json.dumps({"source": source, "state": state, "eligible": pending}), flush=True)
    if db is not None:
        # Timer ticks are minute-aligned. Rounding up a transient read error by
        # a few seconds would miss the final minute of the cancellation window.
        next_at = next_scan(source, at, wake) if pending is not None else int(wake.timestamp()) // 60 * 60
        with db:
            db.execute("INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?,?)",
                       (source, int(now().timestamp()), state, pending, next_at, version))
    return state


async def renew_read_only(root, source):
    """One foreground-style query. No booking parameters, no credential handling here."""
    from . import browser, library, live, venue
    day = now().date().isoformat()
    if source == "library":
        async with browser.browser(root) as context:
            result = await library.read_in_browser(context, root, live.LibraryQuery(
                source="library", day=day, limit=1))
    else:
        async with browser.browser(root, user_agent=venue.CHROME_UA, extra_args=venue.WAF_ARGS) as context:
            result = await venue.read_in_browser(context, root, live.VenueQuery(
                source="venue", day=day, operation="bookings", size=1))
    return result.status in {"ok", "empty"}


async def renew_once(root, source, db):
    from . import browser, runtime
    path = root / SESSIONS[source]
    version = stamp(path)
    if not version:
        return "login_required"  # A cleared session is never permission to sign back in.
    at = now()
    previous = db.execute("SELECT started FROM renewals WHERE source=?", (source,)).fetchone()
    interval = 600 if source == "venue" else 1800
    if previous and at.timestamp()-previous[0] < interval:
        # This is a NEW expiry after a successful check. A failed renewal has a
        # durable paused state and cannot reach this branch through scan().
        with db:
            db.execute("""UPDATE checks SET state='deferred', next=? WHERE source=? AND stamp=?
                          AND state IN ('login_required','session_required')""",
                       (previous[0]+interval, source, version))
        return "session_required"
    try:
        with browser.profile_lock() as locked:
            if locked != root or stamp(path) != version:
                return "changed"
            if (protected(at) or protected(at+timedelta(minutes=3))
                    or (runtime.available_mib() or 0) < 450):
                raise browser.ProfileBusy()
            with db:
                # Only one process may consume a failure. A crash leaves this paused.
                if not db.execute("""UPDATE checks SET state='renewing' WHERE source=? AND stamp=?
                                  AND state IN ('login_required','session_required')""",
                                  (source, version)).rowcount:
                    return "changed"
                db.execute("INSERT OR REPLACE INTO renewals VALUES(?,?)", (source, int(at.timestamp())))
            ok = False
            try:
                async with asyncio.timeout(75):
                    ok = await renew_read_only(root, source)
            except Exception:
                pass
            ok = ok and stamp(path) not in (0, version)
            with db:
                db.execute("UPDATE checks SET state=?, stamp=?, next=0 WHERE source=?",
                           ("refreshed" if ok else "renewal_failed", stamp(path), source))
    except browser.ProfileBusy:
        # No browser or authentication was started. Defer until the next tick.
        with db:
            db.execute("UPDATE checks SET state='deferred' WHERE source=? AND stamp=? AND state IN "
                       "('login_required','session_required')", (source, version))
        return "deferred"
    if not ok:
        return "renewal_failed"
    return await scan(root, source, db)


async def run(apply, renew=False):
    from . import browser
    root = browser.state_dir()
    if protected(now()):
        print("grab_window")
        return 0
    async def check(db):
        results = await asyncio.gather(*(scan(root, name, db) for name in SESSIONS))
        if db is not None and renew:
            for index, name in enumerate(SESSIONS):
                if results[index] in AUTH_ERRORS:
                    results[index] = await renew_once(root, name, db)
                    print(json.dumps({"source": name, "after_refresh": results[index]}), flush=True)
        return int(any(s not in {None, "ok", "preview", "cancelled", "changed"} for s in results))

    if not apply:
        return await check(None)
    os.umask(0o077)
    browser.private_dir(root)
    with closing(sqlite3.connect(root / DB, timeout=1)) as db:
        setup(db, now())
        return await check(db)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Enable actual scheduled cancellation")
    parser.add_argument("--renew", action="store_true", help="Allow one normal MCP sign-in per expired session")
    args = parser.parse_args()
    if args.renew and not args.apply:
        parser.error("--renew requires --apply")
    return asyncio.run(run(args.apply, args.renew))


if __name__ == "__main__":
    raise SystemExit(main())
