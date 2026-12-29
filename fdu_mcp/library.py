"""Regular library seats via the official H5 and its UIS session."""
import asyncio
import os
import re
import stat
import tempfile
from contextlib import AsyncExitStack, suppress
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Literal
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel

from . import browser, credentials, http_session, live, performance
from .parsers import SourceError, Status, TZ

ORIGIN = "https://libsrs.fudan.edu.cn"
H5 = ORIGIN + "/h5/index.html"
HOME = H5 + "#/home?"
CONFIRM_PATH = "/api/Seat/confirm"

SESSION_FILE = "library-session.token"
LOGIN_ATTEMPT = "library-login.pending"
LIST_PATH = "/reserve/index/list"
DATE_PATH = "/api/Seat/date"
SEAT_PATH = "/api/Seat/seat"
MY_SEAT_PATH = "/api/Member/seat"
CURRENT_PATH = "/api/index/subscribe"
RULES_PATH = "/api/index/booking_rules"
CANCEL_PATH = "/api/Space/cancel"
AREA_CACHE_TTL = 60
AREA_CACHE_LIMIT = 16
PRECHECK_SECONDS = 2.0


class Area(BaseModel):
    id: str
    library: str | None = None
    floor: str | None = None
    room: str


_area_cache: dict[tuple[Path, bytes, str], tuple[float, dict[str, Area]]] = {}
# A hint may skip an optional negative check, never the official booking checks.
_recent_open_slot = None


class Slot(BaseModel):
    slot_id: str | None = None
    starts_at: datetime
    ends_at: datetime
    bookable: bool


class Appointment(BaseModel):
    id: str
    location: str
    seat: str
    day: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    status: str
    status_code: str | None = None
    can_cancel: bool = False
    created_at: str | None = None


class Result(BaseModel):
    status: Status | Literal["unavailable", "rejected", "booking_unknown"]
    message: str
    source: str = HOME
    fetched_at: datetime | None = None
    areas: list[Area] | None = None
    slots: list[Slot] | None = None
    area: Area | None = None
    slot: Slot | None = None
    available_seats: list[str] | None = None
    available_count: int | None = None
    booked_seat: str | None = None
    appointment: Appointment | None = None


def structure_error() -> SourceError:
    return SourceError("structure_changed", "无法识别图书馆座位系统的页面或响应。")


def login_required() -> SourceError:
    return SourceError("login_required", "需要重新登录。请在 MCP 运行环境的专用浏览器打开图书馆空间预约系统并完成复旦 UIS 验证。")


def require_list(data):
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise structure_error()
    return data


def label(row):
    value = row.get("name")
    if not isinstance(value, str) or not value.strip():
        raise structure_error()
    return value.strip()


def optional_label(row, *keys):
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def areas_from(data) -> list[Area]:
    areas = []
    for room in require_list(data):
        category = optional_label(room, "type_name")
        if category is None:
            raise structure_error()
        if category != "普通座位":
            continue
        area_id = str(room.get("id", ""))
        if not re.fullmatch(r"[0-9]{1,16}", area_id):
            raise structure_error()
        room_name = optional_label(room, "name", "nameMerge")
        if room_name is None:
            raise structure_error()
        areas.append(Area(
            id=area_id, library=optional_label(room, "premisesName", "premises_name", "building_name"),
            floor=optional_label(room, "storeyName", "storey_name", "floor_name"), room=room_name,
        ))
    if len({area.id for area in areas}) != len(areas):
        raise structure_error()
    return areas


def time_label(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", value):
        raise structure_error()
    return value[:5]


def slots_from(data, day: str):
    dates = [row for row in require_list(data) if row.get("day") == day]
    if not dates:
        return []
    if len(dates) != 1:
        raise structure_error()
    slots = []
    for row in require_list(dates[0].get("times")):
        if not row.get("start") or not row.get("end"):
            if str(row.get("status")) == "1":
                raise structure_error()
            continue  # no advertised clock time
        start, end = time_label(row["start"]), time_label(row["end"])
        if start >= end:
            continue
        ident = str(row.get("id", ""))
        slot = Slot(slot_id=ident if re.fullmatch(r"[0-9]{1,20}", ident) else None,
                    starts_at=datetime.fromisoformat(f"{day}T{start}").replace(tzinfo=TZ),
                    ends_at=datetime.fromisoformat(f"{day}T{end}").replace(tzinfo=TZ),
                    bookable=str(row.get("status")) == "1")
        slots.append((slot, row))
    return slots


def running(slot: Slot, now: datetime) -> bool:
    return slot.starts_at <= now < slot.ends_at


def requested(slot: Slot, request: live.LibraryQuery, now: datetime) -> bool:
    if request.slot_id is not None and slot.slot_id != request.slot_id:
        return False
    start, end = slot.starts_at.strftime("%H:%M"), slot.ends_at.strftime("%H:%M")
    return end == request.end_time and (
        start == request.start_time or (
            request.slot_id is not None and request.start_time < start and running(slot, now)
        )
    )


def free_seats(data) -> list[str]:
    rows = require_list(data)
    if any("status" not in row or "in_label" not in row for row in rows):
        raise structure_error()
    seats = [label(row) for row in rows
             if str(row.get("status")) == "1" and str(row.get("in_label")) == "1"]
    if len(set(seats)) != len(seats):
        raise structure_error()
    return seats


async def ready(page, root: Path):
    with performance.library_phase("page_load"):
        response = await browser.navigate(page, HOME, inspect_auth=False)
    if not response.ok:
        raise SourceError("request_failed", f"图书馆预约系统返回 HTTP {response.status}。")
    with performance.library_phase("session_wait"):
        return await _wait_session(page, root)


async def _wait_session(page, root):
    submitted = False
    previous_attempt = (root / LOGIN_ATTEMPT).exists()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 34
    while loop.time() < deadline:
        tick = loop.time()
        if "/pageVerify" in page.url and page.url.startswith(H5):
            raise login_required()
        # UIS and the H5 can replace the document between inspection and evaluation.
        with suppress(browser.BrowserError):
            if credentials.uis_sign_in(page.url) and not submitted:
                if await page.locator(credentials.VERIFY_SELECTOR).count():
                    raise login_required()
                if previous_attempt and await page.locator(credentials.ACCOUNT_SELECTOR).count():
                    raise login_required()
                with performance.library_phase("uis"), performance.measure(login=True):
                    submitted = await credentials.submit_password(page, root, keyboard=True, attempt_file=LOGIN_ATTEMPT)
            if page.url.startswith(H5):
                # Wait inside the document instead of polling the driver every 250 ms.
                # A navigation or verification page must go back through the outer checks.
                signal = await page.wait_for_function(
                    "() => Boolean(sessionStorage.getItem('token')) || location.href.includes('/pageVerify')",
                    polling=50, timeout=250)
                await signal.dispose()
                if not page.url.startswith(H5) or "/pageVerify" in page.url:
                    continue
                token = valid_token(await page.evaluate("sessionStorage.getItem('token')"))
                if page.url.startswith(H5) and "/pageVerify" not in page.url:
                    if not token:
                        raise login_required()
                    return token
        # Navigation can interrupt a wait immediately. Bound driver work on errors.
        delay = .25 - (loop.time() - tick)
        if delay > 0:
            await page.wait_for_timeout(round(delay * 1000))
    if browser.auth_url(page.url) or (page.url.startswith(H5) and "#/login" in page.url):
        raise login_required()
    raise SourceError("request_failed", "图书馆未在 UIS 回跳后建立预约会话。")


def load_token(root: Path) -> str | None:
    path = root / SESSION_FILE
    try:
        if os.name == "nt" and path.is_symlink():
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "r", encoding="utf-8") as file:
            metadata = os.fstat(file.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                return None
            if os.name != "nt" and stat.S_IMODE(metadata.st_mode) != 0o600:
                return None
            return valid_token(file.read(4097))
    except (OSError, UnicodeError):
        return None


def valid_token(value) -> str | None:
    if isinstance(value, str) and 1 <= len(value) <= 4096 and value.isascii() and value.isprintable() and " " not in value:
        return value
    return None


def save_token(root: Path, token: str):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=root, mode="w", encoding="utf-8", delete=False) as file:
            temporary = Path(file.name)
            file.write(token)
            file.flush()
        temporary.replace(root / SESSION_FILE)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def _api_response(client, token: str, path: str, payload):
    authorization = "bearer" + token
    with performance.measure():
        response = await client.post(
            ORIGIN + path,
            json={**payload, "authorization": authorization},
            headers={"authorization": authorization, "lang": "zh", "Origin": ORIGIN,
                     "Referer": H5, "X-Requested-With": "XMLHttpRequest", "Cache-Control": "no-cache"},
        )
    if response.status_code == 401:
        raise login_required()
    if not response.is_success:
        raise SourceError("request_failed", f"图书馆预约系统查询返回 HTTP {response.status_code}。")
    try:
        result = response.json()
    except ValueError:
        raise structure_error() from None
    if not isinstance(result, dict) or "code" not in result:
        raise structure_error()
    code = str(result["code"])
    if code in {"401", "10001"}:
        raise login_required()
    return result


async def cancel_seat(client, token: str, order_id: str) -> bool:
    """Same id and success code as the H5 seat record's cancel action. Never retry."""
    result = await _api_response(client, token, CANCEL_PATH, {"id": order_id})
    return str(result["code"]) == "1"


async def read_api(client, token: str, path: str, payload):
    result = await _api_response(client, token, path, payload)
    code = str(result["code"])
    if code != ("0" if path == LIST_PATH else "1"):
        raise SourceError("request_failed", "图书馆座位系统未接受查询。")
    if "data" not in result:
        raise structure_error()
    return result["data"]


async def list_areas(client, token, day):
    rows = []
    page_size = 50
    for page_number in range(1, 11):
        data = await read_api(client, token, LIST_PATH,
                              {"id": 1, "date": day, "page": page_number, "size": page_size})
        if not isinstance(data, dict):
            raise structure_error()
        chunk = require_list(data.get("list"))
        rows.extend(chunk)
        try:
            count = int(data["count"])
        except (ValueError, TypeError, KeyError):
            raise structure_error() from None
        if len(rows) >= count:
            return areas_from(rows)
        if not chunk:
            raise structure_error()
    raise SourceError("request_failed", "图书馆区域列表超出查询范围。")


async def submit(page, request, slot: Slot) -> Result:
    with performance.library_phase("selection"):
        button = await _select_button(page, request, slot)
    if isinstance(button, Result):
        return button
    with performance.library_phase("submit"):
        return await _confirm(page, request, button)


async def _select_button(page, request, slot):
    query = urlencode({"date": request.day, "area": request.area_id})
    changed = Result(status="unavailable", message="学校页面的时段已变化，尚未提交。请重新查询该区域的时段。")
    try:
        # The page builds its labels from this response. Resolve the same
        # segment there before matching a label, even if its start has moved.
        async with page.expect_response(
            lambda response: response.url == ORIGIN + DATE_PATH and response.request.method == "POST",
            timeout=12000,
        ) as event:
            await page.goto(H5 + "#/seat-select?" + query, wait_until="domcontentloaded", timeout=12000)
        response = await event.value
        if response.status == 401:
            raise login_required()
        parameters = response.request.post_data_json
        if not response.ok or not isinstance(parameters, dict) or str(parameters.get("build_id")) != request.area_id:
            return changed
        payload = await response.json()
        if isinstance(payload, dict) and str(payload.get("code")) == "10001":
            raise login_required()
        if not isinstance(payload, dict) or str(payload.get("code")) != "1":
            return changed
        choices = [item for item, _ in slots_from(payload.get("data"), request.day)]
        matches = [item for item in choices if item.slot_id == slot.slot_id]
        if slot.slot_id is None or len(matches) != 1:
            return changed
        current = matches[0]
        now = datetime.now(TZ)
        if (
            not current.bookable
            or current.ends_at != slot.ends_at
            or now >= current.ends_at
            or not (
                current.starts_at == slot.starts_at
                or (slot.starts_at < current.starts_at and running(current, now))
            )
        ):
            return changed
        if sum((item.starts_at, item.ends_at) == (current.starts_at, current.ends_at) for item in choices) != 1:
            return changed
        start, end = current.starts_at.strftime("%H:%M"), current.ends_at.strftime("%H:%M")
        period = page.locator(".reg-time").filter(has_text=re.compile(rf"^\s*{start}\s*-\s*{end}\s*$"))
        await period.wait_for(timeout=10000)
        if await period.evaluate("(node) => node.classList.contains('disabledTag')"):
            return Result(status="unavailable", message="学校页面显示该时段已经不可预约。")
        await period.click(timeout=3000)
        await page.get_by_text(re.compile(r"^(列表模式|List mode)$")).click(timeout=3000)
        seat_name = re.compile(rf"^\s*{re.escape(request.seat)}\s*$")
        await page.locator(".grid-seat .btn").filter(has_text=seat_name).click(timeout=4500)
        await page.locator(".grid-seat .btn.active").filter(has_text=seat_name).wait_for(timeout=2000)
        button = page.locator("button.confirm")
        if not await button.count() or not await button.is_enabled(timeout=2000):
            return Result(status="unavailable", message="学校页面当前不允许提交该座位的预约。")
    except (browser.BrowserError, ValueError):
        if browser.auth_url(page.url) or "/pageVerify" in page.url:
            raise login_required() from None
        return Result(status="request_failed", message="学校页面加载或选座失败，尚未提交预约。")
    return button


async def _confirm(page, request, button):
    try:
        async with page.expect_response(
            lambda response: response.url == ORIGIN + CONFIRM_PATH and response.request.method == "POST",
            timeout=12000,
        ) as event:
            await button.click(timeout=3000)
        response = await event.value
        if response.ok:
            payload = await response.json()
            if isinstance(payload, dict) and str(payload.get("code")) == "1":
                return Result(status="ok", message="学校已确认预约成功。", booked_seat=request.seat)
            if isinstance(payload, dict) and str(payload.get("code")) == "10001":
                raise login_required()
            if isinstance(payload, dict) and payload.get("code") is not None:
                reason = (optional_label(payload, "msg", "message") or "")[:200]
                return Result(status="rejected", message=f"学校拒绝了预约：{reason}" if reason
                              else "学校拒绝了预约。请在预约系统查看详情。")
    except (browser.BrowserError, ValueError):
        pass
    return Result(status="booking_unknown", message="未能确认提交结果。请先在学校系统查看当前预约，避免重复提交。")


def receipt_appointment(data, area: Area, request: live.LibraryQuery, submitted_at: datetime) -> Appointment | None:
    """Return a recent, unambiguous school order matching this specific submission."""
    rows = data.get("data") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return None
    matches = []
    end = datetime.fromisoformat(f"{request.day}T{request.end_time}")
    displayed_end = (end - timedelta(seconds=1)).strftime("%H:%M:%S")
    expected_end = {request.end_time, f"{request.end_time}:00", displayed_end, displayed_end[:5]}
    for row in rows:
        if not isinstance(row, dict):
            continue
        ident = str(row.get("id", "")).strip()
        seat = optional_label(row, "name", "seatName", "seat_name") or ""
        location = optional_label(row, "nameMerge", "ennameMerge", "areaName", "area_name") or ""
        day = optional_label(row, "day")
        start = optional_label(row, "start")
        finish = optional_label(row, "end")
        created = optional_label(row, "createTime")
        label = optional_label(row, "statusName", "enStatusName")
        if (not re.fullmatch(r"[0-9]{1,20}", ident) or seat != request.seat
                or not area.room or not location.endswith(area.room)
                or (area.library and not location.startswith(area.library))
                or day not in {request.day, request.day[5:]}
                or not start
                or finish not in expected_end
                or not label or not created):
            continue
        try:
            created_at = datetime.fromisoformat(created)
        except ValueError:
            continue
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=TZ)
        minute = created_at.astimezone(TZ).strftime("%H:%M")
        if start[:5] != request.start_time and not request.start_time < start[:5] <= minute:
            continue
        if (created_at.astimezone(TZ).date().isoformat() != request.day
                or created_at < submitted_at - timedelta(seconds=2)):
            continue
        matches.append(Appointment(
            id=ident, location=location, seat=seat, day=request.day,
            start_time=start[:5], end_time=finish[:5], status=label,
            status_code=str(row.get("status", "")).strip() or None, created_at=created,
            can_cancel=(str(row.get("status")) in {"1", "2", "9"}
                        and label in {"预约成功", "已预约", "预约中", "未签到", "待签到"}
                        and str(row.get("oksign", row.get("cancel"))) == "1"
                        and row.get("signInTime", "missing") in (None, "")
                        and row.get("cancelTime", "missing") in (None, "")),
        ))
    return matches[0] if len(matches) == 1 else None


def is_booking(request: live.LibraryQuery) -> bool:
    return request.seat is not None or request.any_seat


def booking_validation(request: live.LibraryQuery) -> Result | None:
    if request.any_seat and request.seat is not None:
        return Result(status="invalid_input", message="指定座号与任意空座模式不能同时使用。")
    if is_booking(request) and (
        request.area_id is None or request.start_time is None
        or request.end_time is None or request.start_time >= request.end_time
    ):
        return Result(status="invalid_input", message="提交预约需要区域、日期、起止时刻及指定座号或任意空座。")
    return None


def _slot_key(root, token, request):
    return (root, sha256(token.encode()).digest(), request.day, request.area_id,
            request.start_time, request.end_time, request.slot_id)


async def lookup(client, token, request, *, page=None, root=None, preview=False) -> Result | None:
    global _recent_open_slot
    if invalid := booking_validation(request):
        return invalid
    key = (root, sha256(token.encode()).digest(), request.day) if root is not None and (
        preview or not is_booking(request)) else None
    cached = _area_cache.get(key) if key is not None else None
    area = cached[1].get(request.area_id) if cached and cached[0] > monotonic() else None
    # A catalog lookup has no area_id. Reuse the same dated, token-bound index.
    all_areas = list(cached[1].values()) if cached and cached[0] > monotonic() and request.area_id is None else []
    if all_areas and (stats := performance.activity.get()) is not None:
        stats.page_cache_hits += 1
    if area is None and not all_areas:
        all_areas = await list_areas(client, token, request.day)
        indexed = {item.id: item for item in all_areas}
        area = indexed.get(request.area_id)
        if key is not None:
            _area_cache.pop(key, None)
            if len(_area_cache) >= AREA_CACHE_LIMIT:
                _area_cache.pop(next(iter(_area_cache)))
            _area_cache[key] = (monotonic() + AREA_CACHE_TTL, indexed)
    if request.area_id is None:
        if request.library:
            all_areas = [area for area in all_areas
                         if request.library in (area.library or "") or request.library in area.room]
        return Result(status="ok" if all_areas else "empty", message="图书馆区域列表。",
                      areas=all_areas, fetched_at=datetime.now(TZ))
    if area is None:
        return Result(status="empty", message="该日期未列出此座位区域。", fetched_at=datetime.now(TZ))
    choices = slots_from(await read_api(client, token, DATE_PATH, {"build_id": area.id}), request.day)
    if request.start_time is None:
        return Result(status="ok" if choices else "empty", message="学校提供的可选时段。",
                      area=area, slots=[slot for slot, _ in choices], fetched_at=datetime.now(TZ))
    now = datetime.now(TZ)
    matches = [(slot, row) for slot, row in choices if requested(slot, request, now)]
    if len(matches) > 1:
        raise structure_error()
    if not matches or not matches[0][0].bookable:
        return Result(status="unavailable", message="时段未开放或已变化。请使用返回的起止时刻和 slot_id 核对同一时段。", area=area,
                      slots=[slot for slot, _ in choices], fetched_at=datetime.now(TZ))
    slot, row = matches[0]
    if slot.slot_id is None:
        raise structure_error()
    seats = free_seats(await read_api(client, token, SEAT_PATH, {
        "area": area.id, "segment": row["id"], "day": request.day,
        "startTime": row["start"], "endTime": row["end"],
    }))
    details = {"area": area, "slot": slot, "fetched_at": datetime.now(TZ)}
    if not is_booking(request):
        if root is not None:
            _recent_open_slot = (monotonic() + 30, _slot_key(root, token, request)) if seats else None
        return Result(status="ok" if seats else "empty", message="学校当前标为可选的座位。",
                      available_count=len(seats), available_seats=seats[:request.limit], **details)
    if request.any_seat:
        if not seats:
            return Result(status="empty", message="该区域和时段当前没有可预约座位。", available_count=0,
                          available_seats=[], **details)
        # Resolve only within the exact authorized area and slot; never submit more than once.
        request = request.model_copy(update={"seat": seats[0], "any_seat": False})
    elif request.seat not in seats:
        return Result(status="unavailable", message="该座位已不在学校可选列表中。", **details)
    if preview:
        # A positive preview never authorizes a write. Re-read the full selection in the H5 session.
        return None
    submitted_at = datetime.now(TZ)
    result = await submit(page, request, slot)
    if result.status == "ok":
        receipt = None
        try:
            with performance.library_phase("receipt"):
                async with asyncio.timeout(3):
                    data = await read_api(client, token, MY_SEAT_PATH, {"page": 1, "limit": 10})
                    receipt = receipt_appointment(data, area, request, submitted_at)
        except (SourceError, httpx.HTTPError, OSError, TimeoutError, ValueError):
            # The school already accepted the booking. Never retry the write.
            pass
        details["appointment"] = receipt
        details["message"] = (
            f"{result.message}订单状态：{receipt.status}。"
            if receipt else f"{result.message}签到状态未确认，请在学校系统查看。"
        )
    return result.model_copy(update=details)



async def save_from_page(page, root: Path):
    if not page.url.startswith(H5):
        raise login_required()
    token = valid_token(await page.evaluate("sessionStorage.getItem('token')"))
    if token is None:
        raise login_required()
    async with http_session.direct_client(scope=("library", root), timeout=10) as client:
        await read_api(client, token, LIST_PATH,
                       {"id": 1, "date": datetime.now(TZ).date().isoformat(), "page": 1, "size": 1})
    save_token(root, token)
    credentials.reset_attempt(root, attempt_file=LOGIN_ATTEMPT)


async def read_in_browser(context, root, request: live.LibraryQuery) -> Result:
    if invalid := booking_validation(request):
        return invalid
    page = await context.new_page()
    try:
        token = await ready(page, root)
        if token is None:
            raise login_required()
        async with http_session.direct_client(scope=("library", root), timeout=10) as client:
            result = await lookup(client, token, request, page=page, root=root)
        with suppress(OSError):
            save_token(root, token)
            credentials.reset_attempt(root, attempt_file=LOGIN_ATTEMPT)
        return result
    except SourceError as error:
        return Result(status=error.status, message=str(error))
    except (browser.BrowserError, httpx.HTTPError, OSError, TimeoutError):
        if is_booking(request):
            return Result(status="booking_unknown", message="无法确认处理结果。请先检查学校预约记录。")
        return Result(status="request_failed", message="图书馆预约系统连接失败或超时。")
    finally:
        with suppress(browser.BrowserError):
            await page.close()


async def _preview(root, token, request):
    """Only a definite negative can stop the flow. No browser or submission here."""
    hint = _recent_open_slot
    if hint and hint[0] > monotonic() and hint[1] == _slot_key(root, token, request):
        return None
    with performance.library_phase("precheck"):
        try:
            async with asyncio.timeout(PRECHECK_SECONDS):
                async with http_session.direct_client(scope=("library", root), timeout=PRECHECK_SECONDS) as client:
                    result = await lookup(client, token, request, root=root, preview=True)
                    if result and result.status in ("unavailable", "empty"):
                        return result
        except SourceError as error:
            if error.status != "login_required":
                raise
        except (TimeoutError, httpx.TransportError):
            pass  # No write attempted. Fall back to the original browser flow once.
    return None


async def query(request: live.LibraryQuery) -> Result:
    try:
        date.fromisoformat(request.day)
    except ValueError:
        return Result(status="invalid_input", message="请提供有效的预约日期。")
    try:
        if (
            (request.start_time is None) != (request.end_time is None)
            or (request.start_time is not None and (request.area_id is None or request.start_time >= request.end_time))
            or (request.slot_id is not None and request.start_time is None)
        ):
            return Result(status="invalid_input", message="请提供区域 ID 及有效的起止时刻，或省略时间以查询时段。")
        if invalid := booking_validation(request):
            return invalid
        active = await live.relay(browser.state_dir(), request, Result, require_reply=is_booking(request))
        if active is not None:
            return active
        with browser.profile_lock() as root:
            token = load_token(root)
            if token and is_booking(request):
                if negative := await _preview(root, token, request):
                    return negative
            elif token:
                async with http_session.direct_client(scope=("library", root), timeout=10) as client:
                    try:
                        return await lookup(client, token, request, root=root)
                    except SourceError as error:
                        if error.status != "login_required":
                            raise
                        (root / SESSION_FILE).unlink(missing_ok=True)
            async with AsyncExitStack() as stack:
                with performance.library_phase("startup"):
                    context = await stack.enter_async_context(browser.browser(root))
                return await read_in_browser(context, root, request)
    except SourceError as error:
        return Result(status=error.status, message=str(error))
    except (browser.BrowserError, httpx.HTTPError, OSError, TimeoutError, ValueError):
        if is_booking(request):
            return Result(status="booking_unknown", message="无法确认处理结果。请先检查学校预约记录。")
        return Result(status="request_failed", message="图书馆预约系统连接失败或超时。")
