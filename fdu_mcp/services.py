import asyncio
import json
import sqlite3
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from http.cookiejar import Cookie
from pathlib import Path
from time import monotonic, time
from types import SimpleNamespace
from urllib.parse import urlsplit

from . import browser as b
from . import http_session, jwgl_cas, live, public_cache, runtime
from . import parsers as p
from . import published_exams

QUERY_LOCK = asyncio.Lock()

# A short-lived direct session is shared only inside the private Linux profile.
_JWGL_HOST = urlsplit(b.JWGL).hostname
_JWGL_COOKIE_DOMAINS = {_JWGL_HOST, "fudan.edu.cn"}
_JWGL_SESSION_TTL = 30 * 60
_JWGL_MAX_AGE = 60 * 60


class BrowserNeeded(Exception):
    """The validated response needs a rendered school page."""


@dataclass
class _JwglSession:
    key: tuple
    deadline: float
    cookies: list[dict] = field(default_factory=list, repr=False)
    http_cookies: list[Cookie] | None = field(default=None, repr=False)

    hard_deadline: float = field(default_factory=lambda: monotonic() + _JWGL_MAX_AGE)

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
        return (root, *b.profile_identity(root))
    except FileNotFoundError:
        return None


def _jwgl_cookies(cookies):
    now = time()
    return [
        cookie for cookie in cookies
        if cookie["domain"].lstrip(".").lower() in _JWGL_COOKIE_DOMAINS
        and (cookie["expires"] == -1 or cookie["expires"] > now)
    ]


async def _read_portal_http(client, snapshot, root, request, reader, *, verified_terms=None):
    context = SimpleNamespace(request=client, verified_terms=verified_terms)
    result = await reader(context, root, request, api_only=True)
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


def _restore_direct(root, key):
    if not root or key is None or sys.platform != "linux":
        return None
    path = root / "jwgl-direct.json"
    try:
        if path.is_symlink() or path.stat().st_mode & 0o077:
            return None
        saved = json.loads(path.read_text(encoding="utf-8"))
        now = time()
        remaining = saved["until"] - now
        hard = saved.get("hard_until", saved["until"]) - now
        if not (0 < remaining <= _JWGL_SESSION_TTL and 0 < hard <= _JWGL_MAX_AGE):
            path.unlink(missing_ok=True)
            return None
        if saved["profile"] == list(key[1:]):
            cookies = _jwgl_cookies(saved["cookies"])
            if cookies and all(c["domain"].lower() == _JWGL_HOST for c in cookies):
                return _JwglSession(key, monotonic() + min(remaining, hard), cookies,
                                    hard_deadline=monotonic() + hard)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _remember_direct(root, snapshot):
    if not root or sys.platform != "linux":
        return
    from .forum_vpn import save_private_json
    with suppress(OSError, ValueError, TypeError, KeyError):
        cookies = [c for c in snapshot.for_browser() if c["domain"].lower() == _JWGL_HOST]
        path = root / "jwgl-direct.json"
        if not cookies:
            path.unlink(missing_ok=True)
            return
        now, clock = time(), monotonic()
        hard = now + min(_JWGL_MAX_AGE, snapshot.hard_deadline - clock)
        expires = [c["expires"] for c in cookies if c["expires"] != -1]
        until = min(now + min(_JWGL_SESSION_TTL, snapshot.deadline - clock), hard, *expires)
        if until <= now:
            path.unlink(missing_ok=True)
            return
        save_private_json(path, {"profile": list(snapshot.key[1:]), "cookies": cookies,
                                 "until": until, "hard_until": hard})


async def read_with_jwgl_session(root, request, reader):
    """Use the query's existing profile lock for both API requests and browser fallback."""
    global _jwgl_session
    key = _jwgl_session_key(root)
    # On Linux the private, profile-bound snapshot is authoritative across processes.
    on_disk = bool(root) and sys.platform == "linux"
    snapshot = _restore_direct(root, key) if on_disk else _jwgl_session
    render_cookies = None
    if snapshot is not None and key == snapshot.key and monotonic() < snapshot.deadline:
        prior = snapshot.for_browser() if on_disk else None
        try:
            result = await _read_jwgl_api(snapshot, root, request, reader)
        except BrowserNeeded:
            render_cookies = snapshot.for_browser()
        else:
            if result is not None:
                if result.status in {"ok", "empty"}:
                    # Only a live, validated response renews the idle lease.
                    now = monotonic()
                    renewal = min(now + _JWGL_SESSION_TTL, snapshot.hard_deadline)
                    if renewal - snapshot.deadline >= 60 or (on_disk and prior != snapshot.for_browser()):
                        snapshot.deadline = renewal
                        _remember_direct(root, snapshot)
                return result
            if root:
                with suppress(OSError):
                    (root / "jwgl-direct.json").unlink(missing_ok=True)

    _jwgl_session = None
    if key is not None and render_cookies is None:
        async with jwgl_cas.new_client(scope=("jwgl", root)) as client:
            authenticated = await jwgl_cas.establish(root, client)
            if authenticated:
                cookies, verified_terms = authenticated
                snapshot = _JwglSession(key, monotonic() + _JWGL_SESSION_TTL, http_cookies=cookies)
                try:
                    result = await _read_portal_http(client, snapshot, root, request, reader,
                                                     verified_terms=verified_terms)
                except BrowserNeeded:
                    render_cookies = snapshot.for_browser()
                else:
                    if result is not None:
                        if not on_disk:
                            _jwgl_session = snapshot
                        if result.status in {"ok", "empty"}:
                            _remember_direct(root, snapshot)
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
                    snapshot = _JwglSession(key, monotonic() + _JWGL_SESSION_TTL, cookies)
                    if not on_disk:
                        _jwgl_session = snapshot
                    _remember_direct(root, snapshot)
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


def _seed_terms(root, scope, terms, now):
    from . import academic
    for name, build in (
        ("fudan_jw_semesters", lambda: academic.semester_result(*terms, now)),
        ("fudan_jw_teaching_week", lambda: academic.week_from_terms(*terms, now.date(), None)),
    ):
        with suppress(sqlite3.Error, OSError, p.SourceError, ValueError, TypeError, AttributeError):
            result = build()
            if result.status == "ok" and result.fetched_at:
                public_cache.exchange(root, (name, "{}"), result.model_dump_json(exclude_none=True),
                                      public_cache.TTL[name], scope=scope, seed=True)


async def timetable_terms(context, page, base, *, root=None, seed=True):
    scope = public_cache.academic_scope(root) if seed and root and runtime.managed.get() else None
    terms = None
    if page is None and base + b.TIMETABLE_PATH == jwgl_cas.TIMETABLE and isinstance(context, SimpleNamespace):
        terms = vars(context).pop("verified_terms", None)
    if terms is None:
        html = await timetable_page(context, page, base, root=root)
        terms = p.semester_entries(html)
    if scope:
        await asyncio.to_thread(_seed_terms, root, scope, terms, datetime.now(p.TZ))
    return terms


def _validated_terms(root):
    """Only use an unambiguous, current term for a subsequent live print-data request."""
    from . import academic
    name = "fudan_jw_semesters"
    with suppress(OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
        scope = public_cache.academic_scope(root)
        if not scope:
            return None
        hit = public_cache.exchange(root, (name, "{}"), ttl=public_cache.TTL[name], scope=scope)
        if not hit or public_cache.academic_scope(root) != scope:
            return None
        result = academic.Result.model_validate(hit[1])
        now = datetime.now(p.TZ)
        if (not result.fetched_at or result.day != now.date() or result.fetched_at.date() != result.day
                or not 0 <= (now - result.fetched_at).total_seconds() < public_cache.TTL[name]):
            return None
        terms = result.semesters or []
        current, = [term for term in terms if term.current]
        start = current.teaching_start
        if (current.id != result.semester_id or not current.id.isascii() or not current.id.isdigit()
                or not start or start.weekday() != 0 or start > result.day
                or any(t is not current and t.teaching_start and start <= t.teaching_start <= result.day
                       for t in terms)):
            return None
        week = academic.week_result(result.day, current.id, start, current.end_date).week
        if week and week <= 53 and week == result.week:
            return (current.id, start, week), terms
    return None


def _cached_term(root):
    hit = _validated_terms(root)
    return hit[0] if hit else None


def _reuse_allowed(context, page, base, root):
    return (page is None and root and runtime.managed.get() and base == b.JWGL
            and not runtime.refreshing.get() and not getattr(context, "verified_terms", None))


async def student_terms(context, page, base, root):
    """Reuse only dated public term metadata. Identity always comes from live print-data."""
    if _reuse_allowed(context, page, base, root):
        hit = await asyncio.to_thread(_validated_terms, root)
        if hit:
            (current, _, _), terms = hit
            names = {t.id: {"name": t.name} for t in terms
                     if t.name and t.name.strip() and t.id.isascii() and t.id.isdigit()}
            if len(names) == len(terms):
                return current, names
    terms = await timetable_terms(context, page, base, root=root)
    current, _ = p.resolve_semester(*terms)
    return current, terms[1]


async def _table_term(context, page, base, wanted, root, *, infer_week=False):
    if wanted is None and _reuse_allowed(context, page, base, root):
        hit = await asyncio.to_thread(_cached_term, root)
        if hit:
            return hit
    terms = await timetable_terms(context, page, base, root=root)
    if infer_week:
        from .academic import week_from_terms
        current = week_from_terms(*terms, datetime.now(p.TZ).date(), wanted)
        if current.week is None or current.week > 53:
            return current.semester_id, None, None
        return *p.resolve_semester(*terms, current.semester_id), current.week
    return *p.resolve_semester(*terms, wanted), None


async def timetable_data(context, page, base: str, wanted: str | None = None, *, root=None):
    semester_id, monday, _ = await _table_term(context, page, base, wanted, root)
    url = base + b.TIMETABLE_PATH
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
                semester_id, monday, week = await _table_term(
                    context, page, base, request.wanted, root, infer_week=True)
                if week is None:
                    return p.Result(status="empty", source=source, items=[], semester_id=semester_id,
                                    message="今天不在可查询的教学周范围内。", fetched_at=datetime.now(p.TZ))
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
