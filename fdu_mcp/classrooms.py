import asyncio
import re
import unicodedata
from contextlib import suppress
from datetime import date, datetime, time
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from pydantic import BaseModel

from . import browser, campus_gateway, forum_vpn, live
from .parsers import SourceError, Status, TZ, changed

SOURCE = "复旦在线课表 · 教室排课"
SOURCE_URL = "http://10.64.130.6/"
ROOM_CELL = re.compile(r"r\d+\Z")
DATE = re.compile(r"<<\s*(\d{4}-\d{1,2}-\d{1,2})")
SLOT = re.compile(r"(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})")
UNKNOWN_MARKERS = {"?", "？", "未知", "待定", "—", "-", "/", "暂无"}
ALIASES = {
    "全部": "全部校区", "新闻学院": "新闻", "新闻学院教学楼": "新闻",
}
for campus in ("邯郸", "江湾", "张江", "枫林"):
    ALIASES[campus + "校区"] = campus
for digit, number in enumerate("二三四五六", start=2):
    for prefix in ("", "邯郸", "邯郸校区"):
        for label in (f"{number}教", f"{digit}教", f"第{number}教学楼", f"第{digit}教学楼"):
            ALIASES[prefix + label] = f"{number}教"
for wing in ("东", "西"):
    for prefix in ("", "邯郸", "邯郸校区"):
        for label in (f"光华{wing}", f"光华楼{wing}辅楼", f"光华{wing}辅楼"):
            ALIASES[prefix + label] = f"光华{wing}"
for prefix in ("邯郸", "邯郸校区"):
    ALIASES.update({prefix + label: name for label, name in (
        ("新闻", "新闻"), ("新闻学院", "新闻"), ("新闻学院教学楼", "新闻"), ("实验楼", "实验楼"),
    )})
for prefix in ("江湾", "江湾校区"):
    for letter in ("A", "B"):
        for label in (f"{letter}楼", f"{letter}教", f"{letter}教学楼", f"教学楼{letter}", f"J{letter}"):
            ALIASES[prefix + label] = f"J{letter}"
for prefix in ("枫林", "枫林校区"):
    for code in ("F1", "F2", "FKQ", "F护", "F报", "F继"):
        ALIASES[prefix + code] = code
BUILDING_ALIASES = {name.casefold(): target for name, target in ALIASES.items()}
CATALOG_FILE = "classroom-building-catalog.json"
CATALOG_TTL = 6 * 60 * 60


class Period(BaseModel):
    period: int
    start: time
    end: time


class Room(BaseModel):
    room: str
    capacity: int | None = None
    occupied_periods: list[int]
    unknown_periods: list[int]


class ClassroomResult(BaseModel):
    status: Status
    message: str
    source: str = SOURCE
    source_url: str = SOURCE_URL
    timezone: str = "Asia/Shanghai"
    day: date | None = None
    building: str | None = None
    fetched_at: datetime | None = None
    periods: list[Period] | None = None
    free_rooms: list[Room] | None = None
    occupied_rooms: list[Room] | None = None
    unknown_rooms: list[Room] | None = None
    available_buildings: list[str] | None = None


class BuildingOption(BaseModel):
    label: str
    code: str
    specific: bool = False

    def params(self):
        return {"b": self.code, "building": self.code} if self.specific else {"b": self.code}


class BuildingCatalog(BaseModel):
    fetched_at: float
    options: list[BuildingOption]


def norm(value):
    return unicodedata.normalize("NFKC", value).strip().casefold()


def building_option(option):
    value = option["value"]
    label = option.get_text(" ", strip=True)
    if not label or not value.startswith("?"):
        return None
    query = parse_qs(value[1:])
    if len(query.get("b", [])) != 1:
        return None
    code = query["b"][0]
    return BuildingOption(label=label, code=code, specific=query.get("building") == [code])


def building_catalog(soup):
    return [entry for option in soup.select("select option[value]") if (entry := building_option(option))]


def resolve_building(catalog, requested):
    options = {}
    codes = {}
    for entry in catalog:
        params = entry.params()
        options[norm(entry.label)] = (entry.label, params)
        for part in entry.code.split("Or"):
            codes.setdefault(norm(part), (part, {"b": part}))
        if entry.specific:
            codes[norm(entry.code)] = (entry.code, params)
    if not options:
        raise changed("在线课表缺少教学楼选项。")
    key = norm(requested)
    direct = options.get(key) or codes.get(key)
    alias = norm(BUILDING_ALIASES.get("".join(key.split()), key))
    return direct or options.get(alias) or codes.get(alias), [value[0] for value in options.values()]


def building_parameters(soup, requested):
    return resolve_building(building_catalog(soup), requested)


def cached_buildings(root):
    try:
        cache = BuildingCatalog.model_validate_json((root / CATALOG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    age = datetime.now(TZ).timestamp() - cache.fetched_at
    return cache.options if 0 <= age < CATALOG_TTL else []


def cache_buildings(root, options):
    with suppress(OSError):
        data = BuildingCatalog(fetched_at=datetime.now(TZ).timestamp(), options=options)
        forum_vpn.save_private_json(root / CATALOG_FILE, data.model_dump(mode="json"))


def schedule_periods(soup):
    headers = soup.select("td[id^=td0]")
    slots = {}
    for cell in headers:
        identifier = re.fullmatch(r"td0(\d{2})", cell["id"])
        clock = SLOT.search(cell.get_text(" ", strip=True))
        if identifier and clock:
            def parse(value):
                hours, minutes = map(int, value.split(":"))
                return time(hours, minutes)
            index = int(identifier[1])
            slots[index] = Period(period=index, start=parse(clock[1]), end=parse(clock[2]))
    if not slots or sorted(slots) != list(range(1, len(slots) + 1)):
        raise changed("在线课表缺少连续的节次表头。")
    return slots


def select_periods(slots, request):
    if request.start_period is not None:
        if request.start_time is not None or request.end_time is not None:
            raise SourceError("invalid_input", "请只选节次或起止时间。")
        end = request.end_period or request.start_period
        indices = range(request.start_period, end + 1)
        if request.start_period > end or any(index not in slots for index in indices):
            raise SourceError("invalid_input", "节次范围超出在线课表。")
        return [slots[index] for index in indices]
    if request.end_period is not None or request.start_time is None or request.end_time is None:
        raise SourceError("invalid_input", "请给出起始节次，或完整的起止时间。")
    start, end = time.fromisoformat(request.start_time), time.fromisoformat(request.end_time)
    first, last = slots[1], slots[len(slots)]
    if not first.start <= start < end <= last.end:
        raise SourceError("invalid_input", "时间段须落在当日在线课表的节次覆盖范围内。")
    periods = [slot for slot in slots.values() if slot.start < end and slot.end > start]
    if not periods:
        raise SourceError("invalid_input", "该时段没有覆盖任何教学节次。")
    return periods


def room_rows(soup, size, selected):
    results = {}
    for cell in soup.select("td[id]"):
        if not ROOM_CELL.fullmatch(cell["id"]):
            continue
        label = cell.select_one("a[href]")
        if label is None or not (name := label.get_text(" ", strip=True)):
            raise changed("在线课表的教室名称无法识别。")
        row = cell.parent.find_all(["td", "th"], recursive=False)
        if len(row) != size + 2 or row[0] is not cell or any(
            item.get("colspan", "1") != "1" or item.get("rowspan", "1") != "1" for item in row
        ):
            raise changed("在线课表的教室行与节次不匹配。")
        seats = row[1].get_text(" ", strip=True)
        occupied, unknown = [], []
        for slot in selected:
            value = row[slot.period + 1].get_text(" ", strip=True)
            if value in UNKNOWN_MARKERS or (not value and row[slot.period + 1].find(["img", "svg", "canvas"])):
                unknown.append(slot.period)
            elif value:
                occupied.append(slot.period)
        item = Room(room=name, capacity=int(seats) if seats.isascii() and seats.isdigit() else None,
                    occupied_periods=occupied, unknown_periods=unknown)
        previous = results.setdefault(norm(name), item)
        if previous != item:
            raise changed("在线课表为同一教室给出了冲突的排课记录。")
    return list(results.values())


def matching_rooms(rooms, requested, params):
    if requested is None:
        return rooms
    exact = [item for item in rooms if norm(item.room) == norm(requested)]
    if exact:
        return exact
    if norm(requested).isascii() and norm(requested).isdigit():
        suffix = re.compile(r"(?<![0-9])" + re.escape(norm(requested)) + r"\Z")
        prefixes = [norm(part) for part in params["b"].split("Or")]
        matching = [item for item in rooms if suffix.search(norm(item.room))
                    or any(norm(item.room) == prefix + norm(requested) for prefix in prefixes)]
        if len(matching) > 1:
            raise SourceError("invalid_input", "同一范围内有多个相同房号，请输入完整教室名称。")
        return matching
    return []


async def page(context, root, day, params):
    url = campus_gateway.TIMETABLE + "?" + urlencode({**params, "c": "", "p": "", "day": day.isoformat()})

    async def load():
        response = await campus_gateway.fetch(context, url)
        try:
            redirect = urljoin(url, response.headers.get("location", ""))
            if 300 <= response.status < 400 and browser.auth_url(redirect):
                raise SourceError("login_required", forum_vpn.MISSING_VPN)
            if response.status != 200:
                raise SourceError("request_failed", f"在线课表请求失败（HTTP {response.status}）。")
            html = await response.text()
            soup = BeautifulSoup(html, "html.parser")
            if not soup.title or soup.title.get_text(strip=True) != "在线课表":
                if browser.auth_html(html):
                    raise SourceError("login_required", forum_vpn.MISSING_VPN)
                raise changed("WebVPN 响应不是可识别的在线课表。")
            return soup
        finally:
            await response.dispose()

    soup = await forum_vpn.using_vpn(context, root, load)
    display_day = DATE.search(soup.get_text(" ", strip=True))
    if not display_day or tuple(map(int, display_day[1].split("-"))) != (day.year, day.month, day.day):
        raise changed("在线课表没有显示所请求的日期。")
    return soup


async def building_page(context, root, day, requested):
    cached = cached_buildings(root)
    if cached:
        match, _ = resolve_building(cached, requested)
        if match and any(entry.params() == match[1] for entry in cached):
            try:
                target = await page(context, root, day, match[1])
            except SourceError as error:
                if error.status != "structure_changed":
                    raise
            else:
                current = building_catalog(target)
                selected = [building_option(option) for option in target.select("select option[value][selected]")]
                if (current and resolve_building(current, requested)[0] == match
                        and any(entry and entry.params() == match[1] for entry in selected)):
                    cache_buildings(root, current)
                    return match, [], target

    catalog = await page(context, root, day, {"b": "HQ"})
    options = building_catalog(catalog)
    match, labels = resolve_building(options, requested)
    cache_buildings(root, options)
    if not match or match[1] == {"b": "HQ"}:
        return match, labels, catalog
    return match, labels, await page(context, root, day, match[1])


async def read_in_browser(context, root, request):
    try:
        day = date.fromisoformat(request.day)
        match, options, soup = await building_page(context, root, day, request.building)
        if not match:
            return ClassroomResult(status="unsupported", message="在线课表未列出这个教学楼，请使用站点的楼名或代码。",
                                   day=day, available_buildings=options)
        label, params = match
        slots = schedule_periods(soup)
        selected = select_periods(slots, request)
        rooms = matching_rooms(room_rows(soup, len(slots), selected), request.room, params)
        if not rooms:
            return ClassroomResult(status="unsupported", message="该日、楼栋范围内没有找到对应的教室排课记录。",
                                   day=day, building=label, periods=selected)
        free, occupied, unknown = [], [], []
        for room in rooms:
            group = occupied if room.occupied_periods else unknown if room.unknown_periods else free
            group.append(room)
        await forum_vpn.remember_vpn(context, root)
        return ClassroomResult(status="ok", message="空闲表示所选节次未显示排课。现场开放和临时占用以学校安排为准。",
                               day=day, building=label, periods=selected, fetched_at=datetime.now(TZ),
                               free_rooms=free, occupied_rooms=occupied, unknown_rooms=unknown)
    except SourceError as error:
        return ClassroomResult(status=error.status, message=str(error))
    except ValueError:
        return ClassroomResult(status="invalid_input", message="日期或时间无效。")
    except (browser.BrowserError, OSError, TimeoutError):
        return ClassroomResult(status="request_failed", message="在线课表连接失败或超时。")


async def query(request):
    try:
        date.fromisoformat(request.day)
    except ValueError:
        return ClassroomResult(status="invalid_input", message="日期不存在，请使用 YYYY-MM-DD。")
    if request.start_period is not None:
        if request.start_time or request.end_time or (request.end_period or request.start_period) < request.start_period:
            return ClassroomResult(status="invalid_input", message="节次范围无效，不能同时传时间。")
    elif request.end_period or not request.start_time or not request.end_time or request.start_time >= request.end_time:
        return ClassroomResult(status="invalid_input", message="请提供起始节次或完整、递增的起止时间。")
    try:
        async with asyncio.timeout(78):
            for attempt in range(6):
                active = await live.relay(browser.state_dir(), request, ClassroomResult)
                if active is not None:
                    return active
                try:
                    return await forum_vpn.read_with_session(
                        lambda context, root: read_in_browser(context, root, request),
                    )
                except browser.ProfileBusy:
                    if attempt == 5:
                        raise
                    await asyncio.sleep(2)
    except SourceError as error:
        return ClassroomResult(status=error.status, message=str(error))
    except (browser.BrowserError, OSError, TimeoutError, ValueError):
        return ClassroomResult(status="request_failed", message="在线课表连接失败或超时。")
