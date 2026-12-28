import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from fdu_mcp import library, live


class LibraryBookingReceiptTest(unittest.IsolatedAsyncioTestCase):
    async def test_booking_receipt_is_read_once_only_after_success(self):
        now = datetime.now(library.TZ)
        day = now.date().isoformat()
        request = live.LibraryQuery(source="library", day=day, area_id="17",
                                    seat="013", start_time="14:16", end_time="22:00")
        booked = library.Result(status="ok", message="booked", booked_seat="013")
        unknown = library.Result(status="booking_unknown", message="unknown")
        rejected = library.Result(status="rejected", message="rejected")
        matching = {"id": 42, "nameMerge": "示例馆-二层-B108阅览室",
                    "name": "013", "day": day[5:], "start": "14:16:16", "end": "21:59:59",
                    "createTime": now.isoformat(sep=" ", timespec="seconds"),
                    "status": 3, "statusName": "使用中"}
        stale = {**matching, "id": 43,
                 "createTime": (now - timedelta(minutes=5)).isoformat(sep=" ", timespec="seconds")}
        other_room = {**matching, "id": 44, "nameMerge": "示例馆-二层-B109阅览室"}
        wrong_seat = {**matching, "id": 45, "name": "014"}
        cases = (
            (booked, {"data": [stale, other_room, wrong_seat, matching]}, "使用中", "3"),
            (booked, [{**matching, "status": 1, "statusName": "待签到"}], "待签到", "1"),
            (booked, [matching, {**matching, "id": 46}], None, None),
            (booked, [stale, other_room, wrong_seat], None, None),
            (booked, [{**matching, "statusName": None}], None, None),
            (booked, httpx.ReadTimeout("read only"), None, None),
            (unknown, [], None, None),
            (rejected, [], None, None),
        )
        for submission, order_response, label, code in cases:
            with self.subTest(status=submission.status, label=label, data=type(order_response)):
                calls = []

                async def read_api(client, token, path, payload):
                    calls.append(path)
                    if path == library.DATE_PATH:
                        return [{"day": day, "times": [{"id": 2, "start": "14:16:00",
                                                       "end": "22:00:00", "status": 1}]}]
                    if path == library.SEAT_PATH:
                        return [{"name": "013", "status": 1, "in_label": 1}]
                    self.assertEqual(path, library.MY_SEAT_PATH)
                    self.assertEqual(payload, {"page": 1, "limit": 10})
                    if isinstance(order_response, Exception):
                        raise order_response
                    return order_response

                async def submit(*args):
                    calls.append("submit")
                    return submission

                with patch.object(library, "read_api", side_effect=read_api), \
                     patch.object(library, "list_areas", new=AsyncMock(return_value=[
                         library.Area(id="17", library="示例馆", floor="二层", room="B108阅览室")])), \
                     patch.object(library, "submit", side_effect=submit):
                    result = await library.lookup(SimpleNamespace(), "fixture", request, page=object())
                self.assertEqual(result.status, submission.status)
                self.assertEqual(calls, [library.DATE_PATH, library.SEAT_PATH, "submit"] +
                                 ([library.MY_SEAT_PATH] if submission.status == "ok" else []))
                self.assertEqual(result.appointment.status if result.appointment else None, label)
                self.assertEqual(result.appointment.status_code if result.appointment else None, code)
                if submission.status == "ok":
                    self.assertEqual(result.booked_seat, "013")
                    self.assertIn(label or "签到状态未确认", result.message)

    def test_order_in_a_running_period_starts_at_the_minute_it_was_made(self):
        made = datetime.now(library.TZ).replace(hour=14, minute=20, second=5)
        day = made.date().isoformat()
        request = live.LibraryQuery(source="library", day=day, area_id="17", seat="013", start_time="14:16", end_time="22:00")
        area = library.Area(id="17", library="示例馆", floor="二层", room="B108阅览室")
        order = {"id": 42, "nameMerge": "示例馆-二层-B108阅览室", "name": "013", "day": day, "end": "21:59:59",
                 "createTime": made.isoformat(sep=" ", timespec="seconds"), "statusName": "待签到"}
        for start, found in (("14:16:00", True), ("14:20:05", True), ("14:21:00", False), ("14:10:00", False)):
            with self.subTest(start=start):
                self.assertEqual(library.receipt_appointment([{**order, "start": start}], area, request, made) is not None, found)

    async def test_any_seat_booking_also_attaches_receipt_status_code(self):
        now = datetime.now(library.TZ)
        day = now.date().isoformat()
        request = live.LibraryQuery(source="library", day=day, area_id="17",
                                    any_seat=True, start_time="14:16", end_time="22:00")
        matching = {"id": 51, "nameMerge": "示例馆-二层-B108阅览室",
                    "name": "079", "day": day[5:], "start": "14:16:02", "end": "21:59:59",
                    "createTime": now.isoformat(sep=" ", timespec="seconds"),
                    "status": 3, "statusName": "使用中"}

        async def read_api(client, token, path, payload):
            if path == library.DATE_PATH:
                return [{"day": day, "times": [{"id": 2, "start": "14:16:00",
                                               "end": "22:00:00", "status": 1}]}]
            if path == library.SEAT_PATH:
                return [{"name": "079", "status": 1, "in_label": 1}]
            return {"data": [matching]}

        with patch.object(library, "read_api", side_effect=read_api), \
             patch.object(library, "list_areas", new=AsyncMock(return_value=[
                 library.Area(id="17", library="示例馆", floor="二层", room="B108阅览室")])), \
             patch.object(library, "submit", AsyncMock(return_value=library.Result(
                 status="ok", message="booked", booked_seat="079",
             ))):
            result = await library.lookup(SimpleNamespace(), "fixture", request, page=object())
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.booked_seat, "079")
        self.assertIsNotNone(result.appointment)
        self.assertEqual((result.appointment.status, result.appointment.status_code), ("使用中", "3"))
