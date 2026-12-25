import json
import unittest
from datetime import datetime

from fdu_mcp import live, venue
from fdu_mcp.parsers import SourceError

DAY = "2042-09-08"
CALENDAR = {
    "e": "OK",
    "d": {
        "time": [
            {"id": 3800, "str_time": "08:00-09:00", "start_time": "08:00:00", "end_time": "09:00:00"},
            {"id": 3801, "str_time": "09:00-10:00"},
        ],
        "resource": [{"id": 939, "name": "1号场地A"}, {"id": 940, "name": "2号场地B"}],
        "data": {DAY: {
            "939": {"3800": {"num": "1", "status": 0}, "3801": {"num": "0"}},
            "940": {"3800": {"num": "0", "status": 1}, "3801": {"num": "2"}},
        }},
    },
}
VENUES = {"e": "OK", "d": {"data": [
    {"base": {"id": 938, "name": "北区体育馆-羽毛球", "type": 6}},
    {"base": {"id": 1119, "name": "北区体育馆-乒乓球", "type": 6}},
]}}
APPOINTMENTS = {"e": "OK", "d": {"data": [
    {"id": 981155, "status": 3, "is_cancel": 1, "appointment_time": {
        "resource_summary": "4号场地", "time_summary": "12-07 08:00-09:00",
        "groups": [{"resource_id": 1059, "resource_name": "4号场地", "dates": [
            {"date": "2026-12-07", "periods": [{
                "detail_id": 1184239, "resource_id": 1059, "period_id": 3908,
                "date": "2026-12-07", "start_time": "08:00:00", "end_time": "09:00:00",
                "str_time": "08:00-09:00", "can_cancel": 1,
                "cancel_verdict": {"allowed": True, "status_name": "已预约"},
            }]}]}]}},
    {"id": 892645, "status": 3, "is_cancel": 0, "appointment_time": {
        "resource_summary": "2号场地", "time_summary": "08-16 14:00-15:00",
        "groups": [{"dates": [{"date": "2026-08-16", "periods": [{
            "detail_id": 1011598, "start_time": "14:00:00", "end_time": "15:00:00",
            "str_time": "14:00-15:00", "can_cancel": 0,
            "cancel_verdict": {"allowed": False, "status_name": "已预约"},
        }]}]}]}},
]}}


class FakePage:
    """GET 走 fetch（参数是路径字符串），POST 走 XHR（参数是列表）。"""

    def __init__(self, get_body=None, post_body=None):
        self.get_body = get_body or {}
        self.post_body = post_body or {}
        self.calls = []

    async def evaluate(self, script, argument):
        self.calls.append(argument)
        if isinstance(argument, str):
            path = argument.split("?")[0]
            return [200, json.dumps(self.get_body[path])]
        path = argument[0]
        return [200, json.dumps(self.post_body[path])]


class EnvelopeTest(unittest.TestCase):
    def test_ok_unwraps_d(self):
        self.assertEqual(venue.envelope('{"e":"OK","d":{"x":1}}'), {"x": 1})

    def test_error_message_becomes_request_failed(self):
        with self.assertRaises(SourceError) as caught:
            venue.envelope('{"e":"ERR","m":"服务时间未到"}')
        self.assertEqual(caught.exception.status, "request_failed")
        self.assertIn("服务时间", str(caught.exception))

    def test_login_message_becomes_login_required(self):
        with self.assertRaises(SourceError) as caught:
            venue.envelope('{"e":"ERR","m":"请先登录"}')
        self.assertEqual(caught.exception.status, "login_required")

    def test_non_json_is_a_structure_change(self):
        with self.assertRaises(SourceError) as caught:
            venue.envelope("<html></html>")
        self.assertEqual(caught.exception.status, "structure_changed")


class VenueTest(unittest.TestCase):
    def test_venue_list_uses_base_id_and_name(self):
        venues = venue.venues_from(venue.envelope(json.dumps(VENUES)))
        self.assertEqual([(v.id, v.name) for v in venues],
                         [("938", "北区体育馆-羽毛球"), ("1119", "北区体育馆-乒乓球")])

    def test_missing_rows_is_a_structure_change(self):
        with self.assertRaises(SourceError):
            venue.venues_from({})


class CalendarTest(unittest.TestCase):
    def test_free_courts_come_from_num_then_status(self):
        courts, slots = venue.slots_from(venue.envelope(json.dumps(CALENDAR)), DAY)
        self.assertEqual([c.name for c in courts], ["1号场地A", "2号场地B"])
        first = slots[0]
        self.assertEqual((first.id, first.label, first.free_count, first.total), ("3800", "08:00-09:00", 1, 2))
        self.assertEqual(first.free_courts, ["1号场地A"])
        self.assertEqual((first.starts_at.hour, first.ends_at.hour), (8, 9))

    def test_slot_without_start_time_falls_back_to_str_time(self):
        _, slots = venue.slots_from(venue.envelope(json.dumps(CALENDAR)), DAY)
        second = slots[1]
        self.assertEqual((second.starts_at.strftime("%H:%M"), second.ends_at.strftime("%H:%M")),
                         ("09:00", "10:00"))
        self.assertEqual((second.free_courts, second.total), (["2号场地B"], 2))

    def test_empty_matrix_still_lists_slots_as_unbookable(self):
        payload = {"e": "OK", "d": {"time": CALENDAR["d"]["time"], "resource": [], "data": {}}}
        _, slots = venue.slots_from(venue.envelope(json.dumps(payload)), DAY)
        self.assertEqual([s.bookable for s in slots], [False, False])


class RequestTest(unittest.IsolatedAsyncioTestCase):
    async def test_get_goes_through_the_page(self):
        page = FakePage({venue.LIST_PATH: VENUES})
        venues = await venue.list_venues(page)
        self.assertEqual(len(venues), 2)
        self.assertIn(f"id={venue.TOPIC}", page.calls[0])

    async def test_calendar_query_is_json_encoded(self):
        page = FakePage({venue.CALENDAR_PATH: CALENDAR})
        await venue.calendar(page, "938", DAY)
        self.assertIn('date={"start_date":"2042-09-08","end_date":"2042-09-08"}', page.calls[0])

    async def test_412_is_reported_verbatim(self):
        class Blocked(FakePage):
            async def evaluate(self, script, argument):
                return [412, ""]

        with self.assertRaises(SourceError) as caught:
            await venue.list_venues(Blocked())
        self.assertEqual(caught.exception.status, "request_failed")
        self.assertIn("412", str(caught.exception))

    async def test_book_posts_multipart_fields_from_the_page(self):
        launch = {"e": "OK", "d": {"is_relate": False, "process_url": "", "process_id": 0}}
        page = FakePage({venue.CALENDAR_PATH: CALENDAR}, {venue.LAUNCH_PATH: launch})
        venue_obj = venue.Venue(id="938", name="北区体育馆-羽毛球")
        slot = venue.Slot(id="3800", label="08:00-09:00",
                          starts_at=datetime(2042, 9, 8, 8, 0, tzinfo=venue.TZ),
                          ends_at=datetime(2042, 9, 8, 9, 0, tzinfo=venue.TZ),
                          free_courts=["1号场地A"], free_count=1, total=2, bookable=True)
        result = await venue.book(page, venue_obj, slot, DAY, "13800138000")
        self.assertEqual((result.status, result.booked), ("ok", True))
        path, fields = page.calls[-1][0], page.calls[-1][1]
        self.assertEqual(path, venue.LAUNCH_PATH)
        self.assertEqual(fields["collective"], "0")
        payload = json.loads(fields["data"])
        self.assertEqual(payload[0]["group_id"], 938)
        self.assertEqual(payload[0]["resource_ids"], [939])
        self.assertEqual(payload[0]["period"], [{"date": DAY, "period_id": 3800}])
        self.assertIn("13800138000", fields["data_colle"])

    async def test_rejection_keeps_the_server_message(self):
        page = FakePage({venue.CALENDAR_PATH: CALENDAR},
                        {venue.LAUNCH_PATH: {"e": "ERR", "m": "您有未结束的预约"}})
        venue_obj = venue.Venue(id="938", name="示例")
        slot = venue.Slot(id="3800", label="08:00-09:00",
                          starts_at=datetime(2042, 9, 8, 8, 0, tzinfo=venue.TZ),
                          ends_at=datetime(2042, 9, 8, 9, 0, tzinfo=venue.TZ),
                          free_courts=["1号场地A"], free_count=1, total=2, bookable=True)
        result = await venue.book(page, venue_obj, slot, DAY, "13800138000")
        self.assertEqual((result.status, result.booked), ("rejected", False))
        self.assertIn("未结束", result.message)

    async def test_globally_disabled_booking_is_not_reported_as_rejected(self):
        page = FakePage({venue.CALENDAR_PATH: CALENDAR},
                        {venue.LAUNCH_PATH: {"e": "ERR", "m": "您预约的时段已被禁用"}})
        venue_obj = venue.Venue(id="938", name="示例")
        slot = venue.Slot(id="3800", label="08:00-09:00",
                          starts_at=datetime(2042, 9, 8, 8, 0, tzinfo=venue.TZ),
                          ends_at=datetime(2042, 9, 8, 9, 0, tzinfo=venue.TZ),
                          free_courts=["1号场地A"], free_count=1, total=2, bookable=True)
        result = await venue.book(page, venue_obj, slot, DAY, "13800138000")
        self.assertEqual((result.status, result.booked), ("unavailable", False))
        self.assertIn("禁用", result.message)


class GatingTest(unittest.IsolatedAsyncioTestCase):
    async def test_book_allows_direct_submit_without_confirm_flag(self):
        self.assertTrue(live.VenueQuery(
            source="venue", operation="book", day=DAY, venue_id="938",
            start_time="08:00", end_time="09:00", phone="13800138000",
        ).confirm)

    async def test_book_needs_a_phone(self):
        result = await venue.query(live.VenueQuery(
            source="venue", operation="book", day=DAY, venue_id="938",
            start_time="08:00", end_time="09:00", confirm=True,
        ))
        self.assertEqual(result.status, "invalid_input")

    async def test_book_needs_a_window(self):
        result = await venue.query(live.VenueQuery(
            source="venue", operation="book", day=DAY, venue_id="938",
            phone="13800138000", confirm=True,
        ))
        self.assertEqual(result.status, "invalid_input")

    async def test_half_a_window_is_rejected_on_availability(self):
        result = await venue.query(live.VenueQuery(source="venue", day=DAY, start_time="08:00"))
        self.assertEqual(result.status, "invalid_input")

    async def test_bad_day_is_rejected(self):
        result = await venue.query(live.VenueQuery(source="venue", day="2042-13-45"))
        self.assertEqual(result.status, "invalid_input")

    async def test_cancel_allows_direct_submit_without_confirm_flag(self):
        self.assertTrue(live.VenueQuery(
            source="venue", operation="cancel", day=DAY, appointment_id="981155",
        ).confirm)

    async def test_cancel_needs_an_appointment_id(self):
        result = await venue.query(live.VenueQuery(
            source="venue", operation="cancel", day=DAY, confirm=True,
        ))
        self.assertEqual(result.status, "invalid_input")


class AppointmentTest(unittest.TestCase):
    def test_current_shape_is_parsed(self):
        rows = venue.appointments_from(venue.envelope(json.dumps(APPOINTMENTS)))
        self.assertEqual([row.id for row in rows], ["981155", "892645"])
        first = rows[0]
        self.assertEqual((first.venue, first.status, first.can_cancel),
                         ("4号场地", "已预约", True))
        self.assertEqual(first.summary, "12-07 08:00-09:00")
        period = first.periods[0]
        self.assertEqual((period.detail_id, period.date, period.label), (1184239, "2026-12-07", "08:00-09:00"))
        self.assertEqual((period.starts_at, period.ends_at), ("08:00", "09:00"))

    def test_uncancellable_appointment_is_flagged(self):
        rows = venue.appointments_from(venue.envelope(json.dumps(APPOINTMENTS)))
        self.assertFalse(rows[1].can_cancel)

    def test_legacy_detail_shape_still_parses(self):
        legacy = {"e": "OK", "d": {"data": [{"id": 1, "status": 3, "detail": {
            "1059": [{"id": 1184239, "date": "2026-12-07", "start_time": "08:00:00",
                      "end_time": "09:00:00", "str_time": "08:00-09:00", "is_cancel": 1}]}}]}}
        rows = venue.appointments_from(venue.envelope(json.dumps(legacy)))
        self.assertEqual(rows[0].periods[0].detail_id, 1184239)
        self.assertTrue(rows[0].can_cancel)


class CancelTest(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_posts_every_cancellable_detail(self):
        page = FakePage({venue.APPOINTMENT_PATH: APPOINTMENTS},
                        {venue.APPOINTMENT_CANCEL_PATH: {"e": "OK", "d": None}})
        result = await venue.cancel(page, "981155")
        self.assertEqual((result.status, result.cancelled), ("ok", True))
        fields = page.calls[-1][1]
        self.assertEqual(fields["appointment_id"], "981155")
        self.assertEqual(json.loads(fields["appointment_detail_id"]), [1184239])

    async def test_uncancellable_appointment_is_not_posted(self):
        page = FakePage({venue.APPOINTMENT_PATH: APPOINTMENTS},
                        {venue.APPOINTMENT_CANCEL_PATH: {"e": "OK", "d": None}})
        result = await venue.cancel(page, "892645")
        self.assertEqual((result.status, result.cancelled), ("unavailable", False))
        self.assertFalse(any(isinstance(call, list) for call in page.calls))

    async def test_unknown_appointment_is_empty_not_an_error(self):
        page = FakePage({venue.APPOINTMENT_PATH: APPOINTMENTS})
        result = await venue.cancel(page, "1")
        self.assertEqual(result.status, "empty")

    async def test_server_rejection_keeps_the_message(self):
        page = FakePage({venue.APPOINTMENT_PATH: APPOINTMENTS},
                        {venue.APPOINTMENT_CANCEL_PATH: {"e": "ERR", "m": "已超过可取消时间"}})
        result = await venue.cancel(page, "981155")
        self.assertEqual((result.status, result.cancelled), ("rejected", False))
        self.assertIn("可取消时间", result.message)
