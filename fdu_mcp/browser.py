import asyncio
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time
from urllib.parse import urljoin, urlsplit

if sys.platform == "win32":
    import msvcrt
    try:
        import win32crypt
    except ImportError:
        win32crypt = None
    fcntl = None
else:
    import fcntl
    msvcrt = None
    win32crypt = None

import httpx
from bs4 import BeautifulSoup
from playwright.async_api import Error as BrowserError, async_playwright

from . import credentials, runtime
from .paths import state_dir
from .parsers import SourceError

JWGL = "https://fdjwgl.fudan.edu.cn"
WEBVPN = "https://webvpn.fudan.edu.cn"
TIMETABLE_PATH = "/student/for-std/course-table"
WEBVPN_PREFIX = re.compile(r"/https/[a-fA-F0-9]{16,256}")
AUTH_DOMAINS = {"id.fudan.edu.cn", "uis.fudan.edu.cn"}
AUTH_TEXT = {"请先登录", "请重新登录", "登录已过期", "会话已过期", "登录超时", "会话超时"}
WIN_COOKIE_SNAPSHOT = "win-session-cookies.dpapi"


class ProfileBusy(SourceError):
    def __init__(self):
        super().__init__("request_failed", "专用浏览器正在登录或处理另一项查询，请稍后再试。")


def private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or path.is_symlink():
        raise SourceError("request_failed", "会话目录须由当前运行用户独占，权限须为 0700。")
    if sys.platform != "win32":
        if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise SourceError("request_failed", "会话目录须由当前运行用户独占，权限须为 0700。")


@contextmanager
def profile_lock():
    if sys.platform != "win32":
        if os.getuid() == 0:
            raise SourceError("request_failed", "请用专用普通用户运行浏览器。")
        os.umask(0o077)
    root = state_dir()
    private_dir(root)
    lock_path = root / "profile.lock"
    if sys.platform == "win32":
        with lock_path.open("a+b") as guard:
            if guard.tell() == 0:
                guard.write(b"0")
                guard.flush()
            guard.seek(0)
            try:
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ProfileBusy() from None
            try:
                yield root
            finally:
                guard.seek(0)
                try:
                    msvcrt.locking(guard.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
    else:
        with lock_path.open("a") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ProfileBusy() from None
            yield root


def read_routes(root: Path) -> dict:
    path = root / "routes.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    raise SourceError("request_failed", "浏览器入口配置无法读取，请再次手动登录并确认入口。")


def profile_identity(root: Path):
    """Invalidate academic state when either the profile or its routes are replaced."""
    route = (root / "routes.json").stat()
    profile = (root / "chromium").stat()
    return route.st_ino, route.st_mtime_ns, profile.st_dev, profile.st_ino


def save_routes(root: Path, routes: dict) -> None:
    temporary = root / ".routes.tmp"
    temporary.write_text(json.dumps(routes), encoding="utf-8")
    temporary.replace(root / "routes.json")


def clear_browser(root: Path) -> None:
    (root / "jwgl-direct.json").unlink(missing_ok=True)
    (root / "venue-session.json").unlink(missing_ok=True)
    (root / "canteen-session.json").unlink(missing_ok=True)
    profile = root / "chromium"
    if profile.exists():
        private_dir(profile)
        shutil.rmtree(profile)
    (root / "routes.json").unlink(missing_ok=True)
    (root / ".routes.tmp").unlink(missing_ok=True)
    (root / "library-session.token").unlink(missing_ok=True)
    (root / "library-login.pending").unlink(missing_ok=True)
    (root / "canteen-login.pending").unlink(missing_ok=True)
    (root / "canteen-otp-window.pending").unlink(missing_ok=True)
    (root / "ecard-session.json").unlink(missing_ok=True)
    (root / "ecard-login.pending").unlink(missing_ok=True)
    (root / "notices-login.pending").unlink(missing_ok=True)
    (root / "elearning-session.json").unlink(missing_ok=True)
    (root / "elearning-login.pending").unlink(missing_ok=True)
    (root / "gateway-session.json").unlink(missing_ok=True)
    (root / "webvpn-manual-login-required").unlink(missing_ok=True)
    (root / "forum" / "webvpn-token.json").unlink(missing_ok=True)
    (root / "forum" / "gateway-session.json").unlink(missing_ok=True)
    (root / "forum" / "gateway-last-success.json").unlink(missing_ok=True)
    (root / "forum" / "tags-cache.json").unlink(missing_ok=True)
    (root / "forum" / "danke-courses-cache.json").unlink(missing_ok=True)
    (root / "forum" / "uis-manual-login-required").unlink(missing_ok=True)
    (root / "classroom-building-catalog.json").unlink(missing_ok=True)
    (root / "published-exams-text.json").unlink(missing_ok=True)
    (root / WIN_COOKIE_SNAPSHOT).unlink(missing_ok=True)
    (root / ".win-session-cookies.tmp").unlink(missing_ok=True)


def _is_persistent_fudan_cookie(cookie: dict, now: float) -> bool:
    domain = str(cookie.get("domain") or "").lstrip(".").lower()
    expires = cookie.get("expires")
    return (domain == "fudan.edu.cn" or domain.endswith(".fudan.edu.cn")) and (
        isinstance(expires, (int, float)) and expires > now
    )


def _take_win_cookies(root: Path) -> list[dict]:
    if sys.platform != "win32" or win32crypt is None:
        return []
    path = root / WIN_COOKIE_SNAPSHOT
    try:
        encrypted = path.read_bytes()
        # Consume the snapshot before restoring it so a later crash cannot replay it again.
        path.unlink()
    except OSError:
        return []
    try:
        raw = win32crypt.CryptUnprotectData(encrypted, None, None, None, 0)[1]
        items = json.loads(raw.decode("utf-8"))
    except Exception:
        return []
    if not isinstance(items, list):
        return []
    now = time.time()
    return [item for item in items if isinstance(item, dict) and _is_persistent_fudan_cookie(item, now)]


def _cookie_key(cookie: dict) -> tuple:
    return cookie.get("domain"), cookie.get("path"), cookie.get("name"), cookie.get("partitionKey")


def _save_win_cookies(root: Path, cookies: list[dict]) -> None:
    if sys.platform != "win32" or win32crypt is None:
        return
    now = time.time()
    snapshot = root / WIN_COOKIE_SNAPSHOT
    current = [item for item in cookies if _is_persistent_fudan_cookie(item, now)]
    temporary = root / ".win-session-cookies.tmp"
    try:
        snapshot.unlink(missing_ok=True)
        if not current:
            return
        payload = json.dumps(current).encode("utf-8")
        encrypted = win32crypt.CryptProtectData(payload, None, None, None, None, 0)
        temporary.write_bytes(encrypted)
        temporary.replace(snapshot)
    except Exception:
        pass
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def prepare_browser(root: Path) -> Path:
    profile = root / "chromium"
    private_dir(profile)
    default = profile / "Default"
    default.mkdir(exist_ok=True)
    preferences = default / "Preferences"
    data = json.loads(preferences.read_text(encoding="utf-8")) if preferences.exists() else {}
    data["credentials_enable_service"] = False
    data.setdefault("profile", {})["password_manager_enabled"] = False
    data.setdefault("autofill", {}).update(profile_enabled=False, credit_card_enabled=False)
    preferences.write_text(json.dumps(data), encoding="utf-8")
    return profile


@dataclass
class _IdleBrowserPool:
    idle_seconds: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    key: tuple | None = None
    playwright_cm: object | None = None
    context: object | None = None
    timer: asyncio.Task | None = None

    def _cancel_timer(self):
        if self.timer is not None and self.timer is not asyncio.current_task() and not self.timer.done():
            self.timer.cancel()
        self.timer = None

    async def close_current(self):
        self._cancel_timer()
        context, pcm = self.context, self.playwright_cm
        self.key = None
        self.context = None
        self.playwright_cm = None
        try:
            if context is not None:
                await _close_context(context)
        finally:
            if pcm is not None:
                with suppress(Exception):
                    async with asyncio.timeout(6):
                        await pcm.__aexit__(None, None, None)

    def schedule_reclaim(self):
        self._cancel_timer()
        if self.context is None:
            return
        loop = asyncio.get_running_loop()

        async def _reclaim():
            try:
                await asyncio.sleep(self.idle_seconds)
                async with self.lock:
                    await self.close_current()
            except asyncio.CancelledError:
                return

        self.timer = loop.create_task(_reclaim())


_idle_pool: _IdleBrowserPool | None = None


async def _close_context(context):
    with suppress(Exception):
        async with asyncio.timeout(5):
            await context.close()


@asynccontextmanager
async def idle_browser_pool(idle_seconds: float = 30.0):
    """Keep reusable headless contexts briefly warm inside `serve`, reclaiming after idle."""
    global _idle_pool
    pool = _IdleBrowserPool(idle_seconds=idle_seconds)
    prev = _idle_pool
    _idle_pool = pool
    try:
        yield pool
    finally:
        async with pool.lock:
            await pool.close_current()
        _idle_pool = prev


async def discard_pooled_browser() -> None:
    pool = _idle_pool
    if pool is None:
        return
    async with pool.lock:
        await pool.close_current()


def _chrome_installed() -> bool:
    """Look in the folders Playwright searches on Windows, so that both agree on whether Chrome is there."""
    folders = [os.environ.get(name) for name in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)")]
    if drive := os.environ.get("HOMEDRIVE"):  # An MCP client may start us without PROGRAMFILES.
        folders += [f"{drive}/Program Files", f"{drive}/Program Files (x86)"]
    return any(folder and (Path(folder) / "Google/Chrome/Application/chrome.exe").is_file() for folder in folders)


def _launch_options(profile: Path, *, manual: bool, extra_args: tuple[str, ...], user_agent: str | None) -> dict:
    args = ["--disable-sync", "--disable-background-networking", "--disable-crash-reporter",
            "--disable-breakpad", "--disk-cache-size=1", "--renderer-process-limit=3", *extra_args]
    if sys.platform == "win32":
        # Edge ships with Windows. It signs its window in with the Windows account, so --disable-sync must stay.
        options = {"channel": "chrome" if _chrome_installed() else "msedge"}
    elif sys.platform == "darwin" or Path("/usr/bin/google-chrome").is_file():
        options = {"channel": "chrome"}
    else:
        options = {"executable_path": "/usr/bin/chromium"}
    return {
        "user_data_dir": profile,
        "headless": not manual,
        "chromium_sandbox": True,
        "args": args,
        "service_workers": "block",
        "accept_downloads": False,
        "timezone_id": "Asia/Shanghai",
        "locale": "zh-CN",
        **options,
        **({"user_agent": user_agent} if user_agent else {}),
    }


async def _prepare_context(context, root: Path, *, manual: bool) -> None:
    saved_cookies = _take_win_cookies(root)
    if saved_cookies:
        with suppress(BrowserError, ValueError):
            present = {_cookie_key(cookie) for cookie in await context.cookies()}
            missing = [cookie for cookie in saved_cookies if _cookie_key(cookie) not in present]
            if missing:
                await context.add_cookies(missing)
    if not manual:
        # Revalidate query pages without routing every resource through Python.
        await context.set_extra_http_headers({"Cache-Control": "no-cache", "Pragma": "no-cache"})


@asynccontextmanager
async def browser(root: Path, *, manual: bool = False, extra_args: tuple[str, ...] = (),
                  user_agent: str | None = None, reusable: bool = False):
    from .performance import activity
    stats = activity.get()
    if stats is not None:
        stats.browser = True
    profile = root / "chromium"
    if not manual and not profile.exists():
        raise login_required()
    pool = _idle_pool
    if reusable and not manual and pool is not None:
        profile_stat = profile.stat()
        key = (str(root), profile_stat.st_dev, profile_stat.st_ino, tuple(extra_args), user_agent)
        async with pool.lock:
            pool._cancel_timer()
            disconnected = (pool.context is not None and getattr(pool.context, "browser", None)
                            and not pool.context.browser.is_connected())
            if pool.key != key or pool.context is None or disconnected:
                await pool.close_current()
                runtime.allow_launch()
                profile = prepare_browser(root)
                pcm = async_playwright()
                playwright = await pcm.__aenter__()
                try:
                    kwargs = _launch_options(profile, manual=False, extra_args=extra_args, user_agent=user_agent)
                    if stats is not None:
                        stats.launches += 1
                    context = await playwright.chromium.launch_persistent_context(**kwargs)
                    await _prepare_context(context, root, manual=False)
                except BaseException:
                    with suppress(Exception):
                        async with asyncio.timeout(6):
                            await pcm.__aexit__(None, None, None)
                    raise
                pool.key, pool.playwright_cm, pool.context = key, pcm, context
            failed = False
            try:
                yield pool.context
            except BaseException:
                failed = True
                raise
            finally:
                if sys.platform == "win32" and pool.context is not None:
                    with suppress(BrowserError, OSError, ValueError):
                        _save_win_cookies(root, await pool.context.cookies())
                if failed or (runtime.managed.get() and runtime.low()):
                    await pool.close_current()
                else:
                    pool.schedule_reclaim()
        return

    # A pooled context owns the same persistent profile even when idle.
    await discard_pooled_browser()
    runtime.allow_launch()
    profile = prepare_browser(root)
    async with async_playwright() as playwright:
        kwargs = _launch_options(profile, manual=manual, extra_args=extra_args, user_agent=user_agent)
        if stats is not None:
            stats.launches += 1
        context = await playwright.chromium.launch_persistent_context(**kwargs)
        try:
            await _prepare_context(context, root, manual=manual)
            yield context
        finally:
            if sys.platform == "win32":
                with suppress(BrowserError, OSError, ValueError):
                    _save_win_cookies(root, await context.cookies())
            await _close_context(context)


def login_required() -> SourceError:
    return SourceError("login_required", "需要重新登录。请在运行环境的专用浏览器手动登录复旦 UIS，必要时使用官方 WebVPN。")


def https_parts(value: str):
    parts = urlsplit(value)
    if (parts.scheme != "https" or parts.username is not None or parts.password is not None
            or parts.port not in (443, None)):
        raise ValueError
    return parts


def jwgl_base(url: str) -> str | None:
    parts = https_parts(url)
    if not parts.path.endswith(TIMETABLE_PATH):
        return None
    prefix = parts.path[:-len(TIMETABLE_PATH)]
    if parts.hostname == "fdjwgl.fudan.edu.cn" and not prefix:
        return JWGL
    if parts.hostname == "webvpn.fudan.edu.cn" and WEBVPN_PREFIX.fullmatch(prefix):
        return WEBVPN + prefix
    return None


def configured_jwgl(routes: dict) -> str:
    base = routes.get("jwgl", JWGL)
    if isinstance(base, str) and jwgl_base(base + TIMETABLE_PATH) == base:
        return base
    raise SourceError("request_failed", "教务入口配置无效，请在登录浏览器重新确认。")


def auth_url(url: str) -> bool:
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    if parts.hostname in AUTH_DOMAINS:
        return True
    if parts.hostname == "fdjwgl.fudan.edu.cn":
        return path == "/student/sso/login"
    if parts.hostname == "webvpn.fudan.edu.cn":
        prefix, separator, tail = path.partition("/student/sso/login")
        return path in {"", "/login", "/cas/login"} or (
            bool(separator) and not tail and bool(WEBVPN_PREFIX.fullmatch(prefix))
        )
    return False


def auth_html(html: str) -> bool:
    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one("input[type=password]"):
        return True
    for meta in soup.select("meta[http-equiv]"):
        if meta["http-equiv"].lower() == "refresh" and any(host in meta.get("content", "") for host in AUTH_DOMAINS):
            return True
    return any(line.strip("。！! ") in AUTH_TEXT for line in soup.stripped_strings)


def check_status(url: str, status: int) -> None:
    if auth_url(url) or status == 401:
        raise login_required()
    if not 200 <= status < 300:
        raise SourceError("request_failed", f"学校站点返回 HTTP {status}。")


async def navigate(page, url: str, *, inspect_auth: bool = True):
    try:
        response = await page.goto(url, wait_until="commit", timeout=20000)
    except BrowserError:
        if inspect_auth and auth_url(page.url):
            raise login_required() from None
        raise
    if response is None:
        raise SourceError("request_failed", "学校页面未返回有效 HTTP 响应。")
    if inspect_auth:
        check_status(page.url, response.status)
    return response


async def timetable_html(page, base: str, root: Path) -> str:
    """Let the official browser SSO complete using the current UIS session."""
    try:
        response = await navigate(page, base + TIMETABLE_PATH, inspect_auth=False)
    except BrowserError:
        if auth_url(page.url):
            raise login_required() from None
        raise
    if not auth_url(response.url):
        check_status(response.url, response.status)
        return await response.text()

    def back_at_timetable(url: str) -> bool:
        try:
            return jwgl_base(url) == base
        except ValueError:
            return False

    try:
        await page.wait_for_url(back_at_timetable, wait_until="commit", timeout=8000)
    except BrowserError:
        if not auth_url(page.url):
            raise
        if base != JWGL or not await credentials.submit_password(page, root, keyboard=True):
            raise login_required() from None
        try:
            await page.wait_for_url(
                lambda address: urlsplit(address).netloc == "fdjwgl.fudan.edu.cn",
                wait_until="commit", timeout=14000,
            )
        except BrowserError:
            raise login_required() from None
        if not back_at_timetable(page.url):
            response = await navigate(page, base + TIMETABLE_PATH)
            body = await response.text()
            if auth_html(body):
                raise login_required()
            credentials.reset_attempt(root)
            return body
    await page.wait_for_load_state("domcontentloaded", timeout=12000)
    body = await page.content()
    if not auth_html(body):
        credentials.reset_attempt(root)
    return body


async def get_body(context, url: str, referer: str, *, xhr: bool = False) -> str:
    headers = {"Cache-Control": "no-cache", "Pragma": "no-cache", "Referer": referer}
    if xhr:
        headers.update({"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"})
    if isinstance(context.request, httpx.AsyncClient):
        if https_parts(url).hostname != urlsplit(JWGL).hostname:
            raise SourceError("invalid_input", "教务 HTTP 会话只允许访问官方教务域名。")
        try:
            from .performance import measure
            with measure():
                response = await context.request.get(url, timeout=12, follow_redirects=False, headers=headers)
        except httpx.HTTPError:
            raise SourceError("request_failed", "教务接口连接失败或超时。") from None
        _check_body_response(url, str(response.url), response.status_code, response.headers)
        body = response.text
    else:
        response = await context.request.get(url, timeout=12000, max_redirects=0, headers=headers)
        try:
            _check_body_response(url, response.url, response.status, response.headers)
            body = await response.text()
        finally:
            await response.dispose()
    if body.lstrip().startswith("<") and auth_html(body):
        raise login_required()
    return body


def _check_body_response(url, received_url, status, headers):
    if 300 <= status < 400 and auth_url(urljoin(url, headers.get("location", ""))):
        raise login_required()
    # The direct teaching portal can redirect to its own SSO endpoint first.
    if (300 <= status < 400 and urlsplit(url).hostname == urlsplit(JWGL).hostname
            and urlsplit(urljoin(url, headers.get("location", ""))).path == "/student/sso/login"):
        raise login_required()
    check_status(received_url, status)


def browser_failure() -> SourceError:
    return SourceError("request_failed", "无法启动专用浏览器，或学校站点请求超时、连接失败。")
