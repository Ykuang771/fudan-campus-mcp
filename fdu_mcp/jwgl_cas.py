"""Establish the direct academic portal session using its official UIS flow."""
import asyncio
import base64
import html
import json
import re
import sys
from copy import copy
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import load_der_public_key

from . import browser, credentials, http_session, parsers
from .canteen_uis import requires_human

UIS = "https://id.fudan.edu.cn"
TIMETABLE = browser.JWGL + browser.TIMETABLE_PATH
PORTAL_LOGIN = browser.JWGL + "/student/sso/login"
PORTAL_HOST = urlsplit(browser.JWGL).hostname
LOGIN_HOPS = (PORTAL_LOGIN, UIS + "/authserver/login", UIS + "/idp/authCenter/authenticate", UIS + "/ac/")
SCHOOL_COOKIES = {PORTAL_HOST, "fudan.edu.cn"}
TICKET_LINK = re.compile(re.escape(PORTAL_LOGIN) + r'''\?[^\s"'<>]+''')
AUTH_HEADERS = {"Origin": UIS, "Referer": UIS + "/ac/"}


def _endpoint(url):
    parts = browser.https_parts(url)
    return f"https://{parts.hostname}{parts.path}"


async def _login_context(client):
    url = TIMETABLE
    for expected in LOGIN_HOPS:
        response = await client.get(url)
        if not response.is_redirect or not response.headers.get("location"):
            return None
        url = urljoin(url, response.headers["location"])
        if _endpoint(url) != expected:
            return None

    parts = urlsplit(url)
    page, _, fragment_query = parts.fragment.partition("?")
    data = parse_qs("&".join((parts.query, fragment_query)))
    contexts = data.get("lck", [])
    if (page != "/index" or data.get("entityId") != [browser.JWGL]
            or len(contexts) != 1 or not 0 < len(contexts[0]) <= 4096):
        return None
    return {"entityId": browser.JWGL, "lck": contexts[0]}


def _json(response):
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Unexpected UIS response")
    return data


def _password_chain(methods):
    entries = methods.get("data")
    if methods.get("second") or requires_human(methods) or not isinstance(entries, list):
        return None
    return next((entry["authChainCode"] for entry in entries
                 if isinstance(entry, dict) and entry.get("moduleCode") == "userAndPwd"
                 and entry.get("authChainCode") and not requires_human(entry)), None)


def _ticket(response):
    if response.is_redirect:
        candidates = [urljoin(str(response.url), response.headers.get("location", ""))]
    else:
        response.raise_for_status()
        candidates = TICKET_LINK.findall(html.unescape(response.text))
    for url in candidates:
        if (_endpoint(url) == PORTAL_LOGIN
                and len(parse_qs(urlsplit(url).query).get("ticket", [])) == 1):
            return url
    raise parsers.changed("复旦 UIS 未返回教务系统的官方回跳。")


def new_client(cookies=(), *, scope=None):
    jar = httpx.Cookies()
    for cookie in cookies:
        if not cookie.is_expired():
            jar.jar.set_cookie(copy(cookie))
    return http_session.direct_client(scope=scope, follow_redirects=False, timeout=6, cookies=jar,
                                      headers={"User-Agent": "Mozilla/5.0"})


def school_cookies(client):
    return [
        copy(cookie) for cookie in client.cookies.jar
        if cookie.domain.lstrip(".").lower() in SCHOOL_COOKIES and not cookie.is_expired()
    ]


def browser_cookies(cookies):
    return [
        dict(name=cookie.name, value=cookie.value, domain=cookie.domain, path=cookie.path,
             secure=cookie.secure, expires=cookie.expires if cookie.expires is not None else -1,
             httpOnly=any(key.lower() == "httponly" for key in cookie._rest))
        for cookie in cookies if not cookie.is_expired()
    ]


async def _redeem(client, url):
    for _ in range(6):
        response = await client.get(url)
        if not response.is_redirect:
            response.raise_for_status()
            return
        location = response.headers.get("location")
        if not location:
            break
        url = urljoin(str(response.url), location)
        parts = browser.https_parts(url)
        if parts.hostname != PORTAL_HOST or not (
            parts.path in {"/", "/student"} or parts.path.startswith("/student/")
        ):
            break
    raise browser.login_required()


async def _authenticate(client, account, marker):
    context = await _login_context(client)
    if context is None:
        return None
    methods = _json(await client.post(UIS + "/idp/authn/queryAuthMethods", json=context, headers=AUTH_HEADERS))
    chain = _password_chain(methods)
    if chain is None:
        return None
    data = _json(await client.get(UIS + "/idp/authn/getJsPublicKey", headers=AUTH_HEADERS))
    public_key = load_der_public_key(base64.b64decode(data["data"], validate=True))
    if not isinstance(public_key, rsa.RSAPublicKey):
        return None
    encrypted = public_key.encrypt(account.password.encode(), padding.PKCS1v15())
    marker.touch(mode=0o600, exist_ok=False)
    auth = _json(await client.post(UIS + "/idp/authn/authExecute", headers=AUTH_HEADERS, json={
        **context,
        "authModuleCode": "userAndPwd",
        "authChainCode": chain,
        "requestType": methods.get("requestType") or "chain_type",
        "authPara": {"loginName": account.username, "password": base64.b64encode(encrypted).decode(), "verifyCode": ""},
    }))
    token = auth.get("loginToken")
    if (str(auth.get("code")) != "200" or auth.get("second") or requires_human(auth)
            or not isinstance(token, str) or not token):
        raise browser.login_required()

    callback = await client.post(UIS + "/idp/authCenter/authnEngine", data={"loginToken": token}, headers=AUTH_HEADERS)
    await _redeem(client, _ticket(callback))
    verified = await client.get(TIMETABLE)
    if verified.status_code != 200 or browser.auth_html(verified.text):
        raise browser.login_required()
    parsers.semester(verified.text)
    cookies = school_cookies(client)
    if not cookies:
        raise browser.login_required()
    marker.unlink(missing_ok=True)
    return cookies


async def establish(root, client):
    marker = root / credentials.ATTEMPT
    if sys.platform != "linux" or marker.exists():
        return None
    payload = await asyncio.to_thread(credentials.read_credential, root)
    if payload is None:
        return None
    try:
        account = credentials.Credential(**json.loads(payload))
        async with asyncio.timeout(28):
            from .performance import measure
            with measure(login=True):
                return await _authenticate(client, account, marker)
    except FileExistsError:
        return None
    except parsers.SourceError:
        if marker.exists():
            raise
        return None
    except (httpx.HTTPError, TimeoutError, KeyError, TypeError, ValueError):
        if marker.exists():
            raise parsers.SourceError("request_failed", "教务 UIS 登录或回跳失败，请在专用浏览器确认会话。") from None
        return None
