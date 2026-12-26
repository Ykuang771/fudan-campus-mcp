"""Offline tests for the actual booking worker's failure paths."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fdu_mcp import grab, venue


class BookingOutcomeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch.object(grab.browser, "state_dir", return_value=Path(tmp.name))
        state.start()
        self.addCleanup(state.stop)
        moment = grab.now()
        self.task = grab.Task(id="test", day=moment.date().isoformat(), venue_name="示例馆",
                              times=["19:00-20:00"], status="running")
        self.target = venue.Venue(id="123", name="示例馆")
        self.prep = grab._Prepared(self.task, self.target, [], object(), self.task.times[0],
                                    moment.timestamp())
        grab.save_tasks([self.task])
        self.addCleanup(grab._batch_limit.reset, grab._batch_limit.set(asyncio.Event()))

    async def test_rate_limit_on_first_submit_stops_all_new_writes_in_batch(self):
        with (patch.object(grab, "_wait_for", new_callable=AsyncMock),
              patch.object(grab, "_pace_post", new_callable=AsyncMock),
              patch.object(grab, "_fast_book", side_effect=venue.RateLimited) as first,
              patch.object(grab, "_attempt", new_callable=AsyncMock) as retry):
            result = await grab._run_prepared(None, self.prep, 0, 0, 0)
        first.assert_awaited_once()
        retry.assert_not_awaited()
        self.assertIn("429", result.reason)
        with self.assertRaises(venue.RateLimited):
            grab._before_submit()

    async def test_unknown_first_submit_with_exact_record_confirms_goal_without_retry(self):
        record = venue.Appointment(id="1", venue=self.target.name, status="已预约",
                                   periods=[venue.Period(detail_id=1, date=self.task.day,
                                                        label="", starts_at="19:00", ends_at="20:00")])
        with (patch.object(grab, "_wait_for", new_callable=AsyncMock),
              patch.object(grab, "_pace_post", new_callable=AsyncMock),
              patch.object(grab, "_fast_book", return_value=("booking_unknown", "", "")) as post,
              patch.object(grab, "_attempt", new_callable=AsyncMock) as retry,
              patch.object(venue, "list_appointments", return_value=[record]) as records):
            result = await grab._run_prepared(None, self.prep, 0, 0, 0)
        self.assertEqual(result.status, "booked")
        post.assert_awaited_once()
        records.assert_awaited_once()
        retry.assert_not_awaited()

    async def test_unknown_retry_and_failed_lookup_stops_without_further_writes(self):
        with (patch.object(grab, "_wait_for", new_callable=AsyncMock),
              patch.object(grab, "_pace_post", new_callable=AsyncMock),
              patch.object(grab, "RETRY_SCHEDULE", (0, 0)),
              patch.object(grab, "_fast_book", return_value=("rejected", "未放号", "")),
              patch.object(grab, "_attempt", return_value=("booking_unknown", "", self.prep.slot_text)) as retry,
              patch.object(venue, "list_appointments", side_effect=TimeoutError()) as records):
            result = await grab._run_prepared(None, self.prep, 0, 0, 0)
        self.assertEqual(result.status, "unknown")
        retry.assert_awaited_once()
        records.assert_awaited_once()

    async def test_real_response_parser_distinguishes_rate_limit_and_ambiguous_writes(self):
        page = AsyncMock()
        for status, body, raises in [(429, "", venue.RateLimited), (0, "timeout", venue.BookingUnknown),
                                     (502, "", venue.BookingUnknown), (200, "[]", venue.BookingUnknown)]:
            with self.subTest(status=status, body=body):
                page.evaluate.return_value = [status, body]
                with self.assertRaises(raises):
                    await venue.booking_response(page, {})
        page.evaluate.return_value = [200, '{"e":"OK"}']
        self.assertEqual(await venue.booking_response(page, {}), {"e": "OK"})

    async def test_rate_limit_on_read_does_not_fall_through_to_more_probes(self):
        page = AsyncMock()
        page.evaluate.return_value = [429, ""]
        with self.assertRaises(venue.RateLimited):
            await venue.auth_state(page)
        page.reset_mock()
        page.evaluate.return_value = -429
        with self.assertRaises(venue.RateLimited):
            await grab.browser_rtt(page)
        page.evaluate.assert_awaited_once()
