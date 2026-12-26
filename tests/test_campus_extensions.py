import json
import unittest

import httpx

from fdu_mcp import bus, library_occupancy, school_notices
from fdu_mcp.parsers import SourceError


class CampusExtensionsTest(unittest.TestCase):
    def test_parse_and_filter_bus_schedule(self):
        body = json.dumps({
            "e": 0,
            "d": {
                "data": [
                    {
                        "lists": [
                            {"start": "邯郸校区", "end": "江湾校区", "stime": "7:30", "etime": "17:10"},
                            {"start": "邯郸", "end": "枫林", "stime": "08:00", "etime": ""},
                        ]
                    }
                ]
            },
        })
        trips = bus.parse_bus_schedule(body)
        self.assertEqual(len(trips), 3)
        self.assertEqual((trips[0].from_campus, trips[0].to_campus, trips[0].depart_at), ("邯郸", "江湾", "07:30"))
        filtered = bus.filter_trips(trips, from_campus="江湾", to_campus="邯郸", after_time="12:00")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].depart_at, "17:10")

    def test_parse_library_occupancy(self):
        body = json.dumps({
            "code": "1",
            "data": [
                {"campusName": "理科图书馆", "inNum": "320", "canInNumb": 180, "libraryOpenTime": "08:00-22:00"},
                {"campusName": "文科图书馆", "inNum": 210, "canInNumb": 290, "libraryOpenTime": "08:00-22:00"},
            ],
        })
        halls = library_occupancy.parse_occupancy(body)
        self.assertEqual(len(halls), 2)
        self.assertEqual((halls[0].name, halls[0].inside, halls[0].remaining, halls[0].capacity),
                         ("理科图书馆", 320, 180, 500))

        with self.assertRaises(SourceError):
            library_occupancy.parse_occupancy(json.dumps({"code": "0", "data": []}))

    def test_school_notices_sources_and_parsing(self):
        self.assertEqual(school_notices.find_source("未来信息").id, "fit")
        self.assertEqual(school_notices.find_source("研院").id, "gs")
        self.assertGreaterEqual(len(school_notices.SOURCES), 40)

        html = """
        <ul>
          <li><a href="/2026/1205/c1a1/page.htm">关于2026年秋季学期期末考试安排的通知</a><span>2026-12-05</span></li>
          <li><a href="/2026/1130/c1a2/page.htm">关于开展评奖评优工作的通知</a><span>2026-11-30</span></li>
        </ul>
        """
        items = school_notices.parse_notice_list(html, "https://gs.fudan.edu.cn/tzgg/list.htm")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].date, "2026-12-05")

        detail = school_notices.parse_notice_detail(
            """
            <html><head><title>测试通知 - 复旦大学</title></head><body>
            <h1 class="arti_title">关于期末安排的通知</h1>
            <div class="arti_metas">发布日期：2026-12-05</div>
            <div class="wp_articlecontent"><p>请各位同学按时参加考试，具体见附件说明文档。</p><a href="/files/plan.pdf">考试安排表</a><a href="https://example.invalid/extra.pdf">外部附件</a></div>
            </body></html>
            """,
            "https://gs.fudan.edu.cn/2026/1205/page.htm",
        )
        self.assertEqual((detail.status, detail.date, len(detail.attachments)), ("ok", "2026-12-05", 1))


class SchoolNoticeRequestTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_follows_same_source_https_redirects(self):
        urls = []

        def respond(request):
            urls.append(str(request.url))
            if request.url.path == "/old":
                return httpx.Response(302, headers={"Location": "/article"})
            return httpx.Response(200, text="<h1>复旦通知</h1>")

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            response = await school_notices._fetch_notice(client, "https://gs.fudan.edu.cn/old")
            self.assertEqual(response.status_code, 200)
            for url in (
                "http://gs.fudan.edu.cn/old",
                "https://gs.fudan.edu.cn:8443/old",
                "https://ehall.fudan.edu.cn/old",
            ):
                with self.subTest(url=url), self.assertRaises(SourceError) as error:
                    await school_notices._fetch_notice(client, url)
                self.assertEqual(error.exception.status, "invalid_input")
        self.assertEqual(urls, ["https://gs.fudan.edu.cn/old", "https://gs.fudan.edu.cn/article"])

    async def test_redirect_to_another_host_is_never_requested(self):
        urls = []

        def respond(request):
            urls.append(str(request.url))
            return httpx.Response(302, headers={"Location": "https://example.invalid/article"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with self.assertRaises(SourceError) as error:
                await school_notices._fetch_notice(client, "https://gs.fudan.edu.cn/old")
        self.assertEqual(error.exception.status, "request_failed")
        self.assertEqual(urls, ["https://gs.fudan.edu.cn/old"])
