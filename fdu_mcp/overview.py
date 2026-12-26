"""A dated agenda combining school sources without hiding partial failures."""

import asyncio
import json
import unicodedata
from contextlib import suppress
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel

from . import browser, elearning, http_session, live, parsers as p, published_exams, services

ASSIGNMENTS = "复旦 eLearning · 作业截止"
ASSIGNMENT_BUDGET = 18
CALENDAR_BUDGET = 2.5
OVERDUE_DAYS = 30
FAILURES = (p.SourceError, browser.BrowserError, OSError, ValueError, TimeoutError)


class Entry(BaseModel):
    category: Literal["课程", "普通课程考试", "作业截止"]
    title: str
    source: str
    date: date
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    due_at: datetime | None = None
    location: str | None = None
    course: str | None = None
    course_code: str | None = None
    source_url: str | None = None
    course_id: str | None = None
    assignment_id: str | None = None
    submission_status: elearning.SubmissionStatus | None = None


class Result(BaseModel):
    status: Literal["ok", "empty", "partial", "request_failed", "login_required"]
    start_date: date
    end_date: date
    timezone: str = "Asia/Shanghai"
    items: list[Entry]
    sources: list[p.SourceReport]
    view: Literal["agenda", "todo", "assignments"] = "agenda"
    counts: dict[str, int] | None = None
    course_keyword: str | None = None
    message: str | None = None


def report(source, *, entries=None, error=None):
    if isinstance(error, p.SourceError):
        return p.SourceReport(source=source, status=error.status, message=str(error))
    if error is not None:
        return p.SourceReport(source=source, status="request_failed", message="请求失败或超时。")
    return p.SourceReport(source=source, status="ok" if entries else "empty",
                          message="已读取。" if entries else "这段时间没有已公布的事项。",
                          fetched_at=datetime.now(p.TZ))


def entries_between(items, start, end):
    return [Entry(category=item.category, title=item.title, source=item.source, date=item.date,
                  starts_at=item.starts_at, ends_at=item.ends_at, location=item.location,
                  source_url=item.source_url, course_code=item.course_code)
            for item in items if item.date is not None and start <= item.date <= end]


def classes_between(table, monday, start, end):
    first_week = max(1, (start - monday).days // 7 + 1)
    last_week = (end - monday).days // 7 + 1
    return [item for week in range(first_week, last_week + 1)
            for item in entries_between(p.classes(table, monday, week), start, end)]


async def academics(context, root, start, end, *, api_only=False):
    items = []
    reports = []
    page = None
    try:
        try:
            async with asyncio.timeout(30):
                if not api_only:
                    page = await context.new_page()
                base = browser.configured_jwgl(browser.read_routes(root))
                table, _, monday = await services.timetable_data(context, page, base, root=root)
        except FAILURES as error:
            return items, [report(source, error=error) for source in (p.COURSES, p.EXAMS)], None
        try:
            classes = classes_between(table, monday, start, end)
            items.extend(classes)
            reports.append(report(p.COURSES, entries=classes))
        except FAILURES as error:
            reports.append(report(p.COURSES, error=error))
        try:
            async with asyncio.timeout(8):
                original = await services.personal_exams(context, base, table, include_finished=True)
            exams = entries_between(original, start, end)
            items.extend(exams)
            reports.append(report(p.EXAMS, entries=exams))
        except FAILURES as error:
            reports.append(report(p.EXAMS, error=error))
        else:
            return items, reports, (table, monday, original)
        return items, reports, None
    finally:
        if page is not None:
            with suppress(browser.BrowserError):
                await page.close()


def matches_course(keyword, *values):
    def normalize(text):
        return unicodedata.normalize("NFKC", text or "").casefold().strip()
    return any(normalize(keyword) in normalize(value) for value in values)


async def deadlines(context, root, start, end, *, saved_session=False, keyword=None):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ASSIGNMENT_BUDGET
    snapshot = root / elearning.SESSION_FILE
    if not saved_session and snapshot.exists() and not await context.cookies(elearning.ORIGIN):
        with suppress(ValueError, OSError, KeyError, TypeError, browser.BrowserError):
            saved = json.loads(snapshot.read_text(encoding="utf-8"))
            await context.add_cookies(elearning.canvas_cookies(saved["cookies"]))
    operation = live.ElearningQuery(source="elearning", operation="courses")
    async with asyncio.timeout_at(deadline):
        if saved_session:
            courses = await elearning.read(context.request, operation)
        else:
            courses = await elearning.in_browser(context, root, operation)

    selected = [course for course in courses.items or []
                if not keyword or matches_course(keyword, course.title, course.course_code)]
    if saved_session and len(selected) >= 3:
        try:
            async with asyncio.timeout_at(min(deadline, loop.time() + CALENDAR_BUDGET)):
                candidates = await elearning.calendar_assignment_courses(
                    context.request, [course.course_id for course in selected], start, end,
                )
            selected = [course for course in selected if course.course_id in candidates]
        except FAILURES:
            # The per-course Assignments API also works on sites without the calendar API.
            pass

    limit = asyncio.Semaphore(4)

    async def course_deadlines(course):
        async with limit:
            try:
                operation = live.ElearningQuery(source="elearning", operation="assignments", course_id=course.course_id)
                async with asyncio.timeout(8):
                    result = await elearning.read(context.request, operation)
                return [Entry(category="作业截止", title=item.title, source=ASSIGNMENTS,
                              course=course.title, course_code=course.course_code, date=item.due_at.date(),
                              due_at=item.due_at, source_url=item.url,
                              course_id=course.course_id, assignment_id=getattr(item, "id", None),
                              submission_status=item.submission_status)
                        for item in result.items or [] if item.due_at and start <= item.due_at.date() <= end], None
            except FAILURES as error:
                return [], report(f"{ASSIGNMENTS} · {course.title}", error=error)

    tasks = {asyncio.create_task(course_deadlines(course)): course for course in selected}
    if not tasks:
        return [], []
    try:
        completed, pending = await asyncio.wait(tasks, timeout=max(0, deadline - loop.time()))
        results = [task.result() for task in tasks if task in completed]
        results.extend(([], report(f"{ASSIGNMENTS} · {tasks[task].title}", error=TimeoutError()))
                       for task in tasks if task in pending)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return ([entry for entries, _ in results for entry in entries],
            [error for _, error in results if error is not None])


def interval(window, today):
    if window == "today":
        return today, today
    if window == "tomorrow":
        tomorrow = today + timedelta(days=1)
        return tomorrow, tomorrow
    if window == "next_7_days":
        return today, today + timedelta(days=6)
    if window == "overdue":
        return today - timedelta(days=OVERDUE_DAYS - 1), today
    monday = today - timedelta(days=today.weekday())
    if window == "next_week":
        monday += timedelta(days=7)
    return monday, monday + timedelta(days=6)


def assemble(start, end, items, reports):
    core = [row for row in reports if row.source in (p.COURSES, p.EXAMS, ASSIGNMENTS)]
    failed = [row for row in reports
              if row.status not in {"ok", "empty"} and (row.status != "unsupported" or row in core)]
    available = any(row.status in {"ok", "empty"} for row in core)
    if not items and not available:
        status = "login_required" if core and all(row.status == "login_required" for row in core) else "request_failed"
    elif failed:
        status = "partial"
    else:
        status = "ok" if items else "empty"
    items.sort(key=lambda item: (item.date, item.starts_at or item.due_at
                                 or datetime.combine(item.date, time.max, p.TZ), item.title))
    return Result(status=status, start_date=start, end_date=end, items=items, sources=reports)


def todo_view(result, *, overdue_before=None):
    items = [item if item.submission_status is not None else item.model_copy(update={"submission_status": "unknown"})
             for item in result.items if item.category == "作业截止"
             and item.submission_status not in ("submitted", "not_required")]
    if overdue_before is not None:
        items = [item for item in items if item.due_at is not None and item.due_at < overdue_before]
    else:
        items.extend(item for item in result.items if item.category == "普通课程考试")
    reports = [row for row in result.sources if row.source != p.COURSES]
    filtered = assemble(result.start_date, result.end_date, items, reports)
    filtered.view = "todo"
    if overdue_before is not None:
        filtered.message = f"查询最近 {OVERDUE_DAYS} 天（含今天）到期的作业，待核对项的提交状态由学校确认。"
    return filtered


def filter_course(result, keyword):
    if not keyword.strip():
        return result
    items = [item for item in result.items if matches_course(
        keyword, item.course or (item.title if item.category != "作业截止" else ""), item.course_code)]
    return result.model_copy(update={"items": items, "course_keyword": keyword.strip(),
                                     "status": "empty" if result.status == "ok" and not items else result.status})


async def assignment_source(context, root, start, end, *, saved_session=False, keyword=None):
    try:
        entries, failures = await deadlines(context, root, start, end, saved_session=saved_session, keyword=keyword)
        summary = report(ASSIGNMENTS, entries=entries) if not failures else p.SourceReport(
            source=ASSIGNMENTS, status="request_failed", message="部分课程的作业读取失败。")
        return entries, [summary, *failures]
    except FAILURES as error:
        return [], [report(ASSIGNMENTS, error=error)]


async def saved_assignment_source(root, start, end, *, keyword=None):
    snapshot = root / elearning.SESSION_FILE
    try:
        saved = json.loads(snapshot.read_text(encoding="utf-8"))
        cookies = elearning.canvas_cookies(saved["cookies"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not cookies:
        return None
    try:
        request = await http_session.new_context(
            storage_state={"cookies": cookies, "origins": []}, scope=("elearning", root),
        )
        try:
            context = SimpleNamespace(request=request)
            entries, reports = await assignment_source(context, root, start, end, saved_session=True, keyword=keyword)
            if reports[0].status == "login_required":
                return None
            if reports[0].status in {"ok", "empty"}:
                state = await request.storage_state()
                updated = elearning.canvas_cookies(state["cookies"])
                if updated and updated != cookies:
                    with suppress(OSError):
                        elearning.save_private_json(snapshot, {"cookies": updated, "origins": []})
            return entries, reports
        finally:
            await request.dispose()
    except (browser.BrowserError, OSError, ValueError):
        return None


async def public_source(args, root, start, end):
    extra, summary = await published_exams.supplement(*args, include_finished=True, root=root)
    return entries_between(extra, start, end), [summary]


def assignment_options(request):
    return {"keyword": request.course_keyword} if request.course_keyword else {}


async def assignments_result(root, request, context=None):
    start, end = interval(request.window, datetime.now(p.TZ).date())
    found = await saved_assignment_source(root, start, end, **assignment_options(request))
    if found is None:
        if context is None:
            async with browser.browser(root) as active:
                found = await assignment_source(active, root, start, end, **assignment_options(request))
        else:
            found = await assignment_source(context, root, start, end, **assignment_options(request))
    return assemble(start, end, *found)


async def read(context, root, request, *, api_only=False, saved=None):
    if request.window == "overdue" or request.assignments_only:
        return await assignments_result(root, request, context)
    start, end = interval(request.window, datetime.now(p.TZ).date())
    async with asyncio.TaskGroup() as tasks:
        saved_assignments = saved if saved is not None else tasks.create_task(saved_assignment_source(root, start, end, **assignment_options(request)))
        items, reports, exam_args = await academics(context, root, start, end, api_only=api_only)
        auth_required = api_only and any(row.status == "login_required" for row in reports)
        supplement = (
            tasks.create_task(public_source(exam_args, root, start, end))
            if exam_args is not None and not auth_required else None
        )
        assignments = await saved_assignments
        if assignments is None and not api_only:
            assignments = await assignment_source(context, root, start, end, **assignment_options(request))
    if auth_required:
        # Let the shared portal path renew only the teaching-system session.
        return assemble(start, end, [], reports).model_copy(update={"status": "login_required"})
    if assignments is None:
        raise services.BrowserNeeded()
    results = [assignments]
    if supplement is not None:
        results.append(supplement.result())
    for entries, summaries in results:
        items.extend(entries)
        reports.extend(summaries)
    return assemble(start, end, items, reports)


async def query(request):
    try:
        active = await live.relay(browser.state_dir(), request, Result)
        if active is not None:
            return active
        with browser.profile_lock() as root:
            if request.window == "overdue" or request.assignments_only:
                return await assignments_result(root, request)
            start, end = interval(request.window, datetime.now(p.TZ).date())
            saved = asyncio.create_task(saved_assignment_source(root, start, end, **assignment_options(request)))

            async def read_agenda(context, state, operation, *, api_only=False):
                return await read(context, state, operation, api_only=api_only, saved=saved)

            try:
                return await services.read_with_jwgl_session(root, request, read_agenda)
            finally:
                if not saved.done():
                    saved.cancel()
                with suppress(asyncio.CancelledError):
                    await saved
    except FAILURES as error:
        start, end = interval(request.window, datetime.now(p.TZ).date())
        sources = (ASSIGNMENTS,) if request.window == "overdue" or request.assignments_only else (p.COURSES, p.EXAMS, ASSIGNMENTS)
        return assemble(start, end, [], [report(source, error=error)
                                        for source in sources])
