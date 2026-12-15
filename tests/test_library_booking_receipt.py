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
                                    seat="013", start_time="14:16", end_time="22:00", confirm=True)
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
            (booked, {"data": [stale, other_room, wrong_seat, matching]}, "使用中"),
            (booked, [{**matching, "status": 1, "statusName": "待签到"}], "待签到"),
            (booked, [matching, {**matching, "id": 46}], None),
            (booked, [stale, other_room, wrong_seat], None),
            (booked, [{**matching, "statusName": None}], None),
            (booked, httpx.ReadTimeout("read only"), None),
            (unknown, [], None),
            (rejected, [], None),
        )
        for submission, order_response, label in cases:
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
                if submission.status == "ok":
                    self.assertEqual(result.booked_seat, "013")
                    self.assertIn(label or "签到状态未确认", result.message)
