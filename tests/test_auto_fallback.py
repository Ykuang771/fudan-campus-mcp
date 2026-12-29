import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from fdu_mcp import auto_cancel as ac, auto_fallback as fb, library, venue
from test_auto_cancel import RULE, START, booking, current, first, seat, targets


def court():
    row = booking(sign_status=1)
    first(row)["resource_id"] = 88
    return row


class LastMinute(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sqlite3.connect(self.root / ac.DB)
        self.addCleanup(self.db.close)
        ac.setup(self.db, START)
        self.t, = targets(seat())
        self.at = self.t.deadline - timedelta(seconds=58)
        self.read = AsyncMock(return_value=[self.t])
        self.write = AsyncMock(return_value=True)
        for path in ac.SESSIONS.values():
            (self.root / path).touch()

    def prepare(self, t=None, primary="unknown", offset=100):
        t = t or self.t
        ac.arm(self.db, [t], t.due)
        if primary is not None:
            with self.db:
                self.db.execute("INSERT INTO attempts VALUES(?,?,?,?)",
                                (t.key, t.source, int(t.deadline.timestamp()) - offset, primary))
        self.at = t.deadline - timedelta(seconds=58)
        return fb.Job(t.key, t.source, t.fingerprint, int(t.deadline.timestamp()))

    @asynccontextmanager
    async def school(self, root, source, *, web_only):
        self.assertTrue(web_only)
        yield self.read, self.write

    async def handle(self, job, db=None, **kwargs):
        with patch.object(ac, "school", self.school):
            return await fb.handle(self.root, db or self.db, job, clock=lambda: self.at, **kwargs)

    async def test_success_never_queries_school_even_on_stale_list(self):
        job = self.prepare(primary="cancelled")
        self.assertEqual(fb.due(self.db, self.at), [])
        self.assertEqual(await self.handle(job), "skipped")
        self.read.assert_not_awaited()
        self.write.assert_not_awaited()

    async def test_failed_primary_then_verified_single_fallback_after_restart(self):
        send = AsyncMock(side_effect=TimeoutError)
        result = await ac.process(self.read, send, self.db, lambda: True, clock=lambda: self.t.due)
        self.assertEqual(result[0], "unknown")
        send.assert_awaited_once()
        self.assertEqual(fb.due(self.db, self.t.due), [])
        with closing(sqlite3.connect(self.root / ac.DB)) as other:
            job, = fb.due(other, self.at)
            self.read.reset_mock()
            self.assertEqual(await self.handle(job, other), "cancelled")
            self.assertEqual(self.read.await_count, 2)
        self.assertEqual(await self.handle(job), "skipped")
        self.assertEqual(fb.due(self.db, self.at), [])
        await ac.process(self.read, self.write, self.db, lambda: True, clock=lambda: self.at)
        self.write.assert_awaited_once_with(self.t)
        self.assertEqual(self.db.execute("SELECT outcome FROM attempts").fetchone(), ("cancelled",))

    async def test_primary_read_failure_before_claim_still_covered(self):
        read = AsyncMock(side_effect=[[self.t], TimeoutError()])
        with self.assertRaises(TimeoutError):
            await ac.process(read, self.write, self.db, lambda: True, clock=lambda: self.t.due)
        job, = fb.due(self.db, self.at)
        self.assertEqual(await self.handle(job), "cancelled")
        self.assertFalse(ac.claim(self.db, self.t, self.at))
        self.write.assert_awaited_once_with(self.t)

    async def test_lost_fallback_response_never_creates_third_write(self):
        job = self.prepare(primary="rejected")
        self.write.side_effect = TimeoutError
        self.assertEqual(await self.handle(job), "unknown")
        with closing(sqlite3.connect(self.root / ac.DB)) as other:
            ac.setup(other, self.at)
            self.assertEqual(fb.due(other, self.at), [])
            self.assertEqual(await self.handle(job, other), "skipped")
        self.write.assert_awaited_once()

    async def test_rejection_consumes_last_opportunity(self):
        job = self.prepare()
        self.write.return_value = False
        self.assertEqual(await self.handle(job), "rejected")
        self.assertEqual(await self.handle(job), "skipped")
        self.write.assert_awaited_once()

    async def test_ledger_claim_survives_interrupted_fallback(self):
        job = self.prepare()
        self.assertTrue(fb.claim(self.db, job, lambda: self.at))
        with closing(sqlite3.connect(self.root / ac.DB)) as other:
            self.assertFalse(fb.claim(other, job, lambda: self.at))
            self.assertEqual(fb.due(other, self.at), [])
        self.assertEqual(self.db.execute("SELECT outcome FROM fallbacks").fetchone(), ("unknown",))

    async def test_competing_workers_only_one_write(self):
        job = self.prepare()
        gate = asyncio.Event()
        async def read():
            if self.read.await_count >= 2:
                gate.set()
            await gate.wait()
            return [self.t]
        self.read.side_effect = read
        with closing(sqlite3.connect(self.root / ac.DB)) as other:
            result = await asyncio.wait_for(asyncio.gather(self.handle(job), self.handle(job, other)), 2)
        self.assertCountEqual(result, ["cancelled", "skipped"])
        self.write.assert_awaited_once()

    async def test_primary_wins_between_checks_or_still_in_flight(self):
        job = self.prepare(primary=None)
        async def read():
            if self.read.await_count == 2:
                self.assertTrue(ac.claim(self.db, self.t, self.at))
            return [self.t]
        self.read.side_effect = read
        self.assertEqual(await self.handle(job), "skipped")
        self.assertEqual(fb.due(self.db, self.at), [])
        self.write.assert_not_awaited()

    async def test_late_receipt_during_quiet_period(self):
        job = self.prepare(offset=64)
        async def advance(seconds):
            self.assertEqual(seconds, 9)
            self.at += timedelta(seconds=seconds)
            with self.db:
                self.db.execute("UPDATE attempts SET outcome='cancelled'")
        self.assertEqual(await self.handle(job, sleep=advance), "skipped")
        self.read.assert_not_awaited()

    async def test_same_minute_waits_until_second_and_not_before(self):
        t, = targets(seat(beginTime="2026-12-29 14:00:37"))
        job = self.prepare(t)
        self.at = t.deadline - timedelta(seconds=95)
        self.read.return_value = [t]
        self.assertEqual(fb.due(self.db, self.at), [job])
        async def advance(seconds):
            self.assertEqual(seconds, 35)
            self.at += timedelta(seconds=seconds)
        await self.handle(job, sleep=advance)
        self.write.assert_awaited_once_with(t)

    async def test_expired_after_second_read(self):
        job = self.prepare()
        async def read():
            if self.read.await_count == 2:
                self.at = self.t.deadline
            return [self.t]
        self.read.side_effect = read
        await self.handle(job)
        self.write.assert_not_awaited()

    async def test_signed_gone_ambiguous_moved_or_new_deadline_blocks(self):
        job = self.prepare()
        for matches in ([], [self.t, self.t], [replace(self.t, resource="other")],
                        [replace(self.t, start=self.t.start+timedelta(seconds=1))],
                        [replace(self.t, deadline=self.t.deadline+timedelta(minutes=1))],
                        [replace(self.t, order=1)], [replace(self.t, detail=1)]):
            with self.db:
                self.db.execute("UPDATE fallbacks SET outcome=NULL")
            self.read.side_effect = [[self.t], matches]
            self.assertEqual(await self.handle(job), "not_eligible")
        self.write.assert_not_awaited()

    async def test_no_retry_on_stale_auth_or_changed_session(self):
        job = self.prepare()
        with self.db:
            self.db.execute("INSERT INTO checks VALUES('library',1,'renewal_failed',NULL,0,0)")
        self.assertEqual(await self.handle(job), "skipped")
        self.read.assert_not_awaited()
        with self.db:
            self.db.execute("DELETE FROM checks")
        async def read():
            (self.root / ac.SESSIONS["library"]).unlink()
            return [self.t]
        self.read.side_effect = read
        self.assertEqual(await self.handle(job), "unverified")
        self.write.assert_not_awaited()

    async def test_unknown_reads_do_not_submit_or_claim_success(self):
        job = self.prepare()
        self.read.side_effect = [[self.t], TimeoutError()]
        self.assertEqual(await self.handle(job), "unverified")
        self.write.assert_not_awaited()
        self.assertEqual(self.db.execute("SELECT sent, outcome FROM fallbacks").fetchone(), (None, "unverified"))

    async def test_guard_window_and_protected_times(self):
        job = self.prepare()
        for remaining in (61, 3, 0, -1):
            self.assertFalse(job.within(self.t.deadline - timedelta(seconds=remaining)))
        self.assertTrue(job.within(self.t.deadline - timedelta(seconds=60)))
        with patch.object(ac, "now", return_value=START.replace(hour=7)), patch.object(fb, "due") as due:
            self.assertEqual(await fb.run(self.root, True), 0)
            due.assert_not_called()

    async def test_read_only_mode_old_schema_and_cleanup(self):
        with self.db:
            self.db.execute("DROP TABLE fallbacks")
            self.db.execute("INSERT INTO checks VALUES('library',1,'ok',0,0,0)")
        self.assertNotIn("last_fallback", ac.diagnostics(self.root)["library"])
        self.assertEqual(fb.due(self.db, self.at), [])
        ac.setup(self.db, self.at)
        self.prepare()
        with patch.object(ac, "now", return_value=self.at), patch.object(ac, "school") as school:
            self.assertEqual(await fb.run(self.root, False), 0)
            school.assert_not_called()
        self.assertNotIn("last_fallback", ac.diagnostics(self.root)["library"])
        ac.setup(self.db, self.at + timedelta(days=8))
        self.assertEqual(self.db.execute("SELECT count(*) FROM fallbacks").fetchone(), (0,))

    async def test_no_retroactive_retry_or_plaintext_resource(self):
        self.assertTrue(ac.claim(self.db, self.t, self.t.due))
        ac.arm(self.db, [self.t], self.t.due)
        self.assertEqual(fb.due(self.db, self.at), [])
        other = replace(self.t, order=444, resource="secret room number")
        ac.arm(self.db, [other], other.due)
        self.assertNotIn(other.resource, str(self.db.execute("SELECT * FROM fallbacks").fetchall()))

    async def test_venue_uses_only_fresh_page_and_exact_detail(self):
        t = next(ac.venue_targets([court()]))
        job = self.prepare(t)
        calls = []
        class Page:
            async def evaluate(self, script, arg):
                calls.append(arg)
                if isinstance(arg, str):
                    return [200, json.dumps({"e": "OK", "d": {"data": [court()], "page": 1, "total": 1}})]
                return [200, '{"e":"OK"}']
        @asynccontextmanager
        async def web(*args):
            yield Page()
        with patch.object(ac, "venue_page", web), patch.object(venue, "lightweight") as light:
            self.assertEqual(await fb.handle(self.root, self.db, job, clock=lambda: self.at), "cancelled")
            light.assert_not_called()
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[2][:2], [venue.APPOINTMENT_CANCEL_PATH,
                                    {"appointment_id": "321", "appointment_detail_id": "[600]"}])

    async def test_actual_venue_flags_veto_between_page_reads(self):
        job = self.prepare(next(ac.venue_targets([court()])))
        signed = court()
        first(signed)["sign_status"] = 1
        @asynccontextmanager
        async def web(*args):
            yield object()
        pages = [json.dumps({"e": "OK", "d": {"data": [row], "page": 1, "total": 1}})
                 for row in [court(), signed]]
        with patch.object(ac, "venue_page", web), patch.object(venue, "page_get", side_effect=pages), \
             patch.object(venue, "cancel_details") as write:
            self.assertEqual(await fb.handle(self.root, self.db, job, clock=lambda: self.at), "not_eligible")
            write.assert_not_called()

    async def test_library_runner_reads_current_and_history_twice(self):
        self.prepare()
        with self.db:
            self.db.execute("INSERT INTO checks VALUES('library',1,'unknown',1,0,0)")
        calls = []
        def handle(req):
            path = req.url.path
            calls.append(path)
            if path == library.CANCEL_PATH:
                self.assertEqual(json.loads(req.content)["id"], "321")
                return httpx.Response(200, json={"code": 1})
            if path == library.CURRENT_PATH:
                return httpx.Response(200, json={"code": 1, "data": [current(seat())]})
            data = RULE if path == library.RULES_PATH else {"data": [seat()], "current_page": 1, "total": 1}
            return httpx.Response(200, json={"code": 1, "data": data})
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch.object(ac, "now", return_value=self.at), patch.object(library, "load_token", return_value="fixture"), \
             patch.object(library.http_session, "direct_client", return_value=client):
            self.assertEqual(await fb.run(self.root, True), 0)
        self.assertEqual(calls.count(library.CURRENT_PATH), 2)
        self.assertEqual(calls.count(library.MY_SEAT_PATH), 2)
        self.assertEqual(calls.count(library.CANCEL_PATH), 1)
        state = ac.diagnostics(self.root)["library"]["last_fallback"]
        self.assertEqual(state["outcome"], "cancelled")
        self.assertEqual(state["claimed_at"], self.at.isoformat())
        self.assertEqual(state["primary_outcome"], "unknown")
