import asyncio
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode, urljoin, urlsplit

import httpx

from . import browser, campus_gateway, credentials, http_session, performance, runtime, webvpn_cas
from .parsers import SourceError, TZ

# Fixed service paths used by DanXi's WebVPN transport. The VPN session
# is held by the same dedicated Chromium profile as the academic tools.
FORUM = campus_gateway.FORUM
DANKE = campus_gateway.DANKE
AUTH = campus_gateway.FORUM_AUTH
MISSING_VPN = webvpn_cas.MANUAL
MISSING_FORUM = "需要登录旦挞茶楼。请在 RN 专用浏览器的登录终端输入 forum。"
REPLY_UNKNOWN = "回复结果未知，请检查原帖，不要自动重发。"
POST_UNKNOWN = "发帖结果未知，请检查「我发的洞」，不要自动重发。"
LIKE_UNKNOWN = "点赞结果未知，请重新读取目标楼层核对 liked，不要自动重发。"
VPN_AUTO_LOCK = asyncio.Lock()


def publish_unknown(url: str) -> str:
    path = urlsplit(url).path
    if campus_gateway.DIVISION_HOLES_PATH.fullmatch(path):
        return POST_UNKNOWN
    if campus_gateway.FLOOR_LIKE_PATH.fullmatch(path):
        return LIKE_UNKNOWN
    return REPLY_UNKNOWN


async def _error_detail(response) -> str | None:
    try:
        body = await response.text()
    except Exception:
        return None
    if not isinstance(body, str) or not body.lstrip().startswith("{"):
        return None
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    raw = parsed.get("message")
    if not isinstance(raw, str):
        return None
    text = " ".join(raw.split())
    if not text or "\0" in text:
        return None
    return text[:120]


class BrowserRequired(Exception):
    """Resume through the existing browser and sign-in path."""


class PageRejected(SourceError):
    """An older read endpoint can reject a larger page size."""


class Unclear(SourceError):
    """The gateway failed or its answer is unreadable, so a write may still have happened."""


class GatewayRequest:
    def __init__(self, request: http_session.Client, *, renewable=False):
        self.request = request
        self.renewable = renewable

    async def cookies(self, _url):
        return (await self.request.storage_state())["cookies"]

    async def add_cookies(self, cookies):
        # The CAS client already verified this new session. Never merge stale
        # routing cookies or credentials from any other campus application.
        if not cookies or any(not isinstance(c, dict) or c.get("domain") not in (
                campus_gateway.VPN_HOST, "." + campus_gateway.VPN_HOST) for c in cookies):
            raise SourceError("request_failed", "WebVPN 未返回有效的网关会话。")
        try:
            self.request.replace_cookies(cookies)
        except browser.BrowserError:
            raise SourceError("request_failed", "WebVPN 会话格式异常。") from None


async def request_json(context, url, *, token=None, data=None, post=False):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    response = await campus_gateway.fetch(
        context, url, method="POST" if post else "GET", headers=headers, data=data,
    )
    try:
        if 300 <= response.status < 400:
            target = urljoin(url, response.headers.get("location", ""))
            if browser.auth_url(target) or target.startswith(browser.WEBVPN + "/login?"):
                raise SourceError("login_required", MISSING_VPN)
            raise SourceError("request_failed", "WebVPN 返回了意外跳转。")
        if response.status == 401:
            return 401, None
        if not post and response.status in (400, 422) and re.search(r"/holes/\d+/floors\?", url):
            raise PageRejected("request_failed", f"茶楼楼层分页请求失败（HTTP {response.status}）。")
        if response.status not in (200, 201):
            if response.status >= 500 or (post and 200 <= response.status < 300):
                raise Unclear("request_failed", f"茶楼 WebVPN 请求失败（HTTP {response.status}）。")
            detail = None if url.startswith(AUTH) else await _error_detail(response)
            message = (
                f"茶楼 WebVPN 请求失败（HTTP {response.status}）：{detail}"
                if detail else f"茶楼 WebVPN 请求失败（HTTP {response.status}）。"
            )
            raise SourceError("request_failed", message)
        body = await response.text()
        if body.lstrip().startswith("<") and browser.auth_html(body):
            raise SourceError("login_required", MISSING_VPN)
        try:
            return 200, json.loads(body)
        except ValueError:
            raise Unclear("structure_changed", "茶楼 WebVPN 没有返回可识别的 JSON。") from None
    finally:
        await response.dispose()


def tokens(payload):
    if isinstance(payload, dict):
        access, refresh = payload.get("access"), payload.get("refresh")
        if all(isinstance(value, str) and 0 < len(value) <= 4096
               and value.isascii() and not any(symbol.isspace() for symbol in value)
               for value in (access, refresh)):
            return access, refresh
    raise SourceError("structure_changed", "茶楼登录响应缺少可用的会话。")


def save_token(path: Path, payload):
    access, refresh = tokens(payload)
    save_private_json(path, {"access": access, "refresh": refresh})


def save_private_json(path: Path, payload):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as output:
            temporary = Path(output.name)
            json.dump(payload, output)
            output.flush()
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def token_file(root):
    folder = root / "forum"
    browser.private_dir(folder)
    return folder / "webvpn-token.json"


def saved_vpn_cookies(root):
    path = token_file(root).with_name("gateway-session.json")
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return []
    if not isinstance(stored, list):
        return []
    now = time.time()
    return [cookie for cookie in stored if isinstance(cookie, dict)
            and cookie.get("domain") in (webvpn_cas.VPN_HOST, "." + webvpn_cas.VPN_HOST)
            and isinstance(cookie.get("expires", -1), (int, float))
            and (cookie.get("expires", -1) == -1 or cookie["expires"] > now)]


async def restore_vpn(context, root):
    cookies = saved_vpn_cookies(root)
    if cookies:
        await context.add_cookies(cookies)


async def remember_vpn(context, root):
    cookies = [cookie for cookie in await context.cookies(browser.WEBVPN)
               if cookie["domain"].lstrip(".") == campus_gateway.VPN_HOST]
    if cookies:
        token_path = token_file(root)
        if not isinstance(context, GatewayRequest) or cookies != saved_vpn_cookies(root):
            save_private_json(token_path.with_name("gateway-session.json"), cookies)
        save_private_json(token_path.with_name("gateway-last-success.json"),
                          {"confirmed_at": datetime.now(TZ).isoformat(timespec="seconds")})


def session_status(root):
    folder = root / "forum"
    cookie_path = folder / "gateway-session.json"
    confirmed_path = folder / "gateway-last-success.json"
    try:
        stored = json.loads(cookie_path.read_text(encoding="utf-8"))
        if not isinstance(stored, list):
            raise ValueError
        modified = datetime.fromtimestamp(cookie_path.stat().st_mtime, TZ)
    except (FileNotFoundError, ValueError):
        stored = []
        modified = None
    try:
        mark = json.loads(confirmed_path.read_text(encoding="utf-8"))
        confirmed = datetime.fromisoformat(mark["confirmed_at"])
        if confirmed.tzinfo is None:
            confirmed = None
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        confirmed = None

    expirations = set()
    session_count = 0
    for cookie in stored:
        if not isinstance(cookie, dict) or str(cookie.get("domain", "")).lstrip(".") != campus_gateway.VPN_HOST:
            continue
        expires = cookie.get("expires", -1)
        if expires == -1:
            session_count += 1
        elif isinstance(expires, (int, float)):
            try:
                expirations.add(datetime.fromtimestamp(expires, TZ).isoformat(timespec="seconds"))
            except (ValueError, OverflowError, OSError):
                continue
    return {
        "cookie_file_updated_at": modified.isoformat(timespec="seconds") if modified else None,
        "observed_access_at": confirmed.astimezone(TZ).isoformat(timespec="seconds") if confirmed else None,
        "cookie_expirations": sorted(expirations),
        "session_cookies": session_count,
    }


async def _acquire_vpn_cookies(root, *, allow_browser=False):
    guard = token_file(root).with_name("uis-manual-login-required")
    if guard.exists():
        raise SourceError("login_required", MISSING_VPN)
    raw = await asyncio.to_thread(credentials.read_credential, root)
    if raw is None:
        if allow_browser:
            raise BrowserRequired
        raise SourceError("login_required", MISSING_VPN)
    try:
        credential = credentials.Credential(**json.loads(raw))
    except (TypeError, ValueError):
        raise SourceError("login_required", MISSING_VPN) from None
    try:
        with performance.measure(login=True):
            return await webvpn_cas.establish(credential)
    except SourceError as error:
        if error.status == "login_required":
            guard.touch(mode=0o600)
        raise


async def sign_in_vpn(context, root):
    cookies = await _acquire_vpn_cookies(root, allow_browser=isinstance(context, GatewayRequest))
    await context.add_cookies(cookies)
    save_private_json(token_file(root).with_name("gateway-session.json"), cookies)


async def with_vpn(context, root, url, **kwargs):
    post = kwargs.get("post")

    async def send():
        try:
            return await request_json(context, url, **kwargs)
        except (Unclear, browser.BrowserError, OSError, TimeoutError):
            # Signing in and refreshing also post, but only replies, new holes and likes change forum content.
            if post and not url.startswith(AUTH):
                raise SourceError("request_failed", publish_unknown(url)) from None
            raise

    return await using_vpn(context, root, send, allow_direct=not post,
                           publishing=bool(post and not url.startswith(AUTH)))


async def using_vpn(context, root, load, *, allow_direct=False, publishing=False):
    try:
        response = await load()
    except SourceError as error:
        if error.status != "login_required" or str(error) != MISSING_VPN:
            raise
        if isinstance(context, GatewayRequest):
            if not allow_direct or not context.renewable:
                raise BrowserRequired from None
            context.renewable = False
        async with VPN_AUTO_LOCK:
            await sign_in_vpn(context, root)
            response = await load()
    try:
        token_file(root).with_name("uis-manual-login-required").unlink(missing_ok=True)
    except OSError:
        # The gateway has already answered. A local cleanup failure cannot undo a reply.
        if not publishing:
            raise
    return response


async def use_stored_forum_login(context, root):
    if isinstance(context, GatewayRequest):
        raise BrowserRequired
    payload = await asyncio.to_thread(credentials.read_rn_credential, credentials.RN_FORUM_HELPER)
    if payload is None:
        raise SourceError("login_required", MISSING_FORUM)
    try:
        stored = json.loads(payload)
        revision = stored["revision"]
        email, password = stored["username"], stored["password"]
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{32}", revision):
            raise ValueError
        if not all(isinstance(value, str) and value for value in (email, password)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise SourceError("login_required", MISSING_FORUM) from None
    attempt = token_file(root).with_name("rejected-forum-revision")
    if attempt.exists() and attempt.read_text(encoding="ascii") == revision:
        raise SourceError("login_required", MISSING_FORUM)
    await login_in_browser(context, root, email, password, rejected=(attempt, revision))


async def login(email, password):
    with browser.profile_lock() as root:
        async with browser.browser(root) as context:
            await login_in_browser(context, root, email, password)


async def login_in_browser(context, root, email, password, *, rejected=None):
    status, payload = await with_vpn(
        context, root, AUTH + "/login", data={"email": email, "password": password}, post=True,
    )
    if status == 401:
        if rejected is not None:
            attempt, revision = rejected
            attempt.write_text(revision, encoding="ascii")
        raise SourceError("login_required", "旦挞茶楼拒绝登录。请检查茶楼邮箱和密码。")
    save_token(token_file(root), payload)
    await remember_vpn(context, root)
    token_file(root).with_name("rejected-forum-revision").unlink(missing_ok=True)


async def read(path, parameters=None, *, base=FORUM, data=None, post=False):
    return await read_with_session(
        lambda context, root: read_in_browser(context, root, path, parameters or {}, base=base, data=data, post=post),
        retry_on_timeout=not post,
    )


async def picture(path):
    """Read one picture using the same WebVPN session as forum queries."""
    campus_gateway.validate_picture_path(path)
    root = browser.state_dir()

    async def load(context, _root):
        async with asyncio.timeout(60):
            return await campus_gateway.picture(context, path)

    try:
        cookies = saved_vpn_cookies(root)
        if cookies:
            try:
                return await _gateway_request(cookies, load, root)
            except MalformedCookies:
                pass
            except SourceError as error:
                if error.status != "login_required":
                    raise

        # Reading a usable snapshot does not need the browser profile. Lock
        # only for renewal so a running login browser does not block reads.
        with browser.profile_lock() as root:
            fresh = saved_vpn_cookies(root)
            if not fresh or fresh == cookies:
                async with VPN_AUTO_LOCK:
                    fresh = await _acquire_vpn_cookies(root)
                    save_private_json(token_file(root).with_name("gateway-session.json"), fresh)
        return await _gateway_request(fresh, load, root)
    except (browser.BrowserError, BrowserRequired, httpx.HTTPError, OSError, TimeoutError):
        raise SourceError("request_failed", "茶楼图片没有取到，请稍后再试。") from None


def _replace_route_cookie(cookies, route_cookie):
    kept = [
        cookie for cookie in cookies
        if not (isinstance(cookie, dict)
                and str(cookie.get("domain", "")).lstrip(".") == campus_gateway.VPN_HOST
                and cookie.get("name") == "route")
    ]
    kept.append(route_cookie)
    return kept


class MalformedCookies(BrowserRequired):
    """Cached gateway cookies could not be loaded cleanly."""


async def _gateway_request(cookies, load, root, *, pooled=True):
    try:
        request = await http_session.new_context(storage_state={"cookies": cookies, "origins": []},
                                                 scope=("webvpn", root) if pooled else None)
    except browser.BrowserError as error:
        # The browser profile can still contain a usable session
        # if a previously persisted snapshot is malformed.
        raise MalformedCookies from error
    try:
        pool = browser._idle_pool
        renewable = (pooled and runtime.managed.get() and pool is not None and pool.context is None
                     and not token_file(root).with_name("uis-manual-login-required").exists())
        return await load(GatewayRequest(request, renewable=renewable), root)
    finally:
        await request.dispose()


async def read_with_session(load, *, retry_on_timeout: bool = True):
    with browser.profile_lock() as root:
        cookies = saved_vpn_cookies(root)
        if cookies:
            try:
                try:
                    if not retry_on_timeout:
                        return await _gateway_request(cookies, load, root, pooled=False)
                    return await _gateway_request(cookies, load, root)
                except MalformedCookies:
                    cookies = []
                except (browser.BrowserError, TimeoutError):
                    if not retry_on_timeout:
                        raise
                    route_cookie = await webvpn_cas.probe_healthy_route()
                    if route_cookie is None:
                        raise
                    # A renewal may have rotated the session before the timeout.
                    # Keep the known snapshot until a fresh connection succeeds.
                    previous = saved_vpn_cookies(root)
                    if not previous:
                        raise
                    cookies = _replace_route_cookie(previous, route_cookie)
                    result = await _gateway_request(cookies, load, root, pooled=False)
                    if saved_vpn_cookies(root) == previous:
                        save_private_json(token_file(root).with_name("gateway-session.json"), cookies)
                    return result
            except BrowserRequired:
                pass
        async with browser.browser(root) as context:
            if cookies:
                await restore_vpn(context, root)
            return await load(context, root)


async def remember_result(context, root, payload, post):
    if not isinstance(payload, (list, dict)):
        return
    try:
        await remember_vpn(context, root)
    except (browser.BrowserError, OSError):
        # The reply is already out. Failing to save cookies must not report it as failed.
        if not post:
            raise


async def read_in_browser(context, root, path, parameters, *, base=FORUM, data=None, post=False):
    path_to_token = token_file(root)
    if not path_to_token.exists():
        await use_stored_forum_login(context, root)
    access, refresh = tokens(json.loads(path_to_token.read_text(encoding="utf-8")))
    query = urlencode(parameters) if parameters else ""
    url = f"{base}{path}?{query}" if query else f"{base}{path}"
    status, payload = await with_vpn(context, root, url, token=access, data=data, post=post)
    if status in (200, 201):
        await remember_result(context, root, payload, post)
        return payload
    status, refreshed = await with_vpn(context, root, AUTH + "/refresh", token=refresh, post=True)
    if status == 401:
        await use_stored_forum_login(context, root)
        access, _ = tokens(json.loads(path_to_token.read_text(encoding="utf-8")))
    else:
        save_token(path_to_token, refreshed)
        access, _ = tokens(refreshed)
    status, payload = await with_vpn(context, root, url, token=access, data=data, post=post)
    if status == 401:
        raise SourceError("login_required", MISSING_FORUM)
    await remember_result(context, root, payload, post)
    return payload
