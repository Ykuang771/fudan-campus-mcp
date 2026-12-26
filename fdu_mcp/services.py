import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from http.cookiejar import Cookie
from pathlib import Path
from time import monotonic, time
from types import SimpleNamespace
from urllib.parse import urlsplit

from . import browser as b
from . import http_session, jwgl_cas, live
from . import parsers as p
from . import published_exams

QUERY_LOCK = asyncio.Lock()

# Keep only the direct teach-affairs session, in the current stdio process.
_JWGL_HOST = urlsplit(b.JWGL).hostname
_JWGL_COOKIE_DOMAINS = {_JWGL_HOST, "fudan.edu.cn"}
_JWGL_SESSION_TTL = 15 * 60


class BrowserNeeded(Exception):
    """The validated response needs a rendered school page."""


@dataclass
class _JwglSession:
    key: tuple
    deadline: float
    cookies: list[dict] = field(default_factory=list, repr=False)
    http_cookies: list[Cookie] | None = field(default=None, repr=False)

    def for_browser(self):
        if self.http_cookies is not None:
            return jwgl_cas.browser_cookies(self.http_cookies)
        return _jwgl_cookies(self.cookies)


_jwgl_session: _JwglSession | None = None


def _jwgl_session_key(root: Path):
    routes = b.read_routes(root)
    if not routes.get("jwgl") or b.configured_jwgl(routes) != b.JWGL:
        return None
    try:
        route = (root / "routes.json").stat()
        profile = (root / "chromium").stat()
    except FileNotFoundError:
        return None
    return root, route.st_ino, route.st_mtime_ns, profile.st_dev, profile.st_ino


def _jwgl_cookies(cookies):
    now = time()
    return [
        cookie for cookie in cookies
        if cookie["domain"].lstrip(".").lower() in _JWGL_COOKIE_DOMAINS
        and (cookie["expires"] == -1 or cookie["expires"] > now)
    ]


async def _read_portal_http(client, snapshot, root, request, reader):
    result = await reader(SimpleNamespace(request=client), root, request, api_only=True)
    if result.status == "login_required":
        return None
    if result.status in {"ok", "empty"}:
        snapshot.http_cookies = jwgl_cas.school_cookies(client)
    return result


async def _read_jwgl_api(snapshot, root, request, reader):
    if snapshot.http_cookies is not None:
        async with jwgl_cas.new_client(snapshot.http_cookies, scope=("jwgl", root)) as client:
            return await _read_portal_http(client, snapshot, root, request, reader)
    cookies = _jwgl_cookies(snapshot.cookies)
    if not cookies:
        return None
    try:
        client = await http_session.new_context(
            storage_state={"cookies": cookies, "origins": []}, scope=("jwgl", root),
        )
    except b.BrowserError:
        return None
    try:
        result = await reader(SimpleNamespace(request=client), root, request, api_only=True)
        if result.status == "login_required":
            return None
        if result.status in {"ok", "empty"}:
            with suppress(b.BrowserError, KeyError, TypeError, ValueError):
                state = await client.storage_state()
                snapshot.cookies = _jwgl_cookies(state["cookies"])
        return result
    finally:
        await client.dispose()


async def read_with_jwgl_session(root, request, reader):
    """Use the query's existing profile lock for both API requests and browser fallback."""
    global _jwgl_session
    key = _jwgl_session_key(root)
    snapshot = _jwgl_session
    render_cookies = None
    if snapshot is not None and key == snapshot.key and monotonic() < snapshot.deadline:
        try:
            result = await _read_jwgl_api(snapshot, root, request, reader)
        except BrowserNeeded:
            render_cookies = snapshot.for_browser()
        else:
            if result is not None:
                return result

    _jwgl_session = None
    if key is not None and render_cookies is None:
        async with jwgl_cas.new_client() as client:
            cookies = await jwgl_cas.establish(root, client)
            if cookies:
                snapshot = _JwglSession(key, monotonic() + _JWGL_SESSION_TTL, http_cookies=cookies)
                try:
                    result = await _read_portal_http(client, snapshot, root, request, reader)
                except BrowserNeeded:
                    render_cookies = snapshot.for_browser()
                else:
                    if result is not None:
                        _jwgl_session = snapshot
                        return result

    async with b.browser(root) as context:
        if render_cookies:
            with suppress(b.BrowserError):
                await context.add_cookies(render_cookies)
        result = await reader(context, root, request)
        if key is not None and result.status in {"ok", "empty"}:
            with suppress(b.BrowserError, KeyError, TypeError, ValueError):
                cookies = _jwgl_cookies(await context.cookies())
                if cookies:
                    _jwgl_session = _JwglSession(key, monotonic() + _JWGL_SESSION_TTL, cookies)
        return result


async def timetable_page(context, page, base: str, *, root=None):
    url = base + b.TIMETABLE_PATH
    try:
        html = await b.get_body(context, url, url)
    except p.SourceError as error:
        if error.status != "login_required" or page is None:
            raise
        html = await asyncio.wait_for(b.timetable_html(page, base, root or b.state_dir()), timeout=52)
        if b.auth_html(html):
            raise b.login_required()
        if b.jwgl_base(page.url) != base:
            raise p.changed("课表页跳转到了无法识别的位置。")
    return html


async def timetable_data(context, page, base: str, wanted: str | None = None, *, root=None):
    html = await timetable_page(context, page, base, root=root)
    url = base + b.TIMETABLE_PATH
    semester_id, monday = p.semester(html, wanted)
    body = await b.get_body(context, f"{url}/semester/{semester_id}/print-data", url)
    return p.student_table(body), semester_id, monday


async def personal_exams(context, base: str, table: dict, include_finished: bool):
    url = f"{base}/student/for-std/exam-arrange/info/{p.student_id(table)}"
    return p.regular_exams(await b.get_body(context, url, base + b.TIMETABLE_PATH), include_finished)


def query_failure(source: str, error: Exception, **metadata) -> p.Result:
    problem = error if isinstance(error, p.SourceError) else b.browser_failure()
    return p.Result(status=problem.status, message=str(problem), source=source, **metadata)


async def read_from_browser(context, root, request: live.Query, *, api_only=False) -> p.Result:
    source = live.SOURCES[request.source]
    metadata = {}
    page = None
    try:
        routes = b.read_routes(root)
        if not routes.get("jwgl"):
            raise b.login_required()
        base = b.configured_jwgl(routes)
        if not api_only:
            page = await context.new_page()
            await page.set_extra_http_headers({"Cache-Control": "no-cache", "Pragma": "no-cache"})
        if source == p.COURSES:
            week = request.week
            if week is None:
                from .academic import teaching_week
                html = await timetable_page(context, page, base, root=root)
                current = teaching_week(html, datetime.now(p.TZ).date(), request.wanted)
                if current.week is None or current.week > 53:
                    return p.Result(status="empty", source=source, items=[], semester_id=current.semester_id,
                                    message="今天不在可查询的教学周范围内。", fetched_at=datetime.now(p.TZ))
                week = current.week
                semester_id, monday = p.semester(html, current.semester_id)
                url = base + b.TIMETABLE_PATH
                table = p.student_table(await b.get_body(context, f"{url}/semester/{semester_id}/print-data", url))
            else:
                table, semester_id, monday = await timetable_data(context, page, base, request.wanted, root=root)
            metadata.update(semester_id=semester_id, semester_start=monday, week=week)
            items = p.classes(table, monday, week)
        else:
            table, semester_id, monday = await timetable_data(context, page, base, root=root)
            metadata["semester_id"] = semester_id
            items = await personal_exams(context, base, table, request.include_finished)
            additional, report = await published_exams.supplement(table, monday, items, request.include_finished, root=root)
            metadata["supplement"] = report
            items.extend(additional)
            items.sort(key=lambda item: (item.date is None, item.date, item.starts_at is None, item.starts_at))
        return p.Result(
            status="ok" if items else "empty", source=source, items=items, fetched_at=datetime.now(p.TZ),
            stale=False, message="查询成功。" if items else "该来源在查询范围内没有事项。", **metadata,
        )
    except (p.SourceError, b.BrowserError, OSError, ValueError) as error:
        return query_failure(source, error, **metadata)
    finally:
        if page is not None and not page.is_closed():
            with suppress(b.BrowserError):
                await page.close()


async def query(source: str, *, week: int | None = None, wanted: str | None = None,
                include_finished: bool = False) -> p.Result:
    request = live.Query(source=live.SOURCE_KEYS[source], week=week, wanted=wanted,
                         include_finished=include_finished)
    async with QUERY_LOCK:
        try:
            active = await live.relay(b.state_dir(), request)
            if active is not None:
                return active
            with b.profile_lock() as root:
                if not (root / "chromium").exists():
                    raise b.login_required()
                return await read_with_jwgl_session(root, request, read_from_browser)
        except (p.SourceError, b.BrowserError, OSError, ValueError) as error:
            return query_failure(source, error)
