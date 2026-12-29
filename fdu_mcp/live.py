import asyncio
from contextlib import asynccontextmanager, suppress
import hmac
import json
from pathlib import Path
import secrets
import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, TypeAdapter, model_validator

from . import parsers as p


SOURCES = {"courses": p.COURSES, "exams": p.EXAMS}
SOURCE_KEYS = {source: key for key, source in SOURCES.items()}
SOCKET_NAME = "browser.sock"
TCP_META_NAME = "browser.tcp.json"


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["courses", "exams"]
    week: StrictInt | None = Field(default=None, ge=1, le=53)
    wanted: str | None = Field(default=None, pattern=r"^[0-9]{1,10}$")
    include_finished: bool = False


FORUM_MOMENT = r"^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})$"


class ForumQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["forum"]
    operation: Literal[
        "latest", "search", "view", "tags", "divisions", "messages", "reply", "post", "like", "courses",
        "favorites", "subscriptions", "my_holes", "my_floors",
    ]
    limit: StrictInt = Field(default=10, ge=1, le=50)
    division_id: StrictInt = Field(default=1, gt=0, le=2**63 - 1)
    hole_id: StrictInt | None = Field(default=None, gt=0, le=2**63 - 1)
    floor_id: StrictInt | None = Field(default=None, gt=0, le=2**63 - 1, exclude_if=lambda v: v is None)
    liked: bool | None = Field(default=None, exclude_if=lambda v: v is None)
    offset: StrictInt = Field(default=0, ge=0, le=2**32 - 1)
    keyword: str | None = Field(default=None, min_length=1, max_length=100)
    tag: str | None = Field(default=None, min_length=1, max_length=100)
    tags: list[str] | None = Field(default=None, max_length=10)
    before: str | None = Field(default=None, pattern=FORUM_MOMENT)
    unread_only: bool = True
    content: str | None = Field(default=None, min_length=1, max_length=10000)
    course_id: StrictInt | None = Field(default=None, gt=0, le=2**63 - 1)
    group_id: StrictInt | None = Field(default=None, gt=0, le=2**63 - 1)

    @model_validator(mode="after")
    def validate_limit(self):
        if self.operation == "like":
            if self.floor_id is None or self.liked is None or self.hole_id is not None:
                raise ValueError("点赞需要明确的 floor_id 和 liked，不能传洞号。")
        elif self.floor_id is not None or self.liked is not None:
            raise ValueError("floor_id 和 liked 仅用于点赞。")
        maximum = {
            "latest": 10, "search": 20, "tags": 20, "divisions": 50, "messages": 50,
            "courses": 20, "reply": 1, "post": 1, "like": 1, "view": 50,
            "favorites": 50, "subscriptions": 50, "my_holes": 10, "my_floors": 50,
        }[self.operation]
        if self.limit > maximum:
            raise ValueError(f"该查询每次最多读取 {maximum} 条。")
        return self


class ClassroomQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["classrooms"]
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    building: str = Field(min_length=1, max_length=100)
    room: str | None = Field(default=None, min_length=1, max_length=100)
    start_period: StrictInt | None = Field(default=None, ge=1, le=30)
    end_period: StrictInt | None = Field(default=None, ge=1, le=30)
    start_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class LibraryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["library"]
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    area_id: str | None = Field(default=None, pattern=r"^[0-9]{1,16}$")
    library: str | None = Field(default=None, min_length=1, max_length=100)
    slot_id: str | None = Field(default=None, pattern=r"^[0-9]{1,20}$", exclude_if=lambda v: v is None)
    start_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    seat: str | None = Field(default=None, min_length=1, max_length=100)
    any_seat: bool = False
    limit: StrictInt = Field(default=30, ge=1, le=100)


class VenueQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["venue"]
    operation: Literal["availability", "book", "bookings", "cancel"] = "availability"
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    venue_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    venue_name: str | None = Field(default=None, min_length=1, max_length=100)
    start_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    phone: str | None = Field(default=None, pattern=r"^[0-9]{6,20}$")
    appointment_id: str | None = Field(default=None, pattern=r"^[0-9]{1,20}$")
    size: StrictInt = Field(default=10, ge=1, le=50)


class ElearningQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["elearning"]
    operation: Literal["courses", "assignments", "announcements", "updates", "files", "assignment_detail", "read_file"]
    # Local rendering hint. Older browser relays keep their original wire format.
    excerpt_limit: StrictInt | None = Field(default=None, ge=1, le=50, exclude=True)
    course_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,17}$")
    since: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    assignment_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,17}$")
    file_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,17}$")
    first_page: StrictInt = Field(default=1, ge=1, le=1000)
    page_count: StrictInt = Field(default=1, ge=1, le=3)
    keyword: str | None = Field(default=None, min_length=1, max_length=100)
    page: StrictInt = Field(default=1, ge=1, le=1000)
    size: StrictInt = Field(default=20, ge=1, le=50)


class AcademicQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["academic"]
    operation: Literal["semesters", "lessons", "syllabus", "selected", "week"]
    include_credits: bool = False
    semester_id: str | None = Field(default=None, pattern=r"^[0-9]{1,10}$")
    lesson_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,17}$")
    keyword: str | None = Field(default=None, min_length=1, max_length=100)
    page: StrictInt = Field(default=1, ge=1, le=1000)
    size: StrictInt = Field(default=20, ge=1, le=50)
    day: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


OverviewWindow = Literal["today", "tomorrow", "week", "next_week", "next_7_days", "overdue"]


class OverviewQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["overview"]
    window: OverviewWindow
    assignments_only: bool = False
    course_keyword: str | None = Field(default=None, max_length=100)


class CanteenQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["canteen"]
    campus: Literal["邯郸", "枫林", "江湾", "张江"] | None = None


class EcardDateRange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    start_day: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_day: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class EcardQuery(EcardDateRange):
    source: Literal["ecard"]
    page: StrictInt = Field(default=1, ge=1)
    pages: StrictInt = Field(default=3, ge=1, le=10)


class EcardSummaryQuery(EcardDateRange):
    source: Literal["ecard_summary"]
    group_by: Literal["month", "day"] = "month"
    top_merchants: StrictInt = Field(default=8, ge=1, le=20)


class NoticeQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["notice"]
    url: str = Field(max_length=200)


class GradesQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["grades"]
    view: Literal["grades", "summary", "rank", "compare"] = "grades"
    course_keyword: str | None = Field(default=None, min_length=1, max_length=100)
    semester_id: str | None = Field(default=None, pattern=r"^[0-9]{1,10}$")
    include_rank: bool | None = None
    rank_start_semester: str | None = Field(default=None, min_length=1, max_length=40)
    rank_end_semester: str | None = Field(default=None, min_length=1, max_length=40)

    @property
    def wants_rank(self) -> bool:
        return self.include_rank if self.include_rank is not None else (
            self.course_keyword is None and self.view != "summary"
        )


class CurriculumQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["curriculum"]
    view: Literal["modules", "summary", "ongoing", "detail"] = "modules"


class ElectricityQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["electricity"]
    records_limit: StrictInt = Field(default=10, ge=0, le=100)
    recharge_limit: StrictInt = Field(default=10, ge=0, le=50)


class EcardBalanceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["ecard_balance"]


class BusQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["bus"]
    from_campus: str | None = Field(default=None, min_length=1, max_length=40)
    to_campus: str | None = Field(default=None, min_length=1, max_length=40)
    holiday: bool | None = None
    after_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


Request = (Query | ForumQuery | ClassroomQuery | LibraryQuery | VenueQuery | ElearningQuery | AcademicQuery
           | OverviewQuery | CanteenQuery | EcardQuery | EcardSummaryQuery | EcardBalanceQuery
           | NoticeQuery | GradesQuery | CurriculumQuery | ElectricityQuery | BusQuery)
REQUEST = TypeAdapter(Request)


@asynccontextmanager
async def serve(root: Path, read):
    """Keep data access inside the manually authenticated browser's process."""
    lock = asyncio.Lock()

    if sys.platform == "win32":
        meta_path = root / TCP_META_NAME
        token = secrets.token_hex(16)
        token_bytes = token.encode("ascii")

        async def handle_tcp(reader, writer):
            try:
                auth_line = await asyncio.wait_for(reader.readline(), timeout=5)
                if not hmac.compare_digest(auth_line.strip(), token_bytes):
                    return
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                request = REQUEST.validate_json(line)
                async with lock:
                    result = await read(request)
                writer.write(result.model_dump_json().encode() + b"\n")
                await writer.drain()
            except (ValueError, TimeoutError, OSError):
                pass
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()

        meta_path.unlink(missing_ok=True)
        server = await asyncio.start_server(handle_tcp, host="127.0.0.1", port=0, limit=65536)
        try:
            port = server.sockets[0].getsockname()[1]
            meta_tmp = root / ".browser.tcp.tmp"
            meta_tmp.write_text(json.dumps({"port": port, "token": token}), encoding="utf-8")
            meta_tmp.replace(meta_path)
            async with server:
                yield lock
        finally:
            meta_path.unlink(missing_ok=True)
        return

    socket_path = root / SOCKET_NAME

    async def handle(reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            request = REQUEST.validate_json(line)
            async with lock:
                result = await read(request)
            writer.write(result.model_dump_json().encode() + b"\n")
            await writer.drain()
        except (ValueError, TimeoutError, OSError):
            # Protocol errors may contain unrelated local input. Do not log or echo it.
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    socket_path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(handle, path=socket_path, limit=65536)
    try:
        socket_path.chmod(0o600)
        async with server:
            yield lock
    finally:
        socket_path.unlink(missing_ok=True)


async def relay(root: Path, request: Request, result_model=p.Result, *, require_reply=False):
    if sys.platform == "win32":
        meta_path = root / TCP_META_NAME
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            port = int(meta["port"])
            token = str(meta["token"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port, limit=1024 * 1024), timeout=3,
            )
        except (FileNotFoundError, ConnectionRefusedError, OSError):
            return None
        try:
            writer.write(token.encode("ascii") + b"\n" + request.model_dump_json().encode() + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=82)
            if not line and require_reply:
                raise OSError("Browser relay closed without confirming the request.")
            if not line:
                return None
            return result_model.model_validate_json(line)
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(root / SOCKET_NAME, limit=1024 * 1024), timeout=3,
        )
    except (FileNotFoundError, ConnectionRefusedError):
        return None
    try:
        writer.write(request.model_dump_json().encode() + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=82)
        if not line and require_reply:
            raise OSError("Browser relay closed without confirming the request.")
        if not line:
            return None
        return result_model.model_validate_json(line)
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()
