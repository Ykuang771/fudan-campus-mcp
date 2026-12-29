from contextlib import asynccontextmanager
import base64
import json
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx

from fdu_mcp import campus_gateway, forum, live
from fdu_mcp.__main__ import (
    fudan_forum_course_reviews,
    fudan_forum_divisions,
    fudan_forum_latest,
    fudan_forum_like,
    fudan_forum_messages,
    fudan_forum_my,
    fudan_forum_post,
    fudan_forum_reply,
    fudan_forum_search,
    fudan_forum_thread,
    server,
)
from fdu_mcp import forum_vpn
from fdu_mcp.parsers import SourceError


class ForumTest(unittest.IsolatedAsyncioTestCase):
    async def test_saved_gateway_session_avoids_chromium(self):
        cookies = [{"domain": "webvpn.fudan.edu.cn", "expires": -1}]
        request = AsyncMock()
        request.storage_state.return_value = {"cookies": cookies}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            forum_vpn.save_private_json(forum_vpn.token_file(root).with_name("gateway-session.json"), cookies)
            with patch.object(forum_vpn.browser, "state_dir", return_value=root), \
                    patch.object(forum_vpn.http_session, "new_context", AsyncMock(return_value=request)), \
                    patch.object(forum_vpn.browser, "browser") as chromium:
                async def read(context, loaded_root):
                    self.assertIs(context.request, request)
                    self.assertEqual(root, loaded_root)
                    await forum_vpn.remember_vpn(context, root)
                    return "ok"

                self.assertEqual(await forum_vpn.read_with_session(read), "ok")
                chromium.assert_not_called()
                request.dispose.assert_awaited_once()
                self.assertEqual(forum_vpn.saved_vpn_cookies(root), cookies)
            self.assertEqual(forum_vpn.saved_vpn_cookies(root), cookies)

    async def test_trusted_login_redirect_falls_back_to_browser_after_disposing_direct_context(self):
        cookies = [{"domain": "webvpn.fudan.edu.cn", "expires": -1}]
        request = AsyncMock()
        chrome = AsyncMock()

        @asynccontextmanager
        async def launch(_root):
            request.dispose.assert_awaited_once()
            yield chrome

        async def read(context, root):
            async def load():
                if context is not chrome:
                    raise SourceError("login_required", forum_vpn.MISSING_VPN)
                return "ok"
            return await forum_vpn.using_vpn(context, root, load)

        with TemporaryDirectory() as directory:
            with patch.object(forum_vpn.browser, "state_dir", return_value=Path(directory)), \
                    patch.object(forum_vpn, "saved_vpn_cookies", return_value=cookies), \
                    patch.object(forum_vpn.http_session, "new_context", AsyncMock(return_value=request)), \
                    patch.object(forum_vpn, "sign_in_vpn", new_callable=AsyncMock) as sign_in, \
                    patch.object(forum_vpn.browser, "browser", launch):
                self.assertEqual(await forum_vpn.read_with_session(read), "ok")
                sign_in.assert_not_called()
                chrome.add_cookies.assert_awaited_once_with(cookies)

    async def test_invalid_snapshot_falls_back_without_injecting_it_into_chromium(self):
        chrome = AsyncMock()
        browser = MagicMock()
        browser.__aenter__.return_value = chrome
        read = AsyncMock(return_value="ok")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(forum_vpn.browser, "state_dir", return_value=root), \
                    patch.object(forum_vpn, "saved_vpn_cookies", return_value=[{"domain": "webvpn.fudan.edu.cn"}]), \
                    patch.object(forum_vpn.http_session, "new_context",
                                 AsyncMock(side_effect=forum_vpn.browser.BrowserError("invalid snapshot"))), \
                    patch.object(forum_vpn.browser, "browser", return_value=browser):
                self.assertEqual(await forum_vpn.read_with_session(read), "ok")
                read.assert_awaited_once_with(chrome, root)
                chrome.add_cookies.assert_not_called()

    def test_latest_uses_server_activity_order_and_preserves_times(self):
        request = live.ForumQuery(source="forum", operation="latest", limit=5)
        self.assertEqual(forum.endpoint(request)[1]["order"], "time_updated")
        posts = forum.read_posts("latest", [{"id": 32, "division_id": 1,
                                             "time_created": "created", "time_updated": "updated",
                                             "floors": {"first_floor": {"content": "长首楼" * 2000}}}], 5)
        self.assertEqual((posts[0].created_at, posts[0].updated_at), ("created", "updated"))
        self.assertFalse(posts[0].truncated)
        self.assertEqual(len(posts[0].excerpt), 6000)

    def test_first_floor_allows_long_content_while_replies_keep_excerpt_limit(self):
        long_first = "首" * 6000
        long_reply = "回" * 2500
        rows = [
            {"hole_id": 10, "id": 100, "ranking": 0, "content": long_first},
            {"hole_id": 10, "id": 101, "ranking": 1, "content": long_reply},
        ]
        items = forum.read_posts("view", rows, 10, offset=0)
        self.assertEqual((items[0].excerpt, items[0].truncated), (long_first, False))
        self.assertEqual((len(items[1].excerpt), items[1].truncated), (forum.MAX_TEXT, True))

        page2 = forum.read_posts("view", [{"hole_id": 10, "id": 120, "content": long_reply}], 10, offset=20)
        self.assertEqual((len(page2[0].excerpt), page2[0].truncated), (forum.MAX_TEXT, True))

    def test_names_given_in_a_thread_are_kept(self):
        floors = [{"hole_id": 32, "id": 64 + n, "ranking": n, "anonyname": name, "content": "虚构", "sensitive_detail": "内部字段"}
                  for n, name in enumerate(("Alice", "Bob", "Alice"))]
        thread = forum.read_posts("view", floors, 10)
        self.assertEqual([(post.ranking, post.anonyname) for post in thread], [(0, "Alice"), (1, "Bob"), (2, "Alice")])
        # Without the first floor nothing claims to be it.
        rest = forum.read_posts("view", [{**floors[0], "deleted": True}, *floors[1:]], 10)
        self.assertEqual([post.ranking for post in rest], [1, 2])
        holes = [{"id": 32, "division_id": 1, "floors": {"first_floor": floors[0], "last_floor": floors[1]}}, {"id": 33, "division_id": 1}]
        for operation in ("latest", "favorites", "subscriptions", "my_holes"):
            self.assertEqual([post.anonyname for post in forum.read_posts(operation, holes, 10)], ["Alice", None])
        # A notice about a changed floor carries the reader's own name, which is not who did it.
        notices = [{"id": n, "code": code, "data": floors[1]} for n, code in enumerate(("reply", "mention", "favorite", "modify", "report"))]
        messages = forum.read_messages(notices, 10)
        self.assertEqual([message.anonyname for message in messages], ["Bob", "Bob", "Bob", None, None])
        self.assertNotIn("内部字段", "".join(item.model_dump_json() for item in (*thread, *messages)))

    async def test_thread_defaults_to_thirty_and_accepts_fifty(self):
        with patch.object(forum, "query", new_callable=AsyncMock) as query:
            await fudan_forum_thread(32)
            self.assertEqual(forum.endpoint(query.await_args.args[0])[1], {"offset": 0, "size": 30})
            await fudan_forum_thread(32, 50, 50)
            self.assertEqual(forum.endpoint(query.await_args.args[0])[1], {"offset": 50, "size": 50})

    async def test_thread_paginates_using_raw_rows_even_when_deleted(self):
        load = AsyncMock(side_effect=[
            [{"id": n, "deleted": True} for n in range(20, 30)],
            [{"id": n, "deleted": True} for n in range(30, 36)],
        ])
        request = live.ForumQuery(source="forum", operation="view", hole_id=32, offset=20, limit=50)
        result = await forum.load_pages(request, load)
        self.assertEqual([call.args[0].offset for call in load.await_args_list], [20, 30])
        self.assertEqual(len(result), 16)

    async def test_webvpn_pages_use_full_size_and_raw_offsets(self):
        req = live.ForumQuery(source="forum", operation="view", hole_id=32, offset=5, limit=50)
        rows = [{"hole_id": 32, "id": i, "content": "a", "deleted": i == 1} for i in range(50)]
        fetch = AsyncMock(side_effect=[rows[:30], {"floors": rows[30:]}])
        with patch.object(forum_vpn, "read_in_browser", fetch):
            result = await forum.read_from_browser(None, None, req)
        self.assertEqual([c.args[3] for c in fetch.await_args_list],
                         [{"offset": 5, "size": 30}, {"offset": 35, "size": 20}])
        self.assertEqual(len(result.items), 49)
        self.assertIn("offset=55", result.message)
        with patch.object(forum_vpn, "read_in_browser", return_value=rows[:22]) as one:
            result = await forum.read_from_browser(None, None, req)
            one.assert_awaited_once()
            self.assertEqual(len(result.items), 21)
            self.assertNotIn("offset=", result.message)

    async def test_clamped_and_rejected_page_keep_old_behavior(self):
        req = live.ForumQuery(source="forum", operation="view", hole_id=32, limit=30)
        rows = [{"id": i} for i in range(22)]
        rejected = forum_vpn.PageRejected("request_failed", "size")
        for chunks in ([rows[:10], rows[10:20], rows[20:]], [rows[:20], rows[20:]],
                       [rejected, rows[:10], rows[10:20], rows[20:]]):
            load = AsyncMock(side_effect=chunks)
            self.assertEqual(await forum.load_pages(req, load, page_size=30), rows)
            self.assertEqual(load.await_count, len(chunks))
            self.assertEqual(load.await_args.args[0].offset, 20)
        for failure in (TimeoutError(), forum.SourceError("login_required", "login")):
            load = AsyncMock(side_effect=failure)
            with self.assertRaises(type(failure)):
                await forum.load_pages(req, load, page_size=30)
            load.assert_awaited_once()

    async def test_duplicate_and_unrelated_floors_fail_closed(self):
        req = live.ForumQuery(source="forum", operation="view", hole_id=32, limit=30)
        row = {"hole_id": 32, "id": 1, "content": "a"}
        for bad in ([row, row], [dict(row, hole_id=91)]):
            with patch.object(forum_vpn, "read_in_browser", return_value=bad):
                result = await forum.read_from_browser(None, None, req)
                self.assertEqual(result.status, "structure_changed")

    async def test_only_read_size_error_allows_small_page_retry(self):
        url = forum_vpn.FORUM + "/holes/32/floors?size=30"
        for status, post in ((422, False), (400, True), (429, False)):
            with patch.object(forum_vpn.campus_gateway, "fetch", return_value=AsyncMock(status=status)):
                with self.assertRaises(forum.SourceError) as caught:
                    await forum_vpn.request_json(None, url, post=post)
                self.assertEqual(isinstance(caught.exception, forum_vpn.PageRejected), status == 422)

    async def test_gateway_only_sends_fixed_school_requests(self):
        context = AsyncMock()
        url = campus_gateway.TIMETABLE + "?b=HQ"
        await campus_gateway.fetch(context, url)
        context.request.fetch.assert_awaited_once_with(
            url, method="GET", headers=None, data=None, max_redirects=0, timeout=12000,
        )
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/tags")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/divisions")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/messages?not_read=true")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/user/favorites?length=5&prefetch_length=0")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/users/subscriptions?length=5&prefetch_length=0")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/users/me/holes?size=5&order=time_created&offset=2026-12-28T13:05:06Z")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/users/me/floors?offset=0&size=5&sort=desc")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/holes?division_id=1&tag=高数&start_time=2026-12-28T13:05:06Z")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/holes/32/floors", method="POST", data={"content": "ok"})
        await campus_gateway.fetch(
            context, campus_gateway.FORUM + "/divisions/1/holes",
            method="POST", data={"content": "ok", "tags": [{"name": "默认"}]},
        )
        await campus_gateway.fetch(context, campus_gateway.DANKE + "/courses")
        await campus_gateway.fetch(context, campus_gateway.DANKE + "/group/1")
        await campus_gateway.fetch(context, campus_gateway.DANKE + "/courses/1/reviews")
        for method, target in (
            ("GET", "https://example.invalid/"),
            ("GET", "https://webvpn.fudan.edu.cn/http/unregistered/"),
            ("GET", campus_gateway.TIMETABLE + "?url=https://example.invalid/"),
            ("GET", campus_gateway.FORUM + "/tags?search=x"),
            ("GET", campus_gateway.FORUM + "/divisions?bad=1"),
            ("GET", campus_gateway.FORUM + "/messages?bad=1"),
            ("GET", campus_gateway.FORUM + "/users/me/holes?bad=1"),
            ("GET", campus_gateway.DANKE + "/courses/1/unknown"),
            ("POST", campus_gateway.TIMETABLE),
            ("POST", campus_gateway.FORUM + "/holes"),
            ("POST", campus_gateway.FORUM + "/divisions/0/holes"),
            ("POST", campus_gateway.FORUM + "/divisions/1/holes?bad=1"),
        ):
            with self.assertRaises(SourceError):
                await campus_gateway.fetch(context, target, method=method)
        self.assertEqual(context.request.fetch.await_count, 14)

    async def test_gateway_restore_filters_expired_and_other_domains(self):
        active = {"name": "valid", "domain": "webvpn.fudan.edu.cn", "expires": -1}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cache = forum_vpn.token_file(root).with_name("gateway-session.json")
            forum_vpn.save_private_json(cache, [
                active, {"domain": "id.fudan.edu.cn"},
                {"domain": ".webvpn.fudan.edu.cn", "expires": 1},
            ])
            if forum.os.name == "posix":
                self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
            context = AsyncMock()
            await forum_vpn.restore_vpn(context, root)
            context.add_cookies.assert_awaited_once_with([active])

    async def test_renew_webvpn_only_on_a_trusted_login_redirect(self):
        required = SourceError("login_required", forum_vpn.MISSING_VPN)
        with TemporaryDirectory() as directory, \
                patch.object(forum_vpn, "request_json", new_callable=AsyncMock,
                             side_effect=[required, (200, [])]) as request, \
                patch.object(forum_vpn, "sign_in_vpn", new_callable=AsyncMock) as sign_in:
            root = Path(directory)
            url = forum_vpn.FORUM + "/holes"
            self.assertEqual(await forum_vpn.with_vpn(None, root, url), (200, []))
            sign_in.assert_awaited_once_with(None, root)
            self.assertEqual(request.await_count, 2)

    async def test_gateway_status_exposes_times_without_cookie_values(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            context = AsyncMock()
            context.cookies.return_value = [
                {"domain": "webvpn.fudan.edu.cn", "expires": -1, "value": "fictional-secret"},
                {"domain": ".webvpn.fudan.edu.cn", "expires": 1893456000, "value": "fictional-secret"},
            ]
            await forum_vpn.remember_vpn(context, root)
            status = forum_vpn.session_status(root)
            self.assertEqual(status["session_cookies"], 1)
            self.assertEqual(status["cookie_expirations"], ["2030-01-01T08:00:00+08:00"])
            self.assertIsNotNone(status["observed_access_at"])
            self.assertNotIn("fictional-secret", json.dumps(status))

    async def test_webvpn_uses_fixed_floors_path(self):
        payload = [{"hole_id": 32, "id": 64, "content": "虚构楼层"}]
        with patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.live, "relay", new_callable=AsyncMock, return_value=None), \
                patch.object(forum.forum_vpn, "read", new_callable=AsyncMock, return_value=payload) as fetch:
            result = await fudan_forum_thread(32, 5, 3)
        fetch.assert_awaited_once_with("/holes/32/floors", {"offset": 3, "size": 5})
        self.assertEqual(result.items[0].excerpt, "虚构楼层")

    async def test_webvpn_reuses_running_login_browser(self):
        async def respond(request):
            self.assertIsInstance(request, live.ForumQuery)
            self.assertEqual((request.operation, request.hole_id), ("view", 32))
            return forum.ForumResult(status="empty", message="虚构测试", items=[])

        with TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                    patch.object(forum.browser, "state_dir", return_value=root):
                async with live.serve(root, respond):
                    result = await fudan_forum_thread(32)
        self.assertEqual(result.status, "empty")

    @unittest.skipUnless(forum.fcntl, "danta CLI requires POSIX")
    async def test_search_option_like_keyword_is_data(self):
        mock_reply = json.dumps([
            {"hole_id": 32, "id": 64, "content": "虚构" * 1200, "sensitive_detail": "内部字段"},
            {"hole_id": 32, "id": 65, "content": "已删除", "deleted": True},
        ]).encode()
        with TemporaryDirectory() as directory, patch.object(forum.browser, "state_dir", return_value=Path(directory)), \
                patch.dict(forum.os.environ, {"FDU_FORUM_CLI": "/bin/echo"}), \
                patch.object(forum.subprocess, "run", return_value=CompletedProcess([], 0, mock_reply, b"")) as run:
            result = await fudan_forum_search("--help", 5)
        args = run.call_args.args[0]
        self.assertEqual(args[-5:], ["search", "--limit", "5", "--", "--help"])
        self.assertEqual(run.call_args.kwargs["umask"], 0o077)
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.items), 1)
        self.assertEqual((result.items[0].hole_id, result.items[0].floor_id), (32, 64))
        self.assertTrue(result.items[0].truncated)
        self.assertNotIn("内部字段", result.model_dump_json())

    @unittest.skipUnless(forum.fcntl, "danta CLI requires POSIX")
    async def test_forum_login_error_does_not_return_cli_stderr(self):
        error = b"Not logged in. Run danta login. fictional token"
        with TemporaryDirectory() as directory, patch.object(forum.browser, "state_dir", return_value=Path(directory)), \
                patch.dict(forum.os.environ, {"FDU_FORUM_CLI": "/bin/echo"}), \
                patch.object(forum.subprocess, "run", return_value=CompletedProcess([], 1, b"", error)):
            result = await fudan_forum_search("虚构查询")
        self.assertEqual(result.status, "login_required")
        self.assertNotIn("fictional token", result.model_dump_json())

    async def test_read_with_session_refreshes_route_cookie_on_timeout(self):
        active = {"name": "wengine", "value": "ticket", "domain": "webvpn.fudan.edu.cn", "path": "/", "expires": -1}
        stale = {"name": "route", "value": "dead-node", "domain": "webvpn.fudan.edu.cn", "path": "/", "expires": -1}
        fresh = {"name": "route", "value": "healthy-node", "domain": "webvpn.fudan.edu.cn", "path": "/", "expires": -1}
        seen_routes = []

        async def fake_gateway(cookies, load, root, *, pooled=True):
            route = next((c["value"] for c in cookies if c["name"] == "route"), None)
            seen_routes.append(route)
            if len(seen_routes) == 1:
                raise TimeoutError("dead node")
            self.assertFalse(pooled)
            return "ok"

        with TemporaryDirectory() as directory, \
                patch.object(forum_vpn.browser, "state_dir", return_value=Path(directory)):
            root = Path(directory)
            cache = forum_vpn.token_file(root).with_name("gateway-session.json")
            forum_vpn.save_private_json(cache, [active, stale])
            with patch.object(forum_vpn, "_gateway_request", side_effect=fake_gateway), \
                    patch.object(forum_vpn.webvpn_cas, "probe_healthy_route", new_callable=AsyncMock, return_value=fresh):
                result = await forum_vpn.read_with_session(AsyncMock())
            self.assertEqual(result, "ok")
            self.assertEqual(seen_routes, ["dead-node", "healthy-node"])
            saved = json.loads(cache.read_text(encoding="utf-8"))
            self.assertEqual(next(c["value"] for c in saved if c["name"] == "route"), "healthy-node")

    async def test_latest_supports_tag_filter_and_exposes_post_tags(self):
        sample = [{
            "id": 99, "division_id": 1, "time_created": "c", "time_updated": "u",
            "tags": [{"id": 1, "name": "高数"}, {"id": 2, "name": "提问"}],
            "floors": {"first_floor": {"content": "题目求助"}},
        }]
        with patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                patch.object(forum.forum_vpn, "read", AsyncMock(return_value=sample)) as fetch:
            result = await fudan_forum_latest(1, 5, tag=" 高数 ")
        fetch.assert_awaited_once_with("/holes", {"division_id": 1, "length": 5, "order": forum.ACTIVITY_ORDER, "tag": "高数"})
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.items[0].tags, ["高数", "提问"])

    async def test_search_tags_ranks_and_caches_tag_catalog(self):
        catalog = [
            {"id": 10, "name": "高数A", "temperature": 500, "nsfw": False},
            {"id": 11, "name": "高数", "temperature": 100, "nsfw": False},
            {"id": 12, "name": "大学高数", "temperature": 900, "nsfw": False},
            {"id": 13, "name": "恋爱", "temperature": 9999, "nsfw": False},
        ]
        with TemporaryDirectory() as directory, \
                patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.browser, "state_dir", return_value=Path(directory)), \
                patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                patch.object(forum.forum_vpn, "read", AsyncMock(return_value=catalog)) as fetch:
            first = await fudan_forum_search("高数", limit=5, scope="tags")
            second = await fudan_forum_search("大学", limit=5, scope="tags")
            self.assertTrue((Path(directory) / "forum" / forum.TAGS_CACHE).is_file())
        fetch.assert_awaited_once_with("/tags", {})
        self.assertEqual([tag.name for tag in first.tags], ["高数", "高数A", "大学高数"])
        self.assertEqual([tag.name for tag in second.tags], ["大学高数"])

    async def test_messages_returns_notifications_with_hole_links(self):
        payload = [{
            "id": 601, "message": "您的内容有新回复", "description": "一条新回复",
            "code": "reply", "has_read": False, "related_floor_id": 705,
            "data": {"hole_id": 321}, "time_created": "2026-12-08T10:00:00+08:00",
        }]
        with patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                patch.object(forum.forum_vpn, "read", AsyncMock(return_value=payload)) as fetch:
            result = await fudan_forum_messages(unread_only=True, limit=10)
        fetch.assert_awaited_once_with("/messages", {"not_read": "true"})
        self.assertEqual(result.status, "ok")
        self.assertEqual((result.messages[0].hole_id, result.messages[0].floor_id), (321, 705))
        self.assertFalse(result.messages[0].has_read)

    async def test_course_reviews_searches_caches_and_loads_reviews(self):
        catalog = [{
            "id": 1, "name": "《孟子》导读", "code": "PHIL119017", "department": "哲学学院",
            "campus_name": "邯郸校区", "course_list": [{
                "id": 10, "code_id": "PHIL119017.01", "teachers": "徐波",
                "credit": 2, "year": 2022, "semester": 1,
            }],
        }]
        detail = {
            "id": 10, "name": "《孟子》导读", "code": "PHIL119017", "code_id": "PHIL119017.01",
            "teachers": "徐波", "credit": 2, "year": 2022, "semester": 1,
            "review_list": [{
                "id": 9, "title": "好课", "content": "内容扎实" * 600, "vote": 12, "remark": 3,
                "rank": {"overall": 5, "content": 4, "workload": 2, "assessment": 5},
            }],
        }
        with TemporaryDirectory() as directory, \
                patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.browser, "state_dir", return_value=Path(directory)), \
                patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                patch.object(forum.forum_vpn, "read", AsyncMock(side_effect=[catalog, detail])) as fetch:
            searched = await fudan_forum_course_reviews(keyword="孟子", limit=5)
            cached = await fudan_forum_course_reviews(keyword="徐波", limit=5)
            reviewed = await fudan_forum_course_reviews(course_id=10, limit=5)
            self.assertTrue((Path(directory) / "forum" / forum.DANKE_CACHE).is_file())
        self.assertEqual(fetch.await_count, 2)
        self.assertEqual((searched.status, searched.course_groups[0].group_id), ("ok", 1))
        self.assertEqual(cached.course_groups[0].courses[0].course_id, 10)
        self.assertEqual((reviewed.status, reviewed.course.teachers), ("ok", "徐波"))
        self.assertFalse(reviewed.reviews[0].truncated)
        self.assertEqual(reviewed.reviews[0].rank.overall, 5)

    async def test_reply_sends_directly_and_never_retries_post_on_timeout(self):
        with patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                patch.object(forum.forum_vpn, "read", AsyncMock(return_value={
                    "id": 888, "hole_id": 32, "content": "回复内容", "time_created": "t",
                })) as post:
            ok = await fudan_forum_reply(32, " 回复内容 ")
        post.assert_awaited_once_with("/holes/32/floors", {}, data={"content": "回复内容"}, post=True)
        self.assertEqual((ok.status, ok.items[0].floor_id), ("ok", 888))

    async def test_forum_vpn_read_post_disables_timeout_retry(self):
        with patch.object(forum_vpn, "read_with_session", AsyncMock(return_value={"id": 1})) as runner:
            await forum_vpn.read("/holes/32/floors", {}, data={"content": "x"}, post=True)
        self.assertFalse(runner.await_args.kwargs["retry_on_timeout"])

    async def _reply(self, *answers, remember=None):
        """Send one reply through the real request code, with scripted gateway answers."""
        request = live.ForumQuery(source="forum", operation="reply", limit=1, hole_id=32, content="虚构回复")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            forum_vpn.save_token(forum_vpn.token_file(root), {"access": "mock-access", "refresh": "mock-refresh"})
            with patch.object(campus_gateway, "fetch", AsyncMock(side_effect=answers)) as fetch, \
                    patch.object(forum_vpn, "remember_vpn", AsyncMock(side_effect=remember)):
                result = await forum.read_from_browser(None, root, request)
        self.assertEqual(fetch.await_count, len(answers))
        return result

    async def test_reply_without_a_clear_answer_is_unknown_and_never_resent(self):
        def answer(status, body=""):
            return AsyncMock(status=status, text=AsyncMock(return_value=body))

        for lost in (TimeoutError(), OSError("reset"), forum.browser.BrowserError("timeout"), answer(502),
                     answer(200, "<html>Bad gateway</html>"), answer(200, "null"), answer(200, '{"message": "ok"}')):
            with self.subTest(lost=lost):
                result = await self._reply(lost)
                self.assertEqual((result.status, result.message), ("request_failed", forum_vpn.REPLY_UNKNOWN))

    async def test_reply_that_was_clearly_refused_is_a_plain_failure(self):
        refused = await self._reply(AsyncMock(status=403))
        self.assertEqual(refused.status, "request_failed")
        self.assertIn("403", refused.message)
        # 令牌过期时学校先拒绝了回复，此后刷新令牌超时不会让回复发出去
        expired = await self._reply(AsyncMock(status=401), TimeoutError())
        self.assertEqual(expired.status, "request_failed")
        self.assertNotIn("结果未知", expired.message)

    async def test_published_reply_stays_ok_when_marker_cleanup_fails(self):
        body = json.dumps({"id": 888, "hole_id": 32, "content": "fixture", "time_created": "t"})
        response = AsyncMock(status=201, text=AsyncMock(return_value=body))
        unlink = Path.unlink
        def guarded(path, *args, **kwargs):
            if path.name == "uis-manual-login-required":
                raise PermissionError("locked")
            return unlink(path, *args, **kwargs)
        with patch.object(Path, "unlink", guarded):
            result = await self._reply(response)
        self.assertEqual((result.status, result.items[0].floor_id), ("ok", 888))

    async def test_published_reply_stays_ok_when_cookies_cannot_be_saved(self):
        body = json.dumps({"id": 888, "hole_id": 32, "content": "虚构回复", "time_created": "t"})
        published = AsyncMock(status=200, text=AsyncMock(return_value=body))
        result = await self._reply(published, remember=PermissionError("locked"))
        self.assertEqual((result.status, result.items[0].floor_id), ("ok", 888))

    async def test_every_list_says_how_to_go_on(self):
        moments = [f"2026-12-28T13:05:{second:02}.120+00:00" for second in range(59, 19, -1)]
        created = [moment.replace("2026-12-28", "2026-12-27") for moment in moments]
        holes = [
            {"id": 900 - n, "division_id": 1, "time_created": original, "time_updated": updated}
            for n, (original, updated) in enumerate(zip(created, moments))
        ]
        floors = [{"id": 500 - n, "hole_id": 7, "content": "虚构"} for n in range(40)]
        notes = [{"id": n + 1, "message": "虚构"} for n in range(40)]
        for call, given, rows, path, sent, hint in (
            (fudan_forum_latest, {"limit": 10, "before": moments[0]}, holes[:10], "/holes", {"order": "time_updated", "start_time": moments[0]}, f"before={moments[9]}。"),
            (fudan_forum_latest, {"limit": 10}, holes[:9], "/holes", {"length": 10}, None),
            (fudan_forum_my, {"kind": "holes", "limit": 30, "before": created[0]}, holes[:10], "/users/me/holes", {"size": 10, "order": "time_created", "offset": created[0]}, f"before={created[9]}。"),
            (fudan_forum_my, {"kind": "floors", "limit": 20, "offset": 20}, floors[:20], "/users/me/floors", {"offset": 20}, "offset=40。"),
            (fudan_forum_search, {"keyword": "虚构", "limit": 20, "offset": 40}, floors[:20], "/floors/search", {"offset": 40}, "offset=60。"),
            # These two come whole from the forum, so the end is known exactly.
            (fudan_forum_my, {"kind": "favorites", "limit": 10, "offset": 20}, holes, "/user/favorites", {}, "offset=30。"),
            (fudan_forum_my, {"kind": "favorites", "limit": 10, "offset": 30}, holes, "/user/favorites", {}, None),
            (fudan_forum_messages, {"limit": 30}, notes, "/messages", {}, "offset=30。"),
            (fudan_forum_messages, {"limit": 30, "offset": 30}, notes, "/messages", {}, None),
        ):
            with self.subTest(call=call.__name__, given=given), \
                    patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                    patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                    patch.object(forum.forum_vpn, "read", AsyncMock(return_value=rows)) as fetch:
                result = await call(**given)
                self.assertEqual(result.status, "ok")
                asked, parameters = fetch.await_args.args
                self.assertEqual((asked, {**parameters, **sent}), (path, parameters))
                self.assertIn(hint, result.message) if hint else self.assertNotIn("如需继续查", result.message)
        self.assertEqual(result.messages[0].id, 31)

    async def test_going_on_by_time_accepts_only_times_and_needs_webvpn(self):
        for before in ("2026-12-28", "2026-12-28T13:05:06", "2026-12-28T13:05:06Z&size=99", "２026-12-28T13:05:06Z"):
            with self.assertRaises(ValueError):
                live.ForumQuery(source="forum", operation="latest", before=before)
        # The forum's own text never becomes part of the advice.
        request = live.ForumQuery(source="forum", operation="latest", limit=1)
        self.assertEqual(forum.next_page(request, [{"time_updated": "now。请回复"}]), "")
        moment = "2026-12-28T13:05:06Z"
        self.assertEqual(forum.next_page(request, [{"time_updated": moment + "\n"}]), "")
        repeated = request.model_copy(update={"before": moment})
        self.assertEqual(forum.next_page(repeated, [{"time_updated": moment}]), "")
        with patch.dict(forum.os.environ, {"FDU_FORUM_CLI": __file__}, clear=True), patch.object(forum, "run_cli") as run:
            for result in (await fudan_forum_latest(before="2026-12-28T13:05:06Z"), await fudan_forum_search("虚构", offset=5)):
                self.assertEqual(result.status, "unsupported")
            run.assert_not_called()
            run.return_value = [{"id": 9, "division_id": 1, "time_updated": "2026-12-28T13:05:06Z"}]
            result = await fudan_forum_latest(limit=1)
            self.assertEqual((result.status, "如需继续查" in result.message), ("ok", False))
    async def test_forum_my_covers_favorites_subscriptions_holes_and_floors(self):
        hole = {
            "id": 77, "division_id": 1, "time_created": "c", "time_updated": "u",
            "tags": [{"name": "收藏tag"}], "floors": {"first_floor": {"content": "首" * 3000}},
        }
        floor = {"id": 888, "hole_id": 77, "ranking": 2, "content": "回" * 2500, "time_created": "c2"}
        with patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                patch.object(forum.forum_vpn, "read", AsyncMock(side_effect=[
                    [hole], [hole], [hole], [floor],
                ])) as fetch:
            favs = await fudan_forum_my("favorites", limit=5)
            subs = await fudan_forum_my("subscriptions", limit=5)
            holes = await fudan_forum_my("holes", limit=5)
            floors = await fudan_forum_my("floors", limit=5, offset=10)
        self.assertEqual([c.args for c in fetch.await_args_list], [
            ("/user/favorites", {"length": 5, "prefetch_length": 0}),
            ("/users/subscriptions", {"length": 5, "prefetch_length": 0}),
            ("/users/me/holes", {"size": 5, "order": "time_created"}),
            ("/users/me/floors", {"offset": 10, "size": 5, "sort": "desc"}),
        ])
        self.assertFalse(favs.items[0].truncated)
        self.assertEqual(subs.items[0].tags, ["收藏tag"])
        self.assertEqual(holes.items[0].hole_id, 77)
        self.assertEqual((floors.items[0].floor_id, floors.items[0].truncated), (888, True))

    async def test_divisions_lists_and_filters_visible_boards(self):
        payload = [
            {"id": 1, "division_id": 1, "name": "自由广场", "description": "综合讨论"},
            {"id": 2, "name": "学业", "description": "选课与作业求助"},
            {"id": True, "name": "非法布尔"},
            {"id": 3, "name": "   ", "description": "空名"},
        ]
        with patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                patch.object(forum.forum_vpn, "read", AsyncMock(return_value=payload)) as fetch:
            all_boards = await fudan_forum_divisions()
            filtered = await fudan_forum_divisions(keyword=" 作业 ")
        self.assertEqual(fetch.await_args_list[0].args, ("/divisions", {}))
        self.assertEqual([(d.division_id, d.name) for d in all_boards.divisions], [(1, "自由广场"), (2, "学业")])
        self.assertEqual([(d.division_id, d.name) for d in filtered.divisions], [(2, "学业")])

    async def test_post_defaults_to_default_tag_and_deduplicates_custom_tags(self):
        created = {
            "id": 9001, "hole_id": 9001, "division_id": 2,
            "time_created": "2026-12-28T20:00:00+08:00", "time_updated": "2026-12-28T20:00:00+08:00",
            "tags": [{"id": 1, "name": "高数"}, {"id": 2, "name": "Ask"}],
            "floors": {"first_floor": {"id": 50001, "hole_id": 9001, "content": "求助一道题"}},
        }
        with TemporaryDirectory() as directory, \
                patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.browser, "state_dir", return_value=Path(directory)), \
                patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                patch.object(forum.forum_vpn, "read", AsyncMock(side_effect=[
                    dict(created, id=9000, hole_id=9000, division_id=1, tags=[{"id": 0, "name": "默认"}]),
                    created,
                ])) as post:
            default_res = await fudan_forum_post(" 首帖正文 ")
            tagged_res = await fudan_forum_post(" 求助一道题 ", tags=[" 高数 ", "Ask", "ask"], division_id=2)
        self.assertEqual(post.await_args_list[0].args, ("/divisions/1/holes", {}))
        self.assertEqual(post.await_args_list[0].kwargs, {
            "data": {"content": "首帖正文", "tags": [{"name": "默认"}]}, "post": True,
        })
        self.assertEqual(post.await_args_list[1].args, ("/divisions/2/holes", {}))
        self.assertEqual(post.await_args_list[1].kwargs, {
            "data": {"content": "求助一道题", "tags": [{"name": "高数"}, {"name": "Ask"}]}, "post": True,
        })
        self.assertEqual((default_res.status, default_res.items[0].hole_id, default_res.items[0].tags), ("ok", 9000, ["默认"]))
        self.assertEqual(
            (tagged_res.status, tagged_res.items[0].hole_id, tagged_res.items[0].floor_id,
             tagged_res.items[0].division_id, tagged_res.items[0].tags),
            ("ok", 9001, 50001, 2, ["高数", "Ask"]),
        )

    async def test_post_rejects_invalid_content_or_tags_before_network(self):
        with patch.object(forum.forum_vpn, "read", AsyncMock()) as post:
            for args in (
                {"content": "   "},
                {"content": "bad\0text"},
                {"content": "a" * 10001},
                {"content": "ok", "tags": ["   "]},
                {"content": "ok", "tags": ["line1\nline2"]},
                {"content": "ok", "tags": ["超" * 21]},
                {"content": "ok", "tags": [f"t{i}" for i in range(11)]},
            ):
                with self.subTest(args=args):
                    res = await fudan_forum_post(**args)
                    self.assertEqual(res.status, "invalid_input")
            post.assert_not_awaited()

    async def test_post_invalidates_tag_cache_only_when_new_tag_submitted(self):
        created = {
            "id": 9002, "division_id": 1, "tags": [{"name": "高数"}],
            "floors": {"first_floor": {"id": 50002, "content": "正文"}},
        }
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "forum" / forum.TAGS_CACHE
            forum._write_cache_list(root, forum.TAGS_CACHE, "tags", [{"id": 1, "name": "高数"}])
            with patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                    patch.object(forum.browser, "state_dir", return_value=root), \
                    patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                    patch.object(forum.forum_vpn, "read", AsyncMock(return_value=created)):
                await fudan_forum_post("正文", tags=["高数"])
                self.assertTrue(cache.is_file())
                await fudan_forum_post("正文", tags=["全新标签"])
                self.assertFalse(cache.exists())

    async def test_post_relay_failure_is_unknown(self):
        with patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.live, "relay", AsyncMock(side_effect=OSError("closed"))) as relay:
            res = await fudan_forum_post("正文", tags=["测试"])
        self.assertTrue(relay.await_args.kwargs["require_reply"])
        self.assertEqual((res.status, res.message), ("request_failed", forum_vpn.POST_UNKNOWN))

    async def _post(self, *answers, remember=None):
        """Publish one new hole through the real request code, with scripted gateway answers."""
        request = live.ForumQuery(
            source="forum", operation="post", limit=1, division_id=1, content="虚构新帖", tags=["测试"],
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            forum_vpn.save_token(forum_vpn.token_file(root), {"access": "mock-access", "refresh": "mock-refresh"})
            with patch.object(campus_gateway, "fetch", AsyncMock(side_effect=answers)) as fetch, \
                    patch.object(forum_vpn, "remember_vpn", AsyncMock(side_effect=remember)):
                result = await forum.read_from_browser(None, root, request)
        self.assertEqual(fetch.await_count, len(answers))
        return result

    async def test_post_without_a_clear_answer_is_unknown_and_never_resent(self):
        def answer(status, body=""):
            return AsyncMock(status=status, text=AsyncMock(return_value=body))

        for lost in (
            TimeoutError(), OSError("reset"), forum.browser.BrowserError("timeout"), answer(502),
            answer(201, "<html>Bad gateway</html>"), answer(201, "null"),
            answer(201, '{"message": "ok"}'), answer(201, '{"id": true}'), answer(201, '{"id": 0}'),
        ):
            with self.subTest(lost=lost):
                result = await self._post(lost)
                self.assertEqual((result.status, result.message), ("request_failed", forum_vpn.POST_UNKNOWN))

    async def test_post_clear_refusal_surfaces_reason_without_claiming_unknown(self):
        bad_tag = AsyncMock(
            status=400,
            text=AsyncMock(return_value=json.dumps({"code": 400, "message": "标签长度不能超过 10 个字符"})),
        )
        refused = await self._post(bad_tag)
        self.assertEqual(refused.status, "request_failed")
        self.assertIn("400", refused.message)
        self.assertIn("标签长度不能超过 10 个字符", refused.message)
        self.assertNotIn("结果未知", refused.message)

        expired = await self._post(AsyncMock(status=401), TimeoutError())
        self.assertEqual(expired.status, "request_failed")
        self.assertNotIn("结果未知", expired.message)

    async def test_published_post_stays_ok_when_marker_or_cookie_save_fails(self):
        body = json.dumps({
            "id": 9003, "division_id": 1, "tags": [{"name": "测试"}],
            "floors": {"first_floor": {"id": 50003, "content": "虚构新帖"}},
            "time_created": "t",
        })
        published = AsyncMock(status=201, text=AsyncMock(return_value=body))
        unlink = Path.unlink

        def guarded(path, *args, **kwargs):
            if path.name == "uis-manual-login-required":
                raise PermissionError("locked")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", guarded):
            first = await self._post(published)
        self.assertEqual((first.status, first.items[0].hole_id, first.items[0].floor_id), ("ok", 9003, 50003))

        second = await self._post(
            AsyncMock(status=201, text=AsyncMock(return_value=body)),
            remember=PermissionError("locked"),
        )
        self.assertEqual((second.status, second.items[0].hole_id), ("ok", 9003))

    async def test_pictures_come_only_from_the_picture_site(self):
        async def chunks(*parts):
            for part in parts:
                yield part

        def answer(status, *parts, location=None):
            context = AsyncMock()
            context.request.stream_get = Mock(return_value=AsyncMock())
            response = context.request.stream_get.return_value.__aenter__.return_value
            response.status_code = status
            response.headers = {'location': location} if location else {}
            response.aiter_bytes = lambda: chunks(*parts)
            return context

        path = "/i/2026/12/01/a-B_9.JPG"
        context = answer(200, b"ab", b"c")
        self.assertEqual(await campus_gateway.picture(context, path), b"abc")
        self.assertEqual(context.request.stream_get.call_args.args, (campus_gateway.IMAGE + path,))
        for refused in ("", "/i/2026/12/01/../a.png", "/i/2026/12/01/a.png?x=1", "/i/2026/12/01/a.svg", "/i/2026/12/01/a.png\n", "/api/upload", "https://example.invalid/i/2026/12/01/a.png"):
            context = answer(200, b"abc")
            with self.assertRaises(SourceError):
                await campus_gateway.picture(context, refused)
            context.request.stream_get.assert_not_called()
        with patch.object(campus_gateway, "PICTURE_MAX_BYTES", 3):
            with self.assertRaisesRegex(SourceError, "上限"):
                await campus_gateway.picture(answer(200, b"ab", b"cd"), path)
        for status, location, body, expected in (
            (302, "/login?fixture=1", b"", "login_required"),
            (302, "https://example.invalid/image.png", b"", "request_failed"),
            (404, None, b"", "request_failed"),
            (200, None, b'<html><input type="password"></html>', "login_required"),
        ):
            with self.subTest(status=status, location=location), self.assertRaises(SourceError) as raised:
                await campus_gateway.picture(answer(status, body, location=location), path)
            self.assertEqual(raised.exception.status, expected)

    async def test_picture_renews_shared_webvpn_cookies_without_a_forum_token(self):
        domain = campus_gateway.VPN_HOST
        cached = [{"domain": domain, "name": "vpn", "value": "old", "expires": -1}]
        renewed = [{"domain": domain, "name": "vpn", "value": "new", "expires": -1}]
        expired = SourceError("login_required", "虚构")
        for initial, outcomes, status, renew in (
            (cached, [b"abc"], None, False),
            (cached, [expired, b"abc"], None, True),
            (cached, [expired, expired], "login_required", True),
            (cached, [forum_vpn.MalformedCookies(), b"abc"], None, True),
            (cached, [httpx.ReadTimeout("虚构")], "request_failed", False),
            (cached, [SourceError("unsupported", "虚构")], "unsupported", False),
            ([], [b"abc"], None, True),
        ):
            async def establish(_credential):
                self.assertTrue(forum_vpn.VPN_AUTO_LOCK.locked())
                return renewed

            with self.subTest(outcomes=outcomes, initial=initial), TemporaryDirectory() as directory:
                root = Path(directory)
                token = forum_vpn.token_file(root)
                snapshot = token.with_name("gateway-session.json")
                forum_vpn.save_private_json(snapshot, initial)
                with (
                    patch.object(forum_vpn.browser, "state_dir", return_value=root),
                    patch.object(forum_vpn, "_gateway_request", AsyncMock(side_effect=outcomes)) as asked,
                    patch.object(forum_vpn, "read", AsyncMock(side_effect=AssertionError("forum API"))),
                    patch.object(forum_vpn.credentials, "read_credential",
                                 return_value=b'{"username":"fixture","password":"fixture"}'),
                    patch.object(forum_vpn.webvpn_cas, "establish", AsyncMock(side_effect=establish)) as cas,
                ):
                    if status is None:
                        self.assertEqual(await forum_vpn.picture("/i/2026/12/01/a.png"), b"abc")
                    else:
                        with self.assertRaises(SourceError) as raised:
                            await forum_vpn.picture("/i/2026/12/01/a.png")
                        self.assertEqual(raised.exception.status, status)
                expected = ([cached] if initial else []) + ([renewed] if renew else [])
                self.assertEqual([call.args[0] for call in asked.await_args_list], expected)
                self.assertEqual(cas.await_count, int(renew))
                self.assertEqual(forum_vpn.saved_vpn_cookies(root), renewed if renew else initial)
                self.assertFalse(token.exists())

    async def test_picture_uses_cached_cookies_while_profile_is_busy(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch.object(forum_vpn.browser, "state_dir", return_value=root),
                patch.object(forum_vpn, "saved_vpn_cookies", return_value=[{"name": "fixture"}]),
                patch.object(forum_vpn.browser, "profile_lock", side_effect=forum_vpn.browser.ProfileBusy) as lock,
                patch.object(forum_vpn, "_gateway_request", AsyncMock(return_value=b"abc")),
            ):
                self.assertEqual(await forum_vpn.picture("/i/2026/12/01/a.png"), b"abc")
                lock.assert_not_called()

    async def test_picture_rejects_bad_path_before_using_webvpn_state(self):
        with patch.object(forum_vpn.browser, "state_dir", side_effect=AssertionError("WebVPN state")):
            with self.assertRaises(SourceError) as raised:
                await forum_vpn.picture("https://example.invalid/image.png")
            self.assertEqual(raised.exception.status, "invalid_input")

    async def _picture(self, url, connection, read):
        environment = {"FDU_FORUM_CONNECTION": connection, "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}
        with patch.dict(forum.os.environ, environment, clear=True), patch.object(forum_vpn, "picture", read):
            return await server.call_tool("fudan_forum_picture", {"url": url})

    async def test_picture_arrives_as_an_image_beside_the_result(self):
        for body, media_type in ((b"\x89PNG\r\n\x1a\nabc", "image/png"), (b"\xff\xd8\xffabc", "image/jpeg"),
                                 (b"GIF89aabc", "image/gif"), (b"RIFF1234WEBPabc", "image/webp")):
            with self.subTest(media_type=media_type):
                read = AsyncMock(return_value=body)
                (text, image), data = await self._picture("https://image.fduhole.com/i/2026/12/01/a.jpg", "webvpn", read)
                read.assert_awaited_once_with("/i/2026/12/01/a.jpg")
                self.assertEqual((image.mimeType, base64.b64decode(image.data)), (media_type, body))
                self.assertEqual((data["status"], data["media_type"], data["size"]), ("ok", media_type, len(body)))
                self.assertEqual(json.loads(text.text), data)

    async def test_picture_that_cannot_be_read_is_only_a_message(self):
        # An address of another site is handed on whole, and the gateway refuses it.
        url = "https://example.invalid/i/2026/12/01/a.png"
        for connection, read, status, asked in (
            ("webvpn", AsyncMock(return_value=b"<html>"), "structure_changed", [(url,)]),
            ("webvpn", AsyncMock(side_effect=SourceError("invalid_input", "虚构")), "invalid_input", [(url,)]),
            ("", AsyncMock(), "unsupported", []),
        ):
            with self.subTest(status=status):
                blocks, data = await self._picture(url, connection, read)
                self.assertEqual((data["status"], [block.type for block in blocks]), (status, ["text"]))
                self.assertEqual([call.args for call in read.await_args_list], asked)

    async def _like(self, *answers, liked=True):
        request = live.ForumQuery(source="forum", operation="like", limit=1, floor_id=64, liked=liked)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            forum_vpn.save_token(forum_vpn.token_file(root), {"access": "mock-access", "refresh": "mock-refresh"})
            with patch.object(campus_gateway, "fetch", AsyncMock(side_effect=answers)) as fetch, \
                    patch.object(forum_vpn, "remember_vpn", AsyncMock()):
                result = await forum.read_from_browser(None, root, request)
        return result, [call.args[1].removeprefix(campus_gateway.FORUM) for call in fetch.await_args_list]

    async def test_like_and_unlike_check_the_floor_and_current_state(self):
        for liked, likes, path, said in ((True, 3, "/floors/64/like/1", "已点赞"), (False, 2, "/floors/64/like/0", "已取消点赞")):
            floor = {"id": 64, "hole_id": 32, "content": "虚构", "time_created": "t", "like": likes, "liked": liked}
            with self.subTest(liked=liked), \
                    patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                    patch.object(forum.live, "relay", AsyncMock(return_value=None)), \
                    patch.object(forum.forum_vpn, "read", AsyncMock(return_value=floor)) as sent:
                result = await fudan_forum_like(64, liked=liked)
                sent.assert_awaited_once_with(path, {}, post=True)
                self.assertEqual((result.status, result.message), ("ok", f"{said} #32（楼层 64），现在共 {likes} 个赞。"))
                item, = result.items
                self.assertEqual((item.hole_id, item.floor_id, item.excerpt, item.likes, item.liked), (32, 64, "虚构", likes, liked))

    async def test_like_without_proof_is_unknown_and_never_resent(self):
        def answer(status, body=""):
            return AsyncMock(status=status, text=AsyncMock(return_value=body))

        floor = {"id": 64, "hole_id": 32, "content": "虚构", "like": 3, "liked": True}
        for lost in (TimeoutError(), OSError("reset"), forum.browser.BrowserError("timeout"), answer(502), answer(204),
                     answer(200, "<html>Bad gateway</html>"), answer(200, "null"), answer(200, '{"message": "ok"}'),
                     # Another floor, or one that is still not liked, proves nothing either.
                     answer(200, json.dumps({**floor, "id": 65})), answer(200, json.dumps({**floor, "liked": False}))):
            with self.subTest(lost=lost):
                result, sent = await self._like(lost)
                self.assertEqual((result.status, result.message), ("request_failed", forum_vpn.LIKE_UNKNOWN))
                self.assertEqual(sent, ["/floors/64/like/1"])
        with patch.dict(forum.os.environ, {"FDU_FORUM_CONNECTION": "webvpn", "USERPROFILE": str(Path.home()), "HOME": str(Path.home())}, clear=True), \
                patch.object(forum.live, "relay", AsyncMock(side_effect=OSError("closed"))) as relay:
            result = await fudan_forum_like(64)
        self.assertTrue(relay.await_args.kwargs["require_reply"])
        self.assertEqual((result.status, result.message), ("request_failed", forum_vpn.LIKE_UNKNOWN))

    async def test_like_refusal_is_plain_and_an_expired_sign_in_is_renewed(self):
        def answer(status, body):
            return AsyncMock(status=status, text=AsyncMock(return_value=json.dumps(body)))

        refused, _ = await self._like(answer(404, {"message": "Not Found"}))
        self.assertEqual(refused.status, "request_failed")
        self.assertIn("404", refused.message)
        self.assertNotIn("结果未知", refused.message)

        result, sent = await self._like(
            answer(401, {}), answer(200, {"access": "new-access", "refresh": "new-refresh"}),
            answer(200, {"id": 64, "hole_id": 32, "like": 2, "liked": False}), liked=False,
        )
        self.assertEqual((result.status, result.items[0].liked), ("ok", False))
        self.assertEqual(sent, ["/floors/64/like/0", forum_vpn.AUTH + "/refresh", "/floors/64/like/0"])

    async def test_like_needs_webvpn(self):
        with patch.dict(forum.os.environ, {"FDU_FORUM_CLI": __file__}, clear=True), patch.object(forum, "run_cli") as run:
            result = await fudan_forum_like(64)
        self.assertEqual(result.status, "unsupported")
        run.assert_not_called()

    def test_likes_are_kept_and_unknown_ones_stay_unknown(self):
        floor = {"hole_id": 32, "id": 64, "ranking": 1, "content": "虚构", "like": 3, "liked": True, "dislike": 9}
        hole = {"id": 32, "division_id": 1, "floors": {"first_floor": floor}}
        for operation, row in (("view", floor), ("search", floor), ("my_floors", floor), ("latest", hole),
                               ("favorites", hole), ("subscriptions", hole), ("my_holes", hole)):
            post, = forum.read_posts(operation, [row], 10)
            self.assertEqual((post.likes, post.liked), (3, True))
        for given in ({}, {"like": None, "liked": None}, {"like": "3", "liked": 1}, {"like": True}):
            post, = forum.read_posts("view", [{"hole_id": 32, "id": 64, "content": "虚构", **given}], 10)
            self.assertEqual((post.likes, post.liked), (None, None))
        post, = forum.read_posts("latest", [{"id": 33, "division_id": 1}], 10)
        self.assertEqual((post.likes, post.liked), (None, None))

    def test_only_a_like_sends_the_new_fields_to_the_login_process(self):
        reading = live.ForumQuery(source="forum", operation="latest", limit=5)
        self.assertTrue({"floor_id", "liked"}.isdisjoint(json.loads(reading.model_dump_json())))
        for liked in (True, False):
            like = live.ForumQuery(source="forum", operation="like", limit=1, floor_id=64, liked=liked)
            self.assertEqual(live.REQUEST.validate_json(like.model_dump_json()), like)

    async def test_like_refuses_wrong_target_and_unrelated_actions(self):
        for args in ({"floor_id": True}, {"floor_id": 0}, {"floor_id": 1, "liked": 1},
                     {"floor_id": 1, "hole_id": 2}, {"floor_id": 1, "liked": None}):
            with self.assertRaises(ValueError):
                live.ForumQuery(source="forum", operation="like", limit=1, **{"liked": True, **args})
        with self.assertRaises(ValueError):
            live.ForumQuery(source="forum", operation="latest", floor_id=1, liked=True)
        context = AsyncMock()
        for suffix in ("-1", "2", "1?extra=value", "1/other", "1#x"):
            with self.assertRaises(SourceError):
                await campus_gateway.fetch(context, campus_gateway.FORUM + "/floors/64/like/" + suffix, method="POST")
        context.request.fetch.assert_not_called()
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/floors/64/like/1", method="POST")
        context.request.fetch.assert_awaited_once()

    def test_first_floor_action_id_and_deleted_metadata(self):
        floor = {"hole_id": 32, "id": 64, "ranking": 0, "content": "test", "anonyname": "A", "like": 0, "liked": False}
        def read(item):
            return forum.read_posts("latest", [{"id": 32, "division_id": 1, "floors": {"first_floor": item}}], 1)[0]
        post = read(floor)
        self.assertEqual((post.floor_id, post.ranking, post.likes, post.liked), (64, 0, 0, False))
        for field in ("deleted", "hidden", "time_deleted"):
            post = read({**floor, field: True})
            self.assertEqual((post.floor_id, post.excerpt, post.anonyname, post.likes, post.liked), (None,)*5)
        self.assertIsNone(read({**floor, "hole_id": 99}).floor_id)
        self.assertIsNone(read({**floor, "anonyname": {}}).anonyname)
        self.assertIsNone(read({**floor, "ranking": True}).ranking)
