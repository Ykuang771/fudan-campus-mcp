from contextlib import asynccontextmanager
import json
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from fdu_mcp import campus_gateway, forum, live
from fdu_mcp.__main__ import (
    fudan_forum_course_reviews,
    fudan_forum_latest,
    fudan_forum_messages,
    fudan_forum_my,
    fudan_forum_reply,
    fudan_forum_search,
    fudan_forum_thread,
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
            with patch.object(forum_vpn.browser, "state_dir", return_value=root), \
                    patch.object(forum_vpn, "saved_vpn_cookies", return_value=cookies), \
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

    async def test_gateway_only_sends_fixed_school_requests(self):
        context = AsyncMock()
        url = campus_gateway.TIMETABLE + "?b=HQ"
        await campus_gateway.fetch(context, url)
        context.request.fetch.assert_awaited_once_with(
            url, method="GET", headers=None, data=None, max_redirects=0, timeout=12000,
        )
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/tags")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/messages?not_read=true")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/user/favorites?length=5&prefetch_length=0")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/users/subscriptions?length=5&prefetch_length=0")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/users/me/holes?size=5&order=time_created")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/users/me/floors?offset=0&size=5&sort=desc")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/holes?division_id=1&tag=高数")
        await campus_gateway.fetch(context, campus_gateway.FORUM + "/holes/32/floors", method="POST", data={"content": "ok"})
        await campus_gateway.fetch(context, campus_gateway.DANKE + "/courses")
        await campus_gateway.fetch(context, campus_gateway.DANKE + "/group/1")
        await campus_gateway.fetch(context, campus_gateway.DANKE + "/courses/1/reviews")
        for method, target in (
            ("GET", "https://example.invalid/"),
            ("GET", "https://webvpn.fudan.edu.cn/http/unregistered/"),
            ("GET", campus_gateway.TIMETABLE + "?url=https://example.invalid/"),
            ("GET", campus_gateway.FORUM + "/tags?search=x"),
            ("GET", campus_gateway.FORUM + "/messages?bad=1"),
            ("GET", campus_gateway.FORUM + "/users/me/holes?bad=1"),
            ("GET", campus_gateway.DANKE + "/courses/1/unknown"),
            ("POST", campus_gateway.TIMETABLE),
            ("POST", campus_gateway.FORUM + "/holes"),
        ):
            with self.assertRaises(SourceError):
                await campus_gateway.fetch(context, target, method=method)
        self.assertEqual(context.request.fetch.await_count, 12)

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
            {"hole_id": 32, "id": 64, "content": "虚构" * 1200, "anonyname": "内部字段"},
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

        async def fake_gateway(cookies, load, root):
            route = next((c["value"] for c in cookies if c["name"] == "route"), None)
            seen_routes.append(route)
            if len(seen_routes) == 1:
                raise TimeoutError("dead node")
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
