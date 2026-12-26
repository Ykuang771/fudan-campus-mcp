"""体育场馆预约任务：登记 → 06:56 预热 → 07:00 抢场 → 回写结果。

MCP 侧只做登记/查询/撤销，秒级返回；真正抢场由 systemd timer 在 06:56:30 拉起
``python -m fdu_mcp.grab --due`` 的短进程完成，跑完即退，不常驻。

分工的理由：这台机器只有 936 MiB 内存，常驻一个保温的 Chromium 要多吃 400 MiB；
而预热真正值钱的只是「07:00 前跑完瑞数质询、确认登录态」，提前三分钟起进程就够。

时区：全部用 Asia/Shanghai 的 aware datetime 计算，再转绝对时间戳。服务器本身跑在
US/Eastern 也不会算错——这一点必须显式处理，否则「07:00」会变成北京时间 20:00。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import email.utils
import json
import logging
import os
import re
import secrets
import sqlite3
import statistics
import time
import urllib.error
import urllib.request
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel

from . import browser, venue
from .parsers import TZ as SHANGHAI
from .parsers import SourceError

OPEN_AT = (7, 0, 0)                 # 每天 07:00 放号
RELEASE_DAYS_AHEAD = 2              # 07:00 放的是「今天 + 2 天」的号
CLOCK_SOURCES = ("https://www.baidu.com/", "https://www.qq.com/", "https://www.aliyun.com/")

BURST_SECONDS = 12                  # 已废弃，保留常量避免旧配置引用报错
BURST_INTERVAL = 0.25
SLOW_INTERVAL = 2.0
WINDOW_SECONDS = 180                # 兜底循环的总窗口
EARLY_MS = 150
STOP_AFTER_SAME_ERROR = 8

# 首发精度控制：预取载荷后只发一次 POST，按「纯网络往返」的一半反推发出时刻，
# 目标是让 POST 落在放号之后 10ms 左右（用户要求 ≤30ms）。
#
# 注意不能用读取日历那次的 rtt：日历接口服务端要算，实测 0.4~1.0s，用它的一半
# 会把发出时刻定得太早（实测提前了 356ms）。网络往返要用轻量 HEAD 单独量。
ARRIVE_MS = 10
MIN_LEAD_MS = 0
MAX_LEAD_MS = 800
RTT_SAMPLES = 5

# 放号后这么久还没抢到就收手（用户要求 15 秒）
SOLD_OUT_SECONDS = 15

# 首发之后的重试时点（相对放号时刻的秒数）。刻意稀疏：
# 实测连续 6 次快速提交就会触发「点击太频繁了」，之后 60 多秒全是「前方拥挤请稍后再试」。
RETRY_SCHEDULE = (0.5, 2.5, 6.0, 10.0, 14.0)
CONGESTION_BACKOFF = 5.0
CONGESTION_HINTS = ("频繁", "拥挤", "稍后再试")
# 两个任务的首发不能同时打出去：实测间隔 22ms 会被判成「点击太频繁了」。
# 错开 0.25 秒——第二片落在 +0.26s 左右，仍然很早，但不像连点。
FIRST_GAP = 0.25
# 兜底重试与校准共用：两次提交至少隔这么久。多任务并发时也不会一起轰。
POST_MIN_GAP = 0.60

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SPAN_RE = re.compile(r"允许预约时间为：(\d{4}-\d{2}-\d{2})\s*至\s*(\d{4}-\d{2}-\d{2})")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$")

LOG = logging.getLogger("fdu_mcp.grab")


# --------------------------------------------------------------------------- 模型


class Task(BaseModel):
    id: str
    day: str                      # 场地使用日期
    venue_name: str
    times: list[str]
    resolved_venue: str = ""
    phone: str = ""
    status: str = "scheduled"     # scheduled / running / booked / failed / cancelled / unknown
    fire_at: str = ""             # 开始抢的绝对时刻（+08:00）
    prewarm_at: str = ""
    created_at: str = ""
    updated_at: str = ""
    booking: str = ""             # 抢到的时段
    reason: str = ""


class Plan(BaseModel):
    status: str = "ok"            # ok / invalid_input / empty
    task_id: str | None = None
    day: str | None = None
    fire_at: str | None = None
    prewarm_at: str | None = None
    message: str = ""


class Overview(BaseModel):
    status: str = "ok"
    tasks: list[Task] = []
    message: str = ""


# --------------------------------------------------------------------------- 存储


def root_dir() -> Path:
    return browser.state_dir() / "grab"


def _store() -> Path:
    return root_dir() / "tasks.json"


def _stamp(moment: datetime) -> str:
    return moment.astimezone(SHANGHAI).isoformat(timespec="seconds")


_transaction = ContextVar("grab_transaction", default=None)


@contextlib.contextmanager
def _store_lock():
    """Serialize cross-process claims and migrate the legacy file atomically."""
    root = root_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "tasks.sqlite3"
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    try:
        with contextlib.closing(sqlite3.connect(path, timeout=3)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS events(id TEXT, state TEXT, at TEXT)")
            token = _transaction.set(db)
            try:
                if not db.execute("PRAGMA user_version").fetchone()[0]:
                    if _store().exists():
                        rows = json.loads(_store().read_text(encoding="utf-8"))
                        if not isinstance(rows, list):
                            raise ValueError
                        tasks = [Task.model_validate(row) for row in rows]
                        if len({t.id for t in tasks}) != len(tasks):
                            raise ValueError
                        save_tasks(tasks)
                    db.execute("PRAGMA user_version=1")
                yield db
            finally:
                _transaction.reset(token)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise SourceError("request_failed", "任务库读取或写入失败，请检查原始记录和磁盘。") from exc


def load_tasks() -> list[Task]:
    db = _transaction.get()
    if db is None:
        with _store_lock():
            return load_tasks()
    return [Task.model_validate_json(row[0]) for row in db.execute("SELECT payload FROM tasks ORDER BY rowid")]


def save_tasks(tasks: list[Task]) -> None:
    db = _transaction.get()
    if db is None:
        with _store_lock():
            return save_tasks(tasks)
    prior = dict(db.execute("SELECT id, payload FROM tasks"))
    for task in tasks:
        payload = task.model_dump_json()
        if prior.get(task.id) == payload:
            continue
        db.execute("INSERT INTO tasks VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                   (task.id, payload))
        if task.id not in prior or Task.model_validate_json(prior[task.id]).status != task.status:
            db.execute("INSERT INTO events VALUES(?,?,?)", (task.id, task.status, _stamp(now())))


def recover(appointments=None):
    """Never replay a possibly submitted booking, even if the worker died."""
    moment = now()
    with _store_lock():
        tasks = load_tasks()
        for task in tasks:
            previous = task.status
            if not task.fire_at:
                continue
            age = (moment - datetime.fromisoformat(task.fire_at)).total_seconds()
            if task.status == "scheduled" and age > 120:
                task.status, task.reason = "expired", "已错过执行窗口，未提交。"
            elif task.status in {"running", "preparing"} and age > 600:
                task.status, task.reason = "interrupted", "执行中断，请核对学校订单，未重试。"
            elif task.status not in {"unknown", "interrupted"}:
                continue
            if appointments and task.status in {"unknown", "interrupted"} and task.resolved_venue:
                matches = [(item.id, f"{p.starts_at}-{p.ends_at}") for item in appointments
                           if item.venue == task.resolved_venue and item.status in {"已预约", "已签到"}
                           for p in item.periods if p.date == task.day and f"{p.starts_at}-{p.ends_at}" in task.times]
                if len(matches) == 1:
                    task.status, task.booking = "booked", matches[0][1]
                    task.reason = "已通过学校有效订单核实，未重新提交。"
            if previous == task.status:
                continue
            task.updated_at = _stamp(moment)
        save_tasks(tasks)


def claim_tasks(task_ids: set[str]) -> list[Task]:
    """Recheck selection under the same lock as cancel, then persist before execution."""
    if not task_ids:
        return []
    with _store_lock():
        tasks = load_tasks()
        claimed = []
        updated_at = _stamp(now())
        for index, task in enumerate(tasks):
            if task.id not in task_ids or task.status != "scheduled":
                continue
            tasks[index] = task.model_copy(update={"status": "running", "updated_at": updated_at})
            claimed.append(tasks[index])
        if claimed:
            save_tasks(tasks)
    return claimed


def update_task(task_id: str, **changes) -> Task | None:
    with _store_lock():
        tasks = load_tasks()
        for index, task in enumerate(tasks):
            if task.id != task_id:
                continue
            if task.status not in {"running", "preparing"}:
                return None
            tasks[index] = task.model_copy(update={**changes, "updated_at": _stamp(now())})
            save_tasks(tasks)
            return tasks[index]
    return None


# --------------------------------------------------------------------------- 时间


def now() -> datetime:
    return datetime.now(SHANGHAI)


def fire_moment(day: date) -> datetime:
    """这批号最早的放号时刻：目标日期 − 2 天的 07:00（北京时间）。"""
    release = day - timedelta(days=RELEASE_DAYS_AHEAD)
    return datetime(release.year, release.month, release.day, *OPEN_AT, tzinfo=SHANGHAI)


def next_batch(moment: datetime) -> datetime:
    """下一个放号批次：今天 07:00 还没到就是今天，否则是明天。"""
    today_open = datetime(moment.year, moment.month, moment.day, *OPEN_AT, tzinfo=SHANGHAI)
    return today_open if moment < today_open else today_open + timedelta(days=1)


def resolve_day(text: str, moment: datetime) -> tuple[date, datetime]:
    """把 day 参数解析成（场地日期, 放号时刻）。

    auto   → 下一批放号对应的场地日期（07:00 未到取今天+2，已过取明天+2）
    ISO 日期 → 该日期对应的放号时刻 = 日期 − 2 天 07:00
    明天/后天 → 同上，按场地日期理解
    """
    text = (text or "").strip()
    if text in {"auto", "next", ""}:
        release = next_batch(moment)
        target = (release + timedelta(days=RELEASE_DAYS_AHEAD)).date()
        return target, release
    if text in {"明天", "tomorrow"}:
        target = (moment + timedelta(days=1)).date()
    elif text in {"后天", "overmorrow"}:
        target = (moment + timedelta(days=2)).date()
    elif text in {"今天", "today"}:
        target = moment.date()
    elif DAY_RE.match(text):
        try:
            target = date.fromisoformat(text)
        except ValueError:
            raise SourceError("invalid_input", "请提供有效的场地日期。") from None
    else:
        raise SourceError("invalid_input", f"看不懂的日期：{text}。用 YYYY-MM-DD 或 auto。")
    if target <= date.min + timedelta(days=RELEASE_DAYS_AHEAD):
        raise SourceError("invalid_input", "日期过早。")
    return target, fire_moment(target)


# --------------------------------------------------------------------------- 登记


def normalise_times(times: list[str] | None) -> list[str]:
    cleaned = []
    for item in times or []:
        text = str(item).strip().replace("~", "-").replace("—", "-")
        if not TIME_RE.match(text):
            raise SourceError("invalid_input", f"时段格式不对：{item}（要 HH:MM-HH:MM）")
        if text[:5] >= text[6:]:
            raise SourceError("invalid_input", "结束时刻必须晚于开始时刻。")
        if text not in cleaned:
            cleaned.append(text)
    if not cleaned:
        raise SourceError("invalid_input", "至少给一个候选时段，如 19:00-20:00。")
    if len(cleaned) > 6:
        raise SourceError("invalid_input", "候选时段最多 6 个。")
    return cleaned


def schedule(day: str, venue_name: str, times: list[str], phone: str = "") -> Plan:
    moment = now()
    if not (venue_name or "").strip():
        return Plan(status="invalid_input", message="请给场馆名，如「江湾 羽毛球」。")
    try:
        target, fire = resolve_day(day, moment)
        slots = normalise_times(times)
    except SourceError as error:
        return Plan(status="invalid_input", message=str(error))

    if phone and not re.fullmatch(r"[0-9]{6,20}", phone.strip()):
        return Plan(status="invalid_input", message="手机号码格式无效。")
    if fire <= moment + timedelta(seconds=210):
        return Plan(status="invalid_input", day=target.isoformat(), fire_at=_stamp(fire),
                    message=(f"{target.isoformat()} 已进入或错过定时调度窗口，放号时刻为（{_stamp(fire)}）。"
                             f"07:00 放的是 T+{RELEASE_DAYS_AHEAD} 的号；"
                             f"请指定之后的放号批次。"))

    task = Task(
        id="g-" + secrets.token_hex(3),
        day=target.isoformat(),
        venue_name=str(venue_name).strip(),
        times=slots,
        phone=(phone or "").strip(),
        fire_at=_stamp(fire),
        prewarm_at=_stamp(fire - timedelta(seconds=210)),
        created_at=_stamp(moment),
        updated_at=_stamp(moment),
    )
    with _store_lock():
        tasks = load_tasks()
        for item in tasks:
            if item.day != task.day or item.status not in {"scheduled","running","preparing","booked","unknown","interrupted"}:
                continue
            if item.venue_name.split() == task.venue_name.split() and item.times == slots:
                return Plan(status="ok", task_id=item.id, day=item.day, fire_at=item.fire_at,
                            message=f"已有相同任务（{item.status}），未重复登记。")
            if any(a[:5] < b[6:] and b[:5] < a[6:] for a in item.times for b in slots):
                return Plan(status="invalid_input", task_id=item.id, message="与已有任务时段冲突，请先核对。")
        tasks.append(task)
        save_tasks(tasks)

    return Plan(status="ok", task_id=task.id, day=task.day, fire_at=task.fire_at,
                prewarm_at=task.prewarm_at,
                message=f"已排 {task.fire_at} 开抢 {task.day} {task.venue_name} "
                        f"{'、'.join(task.times)}。")


def overview(task_id: str | None = None, keep: int = 10) -> Overview:
    tasks = load_tasks()
    if task_id:
        found = [item for item in tasks if item.id == task_id]
        return Overview(status="ok" if found else "empty", tasks=found,
                        message="任务状态。" if found else f"没有任务 {task_id}。")
    recent = sorted(tasks, key=lambda item: item.created_at, reverse=True)[:max(1, keep)]
    return Overview(status="ok" if recent else "empty", tasks=recent,
                    message="最近的预约任务。" if recent else "还没有登记过预约任务。")


def cancel(task_id: str) -> Plan:
    target = None
    with _store_lock():
        tasks = load_tasks()
        for index, item in enumerate(tasks):
            if item.id != task_id:
                continue
            if item.status != "scheduled":
                return Plan(status="invalid_input", task_id=task_id,
                            message=f"任务当前是 {item.status}，只能撤销还没开跑的。")
            tasks[index] = item.model_copy(update={"status": "cancelled",
                                                   "updated_at": _stamp(now())})
            target = tasks[index]
            save_tasks(tasks)
            break
    if target is None:
        return Plan(status="invalid_input", task_id=task_id, message=f"没有任务 {task_id}。")
    return Plan(status="ok", task_id=task_id, day=target.day, fire_at=target.fire_at,
                message=f"已撤销 {task_id}。")


# --------------------------------------------------------------------------- 时钟


def _probe(url: str, timeout: float = 4.0) -> float | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": venue.CHROME_UA})
    started = time.time()
    try:
        with opener.open(request, timeout=timeout) as response:
            header = response.headers.get("Date")
    except urllib.error.HTTPError as error:
        header = error.headers.get("Date")
    except Exception:
        return None
    finished = time.time()
    if not header:
        return None
    try:
        stamp = email.utils.parsedate_to_datetime(header).timestamp()
    except (TypeError, ValueError):
        return None
    return stamp + (finished - started) / 2 - finished


def clock_offset() -> float:
    samples = [value for value in (_probe(url) for url in CLOCK_SOURCES)
               if value is not None and abs(value) < 30]
    if not samples:
        LOG.warning("外部时钟源都不可达，改用本机时钟")
        return 0.0
    offset = statistics.median(samples)
    LOG.info("外部时钟 %d 个样本，中位数偏差 %+.3f 秒", len(samples), offset)
    return offset


_post_lock = asyncio.Lock()
_last_post_at = 0.0


async def _pace_post(gap: float = POST_MIN_GAP) -> None:
    """按最小间隔排队发提交，避免「点击太频繁了」。

    首发用较小的 FIRST_GAP 错开（既不像连点、又尽量早），兜底与校准用 POST_MIN_GAP。
    """
    global _last_post_at
    async with _post_lock:
        left = gap - (time.time() - _last_post_at)
        if left > 0:
            await asyncio.sleep(left)
        _last_post_at = time.time()


async def _wait_for(target_ts: float, offset: float) -> None:
    while True:
        left = target_ts - (time.time() + offset)
        if left <= 0:
            return
        if left > 0.9:
            await asyncio.sleep(left - 0.85)
        elif left > 0.005:
            await asyncio.sleep(0.002)


# --------------------------------------------------------------------------- 抢场


@contextlib.contextmanager
def _profile(timeout: float = 120.0):
    """拿专用浏览器锁；MCP 那边正好在查询时排队等它，最多等 timeout 秒。"""
    deadline = time.time() + timeout
    entered = None
    while True:
        try:
            entered = browser.profile_lock()
            root = entered.__enter__()
            break
        except browser.ProfileBusy:
            if time.time() >= deadline:
                raise
            time.sleep(3)
    try:
        yield root
    finally:
        entered.__exit__(None, None, None)


def _pick(venues, name: str):
    words = [word for word in str(name).split() if word]
    matched = [item for item in venues if all(word in item.name for word in words)]
    exact = [item for item in matched if item.name == name]
    if len(exact) == 1:
        return exact[0]
    if len(matched) > 1:
        raise SourceError("invalid_input", "匹配多个场馆，请指定全名：" + "、".join(v.name for v in matched[:8]))
    return matched[0] if matched else None


def _lead_seconds(rtt: float) -> float:
    """按实测往返的一半反推发出时刻，让 POST 落在放号后 ARRIVE_MS 左右。"""
    lead = rtt / 2 - ARRIVE_MS / 1000
    return min(max(lead, MIN_LEAD_MS / 1000), MAX_LEAD_MS / 1000)


def network_rtt(samples: int = RTT_SAMPLES) -> float:
    """兜底用：urllib 打 HEAD。会新建 TLS 连接，比浏览器复用连接偏大。"""
    values = []
    for _ in range(max(1, samples)):
        started = time.time()
        value = _probe(venue.ORIGIN + "/", timeout=3.0)
        if value is not None:
            values.append(time.time() - started)
    if not values:
        return 0.35
    return statistics.median(values)


# 在页面里用同源 fetch 量往返：连接是浏览器已经建好的 keep-alive，
# 和真正提交 POST 走同一条路径，比新建 TLS 的 HEAD 更准。
RTT_SCRIPT = """async () => {
    const started = performance.now();
    try {
        const response = await fetch('/favicon.ico', {cache: 'no-store', credentials: 'include'});
        if (response.status === 429) return -429;
    } catch (error) {
        return -1;
    }
    return performance.now() - started;
}"""


async def browser_rtt(page, samples: int = RTT_SAMPLES) -> float:
    values = []
    for _ in range(max(1, samples)):
        try:
            value = await page.evaluate(RTT_SCRIPT)
        except Exception:
            value = -1
        if value == -429:
            raise venue.RateLimited()
        if isinstance(value, (int, float)) and value > 0:
            values.append(float(value) / 1000)
    if not values:
        return network_rtt(samples)
    return statistics.median(values)


def _target_slot(slots, times: list[str]):
    index = {(slot.starts_at.strftime("%H:%M"), slot.ends_at.strftime("%H:%M")): slot
             for slot in slots}
    for text in times:
        start, _, end = text.partition("-")
        slot = index.get((start, end))
        if slot is not None and slot.bookable:
            return text, slot
    return "", None


_batch_limit: ContextVar[asyncio.Event | None] = ContextVar("venue_batch_limit", default=None)


def _before_submit() -> None:
    signal = _batch_limit.get()
    if signal is not None and signal.is_set():
        raise venue.RateLimited()


def _mark_rate_limited() -> None:
    signal = _batch_limit.get()
    if signal is not None:
        signal.set()


async def _resolve_unknown(page, task: Task, target, slot_text: str) -> Task:
    """One read-only check; absence or ambiguity is never permission to retry."""
    try:
        _before_submit()  # No extra read if another task has already seen HTTP 429.
        async with asyncio.timeout(5):
            appointments = await venue.list_appointments(page, size=20)
        start, _, end = slot_text.partition("-")
        matches = [item for item in appointments
                   if start and end and item.venue == target.name
                   and item.status in {"已预约", "已签到"}
                   and any((p.date, p.starts_at, p.ends_at) == (task.day, start, end)
                           for p in item.periods)]
        if len(matches) == 1:
            return update_task(task.id, status="booked", booking=slot_text,
                               reason="预约记录有一条符合场馆、日期和时段的有效预约；未重新提交。") or task
    except venue.RateLimited:
        _mark_rate_limited()
    except Exception:
        LOG.warning("%s 无法核对预约记录", task.id)
    return update_task(task.id, status="unknown",
                       reason="无法确认提交结果，请查看预约记录；未重新提交。") or task


async def _fast_book(page, target_venue, day: str, slot, courts, phone: str):
    """预取载荷后直接提交，省掉 venue.book 里那次多余的日历 GET。

    载荷组装与 venue.book 完全一致，只是把 courts/slot 用预取快照传进来。
    """
    wanted = set(slot.free_courts)
    court_ids = [int(court.id) if court.id.isdigit() else court.id
                 for court in courts if court.name in wanted]
    if not court_ids:
        return "unavailable", "预取快照里没有空闲场地", ""
    payload = json.dumps([{
        "resource_ids": court_ids,
        "group_id": int(target_venue.id) if target_venue.id.isdigit() else target_venue.id,
        "period": [{"date": day,
                    "period_id": int(slot.id) if slot.id.isdigit() else slot.id}],
        "number": 1,
    }], ensure_ascii=False)
    contacts = json.dumps([{"name": "手机号", "value": phone, "verify": None, "type": "mobile"}],
                          ensure_ascii=False)
    _before_submit()
    try:
        raw = await venue.booking_response(page, {
            "data": payload, "data_colle": contacts, "collective": "0",
            "captcha": json.dumps({"token": "", "pointJson": ""}),
        })
    except venue.BookingUnknown:
        return "booking_unknown", "提交返回的不是数据，请到预约系统核对", ""
    if raw.get("e") == "OK":
        return "ok", "预约已提交。", ""
    message = str(raw.get("m") or "预约系统拒绝了这次提交。")
    if "登录" in message:
        return "login_required", message, ""
    if "禁用" in message:
        return "unavailable", message, ""
    if "未结束的预约" in message:
        return "rejected", message, ""
    return "rejected", message, ""


async def _attempt(page, target_venue, day: str, times: list[str], phone: str, dry: bool = False):
    _before_submit()
    _, slots = await venue.calendar(page, target_venue.id, day)
    index = {(slot.starts_at.strftime("%H:%M"), slot.ends_at.strftime("%H:%M")): slot
             for slot in slots}
    seen = []
    for text in times:
        start, _, end = text.partition("-")
        slot = index.get((start, end))
        if slot is None:
            seen.append(f"{text} 无此时段")
            continue
        if not slot.bookable:
            seen.append(f"{text} 满")
            continue
        if dry:
            return ("dry_ok",
                    f"{text} 有 {slot.free_count}/{slot.total} 片空位，dry-run 未提交", text)
        await _pace_post()
        result = await venue.book(page, target_venue, slot, day, phone, before_submit=_before_submit)
        return result.status, result.message, text
    return "full", "；".join(seen) or "目标时段都不在可约列表里", ""


class _Prepared:
    """一个任务预取好的首发载荷。"""

    def __init__(self, task: Task, target_venue, courts, slot, slot_text, fire_ts):
        self.task = task
        self.target_venue = target_venue
        self.courts = courts
        self.slot = slot
        self.slot_text = slot_text
        self.fire_ts = fire_ts


async def _prepare(page, task: Task, venues, calendars=None) -> _Prepared | None:
    """放号前把场地 ID、时段 ID 和日历快照一次取好。

    老师提前占掉的场地在快照里已经被排除，所以这里拿到的 court id 就是 07:00
    会放出来的那几片——payload 在放号前就是准的，不需要等开号后再读一次。
    """
    target_venue = _pick(venues, task.venue_name)
    if target_venue is None:
        update_task(task.id, status="failed", reason=f"找不到场馆「{task.venue_name}」")
        return None

    update_task(task.id, status="preparing", resolved_venue=target_venue.name, reason="预热完成，正在预取载荷")
    fetch_started = time.time()
    key = (target_venue.id, task.day)
    if calendars is not None and key in calendars:
        courts, slots = calendars[key]
    else:
        courts, slots = await venue.calendar(page, *key)
        if calendars is not None:
            calendars[key] = courts, slots
    fetch_rtt = time.time() - fetch_started
    slot_text, slot = _target_slot(slots, task.times)
    fire_ts = datetime.fromisoformat(task.fire_at).timestamp()
    LOG.info("%s 预取完成 日历rtt=%.3fs 时段=%s", task.id, fetch_rtt,
             slot_text or "（快照内无空位）")
    update_task(task.id, status="running",
                reason=f"已预取载荷（{slot_text or '无空位'}），等待放号")
    return _Prepared(task, target_venue, courts, slot, slot_text, fire_ts)


async def _run_prepared(page, prep: _Prepared, lead: float, lead_rtt: float,
                        offset: float, dry: bool = False) -> Task:
    task, target_venue = prep.task, prep.target_venue
    courts, slot, slot_text, fire_ts = prep.courts, prep.slot, prep.slot_text, prep.fire_ts

    # ---- 首发：单次 POST，落在放号后 ARRIVE_MS 左右
    if slot is not None:
        await _wait_for(fire_ts - lead, offset)
        sent = time.time() + offset
        if dry:
            return update_task(
                task.id, status="dry_ok", booking=slot_text,
                reason=(f"dry-run 命中：{slot_text}（网络 rtt {lead_rtt * 1000:.0f}ms，"
                        f"发出 {sent - fire_ts:+.3f}s，预计落地 "
                        f"{sent - fire_ts + lead_rtt / 2:+.3f}s）")) or task
        try:
            await _pace_post(FIRST_GAP)
            post_started = time.time()
            sent = time.time() + offset
            status, message, hit = await _fast_book(page, target_venue, task.day,
                                                    slot, courts, task.phone)
            post_rtt = time.time() - post_started
        except venue.RateLimited as error:
            _mark_rate_limited()
            return update_task(task.id, status="failed", reason=str(error)) or task
        except Exception as error:
            post_rtt = 0.0
            status, message, hit = "request_failed", f"{type(error).__name__}: {error}", slot_text
        landed = sent - fire_ts + lead_rtt / 2
        LOG.info("%s 首发 %+0.3fs 预计落地%+0.3fs post_rtt=%.3fs %-12s %s", task.id,
                 sent - fire_ts, landed, post_rtt, status, message)
        update_task(task.id, reason=f"首发 {sent - fire_ts:+.3f}s 落地≈{landed:+.3f}s：{status} {message}"[:200])
        if status == "booking_unknown":
            return await _resolve_unknown(page, task, target_venue, slot_text)
        if status == "ok":
            return update_task(task.id, status="booked", booking=hit or slot_text,
                               reason=f"预约成功：{hit or slot_text}。{message}") or task
        if status == "login_required":
            return update_task(task.id, status="failed",
                               reason=f"登录态失效，需要人工 login --venue。（{message}）") or task
        if status == "unavailable" and "禁用" in message:
            return update_task(task.id, status="failed",
                               reason=f"场馆预约被禁用：{message}") or task
        if status == "rejected" and "未结束的预约" in message:
            return update_task(task.id, status="failed",
                               reason=f"账号已有未结束的预约，未提交。（{message}）") or task
        # 其余（不可预约 / 被抢光 / 网络抖动）交给下面的轮询兜底
    else:
        await _wait_for(fire_ts, offset)

    # ---- 兜底轮询：刻意稀疏。实测连发 6 次就会被「点击太频繁了」限流，
    #      之后 60 多秒全是「前方拥挤请稍后再试」，反而把窗口浪费掉。
    deadline = fire_ts + SOLD_OUT_SECONDS
    same_error, last_error = 0, None
    number = 0
    extra_delay = 0.0

    for scheduled in RETRY_SCHEDULE:
        target_at = fire_ts + scheduled + extra_delay
        while (time.time() + offset) < target_at:
            left = target_at - (time.time() + offset)
            await asyncio.sleep(min(0.2, max(0.01, left)))
        if (time.time() + offset) >= deadline:
            break

        number += 1
        started = time.time() + offset
        try:
            status, message, hit = await _attempt(page, target_venue, task.day,
                                                  task.times, task.phone, dry)
        except venue.RateLimited as error:
            _mark_rate_limited()
            return update_task(task.id, status="failed", reason=str(error)) or task
        except SourceError as error:
            status, message, hit = getattr(error, "status", "request_failed"), str(error), ""
        except Exception as error:              # 浏览器偶发错误不该中断整场
            status, message, hit = "request_failed", f"{type(error).__name__}: {error}", ""

        LOG.info("%s #%03d %+7.3fs %-12s %s", task.id, number, started - fire_ts,
                 status, message)
        update_task(task.id, reason=f"第 {number} 次：{status} {message}"[:200])

        if status == "booking_unknown":
            return await _resolve_unknown(page, task, target_venue, hit)
        if status == "ok":
            return update_task(task.id, status="booked", booking=hit,
                               reason=f"预约成功：{hit}。{message}") or task
        if status == "dry_ok":
            return update_task(task.id, status="dry_ok", booking=hit,
                               reason=f"dry-run 命中：{message}") or task
        if status == "login_required":
            return update_task(task.id, status="failed",
                               reason=f"登录态失效，需要人工 login --venue。（{message}）") or task
        if status == "unavailable" and "禁用" in message:
            return update_task(task.id, status="failed",
                               reason=f"场馆预约被禁用：{message}") or task
        if status == "rejected" and "未结束的预约" in message:
            return update_task(task.id, status="failed",
                               reason=f"账号已有未结束的预约，未提交。（{message}）") or task

        # 被限流：额外退避，别把剩下的窗口全烧在 412 上
        if any(hint in message for hint in CONGESTION_HINTS):
            extra_delay += CONGESTION_BACKOFF
            LOG.warning("%s 触发限流，退避 %.0f 秒", task.id, CONGESTION_BACKOFF)

        if "不可预约" in message:
            span = SPAN_RE.search(message)
            if span:
                LOG.info("服务端放号窗口 %s ~ %s", span.group(1), span.group(2))
            if (time.time() + offset) < fire_ts - WINDOW_SECONDS:
                return update_task(task.id, status="failed",
                                   reason=f"还没到放号时刻：{message}") or task
            if (time.time() + offset) > fire_ts + 30:
                return update_task(task.id, status="failed",
                                   reason=f"放号时刻已过：{message}") or task

        if status == "request_failed":
            same_error = same_error + 1 if (status, message) == last_error else 1
            last_error = (status, message)
            if same_error >= STOP_AFTER_SAME_ERROR:
                break
        else:
            same_error = 0

    return update_task(task.id, status="failed",
                       reason=f"尝试 {number} 次未抢到（窗口 {SOLD_OUT_SECONDS} 秒），"
                              f"最后一次：{status} {message}") or task


async def execute(tasks: list[Task], dry: bool = False) -> None:
    # Both --due and --task are only suggestions until the store grants a claim.
    claimed = await asyncio.to_thread(claim_tasks, {task.id for task in tasks})
    if not claimed:
        return
    claimed.sort(key=lambda task: task.fire_at)
    token = _batch_limit.set(asyncio.Event())
    try:
        offset = clock_offset()
        with _profile() as root:
            await _execute(root, claimed, offset, dry)
    except SourceError as error:
        # Only this worker's claims may be failed. Terminal results are immutable.
        for task in claimed:
            update_task(task.id, status="failed", reason=f"浏览器不可用：{error}")
        raise
    finally:
        _batch_limit.reset(token)


async def _execute(root, tasks: list[Task], offset: float, dry: bool = False) -> None:
    if not (root / "chromium").exists():
        for task in tasks:
            update_task(task.id, status="failed",
                        reason="专用浏览器还没有登录态，先跑 login --venue。")
        return
    async with venue.lightweight(root) as page:
        if page is not None:
            try:
                started = time.monotonic()
                venues = await venue.list_venues(page)
                rtt = time.monotonic() - started
                # Preflight only. Never restart a batch after entering dispatch.
                calendars = {}
                for task in tasks:
                    selected = _pick(venues, task.venue_name)
                    if selected and (selected.id, task.day) not in calendars:
                        calendars[selected.id, task.day] = await venue.calendar(page, selected.id, task.day)
            except venue.RateLimited:
                raise
            except (SourceError, OSError, ValueError, browser.BrowserError):
                pass
            else:
                LOG.info("transport=http")
                return await _dispatch(page, tasks, venues, offset, dry, rtt, calendars)
    async with browser.browser(root, user_agent=venue.CHROME_UA,
                               extra_args=venue.WAF_ARGS) as context:
        page = await context.new_page()
        api = await venue.authenticated_api(context.request)
        if not api:
            await venue.ready(page, context, root)
            api = await venue.authenticated_api(context.request)
        await venue.remember_session(context, root)
        started = time.monotonic()
        venues = await venue.list_venues(api or page)
        rtt = time.monotonic() - started if api else await browser_rtt(page)
        LOG.info("transport=%s", "browser_http" if api else "browser")
        await _dispatch(api or page, tasks, venues, offset, dry, rtt)


async def _dispatch(page, tasks, venues, offset, dry, lead_rtt, calendars=None):
    calendars = {} if calendars is None else calendars
    LOG.info("场馆列表 %d 个", len(venues))
    # 1) 统一预取：所有任务在放号前把载荷一次备好
    preps = []
    for task in tasks:
        try:
            prep = await _prepare(page, task, venues, calendars)
        except venue.RateLimited:
            raise
        except Exception as error:
            LOG.exception("任务 %s 预取失败", task.id)
            update_task(task.id, status="failed", reason=f"预取失败：{error}")
            prep = None
        if prep is not None:
            preps.append(prep)
    if not preps:
        return
    # Use read-only timing. Never send real bookings for calibration.
    _before_submit()
    lead = min(_lead_seconds(lead_rtt), MAX_LEAD_MS / 1000)
    LOG.info("首发提前量 %.3fs，%d 个任务同时连发", lead, len(preps))
    # 排除已完成的任务
    finished = {item.id for item in load_tasks()
                if item.status in {"booked", "failed", "dry_ok", "cancelled", "unknown"}}
    preps = [prep for prep in preps if prep.task.id not in finished]
    if not preps:
        return
    # 3) 并发执行：各任务自己等自己的放号时刻，首发互不排队
    results = await asyncio.gather(
        *[_run_prepared(page, prep, lead, lead_rtt, offset, dry) for prep in preps],
        return_exceptions=True)
    for prep, result in zip(preps, results):
        if isinstance(result, BaseException):
            LOG.error("任务 %s 执行失败：%s", prep.task.id, result)
            update_task(prep.task.id, status="failed",
                        reason=f"{type(result).__name__}: {result}")


def due_tasks(lead: float = 900.0, late: float = 120.0) -> list[Task]:
    moment = time.time()
    picked = []
    for task in load_tasks():
        if task.status != "scheduled" or not task.fire_at:
            continue
        fire_ts = datetime.fromisoformat(task.fire_at).timestamp()
        if moment - late <= fire_ts <= moment + lead:
            picked.append(task)
    return sorted(picked, key=lambda item: item.fire_at)


# --------------------------------------------------------------------------- MCP 工具


def register(server, *, read_only: bool = False) -> None:
    """把预约任务工具挂到 MCP server 上。登记/查询/撤销都只改本地任务表，不发请求。

    只读模式下只挂 status：登记和撤销会改动任务表，跟 --read-only 的语义冲突。
    """
    read_hint = {"readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
    write_hint = {"readOnlyHint": False, "destructiveHint": False,
                  "idempotentHint": False, "openWorldHint": False}

    if not read_only:
        @server.tool(annotations=write_hint)
        async def fudan_venue_grab_schedule(day: str, venue_name: str, times: list[str],
                                            phone: str | None = None) -> Plan:
            """登记一个「早上 7 点自动抢场地」的任务并立刻返回，不会等到开抢。当用户明确给出场地和时段时直接登记。day 是场地使用日期：传 auto 表示抢最近一批（想在明天早上抢就传 auto）；也可传 YYYY-MM-DD。times 是候选时段，按顺序尝试，形如 ["19:00-20:00","18:00-19:00"]。"""
            return await asyncio.to_thread(schedule, day, venue_name, times, phone or "")

    @server.tool(annotations=read_hint)
    async def fudan_venue_grab_status(task_id: str | None = None) -> Overview:
        """查看已登记的预约任务：排队中／预热中／已抢到／失败原因。不传 task_id 时返回最近 10 条。"""
        await asyncio.to_thread(recover)
        result = await asyncio.to_thread(overview, task_id)
        for task in result.tasks:
            task.phone = ""
        return result

    if not read_only:
        @server.tool(annotations=write_hint)
        async def fudan_venue_grab_cancel(task_id: str) -> Plan:
            """撤销一个还没开跑（status=scheduled）的预约任务。当用户明确要求撤销并指定任务时直接执行。"""
            return await asyncio.to_thread(cancel, task_id)

    LOG.info("已挂载预约任务工具（read_only=%s）", read_only)


# --------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fdu_mcp.grab",
                                     description="体育场馆预约任务的执行端")
    parser.add_argument("--due", action="store_true", help="执行窗口内所有待跑任务")
    parser.add_argument("--task", help="只跑指定任务 id")
    parser.add_argument("--list", action="store_true", help="打印任务表")
    parser.add_argument("--dry", action="store_true", help="只预热并确认时段，不提交预约")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.list:
        for task in load_tasks():
            print(f"{task.id}  {task.status:<9} {task.fire_at}  {task.day}  "
                  f"{task.venue_name}  {'、'.join(task.times)}  {task.reason}")
        return 0

    recover()
    tasks = ([task for task in load_tasks() if task.id == args.task]
             if args.task else due_tasks())
    if not tasks:
        print("没有到点的预约任务。")
        return 0

    try:
        asyncio.run(execute(tasks, dry=args.dry))
    except SourceError as error:
        print(f"抢场进程无法启动：{error}")
        return 1

    for task in tasks:
        fresh = next((item for item in load_tasks() if item.id == task.id), task)
        print(f"{fresh.id} {fresh.status} {fresh.booking} {fresh.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
