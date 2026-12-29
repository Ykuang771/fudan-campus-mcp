"""A dated agenda combining school sources without hiding partial failures."""

import asyncio
import json
from contextlib import suppress
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, Field

from . import browser, course_index, elearning, http_session, live, parsers as p, published_exams, runtime, services
from .course_index import matches as matches_course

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
    # Keep the school flag across the login relay even when the end time is missing.
    finished: bool = Field(default=False, exclude_if=lambda value: not value)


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
                  source_url=item.source_url, course_code=item.course_code,
                  finished=item.finished)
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


async def _ddl_courses(context, operation, keyword):
    key = getattr(context, "course_key", None)
    cached = course_index.lookup(key)
    if cached and (not keyword or any(matches_course(keyword, c.title, c.course_code) for c in cached)):
        return cached
    courses = await elearning.read(context.request, operation)
    if key is not None:
        course_index.remember(key, courses.items if courses.status == "ok" else None)
    return courses.items or ()


def _stop_courses(error):
    return isinstance(error, elearning.RateLimited) or (
        isinstance(error, p.SourceError) and error.status == "login_required")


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
            courses = await _ddl_courses(context, operation, keyword)
        else:
            courses = (await elearning.in_browser(context, root, operation)).items or ()

    selected = [course for course in courses
                if not keyword or matches_course(keyword, course.title, course.course_code)]
    matched = len(selected)
    candidates = {}
    narrow = keyword and matched and end - start < timedelta(days=7)
    if saved_session and (matched >= 3 or narrow):
        checked = 0
        try:
            async with asyncio.timeout_at(min(deadline, loop.time() + CALENDAR_BUDGET)):
                size = elearning.CALENDAR_BATCH
                for offset in range(0, matched, size):
                    batch = [course.course_id for course in selected[offset:offset + size]]
                    candidates.update(await elearning.calendar_assignment_courses(
                        context.request, batch, start, end))
                    checked += len(batch)
        except FAILURES as error:
            if _stop_courses(error):
                raise
        # Never infer absence from an incomplete group, or re-read verified empty courses.
        selected = [course for i, course in enumerate(selected)
                    if i >= checked or course.course_id in candidates]

    # Keep the number of tasks independent of the number of courses.
    pending = iter(enumerate(selected))
    results = [None] * len(selected)
    stopped = None

    async def worker():
        nonlocal stopped
        for index, course in pending:
            if stopped or loop.time() >= deadline:
                break
            try:
                operation = live.ElearningQuery(source="elearning", operation="assignments", course_id=course.course_id)
                async with asyncio.timeout(8):
                    assignments = await elearning.deadline_items(
                        context.request, operation, candidates.get(course.course_id))
                entries = [
                    Entry(category="作业截止", title=item.title, source=ASSIGNMENTS,
                          course=course.title, course_code=course.course_code, date=item.due_at.date(),
                          due_at=item.due_at, source_url=item.url,
                          course_id=course.course_id, assignment_id=getattr(item, "id", None),
                          submission_status=item.submission_status)
                    for item in assignments if item.due_at and start <= item.due_at.date() <= end
                ]
                results[index] = entries, None
            except FAILURES as error:
                results[index] = [], report(f"{ASSIGNMENTS} · {course.title}", error=error)
                if _stop_courses(error):
                    if stopped is None or isinstance(error, elearning.RateLimited):
                        stopped = error
                    break

    if not selected:
        return [], [], matched
    tasks = [asyncio.create_task(worker()) for _ in range(min(4, len(selected)))]
    try:
        completed, _ = await asyncio.wait(tasks, timeout=max(0, deadline - loop.time()),
                                          return_when=asyncio.FIRST_EXCEPTION)
        for task in completed:
            task.result()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if stopped and not any(row and row[1] is None for row in results):
        raise stopped
    for i, row in enumerate(results):
        if row is None:
            results[i] = [], report(f"{ASSIGNMENTS} · {selected[i].title}", error=stopped or TimeoutError())
    return ([entry for entries, _ in results for entry in entries],
            [error for _, error in results if error is not None], matched)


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


def _as_beijing(moment):
    return moment.replace(tzinfo=p.TZ) if moment.tzinfo is None else moment.astimezone(p.TZ)


def _exam_finished(item, now):
    if item.finished:
        return True
    if item.ends_at is not None:
        return _as_beijing(item.ends_at) <= now
    exam_day = _as_beijing(item.starts_at).date() if item.starts_at is not None else item.date
    return exam_day < now.date()


def todo_view(result, *, overdue_before=None, now=None):
    items = [item if item.submission_status is not None else item.model_copy(update={"submission_status": "unknown"})
             for item in result.items if item.category == "作业截止"
             and item.submission_status not in ("submitted", "not_required")]
    if overdue_before is not None:
        items = [item for item in items if item.due_at is not None and item.due_at < overdue_before]
    else:
        current = _as_beijing(datetime.now(p.TZ) if now is None else now)
        items.extend(item for item in result.items
                     if item.category == "普通课程考试" and not _exam_finished(item, current))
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


def deadline_summary(result, now):
    """Summarize only the filtered entries returned to the caller."""
    upcoming = []
    overdue = unknown = 0
    for item in result.items:
        if item.category != "作业截止":
            continue
        if item.submission_status in (None, "unknown"):
            unknown += 1
        elif item.submission_status == "pending" and item.due_at:
            if item.due_at < now:
                overdue += 1
            else:
                upcoming.append(item.due_at)
    parts = []
    if overdue:
        parts.append(f"已过截止且未交 {overdue} 项")
    if upcoming:
        soon = sum(due <= now + timedelta(hours=24) for due in upcoming)
        if soon:
            parts.append(f"24 小时内截止且未交 {soon} 项")
        nearest = min(upcoming).astimezone(p.TZ)
        parts.append(f"下一项未交作业 {nearest:%m-%d %H:%M} 截止")
    if unknown:
        parts.append(f"{unknown} 项提交状态待核对")
    if not parts:
        return None
    prefix = "仅按已读到的结果，" if result.status == "partial" else "本次范围内，"
    return prefix + "，".join(parts) + "。"


async def assignment_source(context, root, start, end, *, saved_session=False, keyword=None):
    try:
        entries, failures, matched = await deadlines(
            context, root, start, end, saved_session=saved_session, keyword=keyword)
        summary = report(ASSIGNMENTS, entries=entries) if not failures else p.SourceReport(
            source=ASSIGNMENTS, status="request_failed", message=f"有 {len(failures)} 门课的作业未完整读取。")
        if keyword and not entries and not failures:
            summary.message = (f"匹配到 {matched} 门 eLearning 课程，所选日期内没有到期作业。" if matched else
                               "没有匹配的 eLearning 课程，请核对课程名称或代码。")
        return entries, [summary, *failures]
    except FAILURES as error:
        return [], [report(ASSIGNMENTS, error=error)]


async def saved_assignment_source(root, start, end, *, keyword=None):
    snapshot = root / elearning.SESSION_FILE
    try:
        original = snapshot.read_bytes()
        saved = json.loads(original)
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
            key = course_index.key(root, original)
            context = SimpleNamespace(request=request, course_key=key)
            entries, reports = await assignment_source(context, root, start, end, saved_session=True, keyword=keyword)
            if not snapshot.exists() or snapshot.read_bytes() != original:
                course_index.forget(key)
                if runtime.elearning_fast.get() is not None:
                    return [], [report(ASSIGNMENTS, error=p.SourceError(
                        "login_required", "eLearning 会话已更换，请重新查询。"))]
                return None
            if reports[0].status == "login_required":
                course_index.forget(key)
                return None
            if reports[0].status in {"ok", "empty"}:
                state = await request.storage_state()
                updated = elearning.canvas_cookies(state["cookies"])
                if updated and updated != cookies:
                    with suppress(OSError):
                        if runtime.elearning_fast.get() is None:
                            elearning.rotate_snapshot(snapshot, key, updated)
                        else:
                            elearning.rotate_if_unchanged(snapshot, original, key, updated)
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
        if context is None and (gate := runtime.elearning_fast.get()) is not None:
            async with runtime.wait_budget():
                await gate()
            with browser.profile_lock() as locked:
                found = await _recover_assignments(locked, start, end, request)
        elif context is None:
            found = await _recover_assignments(root, start, end, request)
        else:
            found = await assignment_source(context, root, start, end, **assignment_options(request))
    result = assemble(start, end, *found)
    if request.course_keyword and result.status == "empty" and result.sources:
        result.message = result.sources[0].message
    return result


async def _recover_assignments(root, start, end, request):
    """The caller already holds the profile lock. Never rerun successful academic reads."""
    try:
        async with browser.browser(root) as context:
            return await assignment_source(context, root, start, end, **assignment_options(request))
    except FAILURES as error:
        return [], [report(ASSIGNMENTS, error=error)]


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
        if assignments is None and not auth_required:
            if api_only:
                assignments = await _recover_assignments(root, start, end, request)
            else:
                assignments = await assignment_source(context, root, start, end, **assignment_options(request))
    if auth_required:
        # Let the shared portal path renew only the teaching-system session.
        return assemble(start, end, [], reports).model_copy(update={"status": "login_required"})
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
        if runtime.elearning_fast.get() is not None and (request.window == "overdue" or request.assignments_only):
            return await assignments_result(browser.state_dir(), request)
        with browser.profile_lock() as root:
            if request.window == "overdue" or request.assignments_only:
                return await assignments_result(root, request)
            start, end = interval(request.window, datetime.now(p.TZ).date())
            saved = asyncio.create_task(saved_assignment_source(root, start, end, **assignment_options(request)))

            async def read_agenda(context, state, operation, *, api_only=False):
                return await read(context, state, operation, api_only=api_only, saved=saved)

            try:
                return await services.read_with_jwgl_session(root, request, read_agenda)
            except FAILURES as error:
                # A portal failure must not invalidate a separately verified Canvas result.
                found = await saved
                if found is None:
                    found = [], [report(ASSIGNMENTS, error=p.SourceError(
                        "login_required", "未能通过已保存的 eLearning 会话读取作业，请单独查询 DDL。"))]
                entries, summaries = found
                reports = [report(source, error=error) for source in (p.COURSES, p.EXAMS)]
                return assemble(start, end, entries, [*reports, *summaries])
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
