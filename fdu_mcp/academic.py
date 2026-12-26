"""Read-only course catalog on the existing undergraduate teaching portal."""
import json
import re
from contextlib import suppress
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from pydantic import BaseModel

from . import browser, live, parsers, services

SEARCH = "/student/for-std/lesson-search"
NUMBER = re.compile(r"[1-9][0-9]{0,17}\Z")
LITERAL_TOKEN = re.compile(r"""\s*('(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|[{}\[\]:,]|
    [$A-Za-z_][$\w]*|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)""", re.S | re.X)


class Semester(BaseModel):
    id: str
    name: str | None
    teaching_start: date | None
    current: bool
    end_date: date | None = None


class Lesson(BaseModel):
    id: str
    title: str
    code: str | None
    department: str | None
    credits: int | float | None
    teachers: list[str]
    schedule: str | None
    course_code: str | None = None
    limit_count: int | None = None
    selected_count: int | None = None
    exam_mode: str | None = None
    language: str | None = None
    course_type: str | None = None


class Section(BaseModel):
    title: str | None
    text: str


class Assessment(BaseModel):
    item: str | None
    percent: int | float | None
    standard: str | None


class SelectedCourse(BaseModel):
    title: str
    lesson_code: str | None = None
    credits: float | None = None


class Result(BaseModel):
    status: parsers.Status
    message: str
    source: str = "复旦教务 · 本科开课与教学大纲"
    fetched_at: datetime | None = None
    semesters: list[Semester] | None = None
    semester_id: str | None = None
    lessons: list[Lesson] | None = None
    page: int | None = None
    total_pages: int | None = None
    total: int | None = None
    lesson_id: str | None = None
    syllabus_url: str | None = None
    sections: list[Section] | None = None
    assessments: list[Assessment] | None = None
    text: str | None = None
    selected_courses: list[SelectedCourse] | None = None
    day: date | None = None
    week: int | None = None
    week_start: date | None = None
    week_end: date | None = None


def plain(value):
    return " ".join(value.split()) or None if isinstance(value, str) else None


def named(value):
    return plain(value.get("nameZh")) if isinstance(value, dict) else None


def numeric(value):
    return value if type(value) in (int, float) else None


def count(value):
    return value if type(value) is int and value >= 0 else None


def semester_boundary(entry):
    value = entry.get("endDate")
    if isinstance(value, str):
        with suppress(ValueError):
            return date.fromisoformat(value[:10])
    return None


def teaching_week(html, day, wanted):
    _, entries = parsers.semester_entries(html)
    if wanted is None:
        eligible = []
        for sid, entry in entries.items():
            with suppress(ValueError):
                start = parsers.teaching_monday(entry.get("startDate"))
                if start <= day:
                    eligible.append((start, sid))
        if not eligible:
            return Result(status="empty", day=day, message="日期早于已知学期的首个教学周。")
        _, wanted = max(eligible)
    sid, start = parsers.semester(html, wanted)
    end = semester_boundary(entries[sid])
    if day < start or (end is not None and day > end):
        return Result(status="empty", day=day, semester_id=sid, message="所查日期不在该学期的教学周范围内。")
    week = (day - start).days // 7 + 1
    monday = start + timedelta(weeks=week - 1)
    message = "已按教务首个教学周计算。" if end is not None else "已按教务首个教学周计算，学校未提供学期结束日期。"
    return Result(status="ok", day=day, semester_id=sid, week=week, week_start=monday,
                  week_end=monday + timedelta(days=6), message=message, fetched_at=datetime.now(parsers.TZ))


def selected_courses(table):
    activities = table.get("activities")
    if not isinstance(activities, list):
        raise parsers.changed("个人课表缺少课程活动。")
    courses = {}
    for activity in activities:
        if not isinstance(activity, dict) or not (title := plain(activity.get("courseName"))):
            raise parsers.changed("个人课表缺少课程名称。")
        code = plain(activity.get("lessonCode"))
        credits = activity.get("credits")
        if isinstance(credits, str) and re.fullmatch(r"\d+(?:\.\d+)?", credits.strip()):
            credits = float(credits)
        credits = numeric(credits)
        item = courses.setdefault((title, code), SelectedCourse(title=title, lesson_code=code))
        if credits is not None:
            if item.credits is not None and item.credits != credits:
                raise parsers.changed("同一教学班返回了不一致的学分。")
            item.credits = credits
    return list(courses.values())


def parse_catalog(body):
    try:
        payload = json.loads(body)
        rows, paging = payload["data"], payload["_page_"]
        if not isinstance(rows, list) or not isinstance(paging, dict):
            raise ValueError
        lessons = []
        for row in rows:
            ident = str(row.get("id", ""))
            course = row.get("course") or {}
            title = named(course) or named(row)
            if not NUMBER.fullmatch(ident) or not title:
                raise ValueError
            schedule = (row.get("scheduleText") or {}).get("dateTimePlacePersonText") or {}
            teachers = list(dict.fromkeys(
                name for teacher in (row.get("teacherAssignmentList") or [])
                if (name := named(teacher.get("person")))
            ))
            lessons.append(Lesson(
                id=ident, title=title, code=plain(row.get("code")),
                department=named(row.get("openDepartment")), credits=numeric(course.get("credits")),
                teachers=teachers, schedule=plain(schedule.get("textZh")),
                course_code=plain(course.get("code")), limit_count=count(row.get("limitCount")),
                selected_count=count(row.get("stdCount")), exam_mode=named(row.get("examMode")),
                language=named(row.get("teachLang")), course_type=named(row.get("courseType")),
            ))
        values = [int(paging[key]) for key in ("currentPage", "totalPages", "totalRows")]
        return lessons, values
    except (ValueError, KeyError, TypeError, AttributeError):
        raise parsers.changed("教务开课搜索未返回预期的分页数据。") from None


def literal(html, name):
    match = re.search(rf"\b(?:let|var|const)\s+{name}\s*=\s*", html)
    if match:
        with suppress(ValueError):
            return json.JSONDecoder().raw_decode(html, match.end())[0]
        with suppress(ValueError, SyntaxError, OverflowError):
            return javascript_literal(html, match.end())
    return None


def javascript_literal(source, start):
    if source[start:start + 1] not in ("{", "["):
        raise ValueError
    depth = 0
    tokens = []
    index = start
    # The school embeds JavaScript literals. Only tokenize data, never evaluate expressions.
    while index < len(source):
        match = LITERAL_TOKEN.match(source, index)
        if not match:
            raise ValueError
        value = match[1]
        index = match.end()
        if value[0] in ("'", '"'):
            def escape(token):
                sequence = token[0]
                if sequence == '"':
                    return r'\"'
                if sequence.startswith(r"\x"):
                    return r"\u00" + sequence[2:]
                if sequence == r"\v":
                    return r"\u000b"
                return sequence if sequence[1] in '"\\/bfnrtu' else sequence[1]
            value = '"' + re.sub(r'\\x[0-9a-fA-F]{2}|\\.|"', escape, value[1:-1], flags=re.S) + '"'
        elif value[0].isalpha() or value[0] in ("$", "_"):
            if source[index:].lstrip().startswith(":"):
                value = json.dumps(value)
            elif value == "undefined":
                value = "null"
            elif value not in {"true", "false", "null"}:
                raise ValueError
        elif value in ("{", "["):
            depth += 1
        elif value in ("}", "]"):
            depth -= 1
            if tokens and tokens[-1] == ",":
                tokens.pop()
        tokens.append(value)
        if depth == 0:
            return json.loads("".join(tokens))
    raise ValueError


def html_text(html):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("script, style, noscript, head, nav, header, footer"):
        tag.decompose()
    return " ".join(soup.stripped_strings)


def syllabus_fields(model, criteria):
    if not isinstance(model, dict):
        return [], []
    doc = model.get("structuredDocument") or {}
    paragraphs = (doc.get("paragraphs") or []) if isinstance(doc, dict) else []
    sections = []
    for row in paragraphs:
        if isinstance(row, dict):
            content = row.get("contentZh") or row.get("contentEn")
            if isinstance(content, str) and (body := html_text(content)):
                sections.append(Section(title=plain(row.get("titleZh") or row.get("titleEn")), text=body[:6000]))
    criteria = criteria or model.get("examGradeList") or []
    assessments = [Assessment(item=plain(row.get("criteria")), percent=numeric(row.get("percentage")),
                              standard=plain(row.get("standard")))
                   for row in criteria if isinstance(row, dict)] if isinstance(criteria, list) else []
    return sections, assessments


def syllabus_data(html):
    return syllabus_fields(literal(html, "model"), literal(html, "examGradeList"))


async def syllabus_render(page, url):
    await browser.navigate(page, url)
    await page.wait_for_load_state("domcontentloaded", timeout=9000)
    payload = await page.evaluate("""() => ({
        paragraphs: typeof model === 'object' && model?.structuredDocument?.paragraphs,
        criteria: typeof examGradeList === 'object' ? examGradeList : null
    })""")
    sections, assessments = syllabus_fields(
        {"structuredDocument": {"paragraphs": payload.get("paragraphs")}}, payload.get("criteria"),
    )
    return sections, assessments, html_text(await page.content())


async def read(context, root, request, *, api_only=False):
    page = None
    try:
        if not api_only:
            page = await context.new_page()
        base = browser.configured_jwgl(browser.read_routes(root))
        if request.operation == "selected":
            table, sid, _ = await services.timetable_data(context, page, base, request.semester_id, root=root)
            courses = selected_courses(table)
            return Result(status="ok" if courses else "empty", source=parsers.COURSES,
                          message="已读取课表中有排课的课程。", semester_id=sid,
                          selected_courses=courses, fetched_at=datetime.now(parsers.TZ))
        endpoint = base + SEARCH
        if request.operation != "syllabus":
            html = await services.timetable_page(context, page, base, root=root)
        if request.operation == "week":
            return teaching_week(html, date.fromisoformat(request.day) if request.day else datetime.now(parsers.TZ).date(),
                                 request.semester_id)
        if request.operation == "semesters":
            current, _ = parsers.semester(html)
            _, entries = parsers.semester_entries(html)
            semesters = []
            for ident, entry in entries.items():
                monday = None
                with suppress(ValueError):
                    monday = parsers.teaching_monday(entry.get("startDate"))
                semesters.append(Semester(id=ident, name=plain(entry.get("name")), teaching_start=monday,
                                          current=ident == current, end_date=semester_boundary(entry)))
            semesters.sort(key=lambda item: item.teaching_start or date.min, reverse=True)
            return Result(status="ok", message="已读取学期列表。", semesters=semesters,
                          semester_id=current, fetched_at=datetime.now(parsers.TZ))
        if request.operation == "lessons":
            sid, _ = parsers.semester(html, request.semester_id)
            current, _ = parsers.semester(html)
            course_url = base + browser.TIMETABLE_PATH
            raw = await browser.get_body(context, f"{course_url}/semester/{current}/print-data", course_url)
            ident = parsers.student_id(parsers.student_table(raw))
            query = urlencode({"queryPage__": f"{request.page},{request.size}", "courseNameZhLike": request.keyword})
            body = await browser.get_body(context, f"{endpoint}/semester/{sid}/search/{ident}?{query}", endpoint, xhr=True)
            lessons, (index, pages, total) = parse_catalog(body)
            return Result(status="ok" if lessons else "empty", message="已读取开课查询。",
                          lessons=lessons, semester_id=sid, page=index, total_pages=pages, total=total,
                          fetched_at=datetime.now(parsers.TZ))
        url = f"{endpoint}/teachingSyllabusInfo/{request.lesson_id}"
        body = await browser.get_body(context, url, endpoint)
        sections, assessments = syllabus_data(body)
        fallback = None
        if not sections and not assessments:
            if page is None:
                raise services.BrowserNeeded()
            sections, assessments, rendered = await syllabus_render(page, url)
            if not sections and not assessments:
                markers = ("课程内容", "教学内容", "课程目标", "考核方式", "评分标准", "Course Content",
                           "Learning Outcomes", "Assessment", "Grading")
                if len(rendered) >= 120 and any(marker in rendered for marker in markers):
                    fallback = rendered
            if not sections and not assessments and fallback is None:
                raise parsers.SourceError("unsupported", "此教学班暂无可识别的教学大纲。")
        return Result(status="ok", message="已读取教学大纲。", lesson_id=request.lesson_id,
                      syllabus_url=url, sections=sections, assessments=assessments,
                      text=fallback[:12000] if fallback else None, fetched_at=datetime.now(parsers.TZ))
    except parsers.SourceError as error:
        return Result(status=error.status, message=str(error))
    except (browser.BrowserError, OSError, ValueError, TimeoutError):
        return Result(status="request_failed", message="教务查询连接失败或超时。")
    finally:
        if page is not None:
            with suppress(browser.BrowserError):
                await page.close()


async def query(request):
    try:
        if request.day is not None:
            try:
                date.fromisoformat(request.day)
            except ValueError:
                return Result(status="invalid_input", message="请提供有效的日期。")
        active = await live.relay(browser.state_dir(), request, Result)
        if active is not None:
            return active
        with browser.profile_lock() as root:
            return await services.read_with_jwgl_session(root, request, read)
    except parsers.SourceError as error:
        return Result(status=error.status, message=str(error))
    except (browser.BrowserError, OSError, ValueError, TimeoutError):
        return Result(status="request_failed", message="教务查询连接失败或超时。")
