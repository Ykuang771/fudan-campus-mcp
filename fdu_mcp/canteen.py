"""Read the school's live canteen counts."""
import asyncio
import json
import time
import re
from contextlib import suppress
from datetime import datetime
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from pydantic import BaseModel

from . import academic, browser, campus_session, canteen_uis, credentials, live, parsers as p

URL = canteen_uis.CANTEEN_URL
ATTEMPT = "canteen-login.pending"
CAMPUSES = ("邯郸", "枫林", "江湾", "张江")
ARRAY = re.compile(r"""\[(?:[^\[\]'"]|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")*\]""", re.S)
CLOSED = re.compile(r"(?:仅|只)(?:在|于)?[^。]{0,100}(?:开放|提供|显示|更新)")


class Canteen(BaseModel):
    campus: str
    name: str
    current: int
    capacity: int | None = None
    occupancy: float | None = None


class Result(BaseModel):
    status: p.Status
    message: str
    source: str = URL
    fetched_at: datetime | None = None
    available: bool | None = None
    items: list[Canteen] | None = None


def login_required():
    return p.SourceError(
        "login_required",
        "需要重新登录复旦食堂。请在运行 MCP 的专用浏览器打开「食堂情况」，完成 UIS 登录和学校要求的增强认证。",
    )


def count(value):
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        return int(value)
    return value if type(value) is int and value >= 0 else None


def parse(html):
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script"):
        arrays = []
        for match in ARRAY.finditer(script.string or ""):
            with suppress(ValueError):
                arrays.append(academic.javascript_literal(match[0], 0))
        groups = []
        for names, people, capacities in zip(arrays, arrays[1:], arrays[2:]):
            if (names and len(names) == len(people) == len(capacities)
                    and all(isinstance(name, str) and re.search(r"[\u4e00-\u9fff]", name) for name in names)
                    and all(count(n) is not None for n in people)
                    and all(n in (None, "") or count(n) is not None for n in capacities)):
                groups.append(list(zip(names, people, capacities)))
        if len(groups) == len(CAMPUSES):
            output = []
            for campus, group in zip(CAMPUSES, groups):
                for name, raw_current, raw_capacity in group:
                    current, capacity = count(raw_current), count(raw_capacity)
                    output.append(Canteen(campus=campus, name=" ".join(name.split()), current=current,
                                          capacity=capacity, occupancy=current / capacity if capacity else None))
            return True, output, "已读取食堂实时人数。"
    text = soup.get_text(" ", strip=True)
    if len(text) <= 300 and CLOSED.search(text):
        return False, [], text
    raise p.changed("食堂页面未返回可识别的人数或开放说明。")


def present(html, campus):
    available, items, message = parse(html)
    if campus:
        items = [item for item in items if item.campus == campus]
    return Result(status="ok" if items else "empty", message=message, items=items,
                  available=available, fetched_at=datetime.now(p.TZ))


SESSION = "canteen-session.json"


async def remember(context, root):
    from .forum_vpn import save_private_json
    with suppress(OSError, browser.BrowserError, AttributeError, TypeError, KeyError, ValueError):
        if hasattr(context, "cookies"):
            values = await context.cookies(URL)
        else:
            values = (await context.request.storage_state())["cookies"]
        cookies = [c for c in values if c["domain"].lstrip(".") == "my.fudan.edu.cn"]
        if cookies:
            save_private_json(root / SESSION, {"cookies": cookies, "time": time.time()})


async def save_from_browser(context, root):
    for page in reversed(context.pages):
        if urlsplit(page.url)._replace(query="", fragment="").geturl() != URL:
            continue
        html = await page.content()
        if urlsplit(page.url)._replace(query="", fragment="").geturl() != URL:
            continue
        result = present(html, None)
        await remember(context, root)
        credentials.reset_attempt(root, attempt_file=ATTEMPT)
        return result
    raise login_required()


async def read(context, root, operation, *, api_only=False):
    page = None
    try:
        try:
            result = present(await browser.get_body(context, URL, URL), operation.campus)
        except p.SourceError as error:
            if error.status not in {"login_required", "structure_changed"}:
                raise
            if api_only:
                if error.status != "login_required" or not await canteen_uis.authenticate_http(
                    context.request, root, ATTEMPT,
                ):
                    raise campus_session.BrowserNeeded() from None
                try:
                    result = present(await browser.get_body(context, URL, URL), operation.campus)
                except p.SourceError as failed:
                    if failed.status == "structure_changed":
                        raise campus_session.BrowserNeeded() from None
                    raise
                await remember(context, root)
                credentials.reset_attempt(root, attempt_file=ATTEMPT)
                return result
        else:
            await remember(context, root)
            credentials.reset_attempt(root, attempt_file=ATTEMPT)
            return result
        enrollment = await asyncio.to_thread(canteen_uis.enrolled_credentials, root)
        page = await context.new_page()
        await page.goto(URL, wait_until="commit", timeout=14000)
        submitted = False
        loop = asyncio.get_running_loop()
        until = loop.time() + 30
        while loop.time() < until:
            with suppress(browser.BrowserError):
                if credentials.uis_sign_in(page.url) and not submitted:
                    if enrollment and canteen_uis.login_context(page.url):
                        if (root / ATTEMPT).exists():
                            raise login_required()
                        if await page.locator(canteen_uis.CAPTCHA_SELECTOR).count():
                            raise login_required()
                        await canteen_uis.authenticate(page, root, ATTEMPT, enrollment)
                        submitted = True
                        until = max(until, loop.time() + 10)
                    else:
                        if await page.locator(credentials.VERIFY_SELECTOR).count():
                            raise login_required()
                        if await page.locator(credentials.ACCOUNT_SELECTOR).count():
                            if (root / ATTEMPT).exists():
                                raise login_required()
                            submitted = await credentials.submit_password(page, root, keyboard=True,
                                                                         attempt_file=ATTEMPT)
                if urlsplit(page.url).netloc == "my.fudan.edu.cn":
                    with suppress(p.SourceError):
                        result = present(await page.content(), operation.campus)
                        await remember(context, root)
                        credentials.reset_attempt(root, attempt_file=ATTEMPT)
                        return result
            await asyncio.sleep(0.35)
        if browser.auth_url(page.url):
            raise login_required()
        raise p.changed("食堂页面未返回可识别的数据。")
    except p.SourceError as error:
        message = str(error)
        if error.status == "login_required" and (browser.state_dir() / ATTEMPT).exists():
            message = "食堂 UIS 上次认证未完成，已停止重复提交。请在专用浏览器运行 login --canteen 完成增强认证并输入 canteen 验证。"
        return Result(status=error.status, message=message)
    except (browser.BrowserError, OSError, ValueError, TimeoutError):
        return Result(status="request_failed", message="食堂人数查询连接失败或超时。")
    finally:
        if page is not None:
            with suppress(browser.BrowserError):
                await page.close()


async def query(operation):
    try:
        shared = await live.relay(browser.state_dir(), operation, Result)
        if shared is not None:
            return shared
        with browser.profile_lock() as root:
            if not (root / "chromium").exists():
                raise login_required()
            snapshot = root / SESSION
            if snapshot.is_file():
                from . import http_session
                with suppress(OSError, ValueError, KeyError, TypeError, browser.BrowserError, p.SourceError):
                    saved = json.loads(snapshot.read_text(encoding="utf8"))
                    if 0 <= time.time() - saved["time"] < 86400:
                        api = await http_session.new_context(storage_state=saved, scope=("campus", root))
                        try:
                            from types import SimpleNamespace
                            result = present(await browser.get_body(SimpleNamespace(request=api), URL, URL), operation.campus)
                            credentials.reset_attempt(root, attempt_file=ATTEMPT)
                            return result
                        finally:
                            await api.dispose()
            return await campus_session.read(root, operation, read, start_direct=True)
    except p.SourceError as error:
        message = str(error)
        if error.status == "login_required" and (browser.state_dir() / ATTEMPT).exists():
            message = "食堂 UIS 上次认证未完成，已停止重复提交。请在专用浏览器运行 login --canteen 完成增强认证并输入 canteen 验证。"
        return Result(status=error.status, message=message)
    except (browser.BrowserError, OSError, ValueError, TimeoutError):
        return Result(status="request_failed", message="食堂人数查询连接失败或超时。")
