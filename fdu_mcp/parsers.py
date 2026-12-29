import json
import re
from datetime import date as CalendarDate
from datetime import datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bs4 import BeautifulSoup, SoupStrainer
from pydantic import BaseModel, Field

try:
    TZ = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
COURSES = "复旦教务 · 个人课表"
EXAMS = "复旦教务 · 我的考试"
PERIOD_CLOCK_SOURCE = "https://jwc.fudan.edu.cn/_upload/article/files/05/6f/71ce85ec4ff09117c1a7a869de0e/e8936c95-a1c1-4aff-ad9a-500a2bd7f6a7.pdf#page=2"
PERIOD_CLOCKS = (
    ("08:00", "08:45"), ("08:55", "09:40"), ("09:55", "10:40"), ("10:50", "11:35"),
    ("11:45", "12:30"), ("13:30", "14:15"), ("14:25", "15:10"), ("15:25", "16:10"),
    ("16:20", "17:05"), ("17:15", "18:00"), ("18:30", "19:15"), ("19:25", "20:10"),
    ("20:20", "21:05"), ("21:15", "22:00"),
)
Status = Literal["ok", "empty", "unsupported", "login_required", "request_failed",
                 "structure_changed", "invalid_input"]


class SourceError(Exception):
    def __init__(self, status: Status, message: str):
        super().__init__(message)
        self.status = status


class Item(BaseModel):
    category: Literal["课程", "普通课程考试"]
    source: str
    title: str
    date: CalendarDate | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    location: str | None = None
    course_code: str | None = None
    finished: bool = Field(default=False, exclude=True)
    sitting: str | None = None
    exam_type: str | None = None
    week: int | None = None
    weekday: int | None = None
    periods: list[int] | None = None
    period_clock_source: str | None = None
    source_url: str | None = None


class SourceReport(BaseModel):
    source: str
    status: Status
    message: str
    fetched_at: datetime | None = None
    cached: bool | None = None


class Result(BaseModel):
    status: Status
    source: str
    message: str
    timezone: str = "Asia/Shanghai"
    fetched_at: datetime | None = None
    stale: bool | None = None
    items: list[Item] | None = None
    semester_id: str | None = None
    semester_start: CalendarDate | None = None
    week: int | None = None
    supplement: SourceReport | None = None


def changed(message: str) -> SourceError:
    return SourceError("structure_changed", message)


def text(node) -> str | None:
    if node is None:
        return None
    return " ".join(node.stripped_strings) or None


def semester_entries(html: str) -> tuple[str, dict]:
    selector = BeautifulSoup(html, "html.parser", parse_only=SoupStrainer(id="allSemesters"))
    option = selector.select_one("#allSemesters option")
    script = re.search(r'''\bvar\s+semesters\s*=\s*JSON\.parse\(\s*(['"])(.*?)\1\s*\)\s*;''', html, re.S)
    if option is None or not str(option.get("value", "")).isdigit() or not script:
        raise changed("课表页缺少学期选择或学期元数据。")
    try:
        escaped = script[2]
        if script[1] == "'":
            escaped = escaped.replace(r"\'", "'")
            escaped = re.sub(r'(?<!\\)"', r'\\"', escaped)
        semesters = json.loads(json.loads('"' + escaped + '"'))
        if not isinstance(semesters, list) or not semesters:
            raise ValueError
        by_id = {str(entry["id"]): entry for entry in semesters}
        if option["value"] not in by_id:
            raise ValueError
        return option["value"], by_id
    except (ValueError, TypeError, KeyError, OverflowError):
        raise changed("无法读取学期元数据。") from None


def semester(html: str, wanted: str | None = None, *, today: CalendarDate | None = None) -> tuple[str, CalendarDate]:
    default, by_id = semester_entries(html)
    return resolve_semester(default, by_id, wanted, today=today)


def resolve_semester(default, by_id, wanted=None, *, today=None):
    try:
        semester_id = wanted or default
        if wanted is None:
            current_day = today or datetime.now(TZ).date()
            begun = {}
            for sid, entry in by_id.items():
                try:
                    day = teaching_monday(entry.get("startDate"))
                except ValueError:
                    continue
                if day <= current_day:
                    begun[sid] = day
            if begun:
                semester_id = max(begun, key=begun.get)
        if semester_id not in by_id:
            raise SourceError("invalid_input", "学校课表页未列出该学期。")
        return semester_id, teaching_monday(by_id[semester_id].get("startDate"))
    except (ValueError, TypeError, KeyError, OverflowError):
        raise changed("无法读取学期开学日，或教务周次基准已变化。") from None


def teaching_monday(start_raw) -> CalendarDate:
    if not isinstance(start_raw, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ].*)?", start_raw):
        raise ValueError
    start = CalendarDate.fromisoformat(start_raw[:10])
    if start.isoweekday() != 7:
        raise ValueError
    return start + timedelta(days=1)


def student_table(payload: str) -> dict:
    try:
        data = json.loads(payload)
        tables = data["studentTableVms"]
        if not isinstance(tables, list) or len(tables) != 1 or not isinstance(tables[0], dict):
            raise ValueError
        return tables[0]
    except (ValueError, TypeError, KeyError):
        raise changed("print-data 缺少唯一的个人课表。") from None


def student_id(table: dict) -> int:
    value = table.get("id")
    if type(value) is not int or not 0 < value < 10**16:
        raise changed("个人课表缺少可用的教务内部 ID。")
    return value


def optional_string(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError
    return value.strip() or None


def classes(table: dict, monday: CalendarDate, week: int) -> list[Item]:
    try:
        activities = table["activities"]
        if not isinstance(activities, list):
            raise ValueError
        results = []
        for activity in activities:
            weekday = activity["weekday"]
            start, end = activity["startUnit"], activity["endUnit"]
            weeks = activity["weekIndexes"]
            if (type(weekday) is not int or not 1 <= weekday <= 7
                    or type(start) is not int or type(end) is not int or not 1 <= start <= end <= 30
                    or not isinstance(weeks, list)
                    or any(type(number) is not int or not 1 <= number <= 60 for number in weeks)):
                raise ValueError
            if week + (weekday == 7) not in weeks:
                continue
            name = optional_string(activity["courseName"])
            if not name:
                raise ValueError
            day = monday + timedelta(weeks=week - 1, days=weekday - 1)
            start_clock = datetime.combine(day, time.fromisoformat(PERIOD_CLOCKS[start - 1][0]), TZ) if start <= len(PERIOD_CLOCKS) else None
            end_clock = datetime.combine(day, time.fromisoformat(PERIOD_CLOCKS[end - 1][1]), TZ) if end <= len(PERIOD_CLOCKS) else None
            results.append(Item(
                category="课程", source=COURSES, title=name, date=day, week=week, weekday=weekday,
                periods=list(range(start, end + 1)), location=optional_string(activity.get("room")),
                course_code=optional_string(activity.get("lessonCode")),
                starts_at=start_clock, ends_at=end_clock,
                period_clock_source=PERIOD_CLOCK_SOURCE if start_clock else None,
            ))
        return sorted(results, key=lambda item: (item.date, item.periods, item.title))
    except (TypeError, ValueError, KeyError, OverflowError):
        raise changed("print-data 的活动、周次或节次字段无法识别。") from None


DATE = re.compile(r"(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?!\d)")
CLOCK = re.compile(r"(?<!\d)(\d{1,2})[:：](\d{2})(?!\d)")
PLACEHOLDERS = {"-", "--", "—", "暂无", "待定", "未安排", "无"}


def exam_times(value: str | None, extra: str | None = None) -> dict:
    value = " ".join(part for part in (value, extra) if part)
    dates = [CalendarDate(*map(int, match.groups())) for match in DATE.finditer(value)]
    clocks = [time(*map(int, match.groups())) for match in CLOCK.finditer(value)]
    if len(dates) > 2 or len(clocks) > 2:
        raise ValueError
    first_day = dates[0] if dates else None
    start = datetime.combine(first_day, clocks[0], TZ) if first_day and clocks else None
    end = datetime.combine(dates[-1], clocks[1], TZ) if first_day and len(clocks) == 2 else None
    if start and end and end < start:
        raise ValueError
    return {"date": first_day, "starts_at": start, "ends_at": end}


def location(value: str | None) -> str | None:
    return None if value in PLACEHOLDERS else value


def regular_exams(html: str, include_finished: bool = False) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.select("table.exam-table")
    if not tables or any(table.tbody is None for table in tables):
        raise changed("我的考试页缺少预期的考试表格。")
    results = []
    try:
        for table in tables:
            for row in table.select("tbody > tr"):
                finished = row.get("data-finished") == "true"
                if "tr-empty" in row.get("class", ()) or (finished and not include_finished):
                    continue
                cells = row.find_all("td", recursive=False)
                if len(cells) < 4:
                    raise ValueError
                modern = cells[1].select_one("div.time") is not None or (
                    cells[0].select_one("span.tag-span") is not None
                )
                time_cell = cells[1] if modern else cells[0]
                course_cell = cells[0] if modern else cells[1]
                info = course_cell.find("div")
                course = info.find_all("span") if info else []
                if not course or not (name := text(course[0])):
                    raise ValueError
                if modern:
                    place = cells[2].find("div")
                    place_parts = place.find_all("span", recursive=False)[:3] if place else []
                    room = " ".join(value for node in place_parts if (value := location(text(node)))) or None
                    exam_type = text(course_cell.select_one("span.tag-span"))
                else:
                    place_spans = time_cell.find_all("span")
                    room = location(text(place_spans[2])) if len(place_spans) > 2 else None
                    divisions = course_cell.find_all("div")
                    exam_type = text(divisions[1].find("span")) if len(divisions) > 1 else None
                category = text(course[2]) if len(course) > 2 else None
                results.append(Item(
                    category="普通课程考试", source=EXAMS, title=name, location=room, finished=finished,
                    course_code=text(course[1]) if len(course) > 1 else None,
                    sitting=category.strip("（）() ") if category else None,
                    exam_type=exam_type, **exam_times(text(time_cell.select_one("div.time"))),
                ))
    except ValueError:
        raise changed("我的考试页有无法识别的考试行。") from None
    return results
