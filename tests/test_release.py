import asyncio
import json
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from fdu_mcp import browser, dispatch, grab, venue, library_occupancy, live
from fdu_mcp import __main__ as entry


class ReleaseTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        state = patch.object(browser, "state_dir", return_value=self.root)
        state.start()
        self.addCleanup(state.stop)

    async def asyncSetUp(self):
        await entry.server.prepare(serving=True)
        self.addAsyncCleanup(entry.server.prepare)

    async def test_canteen_http_snapshot_is_origin_scoped(self):
        from types import SimpleNamespace
        from fdu_mcp import canteen
        client = AsyncMock()
        good = {"domain": "my.fudan.edu.cn", "name": "session", "value": "mock"}
        client.storage_state.return_value = {"cookies": [good, dict(good, domain="id.fudan.edu.cn")]}
        context = SimpleNamespace(request=client)
        with patch.object(browser, "get_body", new_callable=AsyncMock), patch.object(canteen, "present"):
            await canteen.read(context, self.root, SimpleNamespace(campus=None), api_only=True)
        self.assertEqual(json.loads((self.root / canteen.SESSION).read_text())["cookies"], [good])

    async def test_offline_health_and_removed_tools(self):
        tools = await entry.server.list_tools()
        self.assertFalse(any("student_mail" in t.name or "ehall" in t.name or "confirm" in t.inputSchema["properties"]
                             for t in tools))
        with patch.object(live, "relay", side_effect=AssertionError):
            _, info = await entry.server.call_tool("fudan_system_status", {})
        self.assertEqual(info["recent"], {})
        self.assertIsNone(info["probe"])

    async def test_coalescing_cache_and_no_content_in_history(self):
        async def query(**kwargs):
            await asyncio.sleep(.04)
            return library_occupancy.Result(status="ok", message="private-result", fetched_at=grab.now())
        name = "fudan_library_occupancy"
        with patch.object(library_occupancy, "query", side_effect=query) as upstream:
            async def call():
                return await entry.server.call_tool(name, {"keyword":"private-keyword"})
            results = await asyncio.gather(*(call() for _ in range(8)))
            self.assertEqual(await call(), results[0])
            upstream.assert_awaited_once()
            self.assertEqual(dispatch.metrics()[name]["mode"], "cache")
            self.assertNotIn(b"private-", (self.root / dispatch.performance.JOURNAL).read_bytes())
            await entry.server.health("library")
            self.assertEqual(upstream.await_count, 2)

    async def test_do_not_cache_errors(self):
        with patch.object(library_occupancy, "query", return_value=library_occupancy.Result(
                status="request_failed", message="failed")) as fetch:
            for _ in range(2):
                await entry.server.call_tool("fudan_library_occupancy", {})
        self.assertEqual(fetch.await_count, 2)

    async def test_queue_and_busy_probe(self):
        async with entry.server._profile:
            info = await entry.server.health("venue")
            self.assertEqual(info.probe["status"], "busy")

    async def test_no_replay_after_lost_reply(self):
        api = AsyncMock()
        api.post.side_effect = TimeoutError()
        with self.assertRaises(venue.BookingUnknown):
            await venue.SessionAPI(api).post(venue.LAUNCH_PATH, {}, timeout=1)
        api.post.assert_awaited_once()

    async def test_worker_uses_api_without_browser(self):
        from contextlib import asynccontextmanager
        @asynccontextmanager
        async def light(root):
            yield object()
        (self.root / "chromium").mkdir()
        task = grab.Task(id="a", day="2030-08-01", venue_name="测试", times=["08:00-09:00"])
        with (patch.object(venue,"lightweight",light),
              patch.object(venue,"list_venues",return_value=[venue.Venue(id="1",name="测试")]),
              patch.object(venue,"calendar",return_value=([],[])) as calendar,
              patch.object(grab,"_run_prepared") as run,
              patch.object(grab,"_fast_book") as submit,
              patch.object(browser,"browser",side_effect=AssertionError)):
            task.fire_at = grab.now().isoformat()
            await grab._execute(self.root,[task],0,True)
            calendar.assert_awaited_once()
            run.assert_awaited_once()
            submit.assert_not_awaited()

    def test_migration_and_recovery(self):
        grab.root_dir().mkdir()
        old = grab.Task(id="x",day="2030-01-02",times=["08:00-09:00"],venue_name="测试",
                        resolved_venue="测试",status="running",fire_at=(grab.now()-timedelta(hours=1)).isoformat())
        grab._store().write_text(json.dumps([old.model_dump()]))
        grab.recover()
        self.assertEqual(grab.load_tasks()[0].status, "interrupted")
        grab.recover([venue.Appointment(id="a",venue="测试",status="已预约",periods=[
            venue.Period(detail_id=1,date=old.day,label="",starts_at="08:00",ends_at="09:00")])])
        self.assertEqual(grab.load_tasks()[0].status, "booked")
        self.assertEqual(grab.claim_tasks({"x"}), [])

    def test_invalid_legacy_never_overwritten(self):
        grab.root_dir().mkdir()
        grab._store().write_text("{")
        with self.assertRaises(grab.SourceError):
            grab.load_tasks()
        self.assertEqual(grab._store().read_text(), "{")

    def test_bad_dates_conflicts_and_unique_venues(self):
        for day,slot in [("2030-02-30","08:00-09:00"),("2042-09-08","20:00-19:00")]:
            self.assertEqual(grab.schedule(day,"test",[slot]).status,"invalid_input")
        a = grab.schedule("2042-09-08","test",["08:00-09:00"])
        self.assertEqual(a.task_id,grab.schedule("2042-09-08","test",["08:00-09:00"]).task_id)
        self.assertEqual(grab.schedule("2042-09-08","test",["08:30-09:30"]).status,"invalid_input")
        with self.assertRaises(grab.SourceError):
            grab._pick([venue.Venue(id="1",name="test A"),venue.Venue(id="2",name="test B")],"test")

    def test_required_null_preserved(self):
        schema = {"properties":{"a":{},"b":{}},"required":["a"]}
        self.assertEqual(dispatch.compact({"a":None,"b":None},schema,{}),{"a":None})
