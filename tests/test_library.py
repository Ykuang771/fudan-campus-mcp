import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

from fdu_mcp import library, live
from fdu_mcp.parsers import SourceError

DAY = "2042-09-08"


class LibraryTest(unittest.IsolatedAsyncioTestCase):
    async def test_seats_via_official_endpoints(self):
        responses = {
            library.LIST_PATH: {"code": 0, "data": {"count": 1, "list": [
                {"id": 101, "name": "示例阅览室", "premisesName": "示例馆",
                 "storeyName": "一楼", "type_name": "普通座位"},
            ]}},
            library.DATE_PATH: {"code": 1, "data": [{"day": DAY, "times": [
                {"id": 2, "start": "09:00:00", "end": "12:00:00", "status": 1},
            ]}]},
            library.SEAT_PATH: {"code": 1, "data": [
                {"name": "001", "status": 1, "in_label": 1},
                {"name": "002", "status": 0, "in_label": 1},
                {"name": "003", "status": 1, "in_label": 0},
            ]},
        }
        paths = []

        def handle(request):
            self.assertEqual(request.url.host, "libsrs.fudan.edu.cn")
            self.assertEqual(request.headers["authorization"], "bearerfixture")
            paths.append(request.url.path)
            return httpx.Response(200, json=responses[request.url.path])

        operation = live.LibraryQuery(
            source="library", day=DAY, area_id="101", start_time="09:00", end_time="12:00",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                result = await library.lookup(client, "fixture", operation, root=root)
                responses[library.SEAT_PATH]["data"][0]["status"] = 0
                refreshed = await library.lookup(client, "fixture", operation, root=root)
        self.assertEqual(paths, [library.LIST_PATH, library.DATE_PATH, library.SEAT_PATH,
                                 library.DATE_PATH, library.SEAT_PATH])
        self.assertEqual((result.status, result.available_count, result.available_seats), ("ok", 1, ["001"]))
        self.assertEqual((refreshed.status, refreshed.available_count), ("empty", 0))

    async def test_any_seat_booking_is_scoped_and_single_attempt(self):
        area = library.Area(id="101", room="示例阅览室", library="示例馆")
        slots = [{"day": DAY, "times": [
            {"id": 2, "start": "09:00:00", "end": "12:00:00", "status": 1},
            {"id": 3, "start": "12:00:00", "end": "15:00:00", "status": 1},
        ]}]
        seat_rows = [
            {"name": "001", "status": 0, "in_label": 1},
            {"name": "002", "status": 1, "in_label": 1},
            {"name": "003", "status": 1, "in_label": 0},
            {"name": "004", "status": 1, "in_label": 1},
        ]
        req = live.LibraryQuery(source="library", day=DAY, area_id="101", start_time="09:00",
                                end_time="12:00", any_seat=True, confirm=True)
        page = object()
        for outcome in ("ok", "unavailable", "booking_unknown"):
            with self.subTest(outcome=outcome):
                selected_seat = "002" if outcome == "ok" else None
                submission = library.Result(status=outcome, message="fixture", booked_seat=selected_seat)
                side_effect = [slots, seat_rows, []] if outcome == "ok" else [slots, seat_rows]
                with patch.object(library, "list_areas", AsyncMock(return_value=[area])), \
                     patch.object(library, "read_api", AsyncMock(side_effect=side_effect)) as api, \
                     patch.object(library, "submit", AsyncMock(return_value=submission)) as submit:
                    result = await library.lookup(None, "fixture", req, page=page)
                self.assertEqual(api.await_args_list[1].args[3], {
                    "area": "101", "segment": 2, "day": DAY,
                    "startTime": "09:00:00", "endTime": "12:00:00",
                })
                submit.assert_awaited_once()
                actual_page, actual_req, slot = submit.await_args.args
                self.assertIs(actual_page, page)
                self.assertEqual((actual_req.area_id, actual_req.day, actual_req.seat, actual_req.confirm),
                                 ("101", DAY, "002", True))
                self.assertFalse(actual_req.any_seat)
                self.assertEqual((slot.starts_at.strftime("%H:%M"), slot.ends_at.strftime("%H:%M")),
                                 ("09:00", "12:00"))
                self.assertEqual((result.status, result.booked_seat), (outcome, selected_seat))
                self.assertEqual(result.area.id, "101")
        self.assertIsNone(req.seat)

    async def test_named_booking_does_not_fall_back_to_other_seat(self):
        req = live.LibraryQuery(source="library", day=DAY, area_id="101", start_time="09:00",
                                end_time="12:00", seat="001", confirm=True)
        area = library.Area(id="101", room="示例阅览室")
        slots = [{"day": DAY, "times": [
            {"id": 2, "start": "09:00:00", "end": "12:00:00", "status": 1},
        ]}]
        seats = [{"name": "002", "status": 1, "in_label": 1}]
        with patch.object(library, "list_areas", AsyncMock(return_value=[area])), \
             patch.object(library, "read_api", AsyncMock(side_effect=[slots, seats])), \
             patch.object(library, "submit", AsyncMock()) as submit:
            result = await library.lookup(None, "fixture", req)
            submit.assert_not_awaited()
        self.assertEqual(result.status, "unavailable")

    async def test_any_seat_no_availability_does_not_submit(self):
        req = live.LibraryQuery(source="library", day=DAY, area_id="101", start_time="09:00",
                                end_time="12:00", any_seat=True, confirm=True)
        area = library.Area(id="101", room="示例阅览室")
        slots = [{"day": DAY, "times": [
            {"id": 2, "start": "09:00:00", "end": "12:00:00", "status": 1},
        ]}]
        with patch.object(library, "list_areas", AsyncMock(return_value=[area])), \
             patch.object(library, "read_api", AsyncMock(side_effect=[slots, []])), \
             patch.object(library, "submit", AsyncMock()) as submit:
            result = await library.lookup(None, "fixture", req)
            submit.assert_not_awaited()
        self.assertEqual((result.status, result.available_count, result.available_seats), ("empty", 0, []))

        with patch.object(library, "list_areas", AsyncMock(return_value=[area])), \
             patch.object(library, "read_api", AsyncMock(return_value=slots)), \
             patch.object(library, "submit", AsyncMock()) as submit:
            result = await library.lookup(None, "fixture", req.model_copy(update={"start_time": "09:01"}))
            submit.assert_not_awaited()
        self.assertEqual(result.status, "unavailable")

    async def test_booking_requires_explicit_scope_before_io(self):
        req = live.LibraryQuery(source="library", day=DAY, area_id="101", start_time="09:00",
                                end_time="12:00", any_seat=True)
        for update in ({"seat": "001"}, {"end_time": None}, {"area_id": None}):
            with self.subTest(update=update):
                invalid = req.model_copy(update=update)
                with patch.object(live, "relay", AsyncMock()) as relay, \
                     patch.object(library, "list_areas", AsyncMock()) as areas:
                    self.assertEqual((await library.query(invalid)).status, "invalid_input")
                    self.assertEqual((await library.lookup(None, "fixture", invalid)).status, "invalid_input")
                    relay.assert_not_awaited()
                    areas.assert_not_awaited()

    async def test_expired_session_is_not_empty(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"code": 10001, "msg": "您尚未登录"})
        )) as client:
            with self.assertRaises(SourceError) as caught:
                await library.list_areas(client, "expired-fixture", DAY)
        self.assertEqual(caught.exception.status, "login_required")

    async def test_booking_relay_eof_does_not_retry(self):
        request = live.LibraryQuery(source="library", day=DAY, area_id="101", start_time="09:00",
                                    end_time="12:00", any_seat=True, confirm=True)
        reader = AsyncMock()
        reader.readline.return_value = b""
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        with patch.object(live.sys, "platform", "linux"), \
             patch.object(live.asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer))), \
             patch.object(library.browser, "profile_lock") as lock:
            result = await library.query(request)
        self.assertEqual(result.status, "booking_unknown")
        writer.write.assert_called_once()
        lock.assert_not_called()

    def test_private_token_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library.save_token(root, "fixture")
            self.assertEqual(library.load_token(root), "fixture")
            token_path = root / library.SESSION_FILE
            if sys.platform != "win32":
                self.assertEqual(token_path.stat().st_mode & 0o777, 0o600)
                token_path.chmod(0o644)
                self.assertIsNone(library.load_token(root))
            else:
                self.assertTrue(token_path.is_file())
