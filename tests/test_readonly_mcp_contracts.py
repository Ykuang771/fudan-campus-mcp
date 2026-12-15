"""Exercise the public MCP entry points without campus access or credentials."""

import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fdu_mcp import library, live, parsers
from fdu_mcp import __main__ as entry


class ReadOnlyContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_library_read_reaches_relay_with_correct_scope(self):
        cases = (
            ({"day": "2042-09-08", "library_name": "Test library"}, None, None, None, 30),
            ({"day": "2042-09-08", "area_id": "101", "start_time": "09:00",
              "end_time": "10:00", "limit": 2}, "101", "09:00", "10:00", 2),
        )
        for arguments, area, start, end, limit in cases:
            with self.subTest(arguments=arguments):
                response = library.Result(status="empty", message="fixture")
                relay = AsyncMock(return_value=response)
                with patch.object(library.browser, "state_dir", return_value=Path("unused")), \
                     patch.object(library.browser, "profile_lock", side_effect=AssertionError("live access")), \
                     patch.object(live, "relay", relay):
                    await entry.server.call_tool("fudan_library_seats", arguments)
                relay.assert_awaited_once()
                request = relay.await_args.args[1]
                self.assertEqual(
                    (request.day, request.library, request.area_id, request.start_time,
                     request.end_time, request.limit, request.seat, request.confirm),
                    ("2042-09-08", arguments.get("library_name"), area, start, end, limit, None, False),
                )
                self.assertEqual(live.REQUEST.validate_json(request.model_dump_json()), request)

    async def test_timetable_read_passes_week_and_semester(self):
        response = parsers.Result(status="empty", source=parsers.COURSES,
                                  message="fixture", items=[])
        query = AsyncMock(return_value=response)
        with patch.object(entry, "query", query):
            await entry.server.call_tool("fudan_weekly_timetable", {"week": 15, "semester_id": "123"})
        query.assert_awaited_once_with(parsers.COURSES, week=15, wanted="123")
