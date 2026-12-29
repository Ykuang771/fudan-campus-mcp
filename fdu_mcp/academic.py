"""Read-only course catalog on the existing undergraduate teaching portal."""
import json
import re
from contextlib import suppress
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from pydantic import BaseModel
from .schema import SharedResult

from . import browser, live, parsers, public_cache, runtime, services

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
    lesson_id: str | None = None
    course_code: str | None = None
    teachers: list[str] | None = None
    credits: float | None = None
    program_credits: float | None = None


class Result(SharedResult):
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


def semester_result(default, entries, now):
    current, start = parsers.resolve_semester(default, entries, today=now.date())
    semesters = []
    for ident, entry in entries.items():
        monday = None
        with suppress(ValueError):
            monday = parsers.teaching_monday(entry.get("startDate"))
        semesters.append(Semester(id=ident, name=plain(entry.get("nameZh")) or plain(entry.get("name")), teaching_start=monday,
                                  current=ident == current, end_date=semester_boundary(entry)))
    semesters.sort(key=lambda item: item.teaching_start or date.min, reverse=True)
    week = week_result(now.date(), current, start, semester_boundary(entries[current]))
    return Result(status="ok", message="已读取学期列表。" + week.message, semesters=semesters,
                  semester_id=current, fetched_at=now, day=week.day, week=week.week,
                  week_start=week.week_start, week_end=week.week_end)


def teaching_week(html, day, wanted):
    return week_from_terms(*parsers.semester_entries(html), day, wanted)


def week_from_terms(default, entries, day, wanted):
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
    sid, start = parsers.resolve_semester(default, entries, wanted)
    end = semester_boundary(entries[sid])
    return week_result(day, sid, start, end)


def week_result(day, sid, start, end):
    if day < start or (end is not None and day > end):
        return Result(status="empty", day=day, semester_id=sid, message="所查日期不在该学期的教学周范围内。")
    week = (day - start).days // 7 + 1
    monday = start + timedelta(weeks=week - 1)
    message = "已按教务首个教学周计算。" if end is not None else "已按教务首个教学周计算，学校未提供学期结束日期。"
    return Result(status="ok", day=day, semester_id=sid, week=week, week_start=monday,
                  week_end=monday + timedelta(days=6), message=message, fetched_at=datetime.now(parsers.TZ))


def cached_week(root, scope, arguments):
    """Project a dated week without giving the source another lease."""
    raw = (arguments or {}).get("day")
    if not isinstance(raw, str) or arguments.get("semester_id") is not None:
        return None
    day = date.fromisoformat(raw)
    if day.isoformat() != raw:
        return None
    key = ("fudan_jw_semesters", "{}")
    hit = public_cache.exchange(root, key, ttl=public_cache.TTL[key[0]], scope=scope)
    if not hit:
        return None
    source = Result.model_validate(hit[1])
    now = datetime.now(parsers.TZ)
    stamp = source.fetched_at
    if (not stamp or not stamp.tzinfo or stamp.date() != now.date() or source.day != now.date()
            or not 0 <= (now - stamp).total_seconds() < public_cache.TTL["fudan_jw_teaching_week"]):
        return None
    terms = source.semesters or []
    if any(not t.teaching_start or t.teaching_start.weekday() != 0 or
           not t.id.isascii() or not t.id.isdigit() for t in terms):
        return None
    begun = [t for t in terms if t.teaching_start <= day]
    if not begun:
        return None
    latest = max(t.teaching_start for t in begun)
    matches = [t for t in begun if t.teaching_start == latest]
    if len(matches) != 1:
        return None
    term = matches[0]
    if not term.end_date or day > term.end_date:
        return None
    result = week_result(day, term.id, latest, term.end_date)
    result.fetched_at = stamp
    return result.model_dump_json(exclude_none=True), result.model_dump(mode="json", exclude_none=True)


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
        ident = str(activity.get("lessonId", ""))
        lesson_id = ident if NUMBER.fullmatch(ident) else None
        key = (title, code, lesson_id if not code else None)
        if key not in courses:
            courses[key] = SelectedCourse(title=title, lesson_code=code)
        item = courses[key]
        course_code = plain(activity.get("courseCode"))
        if ((lesson_id and item.lesson_id and lesson_id != item.lesson_id)
                or (course_code and item.course_code and course_code != item.course_code)):
            raise parsers.changed("同一教学班返回的课程代码或编号不一致。")
        item.lesson_id = lesson_id or item.lesson_id
        item.course_code = course_code or item.course_code
        if isinstance(activity.get("teachers"), list):
            for name in filter(None, map(plain, activity["teachers"])):
                if item.teachers is None:
                    item.teachers = []
                if name not in item.teachers:
                    item.teachers.append(name)
        if credits is not None:
            if item.credits is not None and item.credits != credits:
                raise parsers.changed("同一教学班返回了不一致的学分。")
            item.credits = credits
    return list(courses.values())


async def supplement_credits(context, base, table, courses):
    from . import student_record
    missing = [c for c in courses if c.credits is None]
    if not missing:
        return ""
    notice = ""
    wanted = [c for c in missing if c.course_code]
    if wanted:
        try:
            url = f"{base}{student_record.PROGRAM_PAGE}/new-info/{parsers.student_id(table)}"
            body = await browser.get_body(context, url, base + browser.TIMETABLE_PATH)
            matches = student_record.program_credits(body)
            for item in wanted:
                item.program_credits = matches.get((item.course_code, item.title))
        except parsers.SourceError as exc:
            notice = f"培养方案学分未取得（{exc.status}）。"
        except (browser.BrowserError, OSError, ValueError):
            notice = "培养方案学分查询失败或超时。"
    unresolved = sum(c.program_credits is None for c in missing)
    if unresolved < len(missing):
        notice += "program_credits 为当前培养方案参考值，不代表该学期已获学分。"
    if unresolved:
        notice += f"{unresolved} 门课程学分无法核实。"
    return notice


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
            message = "已读取课表中有排课的课程。"
            if request.include_credits:
                message += await supplement_credits(context, base, table, courses)
            return Result(status="ok" if courses else "empty", source=parsers.COURSES,
                          message=message, semester_id=sid,
                          selected_courses=courses, fetched_at=datetime.now(parsers.TZ))
        endpoint = base + SEARCH
        default_catalog = (request.operation == "lessons" and request.semester_id is None
                           and not runtime.refreshing.get())
        if request.operation != "syllabus" and not default_catalog:
            terms = await services.timetable_terms(context, page, base, root=root, seed=False)
        if request.operation == "week":
            day = date.fromisoformat(request.day) if request.day else datetime.now(parsers.TZ).date()
            return week_from_terms(*terms, day, request.semester_id)
        if request.operation == "semesters":
            return semester_result(*terms, datetime.now(parsers.TZ))
        if request.operation == "lessons":
            if default_catalog:
                table, sid, _ = await services.timetable_data(context, page, base, root=root)
            else:
                current, _ = parsers.resolve_semester(*terms)
                sid = current
                if request.semester_id:
                    sid, _ = parsers.resolve_semester(*terms, request.semester_id)
                course_url = base + browser.TIMETABLE_PATH
                raw = await browser.get_body(context, f"{course_url}/semester/{current}/print-data", course_url)
                table = parsers.student_table(raw)
            ident = parsers.student_id(table)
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
