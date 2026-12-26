import asyncio
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fdu_mcp import __main__ as entry, browser, elearning, notices, parsers, performance, public_cache


class PerformanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        state = patch.object(browser, "state_dir", return_value=self.root)
        state.start()
        self.addCleanup(state.stop)
        self.server = entry.server
        await self.server.prepare(serving=True)
        self.addAsyncCleanup(self.server.prepare)
        self.name = "fudan_jw_notices"
        self.notice = notices.Result(status="ok", message="public", fetched_at=datetime.now(parsers.TZ))

    async def test_no_writes_by_default(self):
        await self.server.prepare()
        with patch.object(notices, "query", return_value=self.notice):
            await self.server.call_tool(self.name, {})
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_cross_connection_refresh_and_private_inputs(self):
        args = {"keyword":"sensitive-term"}
        with patch.object(notices, "query", return_value=self.notice) as upstream:
            first = await self.server.call_tool(self.name, args)
            await self.server.prepare(serving=True)
            second = await self.server.call_tool(self.name, args)
            self.assertEqual(first[1], second[1])
            self.assertEqual(upstream.await_count, 1)
            await self.server.call_tool(self.name, dict(args, refresh=True))
            self.assertEqual(upstream.await_count, 2)
            with self.assertRaises(Exception):
                await self.server.call_tool(self.name, dict(args, refresh="yes"))
            self.assertEqual(upstream.await_count, 2)
        for path in self.root.glob("*.sqlite3"):
            self.assertNotIn(b"sensitive-term", path.read_bytes())
        _, brief = await self.server.call_tool("fudan_system_status", {})
        self.assertNotIn("diagnostics", brief)
        _, detail = await self.server.call_tool("fudan_system_status", {"days":7})
        self.assertEqual(detail["diagnostics"]["days"], 7)
        self.assertEqual(detail["recent"][self.name]["cache_hits"], 1)
        self.assertEqual(detail["recent"][self.name]["live_calls"], 2)

    async def test_refresh_empty_invalidates_old_list(self):
        with patch.object(notices, "query", side_effect=[self.notice, notices.Result(status="empty",message="empty"), self.notice]) as upstream:
            await self.server.call_tool(self.name, {})
            await self.server.call_tool(self.name, {"refresh":True})
            await self.server.call_tool(self.name, {})
            self.assertEqual(upstream.await_count, 3)

    async def test_no_private_or_expired_cache(self):
        key = (self.name, "{}")
        with patch.object(public_cache, "time", return_value=100):
            public_cache.exchange(self.root, ("fudan_ecard","{}"), "private", 10)
            self.assertFalse((self.root/public_cache.DATABASE).exists())
            public_cache.exchange(self.root, key, self.notice.model_dump_json(), 10)
        with patch.object(public_cache, "time", return_value=111):
            self.assertIsNone(public_cache.exchange(self.root, key, ttl=10))

    async def test_coalesced_calls_and_http_measurement(self):
        async def run(*args):
            with performance.measure():
                await asyncio.sleep(.02)
            return self.notice
        with patch.object(notices, "query", side_effect=run) as fetch:
            await asyncio.gather(*(self.server.call_tool(self.name, {}) for _ in range(5)))
            fetch.assert_awaited_once()
        row = performance.history(self.root, 1)[self.name]
        self.assertEqual((row["joined"],row["live_calls"],row["tracked_requests"]), (4,1,1))

    def test_percentiles_exclude_cache_and_queue(self):
        stamp = datetime.now(parsers.TZ).isoformat()
        with patch.object(performance, "MAX_EVENTS", 4):
            for ms, mode in [(1000,"live"),(40,"http"),(70,"browser"),(1,"cache"),(15000,"queue")]:
                performance.record(self.root,(self.name,stamp,"ok",ms,10,50,mode,0,0,0,0))
        row = performance.history(self.root, 1)[self.name]
        self.assertEqual((row["calls"],row["p50_ms"],row["p95_ms"]), (4,30,60))

    async def test_course_lookup(self):
        item = elearning.Item(id="1", course_id="1", title="Logic", url="https://example.org/")
        result = elearning.Result(status="ok",message="ok",items=[item])
        with patch.object(elearning, "query", return_value=result) as query:
            for args in [{},{"course_name":" "},{"course_id":"1","course_name":"Logic"}]:
                self.assertEqual((await entry.fudan_elearning_course_updates(**args)).status, "invalid_input")
            query.assert_not_awaited()
            await entry.fudan_elearning_course_updates(course_name="Logic")
            self.assertEqual(query.await_args.args[0].course_id, "1")
            result.items = [item, item]
            query.reset_mock()
            r = await entry.fudan_elearning_course_updates(course_name="Logic")
            self.assertEqual(r.status,"invalid_input")
            query.assert_awaited_once()
