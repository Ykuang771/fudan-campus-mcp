import re
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from fdu_mcp import live, parsers


START = """
import os
import sys
from pathlib import Path
from fdu_mcp import browser
temporary_state = Path(sys.argv[1])
browser.state_dir = lambda: temporary_state
os.environ.pop("FDU_FORUM_CLI", None)
os.environ.pop("FDU_FORUM_CONNECTION", None)
from fdu_mcp.__main__ import main
sys.argv[1:] = ['serve', *sys.argv[2:]]
main()
"""
GRAB_TOOLS = {
    "fudan_venue_grab_schedule",
    "fudan_venue_grab_status",
    "fudan_venue_grab_cancel",
}

TOOLS = {
    "fudan_jw_selected_courses": {},
    "fudan_canteen_crowd": {},
    "fudan_academic_overview": {},
    "fudan_jw_semesters": {},
    "fudan_jw_teaching_week": {},
    "fudan_jw_lessons": {"keyword": "虚构课程"},
    "fudan_jw_syllabus": {"lesson_id": "123"},
    "fudan_jw_grades": {},
    "fudan_jw_curriculum": {},
    "fudan_school_notice_detail": {"url": "https://example.invalid/"},
    "fudan_elearning_courses": {},
    "fudan_elearning_course_updates": {"course_id": "123"},
    "fudan_elearning_course_files": {"course_id": "123"},
    "fudan_elearning_assignment_detail": {"course_id": "123", "assignment_id": "456"},
    "fudan_elearning_read_file": {"course_id": "123", "file_id": "456"},
    "fudan_weekly_timetable": {"week": 1},
    "fudan_course_exams": {},
    "fudan_classroom_availability": {"day": "2042-09-08", "building": "三教", "start_period": 1},
    "fudan_forum_latest": {},
    "fudan_forum_search": {"keyword": "虚构关键词"},
    "fudan_forum_divisions": {},
    "fudan_forum_thread": {"hole_id": 123},
    "fudan_forum_picture": {"url": "https://image.fduhole.com/i/2042/09/08/a.png"},
    "fudan_forum_messages": {},
    "fudan_forum_my": {},
    "fudan_forum_course_reviews": {"keyword": "高等数学"},
    "fudan_forum_reply": {"hole_id": 123, "content": "虚构回复"},
    "fudan_forum_post": {"content": "虚构新帖"},
    "fudan_forum_like": {"floor_id": 123},
    "fudan_library_seats": {"day": "2042-09-08"},
    "fudan_library_book_seat": {
        "day": "2042-09-08", "area_id": "101", "start_time": "09:00", "end_time": "12:00",
        "seat": "001",
    },
    "fudan_dorm_electricity": {},
    "fudan_bus_schedule": {},
    "fudan_venue_availability": {"day": "2042-09-08"},
    "fudan_venue_book": {
        "day": "2042-09-08", "venue_id": "938", "start_time": "08:00", "end_time": "09:00",
        "phone": "13800138000",
    },
    "fudan_venue_my_bookings": {"size": 10},
    "fudan_venue_cancel": {"appointment_id": "981155"},
}


class StdioTest(unittest.IsolatedAsyncioTestCase):
    async def test_module_filters_and_legacy_course_mode(self):
        cases = (
            (["--module", "academic"], {name for name in TOOLS if name.startswith(
                ("fudan_jw_", "fudan_elearning_", "fudan_course_", "fudan_weekly_", "fudan_academic_", "fudan_school_"))
            } | {"fudan_jw_notices", "fudan_school_notices"}),
            (["--read-only", "--module", "campus", "--module", "forum"],
             {"fudan_classroom_availability", "fudan_library_seats", "fudan_library_occupancy",
              "fudan_canteen_crowd", "fudan_dorm_electricity", "fudan_bus_schedule",
              "fudan_venue_availability", "fudan_venue_my_bookings",
              "fudan_forum_latest", "fudan_forum_search", "fudan_forum_divisions", "fudan_forum_thread",
              "fudan_forum_picture", "fudan_forum_messages", "fudan_forum_my", "fudan_forum_course_reviews",
              "fudan_venue_grab_status"}),
            (["--read-only", "--module", "ecard"], {"fudan_ecard"}),
            (["--read-only", "--module", "campus", "--ecard"],
             {"fudan_classroom_availability", "fudan_library_seats", "fudan_library_occupancy",
              "fudan_canteen_crowd", "fudan_dorm_electricity", "fudan_bus_schedule",
              "fudan_venue_availability", "fudan_venue_my_bookings",
              "fudan_venue_grab_status", "fudan_ecard"}),
        )
        with tempfile.TemporaryDirectory() as temp:
            for args, expected in cases:
                with self.subTest(args=args):
                    params = StdioServerParameters(command=sys.executable, args=["-c", START, temp, *args])
                    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                        await session.initialize()
                        tools = (await session.list_tools()).tools
                        self.assertEqual({tool.name for tool in tools if tool.name != "fudan_system_status"}, expected)

    async def test_readme_matches_registered_tools(self):
        with tempfile.TemporaryDirectory() as temp:
            params = StdioServerParameters(command=sys.executable, args=["-c", START, temp, "--ecard"])
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
        text = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        section = text.split("## ✨ 功能概览与工具清单", 1)[1].split("</details>", 1)[0]
        documented = dict(re.findall(r"^[|] `(fudan_[a-z_]+)` (.*)$", section, re.M))
        self.assertEqual(set(documented), {tool.name for tool in tools})
        self.assertIn(f"**{len(tools)} 项工具**", section)
        for tool in tools:
            row = documented[tool.name]
            params, access = row.split("|")[1:3]
            for name in tool.inputSchema["properties"]:
                self.assertIn(f"`{name}`", params, tool.name)
            self.assertEqual(access.strip(), "只读" if tool.annotations.readOnlyHint else "**写入**", tool.name)

    async def test_read_only_mode_does_not_register_any_write_tools(self):
        with tempfile.TemporaryDirectory() as temp:
            params = StdioServerParameters(command=sys.executable,
                                           args=["-c", START, temp, "--read-only"])
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
                await session.initialize()
                tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                self.assertNotIn("fudan_library_book_seat", tools)
                self.assertNotIn("fudan_forum_post", tools)
                self.assertNotIn("fudan_forum_like", tools)
                self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools.values()))

    async def test_library_any_seat_tool_contract(self):
        # Use the real stdio entry point, but fake school I/O for a valid booking.
        start = START.replace("from fdu_mcp.__main__ import main", """
from fdu_mcp import library
original_query = library.query
async def query(request):
    if request.any_seat and request.seat is None:
        assert (request.area_id, request.day, request.start_time, request.end_time) == (
            "101", "2042-09-08", "09:00", "12:00")
        return library.Result(status="ok", message="fixture", booked_seat="002")
    return await original_query(request)
library.query = query
from fdu_mcp.__main__ import main
""")
        with tempfile.TemporaryDirectory() as temp:
            params = StdioServerParameters(command=sys.executable, args=["-c", start, temp, "--module", "campus"])
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
                await session.initialize()
                listed = await session.list_tools()
                tool = next(t for t in listed.tools if t.name == "fudan_library_book_seat")
                self.assertFalse(tool.annotations.readOnlyHint)
                self.assertIn("any_seat", tool.inputSchema["properties"])
                self.assertIn("任意一个空座", tool.description)
                base = {"day": "2042-09-08", "area_id": "101", "start_time": "09:00", "end_time": "12:00"}
                for args in ({**base, "any_seat": True, "seat": "001"},
                             {**base}):
                    result = await session.call_tool(tool.name, args)
                    self.assertFalse(result.isError)
                    self.assertEqual(result.structuredContent["status"], "invalid_input")
                result = await session.call_tool(tool.name, {**base, "any_seat": True})
                self.assertFalse(result.isError)
                self.assertEqual((result.structuredContent["status"], result.structuredContent["booked_seat"]),
                                 ("ok", "002"))

    async def test_private_browser_reuse(self):
        async def read(request):
            self.assertEqual((request.source, request.week), ("courses", 13))
            return parsers.Result(status="empty", source=parsers.COURSES, message="虚构结果", items=[])

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            request = live.Query(source="courses", week=13)
            async with live.serve(root, read):
                if sys.platform != "win32":
                    self.assertEqual((root / live.SOCKET_NAME).stat().st_mode & 0o777, 0o600)
                else:
                    self.assertTrue((root / live.TCP_META_NAME).is_file())
                for _ in range(2):
                    result = await live.relay(root, request)
                    self.assertEqual((result.status, result.items), ("empty", []))
            self.assertIsNone(await live.relay(root, request))

    async def test_tools_and_fresh_profile(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "profile"
            params = StdioServerParameters(command=sys.executable, args=["-c", START, str(state_path)])
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    self.assertEqual((await session.list_resources()).resources, [])
                    self.assertEqual((await session.list_prompts()).prompts, [])
                    listed = await session.list_tools()
                    self.assertEqual({tool.name for tool in listed.tools if tool.name != "fudan_system_status"},
                                     TOOLS.keys() | GRAB_TOOLS | {
                                         "fudan_jw_notices", "fudan_library_occupancy",
                                         "fudan_school_notices"})
                    for tool in listed.tools:
                        if tool.name == "fudan_system_status":
                            self.assertTrue(tool.annotations.readOnlyHint)
                            continue
                        booking = tool.name in {"fudan_library_book_seat", "fudan_venue_book",
                                                "fudan_venue_cancel", "fudan_forum_reply",
                                                "fudan_forum_post", "fudan_forum_like",
                                                "fudan_venue_grab_schedule",
                                                "fudan_venue_grab_cancel"}
                        self.assertEqual(tool.annotations.readOnlyHint, not booking)
                        self.assertTrue(tool.outputSchema)
                        if tool.name == "fudan_forum_like":
                            self.assertTrue(tool.annotations.idempotentHint)
                            self.assertEqual(set(tool.inputSchema["properties"]), {"floor_id", "liked"})
                            self.assertEqual(tool.inputSchema["required"], ["floor_id"])
                        if tool.name == "fudan_jw_notices":
                            result = await session.call_tool(tool.name, {"since": "2042-02-30"})
                            self.assertEqual(result.structuredContent["status"], "invalid_input")
                            continue
                        if tool.name == "fudan_library_occupancy":
                            result = await session.call_tool(tool.name, {"keyword": "   "})
                            self.assertEqual(result.structuredContent["status"], "invalid_input")
                            continue
                        if tool.name == "fudan_venue_grab_status":
                            result = await session.call_tool(tool.name, {})
                            # 上面刚登记过一条任务，所以这里是 ok 而不是 empty
                            self.assertIn(result.structuredContent["status"], {"ok", "empty"})
                            continue
                        if tool.name == "fudan_venue_grab_schedule":
                            wanted = {"day": "2042-09-08", "venue_name": "虚构场馆", "times": ["19:00-20:00"]}
                            first = await session.call_tool(tool.name, wanted)
                            self.assertEqual(first.structuredContent["status"], "invalid_input")
                            result = await session.call_tool(tool.name, {**wanted, "phone": "13800138000"})
                            self.assertEqual(result.structuredContent["status"], "ok")
                            self.assertIn("没有检测到定时执行器", result.structuredContent["message"])
                            reused = await session.call_tool(tool.name, {**wanted, "day": "2042-09-09"})
                            self.assertEqual(reused.structuredContent["status"], "ok")
                            self.assertNotIn("13800138000", str(reused))
                            continue
                        if tool.name == "fudan_venue_grab_cancel":
                            result = await session.call_tool(tool.name, {"task_id": "g-000000"})
                            self.assertEqual(result.structuredContent["status"], "invalid_input")
                            continue
                        if tool.name == "fudan_school_notices":
                            result = await session.call_tool(tool.name, {})
                            self.assertEqual(result.structuredContent["status"], "ok")
                            self.assertTrue(result.structuredContent["sources"])
                            continue
                        result = await session.call_tool(tool.name, TOOLS[tool.name])
                        self.assertFalse(result.isError)
                        expected = "unsupported" if tool.name.startswith("fudan_forum_") else "login_required"
                        if tool.name in {"fudan_jw_notice_detail", "fudan_school_notice_detail"}:
                            expected = "invalid_input"
                        self.assertEqual(result.structuredContent["status"], expected)
                        if tool.name == "fudan_classroom_availability":
                            self.assertIsNone(result.structuredContent["free_rooms"])
                        elif tool.name == "fudan_academic_overview":
                            self.assertEqual(result.structuredContent["items"], [])
                        elif "items" in result.structuredContent:
                            self.assertIsNone(result.structuredContent["items"])
                    bad_week = await session.call_tool("fudan_weekly_timetable", {"week": 0})
                    self.assertTrue(bad_week.isError)
            self.assertFalse((state_path / "chromium").exists())
            self.assertTrue((state_path / "profile.lock").is_file())
