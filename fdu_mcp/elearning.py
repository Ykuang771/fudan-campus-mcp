"""Read the school's Canvas with the deployment's own UIS session."""
import asyncio
import json
import re
import shutil
import tempfile
from pathlib import Path
from contextlib import suppress
from datetime import date, datetime, timedelta
from typing import Literal
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel

from . import browser, credentials, http_session, live
from .forum_vpn import save_private_json
from .parsers import SourceError, SourceReport, Status, TZ, changed

HOST = "elearning.fudan.edu.cn"
ORIGIN = "https://" + HOST
ENTRY = ORIGIN + "/login/cas"
SESSION_FILE = "elearning-session.json"
LOGIN_ATTEMPT = "elearning-login.pending"
IDENTIFIER = re.compile(r"[1-9][0-9]{0,17}\Z")
NEXT_LINK = re.compile(r'<([^>]+)>;\s*rel="?next"?(?:\s*[,;]|\s*$)', re.I)
MATERIAL_LINK = re.compile(r"/(?:courses/([1-9][0-9]{0,17})/)?files/([1-9][0-9]{0,17})(?:/(?:preview|download))?/?\Z")
ANNOUNCEMENT_BUDGET = 4
PDF_STORAGE_HOST = "elearning.obs.fudan.edu.cn"
PDF_MAX_BYTES = 5 * 1024 * 1024
PDF_PAGE_CHARS = 4000
SubmissionStatus = Literal["pending", "submitted", "unknown", "not_required"]


class Material(BaseModel):
    title: str
    url: str


class AssignmentDetail(BaseModel):
    instructions: str | None = None
    instructions_truncated: bool = False
    submission_types: list[str]
    unlock_at: datetime | None = None
    lock_at: datetime | None = None
    can_submit: bool | None = None
    locked_for_user: bool | None = None
    materials: list[Material]
    materials_truncated: bool = False


class Item(BaseModel):
    id: str
    course_id: str
    title: str
    url: str
    course_code: str | None = None
    due_at: datetime | None = None
    posted_at: datetime | None = None
    excerpt: str | None = None
    submission_status: SubmissionStatus | None = None
    kind: Literal["assignment", "announcement", "file"] | None = None
    updated_at: datetime | None = None
    content_type: str | None = None
    size_bytes: int | None = None
    detail: AssignmentDetail | None = None


class FilePage(BaseModel):
    page: int
    text: str
    truncated: bool = False


class Result(BaseModel):
    status: Status | Literal["partial"]
    message: str
    source: str = "复旦 eLearning"
    fetched_at: datetime | None = None
    items: list[Item] | None = None
    sources: list[SourceReport] | None = None
    truncated: bool = False
    page: int | None = None
    has_more_pages: bool | None = None
    file_pages: list[FilePage] | None = None


def login_required():
    return SourceError("login_required", "需要重新登录复旦 eLearning。若学校要求人工验证，请在 RN 专用浏览器完成。")


def trusted(url, path=None):
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.netloc == HOST and not parsed.fragment
            and (path is None or parsed.path == path))


def _is_permission_denied_401(data) -> bool:
    if not isinstance(data, dict):
        return False
    status = str(data.get("status") or "").strip().lower()
    if status in {"unauthenticated", "未认证"}:
        return False
    if status in {"unauthorized", "未授权"}:
        return True
    errors = data.get("errors")
    if isinstance(errors, list):
        for err in errors:
            if isinstance(err, dict):
                message = str(err.get("message") or "").strip().lower()
                if "用户无权执行该操作" in message or "not authorized" in message:
                    return True
    return False


async def fetch_json(request, url):
    response = await request.get(url, headers={"Accept": "application/json"},
                                 max_redirects=0, timeout=10000)
    try:
        status = response.status
        target = urljoin(url, response.headers.get("location", ""))
        if 300 <= status < 400:
            if browser.auth_url(target) or (trusted(target) and urlsplit(target).path.startswith("/login")):
                raise login_required()
            raise changed("eLearning 查询返回了意外的跳转。")
        if status == 401:
            with suppress(ValueError):
                data = await response.json()
                if _is_permission_denied_401(data):
                    raise SourceError("unsupported", "该课程未向当前账号开放此内容。")
            raise login_required()
        if status in {403, 404}:
            raise SourceError("unsupported", "该课程或接口对当前账号不可用。")
        if status != 200:
            raise SourceError("request_failed", f"eLearning 返回 HTTP {status}。")
        if "json" not in response.headers.get("content-type", "").lower():
            raise changed("eLearning 没有返回预期的 JSON。")
        try:
            return await response.json(), response.headers.get("link", "")
        except ValueError:
            raise changed("eLearning 的 JSON 无法解析。") from None
    finally:
        await response.dispose()


async def rows(request, path, params):
    url = f"{ORIGIN}{path}?{urlencode([*params, ('per_page', 100)])}"
    seen = set()
    result = []
    for _ in range(15):
        if not trusted(url, path) or url in seen:
            raise changed("eLearning 返回了异常分页链接。")
        seen.add(url)
        payload, links = await fetch_json(request, url)
        if not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
            raise changed("eLearning 未返回预期的列表。")
        result.extend(payload)
        next_link = NEXT_LINK.search(links)
        if not next_link:
            return result
        url = urljoin(url, next_link[1])
    raise SourceError("request_failed", "eLearning 查询超过可读取的分页数。")


async def calendar_assignment_courses(request, course_ids, start, end):
    """Use the current user's calendar to find courses with dated assignments."""
    found = set()
    # Canvas accepts at most ten contexts. Pad date-only filters for the
    # site's calendar timezone and apply the Beijing date filter locally.
    for offset in range(0, len(course_ids), 10):
        batch = set(course_ids[offset:offset + 10])
        params = [
            ("type", "assignment"),
            ("start_date", (start - timedelta(days=1)).isoformat()),
            ("end_date", (end + timedelta(days=1)).isoformat()),
            ("excludes[]", "description"),
            *[("context_codes[]", f"course_{course}") for course in sorted(batch)],
        ]
        for event in await rows(request, "/api/v1/calendar_events", params):
            assignment = event.get("assignment")
            if not isinstance(assignment, dict):
                raise changed("eLearning 日历未返回预期的作业。")
            course = str(assignment.get("course_id", ""))
            if (course not in batch or event.get("context_code") != f"course_{course}"
                    or not IDENTIFIER.fullmatch(str(assignment.get("id", "")))):
                raise changed("eLearning 日历返回了异常的作业编号。")
            due = timestamp(assignment.get("due_at"))
            displayed = timestamp(event.get("start_at"))
            if due is None or displayed is None or due != displayed:
                raise changed("eLearning 日历与作业的截止时间不一致。")
            if start <= due.date() <= end:
                found.add(course)
    return found


def timestamp(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise changed("eLearning 时间字段格式变化。")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.astimezone(TZ)
    except ValueError:
        pass
    raise changed("eLearning 时间字段缺少有效时区或日期。")


def submission_status(row) -> SubmissionStatus:
    modes = row.get("submission_types")
    types = {mode for mode in modes if isinstance(mode, str)} if isinstance(modes, list) else set()
    if types and types <= {"none", "not_graded"}:
        return "not_required"
    submission = row.get("submission")
    if not isinstance(submission, dict):
        return "unknown"
    state = submission.get("workflow_state")
    if state == "unsubmitted":
        if submission.get("submitted_at") is not None or not types or types <= {"on_paper", "none", "not_graded"}:
            return "unknown"
        return "pending"
    if state in ("submitted", "pending_review") or isinstance(submission.get("submitted_at"), str):
        return "submitted"
    return "unknown"


def parse_item(row, operation, course_id):
    item_id = str(row.get("id", ""))
    title = row.get("title" if operation == "announcements" else "name")
    if not IDENTIFIER.fullmatch(item_id) or not isinstance(title, str) or not title.strip():
        raise changed("eLearning 条目缺少有效编号或标题。")
    if operation == "courses":
        return Item(id=item_id, course_id=item_id, title=title, url=f"{ORIGIN}/courses/{item_id}",
                    course_code=row.get("course_code"))
    supplied_url = row.get("html_url")
    if not isinstance(supplied_url, str) or not trusted(supplied_url):
        supplied_url = f"{ORIGIN}/courses/{course_id}"
    else:
        supplied_url = ORIGIN + urlsplit(supplied_url).path
    if operation == "assignments":
        return Item(id=item_id, course_id=course_id, title=title, url=supplied_url,
                    due_at=timestamp(row.get("due_at")), submission_status=submission_status(row),
                    kind="assignment", updated_at=timestamp(row.get("updated_at")))
    if row.get("context_code") != f"course_{course_id}":
        raise changed("eLearning 公告返回了意外的课程编号。")
    body = row.get("message")
    excerpt = BeautifulSoup(body, "html.parser").get_text(" ", strip=True)[:600] if isinstance(body, str) else None
    return Item(id=item_id, course_id=course_id, title=title, url=supplied_url,
                posted_at=timestamp(row.get("posted_at")), excerpt=excerpt, kind="announcement")


def file_item(row, course):
    ident = str(row.get("id", ""))
    name = row.get("display_name") or row.get("filename")
    if not IDENTIFIER.fullmatch(ident) or not isinstance(name, str) or not name.strip():
        raise changed("eLearning 课件缺少有效编号或文件名。")
    size = row.get("size")
    content_type = row.get("content-type")
    return Item(id=ident, course_id=course, title=name.strip(), kind="file",
                url=f"{ORIGIN}/courses/{course}/files/{ident}", updated_at=timestamp(row.get("updated_at")),
                size_bytes=size if type(size) is int and size >= 0 else None,
                content_type=content_type if isinstance(content_type, str) else None)


async def course_module_files(request, operation, keyword: str | None) -> Result:
    course_id = operation.course_id
    modules = await rows(request, f"/api/v1/courses/{course_id}/modules", [("include[]", "items")])
    collected: list[Item] = []
    seen: set[str] = set()
    needle = keyword.casefold() if keyword else None

    start = (operation.page - 1) * operation.size
    stop = start + operation.size
    for module in modules:
        if len(seen) > stop:
            break
        if module.get("published") is False:
            continue
        module_name = module.get("name")
        module_label = module_name.strip() if isinstance(module_name, str) and module_name.strip() else None
        raw_items = module.get("items")
        items_count = module.get("items_count")
        if raw_items is None and items_count == 0:
            continue
        if not isinstance(raw_items, list) or (isinstance(items_count, int) and items_count > len(raw_items)):
            module_id = str(module.get("id", ""))
            if not IDENTIFIER.fullmatch(module_id):
                raise changed("eLearning 课程单元缺少有效编号。")
            raw_items = await rows(request, f"/api/v1/courses/{course_id}/modules/{module_id}/items", [])

        for row in raw_items:
            if (not isinstance(row, dict) or row.get("type") != "File"
                    or row.get("published") is False or row.get("hidden_for_user") is True):
                continue
            file_id = str(row.get("content_id", ""))
            title = row.get("title")
            if not IDENTIFIER.fullmatch(file_id) or not isinstance(title, str) or not title.strip() or file_id in seen:
                continue
            cleaned_title = title.strip()
            if needle and needle not in cleaned_title.casefold() and (
                not module_label or needle not in module_label.casefold()
            ):
                continue
            seen.add(file_id)
            if len(seen) > stop:
                break
            if len(seen) <= start:
                continue
            collected.append(Item(
                id=file_id,
                course_id=course_id,
                title=cleaned_title,
                url=f"{ORIGIN}/courses/{course_id}/files/{file_id}",
                excerpt=module_label,
                kind="file",
            ))

    page_items = collected
    has_more = len(seen) > stop
    return Result(
        status="ok" if page_items else "empty",
        message="该课程未直接开放文件目录，已从课程单元（Modules）读取课件列表。" if page_items else "此页没有可见的匹配课件。",
        items=page_items,
        page=operation.page,
        has_more_pages=has_more,
        fetched_at=datetime.now(TZ),
    )


async def course_files(request, operation):
    keyword = operation.keyword.strip() if operation.keyword else None
    if operation.keyword and not keyword:
        raise SourceError("invalid_input", "请提供非空的课件名称关键词。")
    path = f"/api/v1/courses/{operation.course_id}/files"
    params = {"page": operation.page, "per_page": operation.size, "sort": "updated_at", "order": "desc"}
    if keyword:
        params["search_term"] = keyword
    url = f"{ORIGIN}{path}?{urlencode(params)}"
    try:
        payload, links = await fetch_json(request, url)
    except SourceError as error:
        if error.status == "unsupported":
            return await course_module_files(request, operation, keyword)
        raise
    if not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
        raise changed("eLearning 未返回预期的课件列表。")
    items = [file_item(row, operation.course_id) for row in payload if row.get("hidden_for_user") is not True]
    return Result(status="ok" if items else "empty",
                  message="已读取课件元数据。" if items else "此页没有可见的匹配课件。",
                  items=items[:operation.size], page=operation.page, has_more_pages=NEXT_LINK.search(links) is not None,
                  fetched_at=datetime.now(TZ))


async def download_pdf(request, url, destination):
    # Copy only current eLearning cookies in memory. Never forward them to a CDN.
    state = await request.storage_state()
    client = await http_session.new_context(storage_state={"cookies": canvas_cookies(state["cookies"])})
    storage = None
    try:
        for _ in range(4):
            if not trusted(url):
                target = urlsplit(url)
                if (storage is not None or target.scheme != "https"
                        or target.netloc != PDF_STORAGE_HOST or target.fragment):
                    raise changed("eLearning 附件跳转到未验证的站点，已停止下载。")
                storage = await http_session.new_context()
            active = storage if storage is not None else client
            async with active.stream_get(url, headers={
                "Accept": "application/pdf, application/octet-stream", "Accept-Encoding": "identity",
            }) as response:
                status = response.status_code
                if 300 <= status < 400:
                    if storage is not None:
                        raise changed("eLearning 文件存储返回了意外的跳转。")
                    location = response.headers.get("location")
                    if not location:
                        raise changed("eLearning 附件跳转缺少目标。")
                    url = urljoin(url, location)
                    if browser.auth_url(url) or (trusted(url) and urlsplit(url).path.startswith("/login")):
                        raise login_required()
                    continue
                if status == 401:
                    raise login_required()
                if status in {403, 404}:
                    raise SourceError("unsupported", "该附件未向当前账号开放。")
                if status != 200:
                    raise SourceError("request_failed", f"eLearning 附件返回 HTTP {status}。")
                mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if mime not in {"application/pdf", "application/octet-stream"}:
                    raise changed("eLearning 没有返回 PDF。")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise changed("eLearning 返回了未预期的附件编码。")
                declared = response.headers.get("content-length", "")
                if declared.isdecimal() and int(declared) > PDF_MAX_BYTES:
                    raise SourceError("unsupported", "PDF 超过 5 MiB 上限。")
                size = 0
                with destination.open("wb") as out:
                    async for chunk in response.aiter_raw(chunk_size=65536):
                        size += len(chunk)
                        if size > PDF_MAX_BYTES:
                            raise SourceError("unsupported", "PDF 超过 5 MiB 上限。")
                        out.write(chunk)
                with destination.open("rb") as saved:
                    if saved.read(5) != b"%PDF-":
                        raise changed("下载内容不是有效的 PDF 文件。")
                return
        raise changed("eLearning 附件跳转次数超限。")
    except httpx.HTTPError:
        raise SourceError("request_failed", "eLearning 附件下载失败。") from None
    finally:
        await client.dispose()
        if storage is not None:
            await storage.dispose()


async def extract_pdf_pages(command, path, first_page, page_count):
    proc = await asyncio.create_subprocess_exec(
        command, "-f", str(first_page), "-l", str(first_page + page_count - 1),
        "-enc", "UTF-8", "-layout", str(path), "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(8):
            output = bytearray()
            while chunk := await proc.stdout.read(16384):
                output.extend(chunk)
                if len(output) > 131072:
                    raise SourceError("unsupported", "所选 PDF 页面的文本过长，请每次查一页。")
            if await proc.wait() != 0:
                raise SourceError("unsupported", "PDF 无法解析，或起始页超出范围。")
    except TimeoutError:
        raise SourceError("request_failed", "PDF 解析超时。") from None
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
    raw_pages = output.decode("utf-8", errors="replace").split("\f")
    if output.endswith(b"\f"):
        raw_pages.pop()  # Poppler inserts a form feed after each actual page.
    return [FilePage(page=first_page + offset, text=text.strip()[:PDF_PAGE_CHARS],
                     truncated=len(text.strip()) > PDF_PAGE_CHARS)
            for offset, text in enumerate(raw_pages[:page_count])]


async def read_course_file(request, operation):
    course, ident = operation.course_id, operation.file_id
    if not ident:
        raise SourceError("invalid_input", "请提供 eLearning 文件 ID。")
    metadata, _ = await fetch_json(request, f"{ORIGIN}/api/v1/courses/{course}/files/{ident}")
    if (not isinstance(metadata, dict) or str(metadata.get("id")) != ident
            or (metadata.get("context_id") is not None and str(metadata["context_id"]) != course)
            or metadata.get("context_type") not in (None, "Course")):
        raise changed("eLearning 未返回指定课程附件。")
    if any(metadata.get(key) is True for key in ("hidden_for_user", "locked_for_user")):
        raise SourceError("unsupported", "该附件未向当前账号开放。")
    item = file_item(metadata, course)
    if (item.content_type or "").lower().split(";", 1)[0].strip() != "application/pdf":
        raise SourceError("unsupported", "此工具暂只支持 PDF。")
    if item.size_bytes is not None and item.size_bytes > PDF_MAX_BYTES:
        raise SourceError("unsupported", "PDF 超过 5 MiB 上限。")
    command = shutil.which("pdftotext")
    if not command:
        raise SourceError("unsupported", "服务器缺少 PDF 文本提取工具 pdftotext。")
    raw_url = metadata.get("url")
    download = urljoin(ORIGIN, raw_url) if isinstance(raw_url, str) else ""
    allowed_paths = {f"/files/{ident}/download", f"/courses/{course}/files/{ident}/download"}
    if not trusted(download) or urlsplit(download).path not in allowed_paths:
        download = f"{ORIGIN}/courses/{course}/files/{ident}/download"
    with tempfile.TemporaryDirectory(prefix="fdu-eln-") as directory:
        path = Path(directory) / "attachment.pdf"
        await download_pdf(request, download, path)
        pages = await extract_pdf_pages(command, path, operation.first_page, operation.page_count)
    readable = any(page.text for page in pages)
    return Result(status="ok" if readable else "empty",
                  message="已提取 PDF 文本，公式请以原页为准。" if readable else "所选页无可提取文本，暂不支持 OCR。",
                  items=[item], file_pages=pages, truncated=any(p.truncated for p in pages),
                  fetched_at=datetime.now(TZ))


async def assignment_detail(request, operation):
    course, ident = operation.course_id, operation.assignment_id
    if ident is None:
        raise SourceError("invalid_input", "请先通过作业列表获取作业 ID。")
    resource = f"{ORIGIN}/courses/{course}/assignments/{ident}"
    params = urlencode([("include[]", "submission"), ("include[]", "can_submit")])
    row, _ = await fetch_json(request, f"{ORIGIN}/api/v1/courses/{course}/assignments/{ident}?{params}")
    if (not isinstance(row, dict) or str(row.get("id")) != ident
            or (row.get("course_id") is not None and str(row["course_id"]) != course)):
        raise changed("eLearning 未返回指定作业。")
    result = parse_item(row, "assignments", course)
    result.url = resource
    description = row.get("description")
    soup = BeautifulSoup(description if isinstance(description, str) else "", "html.parser")
    for unwanted in soup.select("script, style"):
        unwanted.decompose()
    links = {}
    for node in soup.select("a[href], img[src]"):
        href = node.get("href") or node.get("src")
        if not href:
            continue
        with suppress(ValueError):
            target = urlsplit(urljoin(resource, href))
            if (target.scheme, target.netloc) != ("https", HOST):
                continue
            match = MATERIAL_LINK.fullmatch(target.path)
            if match and (match[1] is None or match[1] == course):
                url = f"{ORIGIN}/courses/{course}/files/{match[2]}"
                title = node.get_text(" ", strip=True) or node.get("alt") or "作业资料"
                links.setdefault(url, Material(title=title[:200], url=url))
    instructions = soup.get_text("\n", strip=True)
    modes = row.get("submission_types")
    result.detail = AssignmentDetail(
        instructions=instructions[:12000] or None, instructions_truncated=len(instructions) > 12000,
        submission_types=[mode for mode in modes if isinstance(mode, str)] if isinstance(modes, list) else [],
        unlock_at=timestamp(row.get("unlock_at")), lock_at=timestamp(row.get("lock_at")),
        can_submit=row["can_submit"] if type(row.get("can_submit")) is bool else None,
        locked_for_user=row["locked_for_user"] if type(row.get("locked_for_user")) is bool else None,
        materials=list(links.values())[:25], materials_truncated=len(links) > 25,
    )
    return Result(status="ok", message="已读取指定作业的说明和提交信息。", items=[result], fetched_at=datetime.now(TZ))


async def course_updates(request, operation):
    try:
        since = date.fromisoformat(operation.since) if operation.since else datetime.now(TZ).date() - timedelta(days=6)
    except ValueError:
        raise SourceError("invalid_input", "请提供有效的起始日期。") from None

    async def source(kind, label):
        try:
            async with asyncio.timeout(ANNOUNCEMENT_BUDGET if kind == "announcements" else None):
                result = await read(request, operation.model_copy(update={"operation": kind, "since": since.isoformat()}))
            items = [item for item in result.items or [] if (stamp := item.updated_at or item.posted_at)
                     and stamp.date() >= since]
            return items, SourceReport(source=label, status="ok" if items else "empty",
                                       message="已读取。" if items else "范围内没有带日期的更新。",
                                       fetched_at=result.fetched_at)
        except SourceError as error:
            return [], SourceReport(source=label, status=error.status, message=str(error))
        except (browser.BrowserError, OSError, TimeoutError):
            return [], SourceReport(source=label, status="request_failed", message="连接失败或超时。")

    batches = await asyncio.gather(source("announcements", "课程公告"), source("assignments", "作业更新"))
    reports = [report for _, report in batches]
    available = [report for report in reports if report.status in {"ok", "empty"}]
    if not available and any(report.status == "login_required" for report in reports):
        raise login_required()
    items = sorted((item for group, _ in batches for item in group),
                   key=lambda item: item.updated_at or item.posted_at, reverse=True)
    status = ("ok" if items else "empty") if len(available) == len(reports) else (
        "partial" if available else reports[0].status
    )
    message = f"已检查 {since.isoformat()} 起的公告发布和作业更新。" if available else "课程公告和作业暂无法读取。"
    return Result(status=status, message=message, fetched_at=datetime.now(TZ) if available else None,
                  items=items[:50] if available else None, sources=reports, truncated=len(items) > 50)


async def read(request, operation: live.ElearningQuery):
    course = operation.course_id
    kind = operation.operation
    if kind != "courses" and course is None:
        raise SourceError("invalid_input", "请先查询 eLearning 课程 ID。")
    if kind == "updates":
        return await course_updates(request, operation)
    if kind == "files":
        return await course_files(request, operation)
    if kind == "read_file":
        return await read_course_file(request, operation)
    if kind == "assignment_detail":
        return await assignment_detail(request, operation)
    if kind == "courses":
        path, params = "/api/v1/courses", [("enrollment_state", "active")]
    elif kind == "assignments":
        path, params = f"/api/v1/courses/{course}/assignments", [("include[]", "submission")]
    else:
        path, params = "/api/v1/announcements", [("context_codes[]", f"course_{course}")]
        if operation.since:
            params.append(("start_date", operation.since))
    data = await rows(request, path, params)
    items = [parse_item(row, kind, course) for row in data]
    if kind == "assignments":
        items.sort(key=lambda item: (item.due_at is None, item.due_at))
    elif kind == "announcements":
        items.sort(key=lambda item: (item.posted_at is not None, item.posted_at), reverse=True)
    return Result(status="ok" if items else "empty", message="查询成功。" if items else "此范围没有数据。",
                  items=items, fetched_at=datetime.now(TZ))


def canvas_cookies(cookies):
    return [cookie for cookie in cookies
            if isinstance(cookie, dict) and str(cookie.get("domain", "")).lstrip(".") == HOST]


async def save_session(context, root):
    cookies = canvas_cookies(await context.cookies(ORIGIN))
    if cookies:
        save_private_json(root / SESSION_FILE, {"cookies": cookies, "origins": []})


async def authenticate(context, root):
    page = await context.new_page()
    submitted = False
    previous_attempt = (root / LOGIN_ATTEMPT).exists()
    try:
        await page.goto(ENTRY, wait_until="commit", timeout=17000)
        loop = asyncio.get_running_loop()
        end = loop.time() + 30
        while loop.time() < end:
            with suppress(browser.BrowserError):
                if credentials.uis_sign_in(page.url) and not submitted:
                    if await page.locator(credentials.VERIFY_SELECTOR).count():
                        raise login_required()
                    if previous_attempt and await page.locator(credentials.ACCOUNT_SELECTOR).count():
                        raise login_required()
                    submitted = await credentials.submit_password(page, root, keyboard=True, attempt_file=LOGIN_ATTEMPT)
                if trusted(page.url) and not urlsplit(page.url).path.startswith("/login"):
                    try:
                        user, _ = await fetch_json(context.request, ORIGIN + "/api/v1/users/self")
                        if isinstance(user, dict) and user.get("id"):
                            credentials.reset_attempt(root, attempt_file=LOGIN_ATTEMPT)
                            return
                        raise changed("eLearning 未确认登录身份。")
                    except SourceError as error:
                        if error.status not in {"login_required", "unsupported"}:
                            raise
            await asyncio.sleep(0.25)
        if browser.auth_url(page.url):
            raise login_required()
        raise SourceError("request_failed", "复旦 UIS 回跳后，eLearning 未建立可用会话。")
    finally:
        with suppress(browser.BrowserError):
            await page.close()


async def in_browser(context, root, operation):
    try:
        result = await read(context.request, operation)
    except SourceError as error:
        if error.status != "login_required":
            raise
        from .performance import measure
        with measure(login=True):
            await authenticate(context, root)
        result = await read(context.request, operation)
    await save_session(context, root)
    return result


async def query(operation):
    try:
        async with asyncio.timeout(75):
            active = await live.relay(browser.state_dir(), operation, Result)
            if active is not None:
                return active
            with browser.profile_lock() as root:
                path = root / SESSION_FILE
                if path.exists():
                    try:
                        snapshot = json.loads(path.read_text(encoding="utf-8"))
                        state = {"cookies": canvas_cookies(snapshot["cookies"]), "origins": []}
                        request = await http_session.new_context(storage_state=state, scope=("elearning", root))
                        try:
                            result = await read(request, operation)
                            state = await request.storage_state()
                            updated = canvas_cookies(state["cookies"])
                            if updated and updated != snapshot.get("cookies"):
                                save_private_json(path, {"cookies": updated, "origins": []})
                            return result
                        finally:
                            await request.dispose()
                    except SourceError as error:
                        if error.status != "login_required":
                            raise
                        path.unlink(missing_ok=True)
                async with browser.browser(root) as context:
                    return await in_browser(context, root, operation)
    except SourceError as error:
        return Result(status=error.status, message=str(error))
    except (browser.BrowserError, OSError, ValueError, TimeoutError, KeyError, TypeError):
        return Result(status="request_failed", message="eLearning 请求或专用会话连接失败。")
