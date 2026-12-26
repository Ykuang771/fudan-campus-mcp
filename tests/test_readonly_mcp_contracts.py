import unittest
from unittest.mock import AsyncMock, patch

from fdu_mcp import __main__ as entry


class ReadOnlyMcpContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await entry.server.prepare(serving=False)

    async def test_library_catalog_reaches_mock_upstream(self):
        for args in [
            {"day": "2030-01-02", "library_name": "Test library"},
            {"day": "2030-01-02", "area_id": "123", "start_time": "14:00", "end_time": "15:00"},
        ]:
            with self.subTest(args=args), patch.object(
                entry.live, "relay",
                new_callable=AsyncMock, return_value=entry.library.Result(status="ok", message="mock"),
            ) as adapter, patch.object(entry.library.browser, "profile_lock", side_effect=AssertionError("live browser forbidden")):
                await entry.server.call_tool("fudan_library_seats", args)
                adapter.assert_awaited_once()
                request = adapter.await_args.args[1]
                self.assertFalse(entry.library.is_booking(request))
                self.assertEqual(request.area_id, args.get("area_id"))
                self.assertEqual(request.start_time, args.get("start_time"))
                self.assertNotIn("confirm", request.model_dump())

    async def test_sports_existing_bookings_forwards_size_to_mock_upstream(self):
        for size in (None, 1, 50):
            with self.subTest(size=size), patch.object(
                entry.live, "relay",
                new_callable=AsyncMock, return_value=entry.venue.Result(status="empty", message="mock"),
            ) as adapter, patch.object(entry.venue.browser, "profile_lock", side_effect=AssertionError("live browser forbidden")):
                await entry.server.call_tool("fudan_venue_my_bookings", {} if size is None else {"size": size})
                adapter.assert_awaited_once()
                request = adapter.await_args.args[1]
                self.assertEqual(request.operation, "bookings")
                self.assertEqual(request.size, 10 if size is None else size)
                self.assertNotIn("confirm", request.model_dump())

    async def test_out_of_range_size_does_not_reach_upstream(self):
        with patch.object(entry.live, "relay", new_callable=AsyncMock) as adapter:
            with self.assertRaisesRegex(Exception, "50"):
                await entry.server.call_tool("fudan_venue_my_bookings", {"size": 51})
            adapter.assert_not_awaited()
