import asyncio
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from time import monotonic, time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fdu_mcp import __main__ as entry, academic, browser, dispatch, parsers
from fdu_mcp import performance, public_cache, runtime, services


class RoundFourTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root/"chromium").mkdir()
        browser.save_routes(self.root, {"jwgl": browser.JWGL})
        directory = patch.object(browser, "state_dir", return_value=self.root)
        directory.start()
        self.addCleanup(directory.stop)
        self.server = entry.server
        await self.server.prepare(serving=True)
        self.addAsyncCleanup(self.server.prepare)

    def test_titles_are_fields_too(self):
        schema = {"title": "Row", "properties": {"title": {"title":"Title", "type":"string"}},
                  "required":["title"],"default":{"title":"kept"}}
        after = dispatch.wire_schema(schema)
        self.assertEqual(after["properties"], {"title":{"type":"string"}})
        self.assertEqual(after["required"], ["title"])
        self.assertEqual(after["default"], {"title":"kept"})
        self.assertEqual(schema["title"], "Row")

    async def test_wait_budget_is_cumulative(self):
        with runtime.request_budget():
            with patch.object(runtime,"monotonic",side_effect=[0,14.99,25,26]):
                async with runtime.wait_budget():
                    pass
                with self.assertRaises(TimeoutError):
                    async with runtime.wait_budget():
                        await asyncio.sleep(.2)
        self.assertIsNone(runtime._queue.get())

    def test_nullable_output_compaction_keeps_constraints(self):
        from jsonschema import Draft202012Validator
        null = {"type": "null"}
        for branch, should_shorten in [
            ({"type": "string"}, True),
            ({"type": "string", "format": "date"}, True),
            ({"type": "array", "items": {"type": "integer"}}, True),
            ({"type": "object", "additionalProperties": {"type": "string"}}, True),
            ({"type": "integer", "minimum": 2}, False),
            ({"enum": ["ok"], "type": "string"}, False),
            ({"const": "x", "type": "string"}, False),
            ({"$ref": "#/$defs/name"}, False)
        ]:
            prop = {"anyOf": [branch, null], "default": None}
            orig = {"type": "object", "required": ["default"], "$defs": {"name": {"type": "string"}},
                    "properties": {"default": prop}}
            copy = dispatch.wire_schema(orig, result=True)
            self.assertEqual(dispatch.wire_schema(orig), orig)
            self.assertEqual("anyOf" not in copy["properties"]["default"], should_shorten)
            self.assertEqual(copy["required"], ["default"])
            left, right = Draft202012Validator(orig), Draft202012Validator(copy)
            for value in [None, 0, 2, False, "x", "ok", "2026-10-01", [], [1], [False], {"a": 2}, {"a": "ok"}]:
                row = {"default": value}
                self.assertEqual(left.is_valid(row), right.is_valid(row), (branch, row))

    async def test_catalog_minimization_preserves_all_input_and_output_fields(self):
        from fdu_mcp.schema import published_result
        def expand(node):
            if isinstance(node, list):
                return [expand(value) for value in node]
            if not isinstance(node, dict):
                return node
            fields = {k: expand(v) for k, v in node.items() if not (k == "default" and v is None)}
            kind = fields.get("type")
            if isinstance(kind, list) and len(kind) == 2 and kind[1] == "null":
                fields["type"] = kind[0]
                return {"anyOf": [fields, {"type": "null"}]}
            return fields
        old, new = 0, 0
        for tool in await self.server.list_tools():
            raw = self.server._catalog[tool.name]
            self.assertEqual(tool.inputSchema, dispatch.wire_schema(raw.inputSchema))
            former = published_result(tool.name, dispatch.wire_schema(raw.outputSchema))
            self.assertEqual(expand(tool.outputSchema), expand(former), tool.name)
            old += len(json.dumps(former))
            new += len(json.dumps(tool.outputSchema))
        self.assertLess(new, old * 0.9)

    async def test_timeout_releases_locks_and_inflight(self):
        async def slow(*args):
            await asyncio.Event().wait()
        with patch.object(runtime,"READ_SECONDS",.08), patch.object(academic,"query",side_effect=slow):
            with self.assertRaisesRegex(Exception,"总时限"):
                await self.server.call_tool("fudan_jw_semesters",{})
        self.assertEqual(self.server._pending,{})
        self.assertFalse(self.server._profile.locked())
        self.assertIsNone(runtime._queue.get())

    async def test_joiner_timeout_leaves_leader(self):
        started,release=asyncio.Event(),asyncio.Event()
        async def slow(*args):
            started.set()
            await release.wait()
            return academic.Result(status="ok",message="ok")
        with patch.object(academic,"query",side_effect=slow) as upstream:
            first=asyncio.create_task(self.server.call_tool("fudan_jw_semesters",{}))
            await asyncio.wait_for(started.wait(), 2)
            try:
                with patch.object(runtime,"QUEUE_SECONDS",.03), self.assertRaisesRegex(Exception,"相同查询"):
                    await self.server.call_tool("fudan_jw_semesters",{})
            finally:
                release.set()
            self.assertEqual((await first)[1]["status"],"ok")
            upstream.assert_awaited_once()

    async def test_catalog_cache_refresh_and_route_isolation(self):
        sample=academic.Result(status="ok",message="test",fetched_at=datetime.now(parsers.TZ))
        with patch.object(academic,"query",return_value=sample) as fetch:
            for name,args in [("fudan_jw_lessons",{"keyword":"test"}),
                              ("fudan_jw_syllabus",{"lesson_id":"1"})]:
                fetch.reset_mock()
                await self.server.call_tool(name,args)
                await self.server.prepare(serving=True)
                await self.server.call_tool(name,args)
                fetch.assert_awaited_once()
                await self.server.call_tool(name,dict(args,refresh=True))
                self.assertEqual(fetch.await_count,2)
                browser.save_routes(self.root,{"jwgl":browser.JWGL,"updated":name})
                self.assertEqual(public_cache.count(self.root),0)
                await self.server.call_tool(name,args)
                self.assertEqual(fetch.await_count,3)

    async def test_default_parameters_share_cache_but_bool_does_not(self):
        sample = academic.Result(status="ok", message="ok", fetched_at=datetime.now(parsers.TZ))
        with patch.object(academic,"query",return_value=sample) as fetch:
            await self.server.call_tool("fudan_jw_lessons",{"keyword":"test"})
            await self.server.call_tool("fudan_jw_lessons",{"keyword":"test","page":1,"size":20})
            fetch.assert_awaited_once()
            with self.assertRaises(Exception):
                await self.server.call_tool("fudan_jw_lessons",{"keyword":"test","page":True})

    def test_space_and_retention(self):
        stamp=datetime.now(parsers.TZ).isoformat()
        with patch.object(performance,"MAX_EVENTS",5):
            for i in range(15):
                performance.record(self.root,("sample",stamp,"ok",i,0,100,"live",0,0,0,0))
        self.assertEqual(performance.history(self.root)["sample"]["calls"],5)
        for i in range(35):
            public_cache.exchange(self.root,("fudan_jw_notices",str(i)),"a"*32768,90)
        self.assertEqual(public_cache.count(self.root),24)
        self.assertLessEqual((self.root/public_cache.DATABASE).stat().st_size,public_cache.MAX_DATABASE_BYTES)

    async def test_full_database_does_not_break_query(self):
        sample=academic.Result(status="ok",message="test",fetched_at=datetime.now(parsers.TZ))
        with patch.object(academic,"query",return_value=sample), \
             patch.object(public_cache,"exchange",side_effect=sqlite3.OperationalError("full")), \
             patch.object(performance,"record",side_effect=sqlite3.OperationalError("full")):
            _,r=await self.server.call_tool("fudan_jw_semesters",{})
            self.assertEqual(r["status"],"ok")

    @unittest.skipUnless(sys.platform=="linux","Linux session")
    async def test_session_renewal_expiry_and_failure(self):
        key=services._jwgl_session_key(self.root)
        cookie={"name":"mock","value":"fixture","domain":"fdjwgl.fudan.edu.cn","expires":-1}
        s=services._JwglSession(key,monotonic()+40,[cookie],hard_deadline=monotonic()+380)
        services._remember_direct(self.root,s)
        path=self.root/"jwgl-direct.json"
        before=path.read_bytes()
        with patch.object(services,"_jwgl_session",None), patch.object(services,"_read_jwgl_api") as api:
            api.return_value=SimpleNamespace(status="request_failed")
            await services.read_with_jwgl_session(self.root,None,None)
            self.assertEqual(before,path.read_bytes())
            api.return_value=SimpleNamespace(status="ok")
            await services.read_with_jwgl_session(self.root,None,None)
            saved=json.loads(path.read_text())
            self.assertGreater(saved["until"],time()+300)
            self.assertLessEqual(saved["until"],saved["hard_until"])
            s.cookies[0]["expires"]=int(time())+30
            services._remember_direct(self.root,s)
            self.assertLessEqual(json.loads(path.read_text())["until"],s.cookies[0]["expires"])
