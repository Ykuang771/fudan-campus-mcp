"""体育场馆查询与预约（booking.fudan.edu.cn，专题 48）。

先验证独立 API 会话，再尝试浏览器内已登录的请求上下文，最后使用网页。
只有写入前可以切换通道。收到限流后停止。

接口来自 ehall / fdu-cli 两个参考实现：
  场馆   GET  /reservation/api/topic/resource-list?id=48&pageSize=200
  日历   GET  /reservation/site/resource/calendar?id=<group>&collective=0&date=<json>
  提交   POST /reservation/site/resource/launch   (multipart/form-data)
  登录态 GET  /reservation/site/appointment/appointment-list?p=1&pageSize=1&type=0
"""
import json
import time
from contextlib import asynccontextmanager, nullcontext, suppress
import logging
from datetime import datetime
from typing import Any, Awaitable, Callable, Literal, TypeVar
from urllib.parse import quote

import httpx
from playwright.async_api import Error as BrowserError
from pydantic import BaseModel

from . import browser, credentials, live, ruishu
from .parsers import SourceError, Status, TZ

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

ORIGIN = "https://booking.fudan.edu.cn"
TOPIC = 48
HOME = f"{ORIGIN}/reservation/fe/site/special/special?id={TOPIC}"
HOST = "booking.fudan.edu.cn"

LIST_PATH = "/reservation/api/topic/resource-list"
CALENDAR_PATH = "/reservation/site/resource/calendar"
LAUNCH_PATH = "/reservation/site/resource/launch"
APPOINTMENT_PATH = "/reservation/site/appointment/appointment-list"
APPOINTMENT_CANCEL_PATH = "/reservation/site/appointment/appointment-cancel"
CAS_SERVICE = f"{ORIGIN}/reservation/api/login/cas"
CAS_LOGIN = "https://id.fudan.edu.cn/authserver/login?service=" + quote(CAS_SERVICE, safe="")

# 瑞数质询 cookie：页面会自己重新求解，旧值留着反而可能被判无效
WAF_COOKIES = {"7GdWaAWutylUO", "7GdWaAWutylUP", "0a2b5cfd50f6f39396"}
# 无头 Chrome 的 UA 里带 HeadlessChrome，会被瑞数标记；换回普通 Chrome UA
CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# --disable-blink-features：去掉 navigator.webdriver，否则瑞数下发无效 cookie；
# --no-proxy-server：系统代理会替换掉本站响应（实测经代理只得到空 400），场馆流程直连
WAF_ARGS = ("--disable-blink-features=AutomationControlled", "--no-proxy-server")

FETCH_SCRIPT = """async (path) => {
    try {
        const response = await fetch(path, {credentials: 'include', cache: 'no-store'});
        return [response.status, await response.text()];
    } catch (error) {
        return [0, String(error)];
    }
}"""

XHR_POST = """([path, fields, timeoutMs]) => new Promise(resolve => {
    const form = new FormData();
    for (const key in fields) form.append(key, fields[key]);
    const request = new XMLHttpRequest();
    request.open('POST', path);
    request.timeout = timeoutMs;
    request.onload = () => resolve([request.status, request.responseText]);
    request.onerror = () => resolve([0, 'network error']);
    request.ontimeout = () => resolve([0, 'timeout']);
    request.send(form);
})"""


def structure_error() -> SourceError:
    return SourceError("structure_changed", "无法识别体育场馆预约系统的响应。")


def login_required() -> SourceError:
    return SourceError(
        "login_required",
        "需要重新登录。请运行 login --venue，在专用浏览器完成复旦 UIS 登录并打开体育场馆预约页。",
    )


# --------------------------------------------------------------------------- models


class Venue(BaseModel):
    id: str
    name: str
    kind: int | None = None


class Court(BaseModel):
    id: str
    name: str


class Slot(BaseModel):
    id: str
    label: str
    starts_at: datetime
    ends_at: datetime
    free_courts: list[str]
    free_count: int
    total: int
    bookable: bool


class Period(BaseModel):
    detail_id: int
    date: str
    label: str
    starts_at: str | None = None
    ends_at: str | None = None
    can_cancel: bool = False


class Appointment(BaseModel):
    id: str
    venue: str | None = None
    summary: str = ""
    status: str = ""
    can_cancel: bool = False
    periods: list[Period] = []


class Result(BaseModel):
    status: Status | Literal["unavailable", "rejected", "booking_unknown"]
    message: str
    source: str = HOME
    fetched_at: datetime | None = None
    venues: list[Venue] | None = None
    venue: Venue | None = None
    courts: list[Court] | None = None
    slots: list[Slot] | None = None
    slot: Slot | None = None
    transport: str | None = None
    booked: bool | None = None
    reservation: dict[str, Any] | None = None
    appointments: list[Appointment] | None = None
    appointment: Appointment | None = None
    cancelled: bool | None = None


# ------------------------------------------------------------------------- parsing


def envelope(text: str) -> dict:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        raise structure_error() from None
    if not isinstance(payload, dict) or "e" not in payload:
        raise structure_error()
    if payload.get("e") != "OK":
        message = str(payload.get("m") or "预约系统拒绝了这次请求。")
        if "登录" in message or "认证" in message:
            raise login_required()
        raise SourceError("request_failed", message)
    data = payload.get("d")
    return data if isinstance(data, dict) else {}


def venues_from(data: dict) -> list[Venue]:
    rows = data.get("data")
    if not isinstance(rows, list):
        raise structure_error()
    venues = []
    for row in rows:
        base = row.get("base") if isinstance(row, dict) else None
        if not isinstance(base, dict):
            raise structure_error()
        venue_id, name = base.get("id"), base.get("name")
        if venue_id is None or not name:
            continue
        kind = base.get("type")
        venues.append(Venue(id=str(venue_id), name=str(name).strip(),
                            kind=kind if isinstance(kind, int) else None))
    if len({venue.id for venue in venues}) != len(venues):
        raise structure_error()
    return venues


def clock(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) >= 5 and text[2] == ":":
        return text[:5]
    return None


def slot_clock(row: dict) -> tuple[str, str] | None:
    start, end = clock(row.get("start_time")), clock(row.get("end_time"))
    if start and end:
        return start, end
    label = row.get("str_time")
    if isinstance(label, str) and "-" in label:
        left, _, right = label.partition("-")
        start, end = clock(left.strip()), clock(right.strip())
        if start and end:
            return start, end
    return None


def cell_free(cell: Any) -> bool:
    if not isinstance(cell, dict):
        return False
    if "num" in cell:
        try:
            return int(cell["num"]) > 0
        except (TypeError, ValueError):
            return False
    try:
        return int(cell.get("status", 1)) == 0
    except (TypeError, ValueError):
        return False


def slots_from(data: dict, day: str) -> tuple[list[Court], list[Slot]]:
    times, rows, matrix = data.get("time"), data.get("resource"), data.get("data")
    if not isinstance(times, list) or not isinstance(rows, list) or not isinstance(matrix, dict):
        raise structure_error()
    courts = []
    for row in rows:
        if not isinstance(row, dict) or row.get("id") is None:
            raise structure_error()
        courts.append(Court(id=str(row["id"]), name=str(row.get("name") or row["id"])))
    names = {court.id: court.name for court in courts}
    by_court = matrix.get(day)
    if not isinstance(by_court, dict):
        by_court = {}

    slots = []
    for row in times:
        if not isinstance(row, dict) or row.get("id") is None:
            continue
        pair = slot_clock(row)
        if pair is None:
            continue
        start, end = pair
        try:
            starts_at = datetime.fromisoformat(f"{day}T{start}").replace(tzinfo=TZ)
            ends_at = datetime.fromisoformat(f"{day}T{end}").replace(tzinfo=TZ)
        except ValueError:
            raise structure_error() from None
        if starts_at >= ends_at:
            continue
        free, total = [], 0
        for court_id, by_time in by_court.items():
            cell = by_time.get(str(row["id"])) if isinstance(by_time, dict) else None
            if cell is None:
                continue
            total += 1
            if cell_free(cell):
                free.append(names.get(str(court_id), str(court_id)))
        slots.append(Slot(
            id=str(row["id"]), label=str(row.get("str_time") or f"{start}-{end}"),
            starts_at=starts_at, ends_at=ends_at,
            free_courts=free, free_count=len(free), total=total, bookable=bool(free),
        ))
    return courts, slots


# ------------------------------------------------------------------- appointments


STATUS_NAMES = {3: "已预约", 2: "已签到", 1: "待审核", 0: "已取消"}


def period_from(row: Any, fallback_date: str = "") -> Period:
    if not isinstance(row, dict):
        raise structure_error()
    detail = row.get("detail_id", row.get("id"))
    if detail is None:
        raise structure_error()
    try:
        detail_id = int(detail)
    except (TypeError, ValueError):
        raise structure_error() from None
    verdict = row.get("cancel_verdict")
    allowed = (bool(row.get("can_cancel")) or bool(row.get("is_cancel"))
               or bool(isinstance(verdict, dict) and verdict.get("allowed")))
    start = row.get("start_time")
    end = row.get("end_time")
    return Period(
        detail_id=detail_id,
        date=str(row.get("date") or fallback_date or ""),
        label=str(row.get("str_time") or ""),
        starts_at=str(start)[:5] if isinstance(start, str) else None,
        ends_at=str(end)[:5] if isinstance(end, str) else None,
        can_cancel=allowed,
    )


def appointment_periods(row: dict) -> list[Period]:
    periods: list[Period] = []
    detail = row.get("appointment_time")
    if isinstance(detail, dict):  # 2026-10 起：groups[].dates[].periods[]
        for group in detail.get("groups") or []:
            if not isinstance(group, dict):
                continue
            for day in group.get("dates") or []:
                if not isinstance(day, dict):
                    continue
                for item in day.get("periods") or []:
                    periods.append(period_from(item, str(day.get("date") or "")))
        return periods
    for rows in (row.get("detail") or {}).values():  # 旧格式
        for item in rows or []:
            periods.append(period_from(item))
    return periods


def appointments_from(data: dict) -> list[Appointment]:
    rows = data.get("data")
    if not isinstance(rows, list):
        raise structure_error()
    out = []
    for row in rows:
        if not isinstance(row, dict) or row.get("id") is None:
            continue
        periods = appointment_periods(row)
        detail = row.get("appointment_time") if isinstance(row.get("appointment_time"), dict) else {}
        status = STATUS_NAMES.get(row.get("status"), str(row.get("status")))
        for period in periods:
            named = None
            if isinstance(detail, dict):
                for group in detail.get("groups") or []:
                    if not isinstance(group, dict):
                        continue
                    for day in group.get("dates") or []:
                        for item in (day or {}).get("periods") or []:
                            if isinstance(item, dict) and item.get("detail_id") == period.detail_id:
                                verdict = item.get("cancel_verdict")
                                if isinstance(verdict, dict) and verdict.get("status_name"):
                                    named = str(verdict["status_name"])
            if named:
                status = named
                break
        out.append(Appointment(
            id=str(row["id"]),
            venue=(str(detail.get("resource_summary")) if detail.get("resource_summary") else None),
            summary=str(detail.get("time_summary") or ""),
            status=status,
            can_cancel=any(period.can_cancel for period in periods),
            periods=periods,
        ))
    return out


async def list_appointments(page, size: int = 20) -> list[Appointment]:
    return appointments_from(
        envelope(await page_get(page, f"{APPOINTMENT_PATH}?p=1&pageSize={size}&type=0"))
    )


async def cancel(page, appointment_id: str) -> Result:
    appointments = await list_appointments(page, size=50)
    target = next((item for item in appointments if item.id == appointment_id), None)
    if target is None:
        return Result(status="empty", message=f"没有找到预约 {appointment_id}。",
                      appointments=appointments, fetched_at=datetime.now(TZ))
    detail_ids = [period.detail_id for period in target.periods if period.can_cancel]
    if not detail_ids:
        return Result(status="unavailable", appointment=target, cancelled=False,
                      message="该预约当前不可取消（可能已超过可取消时间）。",
                      appointments=appointments, fetched_at=datetime.now(TZ))
    return await cancel_details(page, target, detail_ids)


async def cancel_details(page, target: Appointment, detail_ids: list[int]) -> Result:
    """Send only the verified detail IDs. Never expand to the rest of the order."""
    if not detail_ids or not set(detail_ids) <= {p.detail_id for p in target.periods if p.can_cancel}:
        raise ValueError("unverified cancellation details")
    text = await page_post(page, APPOINTMENT_CANCEL_PATH, {
        "appointment_id": str(target.id),
        "appointment_detail_id": json.dumps(detail_ids),
    })
    try:
        raw = json.loads(text)
    except (TypeError, ValueError):
        return Result(status="booking_unknown", appointment=target,
                      message="取消返回的不是数据。请先到预约系统核对。", fetched_at=datetime.now(TZ))
    if raw.get("e") == "OK":
        return Result(status="ok", appointment=target, cancelled=True,
                      message=f"已取消预约 {target.id}（{len(detail_ids)} 个时段）。",
                      fetched_at=datetime.now(TZ))
    message = str(raw.get("m") or "取消失败。")
    if "登录" in message or "认证" in message:
        raise login_required()
    return Result(status="rejected", appointment=target, cancelled=False, message=message,
                  fetched_at=datetime.now(TZ))


# ---------------------------------------------------------------- page interaction


class RateLimited(SourceError):
    def __init__(self):
        super().__init__("request_failed", "预约系统返回 HTTP 429，已限流。")


class BookingUnknown(Exception):
    """A booking may have been written, even though no definitive reply arrived."""


class RequestRejected(SourceError):
    """An explicit HTTP access rejection, not an ambiguous transport result."""

    def __init__(self, status: Status, message: str, *, status_code: int | None = None):
        super().__init__(status, message)
        self.status_code = status_code


def check_http(status: int) -> None:
    if status == 429:
        raise RateLimited()
    if status in (400, 403, 412):
        raise RequestRejected(
            "request_failed",
            f"预约系统返回 HTTP {status}，这次请求没有通过站点校验。",
            status_code=status,
        )
    if status == 401:
        raise login_required()
    if not 200 <= status < 300:
        raise SourceError("request_failed", f"预约系统返回 HTTP {status}。")


async def page_get(page, path: str) -> str:
    outcome = await page.evaluate(FETCH_SCRIPT, path)
    if not isinstance(outcome, list) or len(outcome) != 2:
        raise structure_error()
    status, text = outcome
    if not isinstance(status, int):
        raise structure_error()
    check_http(status)
    return text or ""


async def page_post(page, path: str, fields: dict[str, str]) -> str:
    outcome = await page.evaluate(XHR_POST, [path, fields, 40000])
    if not isinstance(outcome, list) or len(outcome) != 2:
        raise structure_error()
    status, text = outcome
    if not isinstance(status, int):
        raise structure_error()
    check_http(status)
    return text or ""


class HttpPage:
    """Adapt HTTP requests to the page contract."""

    def __init__(self, session):
        self.session = session

    async def evaluate(self, script: str, argument: Any) -> list[Any]:
        if isinstance(argument, str):
            status, text = await self.session.get(argument)
            return [status, text]
        if isinstance(argument, list) and len(argument) == 3:
            path, fields, timeout_ms = argument
            timeout_s = max(1.0, float(timeout_ms) / 1000.0)
            status, text = await self.session.post(path, fields, timeout=timeout_s)
            return [status, text]
        raise structure_error()


def open_http_session(*, client=None, scope: str | None = "venue") -> ruishu.RuiShuSession:
    """Open a direct RuiShu-aware HTTP session configured for booking.fudan.edu.cn."""
    return ruishu.RuiShuSession(
        ORIGIN,
        referer=HOME,
        bootstrap_path=ruishu.BOOTSTRAP_PATH,
        client=client,
        scope=scope,
    )


def can_fallback_to_browser(error: BaseException, *, is_write: bool) -> bool:
    """Return True when it is safe to retry a failed HTTP venue call in Chromium."""
    if isinstance(error, (RateLimited, BookingUnknown)):
        return False
    if isinstance(error, ruishu.PreSendError):
        return True
    if isinstance(error, RequestRejected):
        if is_write:
            # Only HTTP 412 confirms the WAF blocked the write before business logic.
            return error.status_code == 412
        return True
    if is_write:
        return False
    if isinstance(error, SourceError):
        return error.status in {"request_failed", "structure_changed", "login_required"}
    return isinstance(error, (httpx.HTTPError, OSError, TimeoutError, ValueError))


async def run_with_fallback(
    *,
    is_write: bool,
    http_call: Callable[[], Awaitable[_T]],
    browser_call: Callable[[], Awaitable[_T]],
) -> _T:
    """Run ``http_call`` first and fall back to ``browser_call`` when safe."""
    if not ruishu.is_available():
        return await browser_call()
    try:
        return await http_call()
    except Exception as error:
        if not can_fallback_to_browser(error, is_write=is_write):
            raise
        logger.info("HTTP venue path failed (%s); falling back to browser.", type(error).__name__)
        return await browser_call()


async def booking_response(page, fields: dict[str, str]) -> dict:
    """Only successful or explicitly rejected writes have a definitive result."""
    try:
        text = await page_post(page, LAUNCH_PATH, fields)
        raw = json.loads(text)
    except (RateLimited, RequestRejected, ruishu.PreSendError):
        raise
    except SourceError as error:
        if error.status == "login_required":
            raise
        raise BookingUnknown() from error
    except (BrowserError, OSError, ValueError, TypeError) as error:
        raise BookingUnknown() from error
    if not isinstance(raw, dict) or ("e" not in raw and not raw.get("m")):
        raise BookingUnknown()
    return raw


async def drop_stale_waf(context) -> None:
    """清掉旧的瑞数质询 cookie，让页面重新求解。"""
    try:
        cookies = await context.cookies()
    except BrowserError:
        return
    targets = [cookie for cookie in cookies
               if cookie.get("name") in WAF_COOKIES and str(cookie.get("domain", "")).endswith("fudan.edu.cn")]
    if not targets:
        return
    cdp = None
    try:
        cdp = await context.new_cdp_session(context.pages[0] if context.pages else await context.new_page())
        for cookie in targets:
            await cdp.send("Network.deleteCookies", {
                "name": cookie["name"], "domain": cookie["domain"], "path": cookie.get("path") or "/",
            })
    except Exception:
        pass
    finally:
        if cdp is not None:
            try:
                await cdp.detach()
            except Exception:
                pass


AUTH_PROBE = f"{APPOINTMENT_PATH}?p=1&pageSize=1&type=0"


async def auth_state(page) -> str:
    """返回 ok / unauth / notready。notready 含 412（瑞数质询还没跑完）。"""
    try:
        outcome = await page.evaluate(FETCH_SCRIPT, AUTH_PROBE)
    except BrowserError:
        return "notready"
    if not isinstance(outcome, list) or len(outcome) != 2:
        return "notready"
    status, text = outcome
    if status == 429:
        raise RateLimited()
    if not isinstance(status, int) or not 200 <= status < 300:
        return "notready"
    try:
        payload = json.loads(text or "")
    except (TypeError, ValueError):
        return "notready"
    if not isinstance(payload, dict):
        return "notready"
    if payload.get("e") == "OK":
        return "ok"
    message = str(payload.get("m") or "")
    return "unauth" if ("认证" in message or "登录" in message) else "notready"


async def wait_auth(page, seconds: float) -> str:
    state = "notready"
    for _ in range(max(1, int(seconds * 2))):
        state = await auth_state(page)
        if state == "ok":
            return state
        await page.wait_for_timeout(500)
    return state


async def ready(page, context, root, *, allow_login=True) -> None:
    """打开预约页，等瑞数质询跑完；未登录时走一次预约系统自己的 CAS。"""
    await drop_stale_waf(context)
    for attempt in range(2):
        try:
            response = await page.goto(HOME, wait_until="domcontentloaded", timeout=25000)
            if response is not None and response.status == 429:
                raise RateLimited()
            break
        except BrowserError:
            if attempt == 1:
                raise SourceError("request_failed", "预约页打不开，请检查网络或稍后再试。") from None

    if await wait_auth(page, 12) == "ok":
        if allow_login:
            credentials.reset_attempt(root)
        return
    if not allow_login:
        raise login_required()

    # 预约系统有自己的 CAS service（/reservation/api/login/cas），需单独换一次票
    try:
        await page.goto(CAS_LOGIN, wait_until="domcontentloaded", timeout=45000)
    except BrowserError:
        raise login_required() from None
    if credentials.uis_sign_in(page.url):
        try:
            await page.wait_for_url(lambda url: HOST in url, wait_until="domcontentloaded", timeout=5000)
        except BrowserError:
            pass
    if credentials.uis_sign_in(page.url):
        try:
            await page.locator(credentials.ACCOUNT_SELECTOR).first.wait_for(state="visible", timeout=6000)
        except BrowserError:
            pass
        if not await credentials.submit_password(page, root, keyboard=True):
            raise login_required()
        try:
            await page.wait_for_url(lambda url: HOST in url, wait_until="domcontentloaded", timeout=30000)
        except BrowserError:
            raise login_required() from None
    if HOST not in page.url:
        try:
            await page.goto(HOME, wait_until="domcontentloaded", timeout=45000)
        except BrowserError:
            raise login_required() from None
    if await wait_auth(page, 12) != "ok":
        raise login_required()
    credentials.reset_attempt(root)


async def list_venues(page) -> list[Venue]:
    return venues_from(envelope(await page_get(page, f"{LIST_PATH}?id={TOPIC}&pageSize=200")))


async def calendar(page, venue_id: str, day: str) -> tuple[list[Court], list[Slot]]:
    date = json.dumps({"start_date": day, "end_date": day}, separators=(",", ":"))
    query = f"?id={venue_id}&collective=0&date={date}"
    return slots_from(envelope(await page_get(page, CALENDAR_PATH + query)), day)


async def book(page, venue: Venue, slot: Slot, day: str, phone: str, *, before_submit=None) -> Result:
    court_ids = []
    courts, _ = await calendar(page, venue.id, day)
    wanted = set(slot.free_courts)
    for court in courts:
        if court.name in wanted:
            court_ids.append(int(court.id) if court.id.isdigit() else court.id)
    if not court_ids:
        return Result(status="unavailable", message="该时段已经没有空闲场地。", venue=venue, slot=slot)
    payload = json.dumps([{
        "resource_ids": court_ids, "group_id": int(venue.id) if venue.id.isdigit() else venue.id,
        "period": [{"date": day, "period_id": int(slot.id) if slot.id.isdigit() else slot.id}],
        "number": 1,
    }], ensure_ascii=False)
    contacts = json.dumps([{"name": "手机号", "value": phone, "verify": None, "type": "mobile"}],
                          ensure_ascii=False)
    if before_submit is not None:
        before_submit()
    try:
        raw = await booking_response(page, {
            "data": payload, "data_colle": contacts, "collective": "0",
            "captcha": json.dumps({"token": "", "pointJson": ""}),
        })
    except BookingUnknown:
        return Result(status="booking_unknown", message="提交返回的不是数据。请先到预约系统核对。",
                      venue=venue, slot=slot)
    if raw.get("e") == "OK":
        detail = raw.get("d") if isinstance(raw.get("d"), dict) else {}
        return Result(status="ok", message="预约已提交。", booked=True, venue=venue, slot=slot,
                      reservation=detail)
    message = str(raw.get("m") or "预约系统拒绝了这次提交。")
    if "服务时间" in message:
        return Result(status="unavailable", message=message, booked=False, venue=venue, slot=slot)
    if "禁用" in message:
        # 2026-12 实测：场馆维护或关闭时，服务端对该馆任意日期、任意时段都回这一句。
        # 注意日历接口此时仍可能显示「有空」，两者不一致，以提交结果为准。
        return Result(
            status="unavailable", booked=False, venue=venue, slot=slot,
            message=f"{message}（该场馆的预约被禁用，通常与维护或关闭有关；日历仍显示空位属正常现象）",
        )
    if "未结束的预约" in message:
        return Result(status="rejected", message=message, booked=False, venue=venue, slot=slot)
    if "登录" in message:
        raise login_required()
    return Result(status="rejected", message=message, booked=False, venue=venue, slot=slot)


# ------------------------------------------------------------------------- entrypoint


SESSION = "venue-session.json"


async def remember_session(context, root):
    """Save the normal Playwright session for this origin only."""
    from .forum_vpn import save_private_json
    with suppress(OSError, BrowserError, ValueError, TypeError):
        cookies = [c for c in await context.cookies(ORIGIN + AUTH_PROBE)
                   if c["domain"].lstrip(".") == HOST]
        if cookies:
            save_private_json(root / SESSION, {"saved": time.time(), "cookies": cookies})


class SessionAPI:
    """Ordinary Playwright HTTP requests with no redirects or automatic write retries."""
    def __init__(self, api, *, read_timeout_ms=6000):
        self.api = api
        self.read_timeout_ms = read_timeout_ms
        self.sent = False

    async def get(self, path):
        response = await self.api.get(ORIGIN + path, timeout=self.read_timeout_ms, max_redirects=0)
        try:
            return response.status, await response.text()
        finally:
            await response.dispose()

    async def post(self, path, fields, *, timeout):
        if path not in (LAUNCH_PATH, APPOINTMENT_CANCEL_PATH):
            raise ValueError("unexpected booking endpoint")
        self.sent = True
        try:
            response = await self.api.post(ORIGIN + path, multipart=fields,
                                           headers={"Origin": ORIGIN, "Referer": HOME},
                                           max_redirects=0, timeout=int(timeout*1000))
            try:
                if response.status == 429:
                    raise RateLimited()
                if not response.ok:
                    raise BookingUnknown()
                return response.status, await response.text()
            finally:
                await response.dispose()
        except (BrowserError, OSError) as exc:
            raise BookingUnknown() from exc


async def authenticated_api(api):
    candidate = HttpPage(SessionAPI(api))
    if await auth_state(candidate) == "ok":
        return candidate
    return None


@asynccontextmanager
async def lightweight(root, *, monitor=False):
    """Reuse only authenticated sessions, never fall back after dispatch."""
    from contextlib import AsyncExitStack
    from playwright.async_api import async_playwright
    async with AsyncExitStack() as stack:
        page = None
        try:
            state = json.loads((root / SESSION).read_text(encoding="utf8"))
            age = time.time() - state["saved"]
            # A monitor cannot open a login page. Revalidate existing, unexpired
            # cookies with the school and leave the foreground session untouched.
            if age >= 0 and (age < 86400 or monitor):
                cookies = [c for c in state["cookies"] if c["domain"].lstrip(".") == HOST]
                if monitor:
                    cookies = [c for c in cookies if c.get("expires", -1) == -1 or c["expires"] > time.time()]
                if cookies:
                    pw = await stack.enter_async_context(async_playwright())
                    api = await pw.request.new_context(user_agent=CHROME_UA, storage_state={"cookies": cookies, "origins": []})
                    stack.push_async_callback(api.dispose)
                    if monitor:
                        # The monitor always reads the authenticated list first.
                        # Its envelope already checks login, so omit the duplicate probe.
                        page = HttpPage(SessionAPI(api, read_timeout_ms=15000))
                    else:
                        page = await authenticated_api(api)
                    if page is None and not monitor:
                        (root / SESSION).unlink(missing_ok=True)
        except (BrowserError, OSError, ValueError, KeyError, TypeError, AttributeError):
            if monitor:
                raise
            pass
        if page is None:
            await stack.aclose()
        yield page


async def operate(page, request):
    if request.operation == "bookings":
        appointments = await list_appointments(page, size=request.size)
        return Result(status="ok" if appointments else "empty", appointments=appointments,
                      message="当前预约记录。" if appointments else "没有预约记录。",
                      fetched_at=datetime.now(TZ))
    if request.operation == "cancel":
        return await cancel(page, request.appointment_id or "")
    if request.venue_id is None:
        venues = await list_venues(page)
        if request.venue_name:
            words = [word for word in request.venue_name.split() if word]
            venues = [venue for venue in venues if all(word in venue.name for word in words)]
        return Result(status="ok" if venues else "empty", venues=venues,
                      message="体育场馆列表。" if venues else "没有匹配的场馆。",
                      fetched_at=datetime.now(TZ))
    venue = Venue(id=request.venue_id, name=request.venue_id)
    try:
        known = await list_venues(page)
    except RateLimited:
        raise
    except SourceError:
        known = []
    venue = next((item for item in known if item.id == request.venue_id), venue)
    courts, slots = await calendar(page, venue.id, request.day)
    if request.operation == "availability" and request.start_time is None:
        return Result(status="ok" if slots else "empty", venue=venue, courts=courts, slots=slots,
                      message="当天各时段的空余场地。" if slots else "该场馆当天没有时段。",
                      fetched_at=datetime.now(TZ))
    matches = [slot for slot in slots
               if (slot.starts_at.strftime("%H:%M"), slot.ends_at.strftime("%H:%M"))
               == (request.start_time, request.end_time)]
    chosen = matches[0] if len(matches) == 1 else None
    if chosen is None or not chosen.bookable:
        return Result(status="unavailable", venue=venue, courts=courts, slots=slots,
                      message="该时段没有空闲场地。", fetched_at=datetime.now(TZ))
    if request.operation == "availability":
        return Result(status="ok", venue=venue, courts=courts, slots=slots, slot=chosen,
                      message=f"该时段有 {chosen.free_count} 片空闲。", fetched_at=datetime.now(TZ))
    result = await book(page, venue, chosen, request.day, request.phone or "")
    return result.model_copy(update={"courts": courts, "fetched_at": datetime.now(TZ)})


async def read_in_browser(context, root, request: live.VenueQuery) -> Result:
    page = await context.new_page()
    try:
        # A successful list GET does not establish that standalone POSTs work.
        # Choose the normal page before any write, never on an uncertain reply.
        use_api = request.operation not in ("book", "cancel") and hasattr(context, "request")
        api = await authenticated_api(context.request) if use_api else None
        if not api:
            await ready(page, context, root)
            api = await authenticated_api(context.request) if use_api else None
        await remember_session(context, root)
        result = await operate(api or page, request)
        result.transport = "browser_http" if api else "browser"
        return result
    except BookingUnknown:
        return Result(status="booking_unknown", message="请先核对学校订单，未重复提交。")
    except SourceError as error:
        return Result(status=error.status, message=str(error))
    except (BrowserError, OSError, TimeoutError, ValueError):
        if request.operation in ("book", "cancel"):
            return Result(status="booking_unknown", message="无法确认提交结果。请先到预约系统核对。")
        return Result(status="request_failed", message="预约系统连接失败或超时。")
    finally:
        try:
            await page.close()
        except BrowserError:
            pass


async def query(request: live.VenueQuery) -> Result:
    writing = request.operation in ("book", "cancel")
    if request.start_time and request.end_time and (not request.venue_id or request.start_time >= request.end_time):
        return Result(status="invalid_input", message="请指定场馆 ID，且结束时刻须晚于开始时刻。")
    try:
        datetime.fromisoformat(request.day)
    except ValueError:
        return Result(status="invalid_input", message="请提供有效的日期。")
    if request.operation == "book":
        if request.venue_id is None or request.start_time is None or request.end_time is None:
            return Result(status="invalid_input", message="提交预约需要场馆 ID 与起止时刻。")
        if not (request.phone or "").strip():
            return Result(status="invalid_input", message="提交预约需要手机号（学校系统要求填写联系人手机）。")
    elif request.operation == "cancel":
        if not request.appointment_id:
            return Result(status="invalid_input", message="取消预约需要预约号（可用 my_bookings 查）。")
    elif (request.start_time is None) != (request.end_time is None):
        return Result(status="invalid_input", message="请同时提供起止时刻，或都不提供以列出时段。")
    try:
        active = await live.relay(browser.state_dir(), request, Result, require_reply=writing)
        if active is not None:
            return active
        with browser.profile_lock() as root:
            if not (root / "chromium").exists():
                raise login_required()
            async with (nullcontext(None) if writing else lightweight(root)) as page:
                if page is not None:
                    try:
                        result = await operate(page, request)
                        result.transport = "http"
                        return result
                    except RateLimited:
                        raise
                    except (SourceError, BookingUnknown, BrowserError, httpx.HTTPError, OSError, ValueError):
                        if page.session.sent:
                            return Result(status="booking_unknown", transport="http",
                                          message="提交结果不明，请核对订单；未重发。")
            async with browser.browser(root, user_agent=CHROME_UA, extra_args=WAF_ARGS, reusable=True) as context:
                result = await read_in_browser(context, root, request)
            if result.status in {"login_required", "request_failed"}:
                await browser.discard_pooled_browser()
            return result
    except SourceError as error:
        await browser.discard_pooled_browser()
        return Result(status=error.status, message=str(error))
    except (BrowserError, OSError, TimeoutError, ValueError):
        await browser.discard_pooled_browser()
        if request.operation in ("book", "cancel"):
            return Result(status="booking_unknown", message="无法确认处理结果。请先检查预约记录。")
        return Result(status="request_failed", message="预约系统连接失败或超时。")
