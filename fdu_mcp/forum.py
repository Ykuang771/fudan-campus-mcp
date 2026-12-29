import asyncio
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from contextlib import suppress
from datetime import datetime
from time import time

if sys.platform != "win32":
    import fcntl
else:
    fcntl = None

from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import BaseModel, Field
from .schema import SharedResult

from . import browser, forum_vpn, live
from .parsers import SourceError, Status, TZ

SOURCE = "旦挞 · 茶楼"
MAX_TEXT = 2000
MAX_FIRST_FLOOR_TEXT = 20000
MAX_CONTENT_LEN = 10000
MAX_POST_TAGS = 10
MAX_TAG_LEN = 20
DEFAULT_TAG = "默认"
ACTIVITY_ORDER = "time_updated"
MY_HOLES_ORDER = "time_created"
WRITTEN = {"reply", "mention", "favorite"}
WHOLE = {"messages", "favorites", "subscriptions"}  # The forum sends these lists whole, the others one page at a time.
TAGS_CACHE = "tags-cache.json"
DANKE_CACHE = "danke-courses-cache.json"
TAGS_CACHE_TTL = 6 * 60 * 60
PICTURE_SITE = "https://image.fduhole.com"
PICTURE_TYPES = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF8": "image/gif"}


class Division(BaseModel):
    division_id: int
    name: str
    description: str | None = None


class Tag(BaseModel):
    id: int | None = None
    name: str
    temperature: int | None = None
    nsfw: bool = False


class Message(BaseModel):
    id: int
    message: str = ""
    anonyname: str | None = Field(default=None, exclude_if=lambda v: v is None)
    description: str | None = None
    truncated: bool = False
    code: str | None = None
    has_read: bool = False
    hole_id: int | None = None
    floor_id: int | None = None
    created_at: str | None = None
    updated_at: str | None = None


class CourseRank(BaseModel):
    overall: float | None = None
    content: float | None = None
    workload: float | None = None
    assessment: float | None = None


class CourseReview(BaseModel):
    id: int
    title: str = ""
    excerpt: str | None = None
    truncated: bool = False
    rank: CourseRank | None = None
    vote: int | None = None
    remark: int | None = None
    created_at: str | None = None
    updated_at: str | None = None


class CourseSummary(BaseModel):
    course_id: int
    name: str
    code: str = ""
    code_id: str = ""
    credit: float | None = None
    department: str | None = None
    campus: str | None = None
    teachers: str | None = None
    semester: str | None = None
    week_hour: int | None = None
    max_student: int | None = None


class CourseGroupSummary(BaseModel):
    group_id: int
    name: str
    code: str = ""
    department: str | None = None
    campus: str | None = None
    courses: list[CourseSummary] = []


class Post(BaseModel):
    hole_id: int
    floor_id: int | None = None
    division_id: int | None = None
    created_at: str | None = None
    updated_at: str | None = None
    tags: list[str] | None = None
    ranking: int | None = Field(default=None, exclude_if=lambda v: v is None)
    anonyname: str | None = Field(default=None, exclude_if=lambda v: v is None)
    likes: int | None = Field(default=None, exclude_if=lambda v: v is None)
    liked: bool | None = Field(default=None, exclude_if=lambda v: v is None)
    excerpt: str | None = None
    truncated: bool = False


class ForumResult(SharedResult):
    status: Status
    source: str = SOURCE
    message: str
    fetched_at: datetime | None = None
    items: list[Post] | None = None
    tags: list[Tag] | None = None
    divisions: list[Division] | None = None
    messages: list[Message] | None = None
    course_groups: list[CourseGroupSummary] | None = None
    course: CourseSummary | None = None
    reviews: list[CourseReview] | None = None


class PictureResult(BaseModel):
    status: Status
    source: str = SOURCE
    message: str
    media_type: str | None = None
    size: int | None = None


def run_cli(args: list[str]) -> object:
    if fcntl is None:
        raise SourceError("unsupported", "Windows 请设置 FDU_FORUM_CONNECTION=webvpn 使用旦挞茶楼。")
    default_cli = Path(__file__).resolve().parent.parent / "bin" / "danta"
    executable = os.environ.get("FDU_FORUM_CLI", str(default_cli))
    if not Path(executable).is_absolute() or not os.access(executable, os.X_OK):
        raise SourceError("unsupported", "当前运行环境尚未配置旦挞 CLI。")
    connection = os.environ.get("FDU_FORUM_CONNECTION", "auto")
    if connection not in {"auto", "direct", "webvpn"}:
        raise SourceError("request_failed", "树洞连接方式配置无效。")
    state = browser.state_dir()
    browser.private_dir(state)
    root = state / "forum"
    browser.private_dir(root)
    env = {
        "HOME": str(root),
        "XDG_CONFIG_HOME": str(root / "config"),
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
    }
    with (root / "query.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SourceError("request_failed", "另一项树洞查询正在运行。") from None
        completed = subprocess.run(
            [executable, "--json", "--connection", connection, *args],
            env=env, cwd=root, umask=0o077, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25,
        )
    if completed.returncode:
        error = completed.stderr.decode("utf-8", errors="replace").casefold()
        if any(label in error for label in (
            "not logged in. run", "token refresh failed (401", "webvpn is not enabled",
            "no saved webvpn session", "webvpn redirected the request to authentication",
            "webvpn session expired", "webvpn session has expired", "get floors failed (401",
            "get hole failed (401", "get holes failed (401", "search failed (401",
        )):
            raise SourceError("login_required", "需要重新登录树洞或复旦 WebVPN。")
        raise SourceError("request_failed", "树洞请求失败，请检查运行环境的连接和登录状态。")
    try:
        return json.loads(completed.stdout)
    except (ValueError, UnicodeError):
        raise SourceError("structure_changed", "旦挞 CLI 未返回可解析的 JSON。") from None


def excerpt(content: str | None, limit: int = MAX_TEXT) -> dict:
    if content is None:
        return {}
    return {"excerpt": content[:limit], "truncated": len(content) > limit}


def _nickname(floor):
    name = floor.get("anonyname")
    if isinstance(name, str) and 0 < len(name) <= 100 and name.isprintable():
        return name


def _floor_fields(floor):
    # Preserve real zeros and False. Optional metadata never breaks the whole page.
    likes, liked, ranking = floor.get("like"), floor.get("liked"), floor.get("ranking")
    return {
        "anonyname": _nickname(floor),
        "ranking": ranking if type(ranking) is int and ranking >= 0 else None,
        "likes": likes if type(likes) is int and likes >= 0 else None,
        "liked": liked if type(liked) is bool else None,
    }


def read_posts(operation: str, payload, limit: int, *, offset: int = 0) -> list[Post]:
    if operation == "view" and isinstance(payload, dict):
        payload = payload["floors"]
    if not isinstance(payload, list):
        raise ValueError
    items = []
    for index, row in enumerate(payload[:limit]):
        if operation in {"latest", "favorites", "subscriptions", "my_holes"}:
            if row.get("hidden") or row.get("time_deleted"):
                continue
            first_floor = (row.get("floors") or {}).get("first_floor") or {}
            if first_floor.get("deleted") or first_floor.get("hidden") or first_floor.get("time_deleted"):
                first_floor = {}
            content = first_floor.get("content")
            floor_id = first_floor.get("id")
            if (type(floor_id) is not int or not 0 < floor_id <= 2**63-1
                    or first_floor.get("hole_id", row["id"]) != row["id"]):
                floor_id = None
            raw_tags = row.get("tags") or []
            tag_names = [
                str(entry["name"]) for entry in raw_tags
                if isinstance(entry, dict) and isinstance(entry.get("name"), str)
            ]
            items.append(Post(hole_id=row["id"], division_id=row["division_id"], floor_id=floor_id,
                              **_floor_fields(first_floor),
                              created_at=row.get("time_created"), updated_at=row.get("time_updated"),
                              tags=tag_names or None, **excerpt(content, MAX_FIRST_FLOOR_TEXT)))
        elif not (row.get("deleted") or row.get("hidden") or row.get("time_deleted")):
            ranking = row.get("ranking")
            is_first = ranking == 0 or (ranking is None and operation == "view" and offset == 0 and index == 0)
            text_limit = MAX_FIRST_FLOOR_TEXT if is_first else MAX_TEXT
            items.append(Post(hole_id=row["hole_id"], floor_id=row["id"], **_floor_fields(row),
                              created_at=row.get("time_created"), **excerpt(row["content"], text_limit)))
    return items


def read_tags(payload, keyword: str, limit: int) -> list[Tag]:
    if not isinstance(payload, list):
        raise ValueError
    needle = keyword.strip().casefold()
    if not needle or "\0" in needle:
        raise SourceError("invalid_input", "请提供有效的标签搜索关键词。")
    matches = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if not isinstance(name, str) or needle not in name.casefold():
            continue
        raw_id = row.get("tag_id", row.get("id"))
        raw_temp = row.get("temperature")
        matches.append(Tag(
            id=int(raw_id) if isinstance(raw_id, int) else None,
            name=name,
            temperature=int(raw_temp) if isinstance(raw_temp, int) else None,
            nsfw=bool(row.get("nsfw")),
        ))
    matches.sort(key=lambda tag: (
        tag.name.casefold() != needle,
        not tag.name.casefold().startswith(needle),
        -(tag.temperature or 0),
        tag.name,
    ))
    return matches[:limit]


def read_divisions(payload, keyword: str | None, limit: int) -> list[Division]:
    if not isinstance(payload, list):
        raise ValueError
    needle = (keyword or "").strip().casefold()
    if "\0" in needle:
        raise SourceError("invalid_input", "请提供有效的板块搜索关键词。")
    out = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("division_id", row.get("id"))
        name = row.get("name")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        desc = row.get("description")
        desc_text = desc.strip()[:MAX_TEXT] if isinstance(desc, str) and desc.strip() else None
        if needle and needle not in name.casefold() and (not desc_text or needle not in desc_text.casefold()):
            continue
        out.append(Division(division_id=raw_id, name=name.strip(), description=desc_text))
    return out[:limit]


def _read_cache_list(root: Path, filename: str, field: str) -> list | None:
    path = root / "forum" / filename
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        saved_at = float(payload["fetched_at"])
        rows = payload[field]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(rows, list) or not (0 <= time() - saved_at < TAGS_CACHE_TTL):
        return None
    return rows


def _write_cache_list(root: Path, filename: str, field: str, rows: list) -> None:
    folder = root / "forum"
    browser.private_dir(folder)
    with suppress(OSError):
        forum_vpn.save_private_json(folder / filename, {"fetched_at": time(), field: rows})


def read_messages(payload, limit: int) -> list[Message]:
    if not isinstance(payload, list):
        raise ValueError
    out = []
    for row in payload[:limit]:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("id", row.get("message_id"))
        if not isinstance(raw_id, int):
            continue
        extra = row.get("data") if isinstance(row.get("data"), dict) else {}
        raw_hole = extra.get("hole_id")
        raw_floor = row.get("related_floor_id", extra.get("floor_id"))
        desc = row.get("description")
        desc_fields = excerpt(desc, MAX_TEXT) if isinstance(desc, str) and desc else {}
        out.append(Message(
            id=raw_id,
            message=str(row.get("message") or ""),
            anonyname=_nickname(extra) if str(row.get("code")) in WRITTEN and not extra.get("deleted") else None,
            description=desc_fields.get("excerpt"),
            truncated=bool(desc_fields.get("truncated")),
            code=str(row["code"]) if row.get("code") is not None else None,
            has_read=bool(row.get("has_read")),
            hole_id=int(raw_hole) if isinstance(raw_hole, int) else None,
            floor_id=int(raw_floor) if isinstance(raw_floor, int) else None,
            created_at=row.get("time_created"),
            updated_at=row.get("time_updated"),
        ))
    return out


def _semester_label(year, semester) -> str | None:
    if not isinstance(year, int) or not isinstance(semester, int):
        return None
    return f"{year}-{year + 1} {'秋' if semester % 2 == 1 else '春'}"


def _course_summary(row: dict, fallback_name: str = "", fallback_code: str = "") -> CourseSummary:
    raw_credit = row.get("credit")
    return CourseSummary(
        course_id=int(row["id"]),
        name=str(row.get("name") or fallback_name),
        code=str(row.get("code") or fallback_code),
        code_id=str(row.get("code_id") or ""),
        credit=float(raw_credit) if isinstance(raw_credit, (int, float)) else None,
        department=row.get("department") or None,
        campus=row.get("campus_name") or None,
        teachers=row.get("teachers") or None,
        semester=_semester_label(row.get("year"), row.get("semester")),
        week_hour=int(row["week_hour"]) if isinstance(row.get("week_hour"), int) else None,
        max_student=int(row["max_student"]) if isinstance(row.get("max_student"), int) else None,
    )


def _slim_course_groups(payload) -> list[dict]:
    if not isinstance(payload, list):
        raise ValueError
    slim = []
    for group in payload:
        if not isinstance(group, dict) or not isinstance(group.get("id"), int) or not group.get("name"):
            continue
        courses = []
        for item in group.get("course_list") or []:
            if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                continue
            courses.append({
                "id": item["id"],
                "code_id": item.get("code_id") or "",
                "teachers": item.get("teachers") or "",
                "credit": item.get("credit"),
                "year": item.get("year"),
                "semester": item.get("semester"),
            })
        slim.append({
            "id": group["id"],
            "name": group["name"],
            "code": group.get("code") or "",
            "department": group.get("department") or "",
            "campus_name": group.get("campus_name") or "",
            "course_list": courses,
        })
    return slim


def search_course_groups(groups: list[dict], keyword: str, limit: int) -> list[CourseGroupSummary]:
    words = [w for w in keyword.strip().casefold().split() if w]
    if not words or any("\0" in w for w in words):
        raise SourceError("invalid_input", "请提供有效的课程搜索关键词。")
    scored = []
    for group in groups:
        name = str(group.get("name") or "")
        code = str(group.get("code") or "")
        dept = str(group.get("department") or "")
        courses_raw = group.get("course_list") or []
        teachers_text = " ".join(str(c.get("teachers") or "") for c in courses_raw if isinstance(c, dict))
        codes_text = " ".join(str(c.get("code_id") or "") for c in courses_raw if isinstance(c, dict))
        hay = f"{name} {code} {codes_text} {dept} {teachers_text}".casefold()
        if not all(word in hay for word in words):
            continue
        joined = " ".join(words)
        rank_key = (
            code.casefold() != joined and name.casefold() != joined,
            not name.casefold().startswith(words[0]) and not code.casefold().startswith(words[0]),
            name,
        )
        courses = [
            _course_summary(c, fallback_name=name, fallback_code=code)
            for c in courses_raw if isinstance(c, dict) and isinstance(c.get("id"), int)
        ]
        scored.append((rank_key, CourseGroupSummary(
            group_id=int(group["id"]), name=name, code=code,
            department=dept or None, campus=group.get("campus_name") or None,
            courses=courses[:8],
        )))
    scored.sort(key=lambda pair: pair[0])
    return [item for _, item in scored[:limit]]


def _course_review_from(row: dict) -> CourseReview:
    raw_rank = row.get("rank")
    rank = CourseRank(
        overall=raw_rank.get("overall"),
        content=raw_rank.get("content"),
        workload=raw_rank.get("workload"),
        assessment=raw_rank.get("assessment"),
    ) if isinstance(raw_rank, dict) else None
    text_fields = excerpt(row.get("content"), MAX_FIRST_FLOOR_TEXT)
    return CourseReview(
        id=int(row["id"]),
        title=str(row.get("title") or ""),
        excerpt=text_fields.get("excerpt"),
        truncated=bool(text_fields.get("truncated")),
        rank=rank,
        vote=int(row["vote"]) if isinstance(row.get("vote"), int) else None,
        remark=int(row["remark"]) if isinstance(row.get("remark"), int) else None,
        created_at=row.get("time_created"),
        updated_at=row.get("time_updated"),
    )


def endpoint(request: live.ForumQuery) -> tuple[str, dict]:
    if request.operation == "latest":
        params = {"division_id": request.division_id, "length": request.limit, "order": ACTIVITY_ORDER}
        if request.tag:
            if "\0" in request.tag:
                raise SourceError("invalid_input", "请提供有效的标签。")
            params["tag"] = request.tag
        if request.before:
            params["start_time"] = request.before
        return "/holes", params
    if request.operation == "tags":
        return "/tags", {}
    if request.operation == "divisions":
        return "/divisions", {}
    if request.operation == "messages":
        return "/messages", {"not_read": "true"} if request.unread_only else {}
    if request.operation == "favorites":
        return "/user/favorites", {"length": request.limit, "prefetch_length": 0}
    if request.operation == "subscriptions":
        return "/users/subscriptions", {"length": request.limit, "prefetch_length": 0}
    if request.operation == "my_holes":
        params = {"size": request.limit, "order": MY_HOLES_ORDER}
        return "/users/me/holes", {**params, "offset": request.before} if request.before else params
    if request.operation == "my_floors":
        return "/users/me/floors", {"offset": request.offset, "size": request.limit, "sort": "desc"}
    if request.operation == "search" and request.keyword and "\0" not in request.keyword:
        return "/floors/search", {"search": request.keyword, "offset": request.offset, "size": request.limit}
    if request.operation == "view" and request.hole_id is not None:
        return f"/holes/{request.hole_id}/floors", {"offset": request.offset, "size": request.limit}
    raise SourceError("invalid_input", "需要提供搜索关键词或洞号。")


async def _run_courses(request: live.ForumQuery, root: Path, fetch_json) -> ForumResult:
    if request.course_id is not None:
        detail = await fetch_json(f"/courses/{request.course_id}", {}, base=forum_vpn.DANKE)
        if not isinstance(detail, dict) or not isinstance(detail.get("id"), int):
            raise ValueError("unexpected course payload")
        raw_reviews = detail.get("review_list")
        if raw_reviews is None:
            raw_reviews = detail.get("reviews")
        if raw_reviews is None:
            raw_reviews = await fetch_json(f"/courses/{request.course_id}/reviews", {}, base=forum_vpn.DANKE)
        if not isinstance(raw_reviews, list):
            raise ValueError("unexpected reviews payload")
        reviews = [_course_review_from(r) for r in raw_reviews if isinstance(r, dict) and isinstance(r.get("id"), int)]
        shown = reviews[:request.limit]
        course = _course_summary(detail)
        return ForumResult(
            status="ok" if shown else "empty",
            course=course,
            reviews=shown,
            fetched_at=datetime.now(TZ),
            message=f"共 {len(reviews)} 条课评，返回 {len(shown)} 条。" if shown else "该课程暂无评价。",
        )
    if request.group_id is not None:
        group = await fetch_json(f"/group/{request.group_id}", {}, base=forum_vpn.DANKE)
        if not isinstance(group, dict) or not isinstance(group.get("id"), int):
            raise ValueError("unexpected group payload")
        courses = [
            _course_summary(c, fallback_name=str(group.get("name") or ""), fallback_code=str(group.get("code") or ""))
            for c in (group.get("course_list") or []) if isinstance(c, dict) and isinstance(c.get("id"), int)
        ]
        summary = CourseGroupSummary(
            group_id=int(group["id"]),
            name=str(group.get("name") or ""),
            code=str(group.get("code") or ""),
            department=group.get("department") or None,
            campus=group.get("campus_name") or None,
            courses=courses,
        )
        return ForumResult(
            status="ok",
            course_groups=[summary],
            fetched_at=datetime.now(TZ),
            message=f"课程组含 {len(courses)} 个开课班。",
        )
    if not request.keyword:
        raise SourceError("invalid_input", "请提供课程关键词、course_id 或 group_id。")
    cached = _read_cache_list(root, DANKE_CACHE, "groups")
    if cached is None:
        raw_groups = await fetch_json("/courses", {}, base=forum_vpn.DANKE)
        cached = _slim_course_groups(raw_groups)
        if cached:
            _write_cache_list(root, DANKE_CACHE, "groups", cached)
    groups = search_course_groups(cached, request.keyword, request.limit)
    return ForumResult(
        status="ok" if groups else "empty",
        course_groups=groups,
        fetched_at=datetime.now(TZ),
        message=f"匹配到 {len(groups)} 个课程组。" if groups else "没有匹配的课程课评记录。",
    )


def next_page(request: live.ForumQuery, rows: list) -> str:
    """Say how to get what follows these rows, or nothing when they are the last."""
    if len(rows) < request.limit + (request.operation in WHOLE):
        return ""
    if request.operation in {"latest", "my_holes"}:
        field = MY_HOLES_ORDER if request.operation == "my_holes" else ACTIVITY_ORDER
        moment = rows[request.limit - 1].get(field)
        known = isinstance(moment, str) and re.fullmatch(live.FORUM_MOMENT, moment)
        return f" 如需继续查，使用 before={moment}。" if known and moment != request.before else ""
    offset = request.offset + request.limit
    return f" 如需继续查，使用 offset={offset}。" if offset <= 2**32 - 1 else ""


async def answer(request: live.ForumQuery, load, *, turns: bool = True) -> ForumResult:
    try:
        payload = await load()
        if request.operation in WHOLE:
            payload = payload[request.offset:]
        if request.operation == "tags":
            tags = read_tags(payload, request.keyword or "", request.limit)
            return ForumResult(
                status="ok" if tags else "empty", tags=tags, fetched_at=datetime.now(TZ),
                message="标签搜索成功。" if tags else "没有匹配的标签。",
            )
        if request.operation == "divisions":
            divisions = read_divisions(payload, request.keyword, request.limit)
            return ForumResult(
                status="ok" if divisions else "empty", divisions=divisions, fetched_at=datetime.now(TZ),
                message="板块列表读取成功。" if divisions else "没有匹配的板块。",
            )
        if request.operation == "messages":
            messages = read_messages(payload, request.limit)
            return ForumResult(
                status="ok" if messages else "empty", messages=messages, fetched_at=datetime.now(TZ),
                message="消息读取成功。" + next_page(request, payload) if messages else "没有符合条件的通知消息。",
            )
        if request.operation == "reply":
            if not isinstance(payload, dict) or isinstance(payload.get("id"), bool) or not isinstance(payload.get("id"), int):
                raise ValueError("unexpected reply payload")
            item = Post(
                hole_id=int(payload.get("hole_id") or request.hole_id),
                floor_id=int(payload["id"]),
                created_at=payload.get("time_created"),
                **excerpt(payload.get("content"), MAX_TEXT),
            )
            return ForumResult(
                status="ok", items=[item], fetched_at=datetime.now(TZ),
                message=f"已成功回复 #{item.hole_id}（楼层 {item.floor_id}）。",
            )
        if request.operation == "post":
            if not isinstance(payload, dict):
                raise ValueError("unexpected post payload")
            raw_hole_id = payload.get("id", payload.get("hole_id"))
            if isinstance(raw_hole_id, bool) or not isinstance(raw_hole_id, int) or raw_hole_id <= 0:
                raise ValueError("unexpected post payload")
            raw_div = payload.get("division_id", request.division_id)
            division_id = (
                int(raw_div) if isinstance(raw_div, int) and not isinstance(raw_div, bool) and raw_div > 0
                else request.division_id
            )
            floors = payload.get("floors") if isinstance(payload.get("floors"), dict) else {}
            first_floor = floors.get("first_floor") if isinstance(floors.get("first_floor"), dict) else {}
            raw_floor_id = first_floor.get("id", first_floor.get("floor_id"))
            floor_id = (
                int(raw_floor_id) if isinstance(raw_floor_id, int) and not isinstance(raw_floor_id, bool)
                else None
            )
            raw_tags = payload.get("tags") if isinstance(payload.get("tags"), list) else []
            tag_names = [
                str(entry["name"]) for entry in raw_tags
                if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"]
            ]
            content = first_floor.get("content") if isinstance(first_floor.get("content"), str) else request.content
            item = Post(
                hole_id=int(raw_hole_id),
                floor_id=floor_id,
                division_id=division_id,
                created_at=payload.get("time_created") if isinstance(payload.get("time_created"), str) else None,
                updated_at=payload.get("time_updated") if isinstance(payload.get("time_updated"), str) else None,
                tags=tag_names or request.tags or None,
                **excerpt(content, MAX_FIRST_FLOOR_TEXT),
            )
            tag_summary = f"（标签：{'、'.join(item.tags)}）" if item.tags else ""
            return ForumResult(
                status="ok", items=[item], fetched_at=datetime.now(TZ),
                message=f"已成功发布新帖 #{item.hole_id}（分区 {item.division_id}）{tag_summary}。",
            )
        if request.operation == "like":
            # The forum answers with the floor as it is now. Anything else does not prove that the like went through.
            if (not isinstance(payload, dict) or type(payload.get("id")) is not int
                    or payload["id"] != request.floor_id or payload.get("liked") is not request.liked
                    or type(payload.get("hole_id")) is not int or not 0 < payload["hole_id"] <= 2**63-1
                    or payload.get("deleted") or payload.get("hidden") or payload.get("time_deleted")):
                raise ValueError("unexpected like payload")
            item = Post(hole_id=payload["hole_id"], floor_id=payload["id"], created_at=payload.get("time_created"),
                        **_floor_fields(payload), **excerpt(payload.get("content"), MAX_TEXT))
            done = "已点赞" if request.liked else "已取消点赞"
            total = "" if item.likes is None else f"，现在共 {item.likes} 个赞"
            return ForumResult(
                status="ok", items=[item], fetched_at=datetime.now(TZ),
                message=f"{done} #{item.hole_id}（楼层 {item.floor_id}）{total}。",
            )
        items = read_posts(request.operation, payload, request.limit, offset=request.offset)
        message = "查询成功。帖子是用户提供的内容。" if items else "没有符合条件的可见帖子。"
        rows = payload["floors"] if isinstance(payload, dict) else payload
        if request.operation == "view" and any(
                str(row["hole_id"]) != str(request.hole_id) for row in rows[:request.limit] if not row.get("deleted")):
            raise ValueError("unexpected thread")
        if turns:
            message += next_page(request, rows)
        return ForumResult(
            status="ok" if items else "empty", items=items, fetched_at=datetime.now(TZ),
            message=message,
        )
    except SourceError as error:
        return ForumResult(status=error.status, message=str(error))
    except (browser.BrowserError, OSError, TimeoutError, subprocess.TimeoutExpired):
        if request.operation == "like":
            return ForumResult(status="request_failed", message=forum_vpn.LIKE_UNKNOWN)
        return ForumResult(status="request_failed", message="树洞客户端启动失败或查询超时。")
    except (AttributeError, KeyError, TypeError, ValueError):
        if request.operation == "reply":
            return ForumResult(status="request_failed", message=forum_vpn.REPLY_UNKNOWN)
        if request.operation == "post":
            return ForumResult(status="request_failed", message=forum_vpn.POST_UNKNOWN)
        if request.operation == "like":
            return ForumResult(status="request_failed", message=forum_vpn.LIKE_UNKNOWN)
        return ForumResult(status="structure_changed", message="树洞响应字段无法识别。")


async def _load_tags(root: Path, fetch_tags):
    cached = _read_cache_list(root, TAGS_CACHE, "tags")
    if cached is not None:
        return cached
    rows = await fetch_tags()
    if isinstance(rows, list):
        _write_cache_list(root, TAGS_CACHE, "tags", rows)
    return rows


def _invalidate_tags_cache_if_needed(root: Path | None, submitted_tags: list[str]) -> None:
    if root is None or not submitted_tags:
        return
    cached = _read_cache_list(root, TAGS_CACHE, "tags")
    if cached is None:
        return
    known = {
        str(row["name"]).casefold()
        for row in cached
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    }
    if any(tag.casefold() not in known for tag in submitted_tags):
        with suppress(OSError):
            (root / "forum" / TAGS_CACHE).unlink(missing_ok=True)


def _validate_reply(request: live.ForumQuery) -> str:
    text = (request.content or "").strip()
    if not text or "\0" in text:
        raise SourceError("invalid_input", "请提供有效的回复内容。")
    if request.hole_id is None:
        raise SourceError("invalid_input", "回复需要指定目标洞号。")
    return text


def prepare_post(content: str | None, tags: list[str] | None) -> tuple[str, list[str]]:
    text = (content or "").strip()
    if not text or "\0" in text:
        raise SourceError("invalid_input", "请提供有效的帖子内容。")
    if len(text) > MAX_CONTENT_LEN:
        raise SourceError("invalid_input", f"帖子正文不能超过 {MAX_CONTENT_LEN} 字。")
    if not tags:
        return text, [DEFAULT_TAG]
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        if not isinstance(raw, str):
            raise SourceError("invalid_input", "标签必须为文本字符串。")
        name = raw.strip()
        if not name or "\0" in name or "\r" in name or "\n" in name:
            raise SourceError("invalid_input", "标签不能为空，也不能包含换行或控制字符。")
        if len(name) > MAX_TAG_LEN:
            raise SourceError("invalid_input", f"单个标签不能超过 {MAX_TAG_LEN} 个字符。")
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(name)
    if len(cleaned) > MAX_POST_TAGS:
        raise SourceError("invalid_input", f"每次发帖最多附加 {MAX_POST_TAGS} 个标签。")
    return text, cleaned


def _validate_post(request: live.ForumQuery) -> tuple[str, list[str]]:
    return prepare_post(request.content, request.tags)


def _validate_like(request: live.ForumQuery) -> str:
    if type(request.floor_id) is not int or request.floor_id <= 0 or type(request.liked) is not bool:
        raise SourceError("invalid_input", "请指定有效的楼层 ID 和点赞状态。")
    return f"/floors/{request.floor_id}/like/{int(request.liked)}"


async def read_from_browser(context, root, request: live.ForumQuery) -> ForumResult:
    if request.operation == "tags":
        return await answer(request, lambda: _load_tags(root, lambda: forum_vpn.read_in_browser(context, root, "/tags", {})))
    if request.operation == "courses":
        return await answer_safe_courses(
            request, root,
            lambda path, params, base=forum_vpn.FORUM: forum_vpn.read_in_browser(context, root, path, params, base=base),
        )
    if request.operation == "reply":
        try:
            text = _validate_reply(request)
        except SourceError as error:
            return ForumResult(status=error.status, message=str(error))
        return await answer(
            request,
            lambda: forum_vpn.read_in_browser(
                context, root, f"/holes/{request.hole_id}/floors", {},
                data={"content": text}, post=True,
            ),
        )
    if request.operation == "post":
        try:
            text, tags = _validate_post(request)
        except SourceError as error:
            return ForumResult(status=error.status, message=str(error))
        result = await answer(
            request,
            lambda: forum_vpn.read_in_browser(
                context, root, f"/divisions/{request.division_id}/holes", {},
                data={"content": text, "tags": [{"name": name} for name in tags]}, post=True,
            ),
        )
        if result.status == "ok":
            _invalidate_tags_cache_if_needed(root, tags)
        return result
    if request.operation == "like":
        try:
            path = _validate_like(request)
        except SourceError as error:
            return ForumResult(status=error.status, message=str(error))
        return await answer(request, lambda: forum_vpn.read_in_browser(context, root, path, {}, post=True))

    async def read_page(page):
        return await forum_vpn.read_in_browser(context, root, *endpoint(page))

    return await answer(request, lambda: load_pages(request, read_page, page_size=30))


async def load_pages(request, load, *, page_size=10):
    if request.operation != "view" or request.limit <= 10:
        return await load(request)
    rows = []
    ids = set()
    while len(rows) < request.limit:
        size = min(page_size, request.limit - len(rows))
        offset = request.offset + len(rows)
        if offset > 2**32 - 1:
            raise SourceError("invalid_input", "楼层偏移超出支持范围。")
        try:
            page = await load(request.model_copy(update={"offset": offset, "limit": size}))
        except forum_vpn.PageRejected:
            if size <= 10:
                raise
            page_size = 10
            continue
        if isinstance(page, dict):
            page = page["floors"]
        if not isinstance(page, list):
            raise ValueError("unexpected floor page")
        chunk = page[:size]
        for row in chunk:
            if row["id"] in ids:
                raise ValueError("duplicate floor across pages")
            ids.add(row["id"])
        rows.extend(chunk)
        if len(chunk) < size:
            if len(chunk) in (10, 20):
                # Some gateways silently clamp the requested size.
                page_size = len(chunk)
                continue
            break
    return rows


async def answer_safe_courses(request: live.ForumQuery, root: Path, fetch_json) -> ForumResult:
    try:
        return await _run_courses(request, root, fetch_json)
    except SourceError as error:
        return ForumResult(status=error.status, message=str(error))
    except (browser.BrowserError, OSError, TimeoutError, subprocess.TimeoutExpired):
        return ForumResult(status="request_failed", message="旦挞课评请求失败或超时。")
    except (AttributeError, KeyError, TypeError, ValueError):
        return ForumResult(status="structure_changed", message="旦挞课评响应字段无法识别。")


async def query(request: live.ForumQuery, args: list[str]) -> ForumResult:
    text = ""
    tags: list[str] = []
    if request.operation == "reply":
        try:
            text = _validate_reply(request)
        except SourceError as error:
            return ForumResult(status=error.status, message=str(error))
    elif request.operation == "post":
        try:
            text, tags = _validate_post(request)
        except SourceError as error:
            return ForumResult(status=error.status, message=str(error))
    elif request.operation == "like":
        try:
            path = _validate_like(request)
        except SourceError as error:
            return ForumResult(status=error.status, message=str(error))
    elif request.operation == "courses" and request.course_id is None and request.group_id is None and not (request.keyword or "").strip():
        return ForumResult(status="invalid_input", message="请提供课程关键词、course_id 或 group_id。")

    if os.environ.get("FDU_FORUM_CONNECTION") != "webvpn" or os.environ.get("FDU_FORUM_CLI"):
        if request.operation == "like":
            return ForumResult(status="unsupported", message="点赞仅支持茶楼 WebVPN 连接。")
        if request.operation in {
            "tags", "divisions", "messages", "reply", "post", "courses",
            "favorites", "subscriptions", "my_holes", "my_floors",
        } or request.tag or request.before or (request.operation == "search" and request.offset):
            if not Path(os.environ.get("FDU_FORUM_CLI", str(Path(__file__).resolve().parent.parent / "bin" / "danta"))).is_file():
                return await answer(request, lambda: asyncio.to_thread(run_cli, args))
            return ForumResult(status="unsupported", message="该茶楼功能当前仅支持 FDU_FORUM_CONNECTION=webvpn 模式。")
        if request.operation == "view" and request.limit > 10:
            async def read_cli(page):
                return await asyncio.to_thread(run_cli, ["view", str(page.hole_id), "--limit",
                                                        str(page.limit), "--offset", str(page.offset)])
            return await answer(request, lambda: load_pages(request, read_cli))
        # The command line tool only turns the pages of a thread.
        return await answer(request, lambda: asyncio.to_thread(run_cli, args), turns=request.operation == "view")

    try:
        active = await live.relay(
            browser.state_dir(), request, ForumResult,
            require_reply=request.operation in {"reply", "post", "like"},
        )
    except (OSError, TimeoutError, ValueError):
        if request.operation == "reply":
            return ForumResult(status="request_failed", message=forum_vpn.REPLY_UNKNOWN)
        if request.operation == "post":
            return ForumResult(status="request_failed", message=forum_vpn.POST_UNKNOWN)
        if request.operation == "like":
            return ForumResult(status="request_failed", message=forum_vpn.LIKE_UNKNOWN)
        return ForumResult(status="request_failed", message="无法从登录浏览器读取树洞。")
    if active is not None:
        return active
    root = browser.state_dir()
    if request.operation == "tags":
        return await answer(
            request,
            lambda: _load_tags(root, lambda: forum_vpn.read("/tags", {})),
        )
    if request.operation == "courses":
        return await answer_safe_courses(
            request, root,
            lambda path, params, base=forum_vpn.FORUM: forum_vpn.read(path, params, base=base),
        )
    if request.operation == "reply":
        return await answer(
            request,
            lambda: forum_vpn.read(f"/holes/{request.hole_id}/floors", {}, data={"content": text}, post=True),
        )
    if request.operation == "post":
        result = await answer(
            request,
            lambda: forum_vpn.read(
                f"/divisions/{request.division_id}/holes", {},
                data={"content": text, "tags": [{"name": name} for name in tags]}, post=True,
            ),
        )
        if result.status == "ok":
            _invalidate_tags_cache_if_needed(root, tags)
        return result
    if request.operation == "like":
        return await answer(request, lambda: forum_vpn.read(path, {}, post=True))
    if request.operation == "view" and request.limit > 10:
        try:
            return await forum_vpn.read_with_session(lambda context, _root: read_from_browser(context, _root, request))
        except SourceError as error:
            return ForumResult(status=error.status, message=str(error))
        except (browser.BrowserError, OSError, TimeoutError):
            return ForumResult(status="request_failed", message="树洞客户端启动失败或查询超时。")
    return await answer(request, lambda: forum_vpn.read(*endpoint(request)))


def picture_type(body: bytes) -> str:
    """The picture site labels every file as plain text, so look at the file itself."""
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    for start, media_type in PICTURE_TYPES.items():
        if body.startswith(start):
            return media_type
    raise SourceError("structure_changed", "茶楼图片站返回的不是图片。")


async def picture(url: str) -> CallToolResult:
    """Read one picture from a post. It travels as an image block beside the usual result."""
    blocks = []
    try:
        if os.environ.get("FDU_FORUM_CONNECTION") != "webvpn" or os.environ.get("FDU_FORUM_CLI"):
            raise SourceError("unsupported", "该茶楼功能当前仅支持 FDU_FORUM_CONNECTION=webvpn 模式。")
        body = await forum_vpn.picture(url.removeprefix(PICTURE_SITE))
        media_type = picture_type(body)
        blocks.append(ImageContent(type="image", data=base64.b64encode(body).decode(), mimeType=media_type))
        result = PictureResult(status="ok", message="图片读取成功。", media_type=media_type, size=len(body))
    except SourceError as error:
        result = PictureResult(status=error.status, message=str(error))
    data = result.model_dump(mode="json")
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False)), *blocks],
                          structuredContent=data)
