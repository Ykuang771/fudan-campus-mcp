"""Public notice index from Fudan's Academic Affairs Office."""
import asyncio
import re
import unicodedata
from contextlib import suppress
from datetime import date as CalendarDate, datetime
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel

from . import browser, credentials, live, parsers as p

ORIGIN = "https://jwc.fudan.edu.cn"
INDEX = ORIGIN + "/gzdt/"
SOURCE = "复旦大学教务处 · 工作动态"
LIST_PATH = re.compile(r"/gzdt/list(?:[2-9]|[1-9][0-9]+)?\.htm\Z")
ARTICLE_PATH = re.compile(r"/[a-f0-9]{2}/[a-f0-9]{2}/c[0-9]+a[0-9]+/page\.(?:htm|psp)\Z")
FILE_PATH = re.compile(r"/_upload/article/files/[^?]+\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|7z|csv|txt|wps)\Z", re.I)
LOGIN_ATTEMPT = "notices-login.pending"
BODY_LIMIT = 20000


class Notice(BaseModel):
    date: CalendarDate
    title: str
    url: str


class Result(BaseModel):
    status: p.Status
    message: str
    source: str = SOURCE
    source_url: str = INDEX + "list.htm"
    fetched_at: datetime | None = None
    items: list[Notice] | None = None
    pages_scanned: int = 0
    has_more_pages: bool = False


class Attachment(BaseModel):
    title: str
    url: str


class Article(BaseModel):
    status: p.Status
    message: str
    source: str = SOURCE
    source_url: str | None = None
    title: str | None = None
    date: CalendarDate | None = None
    body: str | None = None
    body_truncated: bool = False
    attachments: list[Attachment] | None = None
    fetched_at: datetime | None = None


def public_url(href):
    if not href:
        return None
    url = urljoin(INDEX, href)
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme == "https" and parts.netloc == "jwc.fudan.edu.cn" and not parts.fragment:
        return url
    return None


def parse_page(body):
    soup = BeautifulSoup(body, "html.parser")
    table = soup.select_one(".wp_article_list_table")
    if table is None:
        raise p.changed("教务处网站未返回预期的通知列表。")
    notices = []
    for cell in table.select("td.ti"):
        link = cell.parent.select_one("a[href]")
        title = p.text(link)
        if not title:
            raise p.changed("教务处通知缺少标题。")
        # Some listings link to outside sites. Preserve their title and date
        # only when the official listing provides a same-site link.
        url = public_url(link["href"])
        if not url:
            continue
        try:
            posted = CalendarDate.fromisoformat(cell.get_text(strip=True))
        except ValueError:
            raise p.changed("教务处通知的发布日期格式已变化。") from None
        notices.append(Notice(date=posted, title=title, url=url))
    if not table.select_one("td.ti"):
        raise p.changed("教务处通知列表中缺少发布日期字段。")
    next_link = soup.select_one("a.next[href]")
    next_url = public_url(next_link["href"]) if next_link else None
    if next_url and (not LIST_PATH.fullmatch(urlsplit(next_url).path) or urlsplit(next_url).query):
        raise p.changed("教务处通知的分页地址已变化。")
    return notices, next_url


def normalized(value):
    return unicodedata.normalize("NFKC", value).casefold()


def article_url(url):
    clean = public_url(url)
    if clean and clean == url:
        parts = urlsplit(clean)
        if ARTICLE_PATH.fullmatch(parts.path) and not parts.query:
            return clean
    raise p.SourceError("invalid_input", "请使用公开教务通知查询返回的教务处文章链接。")


def parse_article(body, url):
    soup = BeautifulSoup(body, "html.parser")
    title = p.text(soup.select_one(".arti_title, .article-title, .article_title, h1")) or p.text(soup.title)
    content = soup.select_one(".wp_articlecontent, .arti_content")
    if content is None or not title:
        raise p.changed("教务处文章没有返回可识别的标题或正文。")
    attachments = {}
    for link in content.select("a[href]"):
        candidate = public_url(urljoin(url, link["href"]))
        if candidate:
            parts = urlsplit(candidate)
            if FILE_PATH.fullmatch(parts.path) and not parts.query:
                attachments.setdefault(candidate, Attachment(title=p.text(link) or parts.path.rsplit("/", 1)[-1],
                                                            url=candidate))
    stamp = p.text(soup.select_one(".arti_update, .arti_metas, .article-date")) or ""
    match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", stamp)
    posted = None
    if match:
        with suppress(ValueError):
            posted = CalendarDate.fromisoformat(match[0])
    for unwanted in content.select("script, style"):
        unwanted.decompose()
    text = content.get_text("\n", strip=True)
    status = "ok" if text or attachments else "unsupported"
    return Article(status=status, message="已读取通知。" if status == "ok" else "此通知没有可提取的正文或附件链接。",
                   source_url=url, title=title, date=posted, body=text[:BODY_LIMIT] or None,
                   body_truncated=len(text) > BODY_LIMIT, attachments=list(attachments.values()),
                   fetched_at=datetime.now(p.TZ))


def article_login_required():
    return p.SourceError("login_required", "教务处正文要求复旦 UIS 登录。请在运行环境的专用浏览器打开该通知并完成登录。")


async def public_article(url):
    async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
        for _ in range(3):
            from .performance import measure
            with measure():
                response = await client.get(url)
            if response.is_redirect:
                target = urljoin(url, response.headers.get("location", ""))
                if browser.auth_url(target) or (
                    urlsplit(target).scheme == "https" and urlsplit(target).netloc == "xxb.fudan.edu.cn"
                    and urlsplit(target).path == "/login"
                ):
                    raise article_login_required()
                try:
                    url = article_url(target)
                except p.SourceError:
                    raise p.changed("教务处通知跳到了未识别的地址。") from None
                continue
            if response.status_code in {401, 403}:
                raise article_login_required()
            if response.status_code == 404:
                raise p.SourceError("unsupported", "教务处通知链接已失效。")
            response.raise_for_status()
            if browser.auth_html(response.text):
                raise article_login_required()
            return parse_article(response.text, url)
    raise p.changed("教务处通知跳转次数超出预期。")


async def article_in_browser(context, root, requested):
    url = article_url(requested)
    page = await context.new_page()
    previous_attempt = (root / LOGIN_ATTEMPT).exists()
    submitted = False
    try:
        await page.goto(url, wait_until="commit", timeout=17000)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 35
        while loop.time() < deadline:
            address = urlsplit(page.url)
            if address.scheme == "https" and address.netloc == "jwc.fudan.edu.cn" and ARTICLE_PATH.fullmatch(address.path):
                await page.wait_for_load_state("domcontentloaded", timeout=10000)
                body = await page.content()
                if not browser.auth_html(body):
                    result = parse_article(body, ORIGIN + address.path)
                    credentials.reset_attempt(root, attempt_file=LOGIN_ATTEMPT)
                    return result
            if credentials.uis_sign_in(page.url) and not submitted:
                if await page.locator(credentials.VERIFY_SELECTOR).count():
                    raise article_login_required()
                if previous_attempt and await page.locator(credentials.ACCOUNT_SELECTOR).count():
                    raise article_login_required()
                submitted = await credentials.submit_password(page, root, keyboard=True, attempt_file=LOGIN_ATTEMPT)
            elif address.netloc and address.netloc not in {
                "jwc.fudan.edu.cn", "xxb.fudan.edu.cn", "id.fudan.edu.cn", "uis.fudan.edu.cn",
            }:
                raise p.changed("教务处通知跳到了未识别的地址。")
            await asyncio.sleep(0.25)
        raise article_login_required()
    except p.SourceError as error:
        return Article(status=error.status, message=str(error), source_url=url)
    except browser.BrowserError:
        error = article_login_required() if browser.auth_url(page.url) else browser.browser_failure()
        return Article(status=error.status, message=str(error), source_url=url)
    finally:
        with suppress(browser.BrowserError):
            await page.close()


async def detail(requested):
    url = None
    try:
        url = article_url(requested)
        try:
            return await public_article(url)
        except p.SourceError as error:
            if error.status != "login_required":
                raise
        active = await live.relay(browser.state_dir(), live.NoticeQuery(source="notice", url=url), Article)
        if active is not None:
            return active
        with browser.profile_lock() as root:
            async with browser.browser(root) as context:
                return await article_in_browser(context, root, url)
    except p.SourceError as error:
        return Article(status=error.status, message=str(error), source_url=url)
    except (browser.BrowserError, httpx.HTTPError, OSError, ValueError, TimeoutError):
        return Article(status="request_failed", message="读取教务处通知失败或超时。", source_url=url)


async def query(keyword=None, since=None, limit=10, pages=2):
    try:
        since_day = CalendarDate.fromisoformat(since) if since else None
    except ValueError:
        return Result(status="invalid_input", message="请提供有效的发布日期下限。")
    words = normalized(keyword).split() if keyword is not None else []
    if keyword is not None and not words:
        return Result(status="invalid_input", message="请提供非空的通知标题关键词。")
    url = INDEX + "list.htm"
    visited = set()
    matched = {}
    try:
        async with asyncio.timeout(25), httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
            for _ in range(pages):
                if url is None:
                    break
                if url in visited:
                    raise p.changed("教务处通知分页出现循环。")
                from .performance import measure
                with measure():
                    response = await client.get(url)
                response.raise_for_status()
                rows, url = parse_page(response.text)
                visited.add(str(response.url))
                for item in rows:
                    if (since_day is None or item.date >= since_day) and all(
                        word in normalized(item.title) for word in words
                    ):
                        matched.setdefault(item.url, item)
                if not words and since_day is None and len(matched) >= limit:
                    break
        items = sorted(matched.values(), key=lambda item: item.date, reverse=True)[:limit]
        return Result(status="ok" if items else "empty", message="已读取公开通知。" if items
                      else "已扫描的教务处通知页面没有匹配标题。",
                      fetched_at=datetime.now(p.TZ), items=items, pages_scanned=len(visited),
                      has_more_pages=url is not None)
    except p.SourceError as error:
        return Result(status=error.status, message=str(error), pages_scanned=len(visited))
    except (httpx.HTTPError, TimeoutError):
        return Result(status="request_failed", message="教务处公开通知请求失败或超时。", pages_scanned=len(visited))
