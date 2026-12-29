import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from fdu_mcp import auto_cancel as guard, library, venue


class IdleTickTest(unittest.TestCase):
    def test_idle_cli_does_not_import_browser_or_touch_the_network(self):
        script = """
import asyncio, json, os, sqlite3, sys
from datetime import datetime
from pathlib import Path
from contextlib import closing
from fdu_mcp import auto_cancel as guard, paths
root = Path(sys.argv[1])
paths.state_dir = lambda: root
paths.private_dir(root)
at = datetime(2026, 12, 29, 12, 23, tzinfo=guard.TZ)
guard.now = lambda: at
with closing(sqlite3.connect(root / guard.DB)) as db, db:
    guard.setup(db, at)
    for source in guard.SESSIONS:
        db.execute("INSERT INTO checks VALUES (?, ?, 'ok', 0, ?, 0)",
                   (source, int(at.timestamp()), int(at.timestamp()) + 180))
def unexpected(*args, **kwargs):
    raise AssertionError("unexpected network access")
guard.school = guard.renew_once = unexpected
status = asyncio.run(guard.run(True, True))
assert status == 0
assert all(row["status"] == "ok" for row in guard.diagnostics(root).values())
assert not {"fdu_mcp.browser", "fdu_mcp.parsers", "playwright", "httpx"} & set(sys.modules)
"""
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([sys.executable, "-B", "-c", script, folder], check=True,
                           cwd=Path(__file__).resolve().parents[1], timeout=15)

    @unittest.skipIf(os.name == "nt", "Unix profile ownership")
    def test_idle_profile_rejects_open_permissions_and_symlinks(self):
        from fdu_mcp import browser, paths
        from fdu_mcp.parsers import SourceError
        self.assertIs(browser.private_dir, paths.private_dir)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "profile"
            paths.private_dir(root)
            root.chmod(0o750)
            with self.assertRaises(SourceError):
                paths.private_dir(root)
            root.chmod(0o700)
            link = Path(tmp) / "alias"
            link.symlink_to(root, target_is_directory=True)
            with self.assertRaises(SourceError):
                browser.private_dir(link)


RULE = {"seat": "开馆后90分钟内签到。5、如需取消预约，需在超过预约开始时间30分钟前，具体操作：我的中心。"}
START = datetime(2026, 12, 29, 14, 0, tzinfo=guard.TZ)


def seat(**changes):
    return dict({"id": "321", "name": "012", "space": 12, "nameMerge": "阅览室",
                 "beginTime": "2026-12-29 14:00:00", "endTime": "2026-12-29 21:59:59",
                 "day": "12-29", "start": "14:00", "status": "1", "statusName": "待签到",
                 "cancel": 1, "oksign": "1", "cancelTime": "", "signInTime": None,
                 "timelist": [{"statusName": "预约"}]}, **changes)


def current(row, **changes):
    return dict({"id": row["id"], "status": row["status"], "statusName": row["statusName"],
                 "type": 1, "oksign": 1, "signIn": "0", "signOut": "0", "flag_leave": 0,
                 "space_id": str(row["space"]), "spaceName": row["name"],
                 "beginTime": row["beginTime"], "endTime": row["endTime"]}, **changes)


def targets(row, minutes=30):
    return guard.seat_targets([row], minutes, [current(row)])


def booking(**changes):
    verdict = {"allowed": True, "status": 3, "status_name": "已预约", "limit_min": None, "forced_all": False}
    periods = [{"detail_id": 600+i, "date": "2026-12-29", "start_time": f"{14+i}:00:00",
                "end_time": f"{15+i}:00:00", "can_cancel": 1, "sign_status": 0,
                "cancel_verdict": verdict.copy()} for i in range(2)]
    return dict({"id": 321, "status": 3, "is_creater": True, "status_name": "已预约", "is_group": 0,
                 "sign_status": 0, "is_cancel": 1, "is_all_cancel": 0, "cancel_verdict": verdict,
                 "appointment_time": {"has_more": 0, "period_count": 2,
                                      "groups": [{"dates": [{"periods": periods}]}]}}, **changes)


def first(row):
    return row["appointment_time"]["groups"][0]["dates"][0]["periods"][0]


class Rules(unittest.TestCase):
    def test_library_uses_cancel_rule_not_grace(self):
        minutes = guard.seat_minutes(RULE)
        self.assertEqual(minutes, 30)
        t, = targets(seat(), minutes)
        self.assertEqual(t.due, START+timedelta(minutes=28))
        self.assertFalse(t.in_window(t.due-timedelta(seconds=1)))
        self.assertTrue(t.in_window(t.due))
        self.assertTrue(t.in_window(t.deadline-timedelta(seconds=1)))
        self.assertFalse(t.in_window(t.deadline))
        for bad in ({}, {"seat": "开始前30分钟"}, {"seat": RULE["seat"]*2}, {"seat": "90分钟签到"}):
            with self.assertRaises(ValueError):
                guard.seat_minutes(bad)

    def test_seat_time_seconds_and_year_from_order(self):
        t, = targets(seat(beginTime="2026-12-29 14:00:32"))
        self.assertEqual(t.due.second, 32)
        self.assertEqual(t.start.year, 2026)

    def test_signed_seat_and_ambiguity(self):
        for data in [dict(status=3), dict(statusName="已签到"), dict(signInTime="14:01"),
                     dict(cancelTime="14:02"), dict(cancel="0"), dict(oksign=0),
                     dict(beginTime="bad"), dict(day="12-27"), dict(id=True),
                     dict(timelist=[{"statusName": "签到"}]), dict(statusName=None)]:
            with self.subTest(data=data):
                self.assertFalse(list(targets(seat(**data))))
        r = seat()
        del r["signInTime"]
        self.assertFalse(list(targets(r)))

    def test_seat_status_transition_and_home_veto(self):
        row = seat(status="9", statusName="预约成功", cancel=0)
        del row["oksign"]
        t, = targets(row)
        self.assertEqual(t.due, START + timedelta(minutes=28))
        for changes in ({"oksign": "0"}, {"signIn": "1"}, {"signOut": 1}, {"flag_leave": 1},
                        {"id": "322"}, {"type": 2}, {"status": 3}, {"statusName": "使用中"},
                        {"space_id": "13"}, {"spaceName": "013"}, {"beginTime": ""}, {"endTime": None}):
            with self.subTest(changes=changes):
                self.assertFalse(list(guard.seat_targets([row], 30, [current(row, **changes)])))
        for active in ([], [current(row), current(row)]):
            self.assertFalse(list(guard.seat_targets([row], 30, active)))

    def test_booking_receipt_includes_fresh_cancel_flag(self):
        from types import SimpleNamespace
        row = seat(status="2", statusName="预约成功", cancel=1, createTime="2026-12-29 14:00:00",
                   end="21:59", nameMerge="示例馆-阅览室")
        del row["oksign"]
        req = SimpleNamespace(day="2026-12-29", start_time="14:00", end_time="22:00", seat="012")
        area = SimpleNamespace(library="示例馆", room="阅览室")
        self.assertTrue(library.receipt_appointment([row], area, req, START).can_cancel)
        row["signInTime"] = "2026-12-29 14:00:00"
        self.assertFalse(library.receipt_appointment([row], area, req, START).can_cancel)

    def test_sport_period_limits(self):
        r = booking()
        first(r)["cancel_verdict"]["limit_min"] = "15"
        a, b = guard.venue_targets([r])
        self.assertEqual(a.due, START-timedelta(minutes=17))
        self.assertEqual(b.due, START+timedelta(minutes=58))
        self.assertFalse(a.in_window(a.deadline))
        r["cancel_verdict"]["limit_min"] = 30
        self.assertEqual([t.detail for t in guard.venue_targets([r])], [601])

    def test_sport_requires_owner_signs_and_no_forced_batch(self):
        r = booking(sign_status=1)
        r["appointment_time"]["groups"][0]["dates"][0]["periods"].pop()
        r["appointment_time"]["period_count"] = 1
        self.assertEqual([t.detail for t in guard.venue_targets([r])], [600])
        first(r)["sign_status"] = 1
        self.assertEqual(list(guard.venue_targets([r])), [])
        for data in [dict(is_creater=False), dict(is_group=1), dict(status=2), dict(sign_status=2),
                     dict(sign_status=None), dict(is_all_cancel=1), dict(is_cancel="0")]:
            with self.subTest(data=data):
                self.assertFalse(list(guard.venue_targets([booking(**data)])))
        for field, value in [("sign_status", 1), ("sign_status", None), ("can_cancel", "0"),
                             ("allowed", "0"), ("forced_all", True), ("limit_min", "bad"),
                             ("status_name", "已签到"), ("start_time", "45:30")]:
            r = booking()
            p = first(r)
            (p if field in p else p["cancel_verdict"])[field] = value
            self.assertEqual([t.detail for t in guard.venue_targets([r])], [601])

    def test_grab_exclusion_and_wake(self):
        for h, m, skip in [(6, 53, False), (6, 54, True), (7, 2, True), (7, 7, False)]:
            self.assertEqual(guard.protected(START.replace(hour=h, minute=m)), skip)
        self.assertEqual(guard.next_scan("venue", START.replace(minute=27), START.replace(minute=32)),
                         START.replace(minute=28).timestamp())
        self.assertEqual(guard.next_scan("venue", START.replace(minute=28), START.replace(minute=43)),
                         START.replace(minute=42).timestamp())
        self.assertEqual(guard.next_scan("venue", START, START.replace(minute=6)),
                         START.replace(minute=6).timestamp())
        self.assertEqual(guard.next_scan("library", START, START.replace(minute=15)),
                         START.replace(minute=5).timestamp())


class Execution(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sqlite3.connect(self.root / guard.DB)
        self.addCleanup(self.db.close)
        guard.setup(self.db, START)
        self.target, = targets(seat())
        self.at = self.target.due
        self.submit = AsyncMock(return_value=True)

    async def invoke(self, read, **kwargs):
        return await guard.process(read, self.submit, self.db, lambda: True, clock=lambda: self.at, **kwargs)

    async def test_preview_never_claims_or_writes(self):
        await guard.process(AsyncMock(return_value=[self.target]), self.submit, None,
                            lambda: True, clock=lambda: self.at)
        self.submit.assert_not_awaited()
        self.assertEqual(self.db.execute("SELECT count(*) FROM attempts").fetchone(), (0,))

    async def test_second_read_sign_change_missing_and_ambiguous(self):
        for rows in ([], [self.target]*2, list(targets(seat(name="014")))):
            await self.invoke(AsyncMock(side_effect=[[self.target], rows]))
        self.submit.assert_not_awaited()

    async def test_session_change_and_expired_recheck(self):
        await guard.process(AsyncMock(return_value=[self.target]), self.submit, self.db,
                            lambda: False, clock=lambda: self.at)
        async def slow():
            self.at += timedelta(minutes=1)
            return [self.target]
        await self.invoke(slow)
        self.submit.assert_not_awaited()

    async def test_wait_for_seconds(self):
        self.target, = targets(seat(beginTime="2026-12-29 14:00:34"))
        async def advance(seconds):
            self.assertEqual(seconds, 34)
            self.at += timedelta(seconds=seconds)
        read = AsyncMock(return_value=[self.target])
        await self.invoke(read, sleep=advance)
        self.assertEqual(read.await_count, 2)
        self.submit.assert_awaited_once_with(self.target)

    async def test_lost_reply_not_retried_across_restart(self):
        self.submit.side_effect = TimeoutError()
        read = AsyncMock(return_value=[self.target])
        self.assertEqual((await self.invoke(read))[0], "unknown")
        with sqlite3.connect(self.root / guard.DB) as second:
            await guard.process(read, self.submit, second, lambda: True, clock=lambda: self.at)
            self.assertEqual(second.execute("SELECT outcome FROM attempts").fetchone(), ("unknown",))
        second.close()
        self.submit.assert_awaited_once()

    async def test_page_two_and_incomplete_list(self):
        read = AsyncMock(side_effect=[{"data": [{"id": p}], "page": p, "total": 2} for p in (1, 2)])
        self.assertEqual(len(await guard.records(read)), 2)
        read = AsyncMock(side_effect=[{"data": [{"id": 1}], "page": p, "total": 2} for p in (1, 2)])
        with self.assertRaises(ValueError):
            await guard.records(read)

    async def test_send_one_venue_detail_never_whole_order(self):
        seen = []
        calls = []
        class Page:
            def __init__(self, kind):
                self.kind = kind

            async def evaluate(self, script, arg):
                calls.append((self.kind, "read" if isinstance(arg, str) else "write"))
                if isinstance(arg, str):
                    return [200, json.dumps({"e": "OK", "d": {"data": [booking()], "page": 1, "total": 1}})]
                seen.append(arg)
                return [200, '{"e":"OK"}']
        @asynccontextmanager
        async def lightweight(*args, **kwargs):
            yield Page("list")
            calls.append(("list", "close"))
        @asynccontextmanager
        async def web(*args, **kwargs):
            yield Page("web")
        with patch.object(venue, "lightweight", lightweight), patch.object(guard, "venue_page", web):
            async with guard.school(self.root, "venue") as (read, submit):
                await guard.process(read, submit, self.db, lambda: True, clock=lambda: START-guard.LEAD)
        self.assertEqual(calls, [("list", "read"), ("list", "close"), ("web", "read"), ("web", "write")])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], venue.APPOINTMENT_CANCEL_PATH)
        self.assertEqual(seen[0][1], {"appointment_id": "321", "appointment_detail_id": "[600]"})

    async def test_venue_no_browser_when_early_and_no_write_when_signed_on_page(self):
        @asynccontextmanager
        async def lightweight(*args, **kwargs):
            yield "list"
        @asynccontextmanager
        async def web(*args):
            yield "web"
        async def get(client, path):
            record = booking()
            if client == "web":
                first(record)["sign_status"] = 1
            return json.dumps({"e": "OK", "d": {"data": [record], "page": 1, "total": 1}})
        with patch.object(venue, "lightweight", lightweight), patch.object(guard, "venue_page", side_effect=web) as opened, \
             patch.object(venue, "page_get", side_effect=get), patch.object(venue, "cancel_details") as write:
            async with guard.school(self.root, "venue") as (read, submit):
                await guard.process(read, submit, self.db, lambda: True, clock=lambda: START-timedelta(minutes=8))
                opened.assert_not_called()
            async with guard.school(self.root, "venue") as (read, submit):
                await guard.process(read, submit, self.db, lambda: True, clock=lambda: START-guard.LEAD)
                opened.assert_called_once()
            write.assert_not_called()

    async def test_normal_writes_choose_browser_before_submission(self):
        from types import SimpleNamespace
        page = AsyncMock()
        ctx = SimpleNamespace(new_page=AsyncMock(return_value=page), request=object())
        for operation in ("book", "cancel"):
            req = SimpleNamespace(operation=operation)
            with patch.object(venue, "ready", new=AsyncMock()), patch.object(venue, "remember_session", new=AsyncMock()), \
                 patch.object(venue, "authenticated_api") as api, patch.object(venue, "operate", new=AsyncMock(
                     return_value=venue.Result(status="ok", message="ok"))) as operate:
                result = await venue.read_in_browser(ctx, self.root, req)
                api.assert_not_called()
                operate.assert_awaited_once_with(page, req)
                self.assertEqual(result.transport, "browser")

    async def test_venue_final_read_never_runs_login_itself(self):
        page = AsyncMock()
        with patch.object(venue, "drop_stale_waf", new=AsyncMock()), \
             patch.object(venue, "wait_auth", new=AsyncMock(return_value="unauth")), \
             patch.object(venue.credentials, "submit_password") as submit:
            with self.assertRaises(venue.SourceError):
                await venue.ready(page, object(), self.root, allow_login=False)
            page.goto.assert_awaited_once()
            submit.assert_not_called()

    async def test_library_consent_and_wire_fields(self):
        calls = []
        def handle(request):
            path = request.url.path
            calls.append(path)
            if path == library.CANCEL_PATH:
                self.assertEqual(json.loads(request.content), {"id": "321", "authorization": "bearerfixture"})
                return httpx.Response(200, json={"code": 1})
            if path == library.CURRENT_PATH:
                return httpx.Response(200, json={"code": 1, "data": [current(seat())]})
            data = RULE if path == library.RULES_PATH else {"data": [seat()], "current_page": 1, "total": 1}
            return httpx.Response(200, json={"code": 1, "data": data})
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch.object(library, "load_token", return_value="fixture"), \
             patch.object(library.http_session, "direct_client", return_value=client):
            async with guard.school(self.root, "library") as (read, submit):
                result = await guard.process(read, submit, self.db, lambda: True, clock=lambda: self.at)
        self.assertEqual(result[0], "cancelled")
        self.assertEqual(calls, [library.MY_SEAT_PATH, library.RULES_PATH, library.CURRENT_PATH,
                                 library.RULES_PATH, library.MY_SEAT_PATH, library.CURRENT_PATH, library.CANCEL_PATH])

    async def test_login_failure_pauses_until_session_replacement(self):
        @asynccontextmanager
        async def session(*args):
            yield AsyncMock(return_value=[]), self.submit
        with patch.object(guard, "school", side_effect=session) as mocked:
            self.assertEqual(await guard.scan(self.root, "library", self.db), "login_required")
            self.assertIsNone(await guard.scan(self.root, "library", self.db))
            mocked.assert_not_called()
            self.assertIsNone(guard.diagnostics(self.root)["library"]["next_check"])
            (self.root / guard.SESSIONS["library"]).touch()
            self.assertEqual(await guard.scan(self.root, "library", self.db), "ok")
            mocked.assert_called_once()

    async def test_failed_renewal_stays_paused_across_restart(self):
        token = self.root / guard.SESSIONS["library"]
        token.write_text("fixture")
        with self.db:
            self.db.execute("INSERT INTO checks VALUES('library',1,'login_required',NULL,0,?)",
                            (guard.stamp(token),))
        from fdu_mcp import browser, runtime
        with patch.object(browser, "state_dir", return_value=self.root), \
             patch.object(runtime, "available_mib", return_value=520), \
             patch.object(guard, "now", return_value=START), \
             patch.object(guard, "renew_read_only", new=AsyncMock(side_effect=TimeoutError())) as renew:
            self.assertEqual(await guard.renew_once(self.root, "library", self.db), "renewal_failed")
            with closing_connection(self.root) as db:
                self.assertIsNone(await guard.scan(self.root, "library", db))
                await guard.renew_once(self.root, "library", db)
            renew.assert_awaited_once()
            self.assertEqual(guard.diagnostics(self.root)["library"]["status"], "renewal_failed")

    async def test_renew_once_rechecks_after_real_session_replacement(self):
        from fdu_mcp import browser, runtime
        token = self.root / guard.SESSIONS["library"]
        token.write_text("fixture")
        with self.db:
            self.db.execute("INSERT INTO checks VALUES('library',1,'login_required',NULL,0,?)",
                            (guard.stamp(token),))
        async def renew(*unused):
            import os
            os.utime(token, (12345, 12345))
            return True
        with patch.object(browser, "state_dir", return_value=self.root), \
             patch.object(runtime, "available_mib", return_value=500), \
             patch.object(guard, "now", return_value=START), \
             patch.object(guard, "renew_read_only", side_effect=renew) as once, \
             patch.object(guard, "scan", new=AsyncMock(return_value="ok")) as scan:
            self.assertEqual(await guard.renew_once(self.root, "library", self.db), "ok")
            scan.assert_awaited_once()
            token.unlink()
            self.assertEqual(await guard.renew_once(self.root, "library", self.db), "login_required")
            once.assert_awaited_once()

    async def test_second_expiry_after_success_is_deferred_not_lost(self):
        token = self.root / guard.SESSIONS["venue"]
        token.touch()
        with self.db:
            self.db.execute("INSERT INTO checks VALUES('venue',1,'session_required',NULL,0,?)",
                            (guard.stamp(token),))
            self.db.execute("INSERT INTO renewals VALUES('venue',?)", (int(START.timestamp())-180,))
        with patch.object(guard, "now", return_value=START), patch.object(guard, "renew_read_only") as renew:
            await guard.renew_once(self.root, "venue", self.db)
            state = guard.diagnostics(self.root)["venue"]
            self.assertEqual(state["status"], "deferred")
            self.assertEqual(state["next_check"], (START+timedelta(minutes=7)).isoformat())
            self.assertIsNone(await guard.scan(self.root, "venue", self.db))
            renew.assert_not_called()

    async def test_busy_or_low_memory_never_opens_browser(self):
        from fdu_mcp import browser, runtime
        token = self.root / guard.SESSIONS["venue"]
        token.touch()
        with self.db:
            self.db.execute("INSERT INTO checks VALUES('venue',1,'session_required',NULL,0,?)",
                            (guard.stamp(token),))
        with patch.object(browser, "state_dir", return_value=self.root), \
             patch.object(runtime, "available_mib", return_value=220), \
             patch.object(guard, "renew_read_only") as renew:
            self.assertEqual(await guard.renew_once(self.root, "venue", self.db), "deferred")
            renew.assert_not_called()
            self.assertEqual(guard.diagnostics(self.root)["venue"]["status"], "deferred")


def closing_connection(root):
    from contextlib import closing
    return closing(sqlite3.connect(root / guard.DB))
