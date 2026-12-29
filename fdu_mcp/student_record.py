"""Read-only grades, GPA, and curriculum completion from Fudan's undergraduate portal."""
import asyncio
import json
import re
from contextlib import suppress
from datetime import date, datetime
from typing import Literal
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

from . import browser, live, parsers as p, services

GRADE_SHEET = "/student/for-std/grade/sheet/info/{student_id}"
GPA_INDEX = "/student/for-std/grade/my-gpa/search-index/{student_id}"
GPA_SEARCH = "/student/for-std/grade/my-gpa/search"
PROGRAM_PAGE = "/student/for-std/program-completion-preview"
NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAJOR_ID_RE = re.compile(r"\b(?:var|let|const)\s+majorId\s*=\s*['\"]?(\d+)['\"]?")


class CourseGrade(BaseModel):
    course: str
    code: str | None = None
    credits: float | None = None
    grade: str
    gp: float | None = None
    course_type: str | None = None
    semester: str | None = None
    passed: bool | None = Field(default=None, exclude=True)


class SemesterGrades(BaseModel):
    semester_id: str
    semester_name: str
    gpa: float | None = None
    credits: float = 0.0
    courses: list[CourseGrade]


class TermSummary(BaseModel):
    semester_id: str
    semester_name: str
    course_count: int
    credits: float
    gpa: float | None = None
    gpa_credits: float
    passed_credits: float | None = None


class GpaTermRange(BaseModel):
    semester: str
    start_date: str | None = None
    end_date: str | None = None


class GpaRank(BaseModel):
    period: str | None = None
    gpa: float | None = None
    credits: float | None = None
    ranking: int | None = None
    total: int | None = None
    major_ranking: int | None = None
    major_total: int | None = None
    major: str | None = None
    department: str | None = None
    grade: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    available_terms: list[GpaTermRange] | None = None


class GradesResult(BaseModel):
    status: p.Status
    message: str
    source: str = "复旦教务 · 个人成绩与 GPA"
    fetched_at: datetime | None = None
    semester_id: str | None = None
    weighted_gpa: float | None = None
    total_credits: float | None = None
    semesters: list[SemesterGrades] | None = None
    summary: list[TermSummary] | None = None
    official_gpa: GpaRank | None = None
    rank_comparison: list[GpaRank] | None = None


class CurriculumModule(BaseModel):
    name: str
    required_credits: float | None = None
    earned_credits: float | None = None
    taking_credits: float | None = None
    remaining_credits: float | None = None


class OngoingCourse(BaseModel):
    code: str
    title: str
    credits: float | None = None


class CurriculumResult(BaseModel):
    status: p.Status
    message: str
    source: str = "复旦教务 · 培养方案完成情况"
    fetched_at: datetime | None = None
    modules: list[CurriculumModule] | None = None
    ongoing: list[OngoingCourse] | None = None
    text: str | None = None


def _num(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned and NUMBER_RE.fullmatch(cleaned):
            return float(cleaned)
    return None


def _text(value) -> str | None:
    if isinstance(value, str):
        cleaned = " ".join(value.split())
        return cleaned or None
    return None


def weighted_gpa(courses: list[CourseGrade]) -> tuple[float | None, float]:
    total_credits = round(sum(c.credits for c in courses if c.credits is not None), 2)
    counted = [c for c in courses if c.gp is not None and c.credits is not None and c.credits > 0]
    counted_credits = sum(c.credits for c in counted if c.credits is not None)
    if not counted_credits:
        return None, total_credits
    gpa = round(sum((c.gp or 0.0) * (c.credits or 0.0) for c in counted) / counted_credits, 3)
    return gpa, total_credits


def parse_grade_sheet(body: str, semester_names: dict[str, str], *,
                      course_keyword: str | None = None) -> list[SemesterGrades]:
    try:
        data = json.loads(body)
    except ValueError:
        raise p.changed("教务系统返回的成绩格式无法解析。") from None
    if not isinstance(data, dict) or not isinstance(data.get("semesterId2studentGrades"), dict):
        raise p.changed("教务系统成绩响应缺少 semesterId2studentGrades 字段。")

    # The sheet can include terms older than those in the timetable selector.
    names = dict(semester_names)
    if isinstance(data.get("semesters"), list):
        for entry in data["semesters"]:
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("id", ""))
            label = _text(entry.get("nameZh")) or _text(entry.get("name"))
            if sid.isascii() and sid.isdigit() and label:
                names[sid] = label
    keyword = "".join(course_keyword.split()).casefold() if course_keyword else ""
    semesters: list[SemesterGrades] = []
    for sid, rows in data["semesterId2studentGrades"].items():
        sid_str = str(sid)
        sem_name = names.get(sid_str) or f"学期 {sid_str}"
        courses: list[CourseGrade] = []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict) or ("published" in row and row["published"] is not True):
                    continue
                course = _text(row.get("courseName")) or _text(row.get("courseNameEn"))
                if not course:
                    continue
                if keyword and not any(keyword in "".join(val.split()).casefold() for val in (
                    course, _text(row.get("courseNameEn")), _text(row.get("courseCode")),
                    _text(row.get("lessonCode"))) if val):
                    continue
                raw_grade = row.get("gaGrade")
                grade = _text(str(raw_grade)) if raw_grade is not None else None
                code = _text(row.get("lessonCode")) or _text(row.get("courseCode"))
                credits = _num(row.get("credits"))
                if credits is None:
                    credits = _num(row.get("credit"))
                gp = _num(row.get("gp"))
                ctype = _text(row.get("courseModuleTypeName")) or _text(row.get("courseType"))
                courses.append(CourseGrade(
                    course=course, code=code, credits=credits, grade=grade or "未出",
                    gp=gp, course_type=ctype, semester=sem_name,
                    passed=row.get("passed") if type(row.get("passed")) is bool else None,
                ))
        if courses:
            sem_gpa, sem_credits = weighted_gpa(courses)
            semesters.append(SemesterGrades(
                semester_id=sid_str, semester_name=sem_name, gpa=sem_gpa,
                credits=sem_credits, courses=courses,
            ))
    semesters.sort(key=lambda item: int(item.semester_id) if item.semester_id.isdigit() else 0, reverse=True)
    return semesters


def term_summary(term: SemesterGrades) -> TermSummary:
    graded = sum(c.credits for c in term.courses if c.gp is not None and c.credits and c.credits > 0)
    passed = None
    if all(c.passed is not None and c.credits is not None for c in term.courses):
        passed = round(sum(c.credits for c in term.courses if c.passed), 2)
    return TermSummary(semester_id=term.semester_id, semester_name=term.semester_name,
                       course_count=len(term.courses), credits=term.credits, gpa=term.gpa,
                       gpa_credits=round(graded, 2), passed_credits=passed)


def parse_gpa_rank(body: str, student_number: str | None) -> GpaRank | None:
    try:
        data = json.loads(body)
    except ValueError:
        raise p.changed("教务排名响应无法解析。") from None
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise p.changed("教务排名响应缺少排名列表。")
    if not student_number:
        return None
    me = next((row for row in rows if isinstance(row, dict) and _student_code(row) == student_number), None)
    if me is None:
        return None
    ranking_num = _num(me.get("ranking"))
    page = data.get("_page_")
    # A page length is not necessarily the size of the cohort.
    total = len(rows) if page is None else None
    if isinstance(page, dict):
        total = page.get("totalRows")
    if type(total) is not int or total < len(rows):
        total = None
    place = (int(ranking_num) if ranking_num and ranking_num.is_integer() and ranking_num > 0
             and (total is None or ranking_num <= total) else None)
    return GpaRank(
        gpa=_num(me.get("gpa")),
        credits=_num(me.get("credit")),
        ranking=place,
        total=total,
        major=_text(me.get("major")),
        department=_text(me.get("department")),
        grade=_text(str(me.get("grade"))) if me.get("grade") is not None else None,
    )


def parse_gpa_index(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    grade_inp = soup.select_one('input[name="grade"]')
    dept_inp = soup.select_one('input[name="departmentAssoc"]')
    major_inp = soup.select_one('input[name="majorAssoc"], select[name="majorAssoc"]')
    grade_val = _text(grade_inp.get("value")) if grade_inp else None
    dept_val = _text(dept_inp.get("value")) if dept_inp else None
    major_val = _text(major_inp.get("value")) if major_inp else None
    if not major_val:
        match = MAJOR_ID_RE.search(html)
        if match and match.group(1) != "0":
            major_val = match.group(1)

    term_map: dict[str, dict[str, str | None]] = {}
    order: list[str] = []
    for field_name, attr in (("startDate", "start_date"), ("endDate", "end_date")):
        sel = soup.select_one(f'select[name="{field_name}"]')
        if sel is None:
            continue
        for opt in sel.select("option"):
            val = _text(opt.get("value"))
            label = _text(opt.get_text(" ", strip=True))
            if not val or not DATE_RE.fullmatch(val) or not label:
                continue
            if label not in term_map:
                term_map[label] = {"start_date": None, "end_date": None}
                order.append(label)
            term_map[label][attr] = val

    terms = [
        GpaTermRange(semester=label, start_date=term_map[label]["start_date"], end_date=term_map[label]["end_date"])
        for label in order
    ]
    return {
        "grade": grade_val,
        "department_id": dept_val,
        "major_id": major_val,
        "terms": terms,
    }


def _norm_term_label(label: str) -> str:
    text = re.sub(r"\s+", "", label)
    text = text.replace("第一学期", "1学期").replace("第二学期", "2学期").replace("第三学期", "3学期")
    return text


def _match_term_date(
    spec: str,
    bound: Literal["start", "end"],
    terms: list[GpaTermRange],
    semester_names: dict[str, str],
) -> str | None:
    cleaned = spec.strip()
    if DATE_RE.fullmatch(cleaned):
        try:
            return date.fromisoformat(cleaned).isoformat()
        except ValueError:
            return None
    candidate_label = semester_names.get(cleaned, cleaned)
    norm_target = _norm_term_label(candidate_label)
    attr = "start_date" if bound == "start" else "end_date"
    for term in terms:
        if _norm_term_label(term.semester) == norm_target:
            return getattr(term, attr)
    return None


def resolve_rank_dates(
    terms: list[GpaTermRange],
    semester_names: dict[str, str],
    semester_id: str | None,
    rank_start: str | None,
    rank_end: str | None,
) -> tuple[str | None, str | None]:
    explicit = rank_start is not None or rank_end is not None
    start_date: str | None = None
    end_date: str | None = None
    if explicit:
        available = "、".join(t.semester for t in terms) if terms else "无"
        if rank_start is not None:
            start_date = _match_term_date(rank_start, "start", terms, semester_names)
            if not start_date:
                raise p.SourceError("invalid_input", f"未找到起始学期 {rank_start!r}；可选学期：{available}，或传 YYYY-MM-DD 日期。")
        if rank_end is not None:
            end_date = _match_term_date(rank_end, "end", terms, semester_names)
            if not end_date:
                raise p.SourceError("invalid_input", f"未找到结束学期 {rank_end!r}；可选学期：{available}，或传 YYYY-MM-DD 日期。")
    elif semester_id:
        start_date = _match_term_date(semester_id, "start", terms, semester_names)
        end_date = _match_term_date(semester_id, "end", terms, semester_names)
        if not (start_date and end_date):
            start_date = None
            end_date = None

    if start_date and end_date and start_date > end_date:
        raise p.SourceError("invalid_input", f"起始日期 {start_date} 不能晚于结束日期 {end_date}。")
    return start_date, end_date


def merge_gpa_ranks(
    dept_rank: GpaRank | None,
    major_rank: GpaRank | None,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    terms: list[GpaTermRange] | None = None,
) -> GpaRank | None:
    if dept_rank is None and major_rank is None:
        return None
    primary = dept_rank or major_rank
    assert primary is not None
    return GpaRank(
        gpa=primary.gpa if primary.gpa is not None else (major_rank.gpa if major_rank else None),
        credits=primary.credits if primary.credits is not None else (major_rank.credits if major_rank else None),
        ranking=dept_rank.ranking if dept_rank else None,
        total=dept_rank.total if dept_rank else None,
        major_ranking=major_rank.ranking if major_rank else None,
        major_total=major_rank.total if major_rank else None,
        major=primary.major or (major_rank.major if major_rank else None),
        department=primary.department or (major_rank.department if major_rank else None),
        grade=primary.grade or (major_rank.grade if major_rank else None),
        start_date=start_date,
        end_date=end_date,
        available_terms=terms or None,
    )


def _student_code(record: dict) -> str | None:
    code = record.get("code")
    if type(code) in (int, str):
        return str(code).strip() or None
    return None


def _semester_names(entries: dict) -> tuple[dict[str, str], list[str]]:
    names: dict[str, str] = {}
    ids: list[str] = []
    for sid, entry in entries.items():
        ids.append(sid)
        name = _text(entry.get("nameZh")) or _text(entry.get("name")) or f"学期 {sid}"
        names[sid] = name
    ids.sort(key=lambda s: int(s) if s.isdigit() else 0, reverse=True)
    return names, ids


async def _load_student_context(context, page, root):
    routes = browser.read_routes(root)
    if not routes.get("jwgl"):
        raise browser.login_required()
    base = browser.configured_jwgl(routes)
    semester_id, entries = await services.student_terms(context, page, base, root)
    names, ordered_ids = _semester_names(entries)
    url = base + browser.TIMETABLE_PATH
    body = await browser.get_body(context, f"{url}/semester/{semester_id}/print-data", url)
    table = p.student_table(body)
    student_id = p.student_id(table)
    return base, student_id, _student_code(table), names, ordered_ids


def grade_input_error(request: live.GradesQuery) -> str | None:
    start, end = request.rank_start_semester, request.rank_end_semester
    bounds = start is not None or end is not None
    if request.course_keyword is not None:
        if not request.course_keyword.strip():
            return "course_keyword 不能为空白。"
        if request.view != "grades" or request.wants_rank or bounds:
            return "course_keyword 仅筛选成绩明细，请去掉排名参数并使用 view=grades。"
    if request.view == "summary" and bounds and request.include_rank is None:
        return "summary 默认不查排名。按排名区间同时查询时请指定 include_rank=true。"
    if not request.wants_rank and (bounds or request.view in {"rank", "compare"}):
        return "include_rank=false 与排名视图或 rank_start_semester、rank_end_semester 冲突。"
    if request.view == "compare" and (bounds or request.semester_id):
        return "view=compare 自动选取学期，请去掉 semester_id、rank_start_semester 和 rank_end_semester。"
    if request.view == "rank" and bounds and request.semester_id:
        return "view=rank 时 semester_id 与 rank_start_semester、rank_end_semester 不能同时使用。"
    for value in (start, end):
        if value is None:
            continue
        if not value.strip():
            return "排名学期不能为空白。"
        if DATE_RE.fullmatch(value.strip()):
            try:
                date.fromisoformat(value.strip())
            except ValueError:
                return "排名日期不存在，请使用有效的 YYYY-MM-DD 日期。"
    if start and end and DATE_RE.fullmatch(start.strip()) and DATE_RE.fullmatch(end.strip()):
        if start.strip() > end.strip():
            return "rank_start_semester 不能晚于 rank_end_semester。"
    return None


def comparison_periods(terms: list[GpaTermRange], today: date):
    # Only use the official selector dates, never assume numeric IDs are consecutive.
    pairs = set()
    for term in terms:
        if not term.start_date or not term.end_date:
            continue
        try:
            first = date.fromisoformat(term.start_date)
            last = date.fromisoformat(term.end_date)
        except ValueError:
            continue
        if first <= last:
            pairs.add((first, last))
    active = [pair for pair in pairs if pair[0] <= today <= pair[1]]
    if len(active) != 1:
        raise p.SourceError("unsupported", "教务排名页无法唯一确定本学期。可用 view=rank 指定学期或查询累计。")
    first, last = active[0]
    previous = [pair for pair in pairs if pair[1] < first]
    result = []
    if previous:
        prev_start, prev_end = max(previous, key=lambda pair: pair[1])
        if sum(end == prev_end for _, end in previous) != 1:
            raise p.changed("上学期统计区间不唯一，已停止比较。")
        result.append(("上学期", prev_start.isoformat(), prev_end.isoformat()))
    result.append(("本学期", first.isoformat(), last.isoformat()))
    if previous:
        result.append(("两学期合并", prev_start.isoformat(), last.isoformat()))
    result.append(("累计", None, None))
    return result


async def _read_ranks(context, base, referer, student_id, stu_no, names, request):
    if not stu_no:
        raise p.changed("教务课表缺少本人学号，无法核对排名。")
    index = base + GPA_INDEX.format(student_id=student_id)
    meta = parse_gpa_index(await browser.get_body(context, index, referer))
    if not meta["grade"] or not meta["department_id"]:
        raise p.changed("教务排名页缺少年级或院系，无法确认统计范围。")
    terms = meta["terms"]
    compare = request.view == "compare"
    warnings = []
    if compare:
        periods = comparison_periods(terms, datetime.now(p.TZ).date())
        if len(periods) < 4:
            warnings.append("未找到上学期，略过上学期及合并区间")
    else:
        start, end = resolve_rank_dates(terms, names, request.semester_id,
                                        request.rank_start_semester, request.rank_end_semester)
        if request.semester_id and start is None and end is None:
            raise p.SourceError("unsupported", "该学期没有匹配的官方排名区间，未用累计排名替代。")
        periods = [("指定区间" if start or end else "累计", start, end)]

    async def fetch(params, major):
        url = f"{base}{GPA_SEARCH}?{urlencode([*params, ('majorAssoc', major)])}"
        try:
            raw = await browser.get_body(context, url, index, xhr=True)
            return parse_gpa_rank(raw, stu_no)
        except p.SourceError as exc:
            return exc
        except (browser.BrowserError, OSError, ValueError):
            return p.SourceError("request_failed", "教务排名请求失败或超时。")

    ranks = []
    failure = None
    for period, start, end in periods:
        params = [("studentAssoc", student_id), ("grade", meta["grade"]),
                  ("departmentAssoc", meta["department_id"])]
        if start:
            params.append(("startDate", start))
        if end:
            params.append(("endDate", end))
        # Only the two independent scopes overlap. Never fetch multiple periods in parallel.
        scopes = [("院系", "")]
        if meta["major_id"]:
            scopes.append(("专业", meta["major_id"]))
        results = await asyncio.gather(*(fetch(params, major) for _, major in scopes))
        valid = []
        for (scope, _), result in zip(scopes, results):
            if isinstance(result, p.SourceError):
                failure = result
                warnings.append(f"{period}{scope}查询失败（{result.status}）")
                result = None
            elif result is None or result.ranking is None:
                warnings.append(f"{period}{scope}无可核实名次")
            elif result.total is None:
                warnings.append(f"{period}{scope}人数不明")
            valid.append(result)
        merged = merge_gpa_ranks(valid[0], valid[1] if len(valid) > 1 else None,
                                 start_date=start, end_date=end,
                                 terms=terms if request.view == "grades" else None)
        if merged:
            merged.period = period
            ranks.append(merged)
        if failure:
            if not ranks:
                raise failure
            if period != periods[-1][0]:
                warnings.append("后续区间未查询")
            break
    if not meta["major_id"]:
        warnings.append("教务排名页未提供专业选项")
    return ranks, warnings


async def read_grades(context, root, request: live.GradesQuery, *, api_only=False) -> GradesResult:
    if reason := grade_input_error(request):
        return GradesResult(status="invalid_input", message=reason)
    page = None
    try:
        if not api_only:
            page = await context.new_page()
        base, student_id, stu_no, names, ordered_ids = await _load_student_context(context, page, root)
        referer = base + browser.TIMETABLE_PATH
        semesters = None
        overall_gpa = overall_credits = None
        if request.view in {"grades", "summary"}:
            sheet = base + GRADE_SHEET.format(student_id=student_id)
            sid = request.semester_id or ""
            body = await browser.get_body(context, f"{sheet}?semester={sid}", referer, xhr=True)
            semesters = parse_grade_sheet(body, names, course_keyword=request.course_keyword)
            if sid:
                semesters = [sem for sem in semesters if sem.semester_id == sid]
            elif not semesters and not request.course_keyword and not json.loads(body)["semesterId2studentGrades"]:
                for part_id in ordered_ids[:12]:
                    part = await browser.get_body(context, f"{sheet}?semester={part_id}", referer, xhr=True)
                    semesters.extend(sem for sem in parse_grade_sheet(part, names) if sem.semester_id == part_id)
            overall_gpa, overall_credits = weighted_gpa([c for sem in semesters for c in sem.courses])

        ranks, warnings = [], []
        if request.wants_rank:
            try:
                ranks, warnings = await _read_ranks(context, base, referer, student_id, stu_no, names, request)
            except p.SourceError as exc:
                if not semesters or exc.status == "invalid_input":
                    raise
                warnings.append(f"官方排名不可用（{exc.status}），已保留成绩单")
            except (browser.BrowserError, OSError, ValueError):
                if not semesters:
                    raise
                warnings.append("官方排名查询连接失败，已保留成绩单")

        if request.course_keyword:
            message = "只统计匹配的已公布成绩，不代表全部课程。" if semesters else "已公布成绩中未匹配到课程。"
        elif request.view == "summary":
            message = ("按已公布课程汇总。加权绩点只计有绩点的正学分课程，通过学分按课程记录统计，"
                       "不扣除重复修读，未提供通过标志或学分时不汇总通过学分。") if semesters else "暂无已公布成绩。"
        elif request.view == "grades":
            message = "已查询个人成绩。" if semesters else "教务系统暂无已公布的成绩记录。"
        else:
            message = "已查询官方 GPA。" if ranks else "没有可核对的本人排名记录。"
        if ranks:
            message += "名次按同年级院系和专业统计，无全校排名。学期内以已公布成绩为准。"
        if warnings:
            message += "、".join(warnings) + "。"
        return GradesResult(
            status="ok" if semesters or ranks else "empty",
            message=message,
            fetched_at=datetime.now(p.TZ),
            semester_id=request.semester_id,
            weighted_gpa=overall_gpa,
            total_credits=overall_credits,
            semesters=semesters if request.view == "grades" else None,
            summary=[term_summary(t) for t in semesters] if request.view == "summary" else None,
            official_gpa=ranks[0] if ranks and request.view != "compare" else None,
            rank_comparison=ranks if request.view == "compare" else None,
        )
    except p.SourceError as error:
        return GradesResult(status=error.status, message=str(error), semester_id=request.semester_id)
    except (browser.BrowserError, OSError, ValueError):
        return GradesResult(status="request_failed", message="教务成绩查询连接失败或超时。", semester_id=request.semester_id)
    finally:
        if page is not None and not page.is_closed():
            with suppress(browser.BrowserError):
                await page.close()


# ------------------------------------------------------------ curriculum parsing


def _extract_tables(html: str, *, row_limit: int | None = 200) -> list[tuple[str | None, list[str], list[list[str]]]]:
    from bs4 import SoupStrainer
    soup = BeautifulSoup(html, "html.parser", parse_only=SoupStrainer("table"))
    tables = []
    for table in soup.find_all("table"):
        raw_rows = []
        th_row_idx = None
        for idx, tr in enumerate(table.find_all("tr")):
            cells = [" ".join(td.get_text(" ", strip=True).split()) for td in tr.find_all(["th", "td"])]
            if any(cells):
                if th_row_idx is None and tr.find("th"):
                    th_row_idx = len(raw_rows)
                raw_rows.append(cells)
        if not raw_rows:
            continue
        header_idx = th_row_idx if th_row_idx is not None else 0
        header = raw_rows[header_idx]
        body_rows = [r for i, r in enumerate(raw_rows) if i != header_idx][:row_limit]
        tables.append((None, header, body_rows))
    return tables


def program_credits(html: str) -> dict[tuple[str, str], float]:
    """Accept only a unique code, name and credit across all module rows."""
    matches = {}
    found = False
    for _, header, rows in _extract_tables(html, row_limit=None):
        labels = ("代码", "名称", "学分")
        if "完成学分" not in header or not all(header.count(col) == 1 for col in labels):
            continue
        found = True
        code, name, credit = (header.index(col) for col in labels)
        for row in rows:
            if len(row) != len(header) or not row[code] or not row[name]:
                continue
            key = row[code], row[name]
            matches.setdefault(key, set()).add(_num(row[credit]))
    if not found:
        raise p.changed("培养方案缺少课程学分表。")
    return {key: value for key, values in matches.items() if len(values) == 1
            for value in values if value is not None and value >= 0}


def _tables_to_text(tables, max_chars: int = 9000) -> str:
    # The same response includes a personal information table and arbitrary remarks.
    # Only return the teaching columns from a recognized plan, never page captions.
    wanted = ("代码", "名称", "是否必修", "学分", "完成学分", "成绩", "是否通过", "在读状态")
    lines = []
    for _, header, rows in tables:
        if not all(header.count(key) == 1 for key in ("代码", "名称", "学分", "完成学分")):
            continue
        columns = [header.index(key) for key in wanted if header.count(key) == 1]
        lines.append(" | ".join(header[i] for i in columns))
        for row in rows:
            if len(row) == len(header) and row[header.index("代码")]:
                lines.append(" | ".join(row[i] for i in columns))
            elif 3 <= len(row) < len(header) and _num(row[1]) is not None:
                lines.append(f"【{row[0]}】")
    return "\n".join(lines)[:max_chars]


def ongoing_courses(body: str) -> CurriculumResult:
    matched = False
    courses = {}
    incomplete = False
    for _, header, rows in _extract_tables(body, row_limit=None):
        labels = ("代码", "名称", "学分", "在读状态")
        if "完成学分" not in header or not all(header.count(key) == 1 for key in labels):
            continue
        matched = True
        code, name, credit, status = (header.index(key) for key in labels)
        for row in rows:
            if len(row) != len(header) or row[status] != "在读":
                continue
            if not row[code] or not row[name]:
                incomplete = True
                continue
            key = (row[code], row[name])
            value = _num(row[credit])
            if key not in courses:
                courses[key] = OngoingCourse(code=key[0], title=key[1], credits=value)
            elif courses[key].credits != value:
                courses[key].credits = None
            if courses[key].credits is None:
                incomplete = True
    if not matched:
        raise p.changed("培养方案未能识别在读状态列，无法核实在读课程。")
    if not courses and incomplete:
        raise p.changed("在读课程缺少代码或名称。")
    message = "已按培养方案在读标记汇总，按课程代码和名称去重，范围可能与本学期课表不同。"
    if incomplete:
        message += "部分课程缺少代码或名称，或学分无法核实。"
    return CurriculumResult(status="ok" if courses else "empty", message=message,
                            fetched_at=datetime.now(p.TZ), ongoing=list(courses.values()))


def _modules_from_tables(tables) -> list[CurriculumModule]:
    out: list[CurriculumModule] = []
    for _, header, rows in tables:
        if any(re.search(r"学号|姓名|身份证|证件号|电话号码", col) for col in header):
            continue

        def find_col(pattern):
            for i, col in enumerate(header):
                if re.search(pattern, col):
                    return i
            return -1

        name_i = find_col(r"类别|模块|课程组|名称|分类")
        req_i = find_col(r"要求|应修|最低")
        earned_i = find_col(r"已(获|修|得|完成)|实修|获得|完成学分")
        rem_i = find_col(r"还需|差额|尚需|未完成|缺")
        is_fudan_detail = len(header) >= 8 and any("完成学分" in h for h in header)
        if not is_fudan_detail and (name_i < 0 or (req_i < 0 and earned_i < 0)):
            continue
        for row in rows:
            if is_fudan_detail and len(row) < len(header) and len(row) >= 3:
                # 复旦 2+X+Y 培养方案表中的模块汇总行（前若干列 colspan 合并为模块名称，后紧跟应修学分、完成学分）
                mod_name = row[0].strip()
                req = _num(row[1])
                earned = _num(row[2])
                if mod_name and (req is not None or earned is not None):
                    rem = round(max(0.0, req - earned), 2) if (req is not None and earned is not None) else None
                    out.append(CurriculumModule(
                        name=mod_name, required_credits=req, earned_credits=earned, remaining_credits=rem,
                    ))
                continue
            if is_fudan_detail:
                continue
            if name_i >= len(row) or not row[name_i]:
                continue
            req = _num(row[req_i]) if 0 <= req_i < len(row) else None
            earned = _num(row[earned_i]) if 0 <= earned_i < len(row) else None
            rem = _num(row[rem_i]) if 0 <= rem_i < len(row) else None
            if rem is None and req is not None and earned is not None:
                rem = round(max(0.0, req - earned), 2)
            out.append(CurriculumModule(
                name=row[name_i], required_credits=req, earned_credits=earned, remaining_credits=rem,
            ))
    return out[:80]


def _modules_from_json(data) -> list[CurriculumModule]:
    out: list[CurriculumModule] = []

    def pick(obj: dict, pattern: str) -> float | None:
        for k, v in obj.items():
            if re.search(pattern, k, re.I):
                val = _num(v)
                if val is not None:
                    return val
        return None

    def name_of(obj: dict) -> str | None:
        for key in ("nameZh", "name", "typeName", "moduleName", "courseTypeName", "groupName", "title"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return " ".join(val.split())
            if isinstance(val, dict) and isinstance(val.get("nameZh"), str) and val["nameZh"].strip():
                return " ".join(val["nameZh"].split())
        return None

    def walk(value, depth: int):
        if len(out) >= 80 or depth > 8:
            return
        if isinstance(value, list):
            for item in value:
                walk(item, depth)
            return
        if not isinstance(value, dict):
            return
        name = name_of(value)
        req = pick(value, r"^(require|required|min|need)\w*credit")
        earned = pick(value, r"^(passed|acquired|finished|completed|obtain|earned|got)\w*credit")
        taking = pick(value, r"^(taking|studying|selected|inProgress|current)\w*credit")
        next_depth = depth
        if name and (req is not None or earned is not None):
            rem = round(max(0.0, req - earned), 2) if (req is not None and earned is not None) else None
            prefix = "　" * min(depth, 3)
            out.append(CurriculumModule(
                name=f"{prefix}{name}",
                required_credits=req,
                earned_credits=earned,
                taking_credits=taking,
                remaining_credits=rem,
            ))
            next_depth = depth + 1
        for child in value.values():
            if isinstance(child, (dict, list)):
                walk(child, next_depth)

    walk(data, 0)
    return out


def parse_curriculum_payload(body: str, *, with_detail=True) -> tuple[list[CurriculumModule], str]:
    text = ""
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if isinstance(data, (dict, list)):
        modules = _modules_from_json(data)
    else:
        tables = _extract_tables(body, row_limit=None)
        modules = _modules_from_tables(tables)
        if with_detail:
            text = _tables_to_text(tables)
    if with_detail and not text:
        text = "\n".join(m.name for m in modules)
    return modules, text


def curriculum_result(view, modules, text):
    message = "已读取培养方案模块。模块可能重叠，请勿直接相加。"
    if view == "summary":
        overall = [m for m in modules if "方案整体修读情况" in m.name or m.name.strip() == "培养方案总计"]
        if len(overall) != 1:
            raise p.SourceError("unsupported", "未找到唯一的方案整体汇总行，请用 modules 查询各模块。")
        modules = overall
        message = "仅列学校方案整体行。学分差额未扣除在读课程，毕业资格以学校审核为准。"
    if not modules and not text:
        message = "教务系统未返回培养方案明细。"
    if view == "detail" and len(text) >= 9000:
        message += "明细文本达到长度上限，内容可能不完整。"
    return CurriculumResult(status="ok" if modules or text else "empty", message=message,
                            fetched_at=datetime.now(p.TZ), modules=modules,
                            text=text if view == "detail" else None)


async def read_curriculum(context, root, request: live.CurriculumQuery, *, api_only=False) -> CurriculumResult:
    page = None
    try:
        if not api_only:
            page = await context.new_page()
        base, student_id, _, _, _ = await _load_student_context(context, page, root)
        detail = request.view == "detail"
        referer = base + browser.TIMETABLE_PATH
        try:
            body = await browser.get_body(context, f"{base}{PROGRAM_PAGE}/new-info/{student_id}", referer)
        except p.SourceError as error:
            if error.status == "login_required" or request.view == "ongoing":
                raise
        else:
            if request.view == "ongoing":
                return ongoing_courses(body)
            modules, text = parse_curriculum_payload(body, with_detail=detail)
            if modules:
                return curriculum_result(request.view, modules, text)
        if api_only:
            raise services.BrowserNeeded()

        fallback: tuple[list[CurriculumModule], str] | None = None

        for suffix in (f"/json/{student_id}", f"/info/{student_id}"):
            url = base + PROGRAM_PAGE + suffix
            try:
                body = await browser.get_body(context, url, referer, xhr=True)
            except p.SourceError as error:
                if error.status == "login_required":
                    raise
                continue
            modules, text = parse_curriculum_payload(body, with_detail=detail)
            if len(modules) > 1:
                return curriculum_result(request.view, modules, text)
            if modules or text:
                fallback = (modules, text)

        await browser.navigate(page, base + PROGRAM_PAGE)
        for _ in range(20):
            html = await page.content()
            if "<table" in html.lower() and "学分" in html:
                modules, text = parse_curriculum_payload(html, with_detail=detail)
                if modules or text:
                    if not modules and fallback:
                        modules = fallback[0]
                    return curriculum_result(request.view, modules, text)
            await page.wait_for_timeout(400)

        return curriculum_result(request.view, *(fallback or ([], "")))
    except p.SourceError as error:
        return CurriculumResult(status=error.status, message=str(error))
    except (browser.BrowserError, OSError, ValueError):
        return CurriculumResult(status="request_failed", message="培养方案查询连接失败或超时。")
    finally:
        if page is not None and not page.is_closed():
            with suppress(browser.BrowserError):
                await page.close()


async def query_grades(request: live.GradesQuery) -> GradesResult:
    if reason := grade_input_error(request):
        return GradesResult(status="invalid_input", message=reason)
    async with services.QUERY_LOCK:
        try:
            active = await live.relay(browser.state_dir(), request, GradesResult)
            if active is not None:
                return active
            with browser.profile_lock() as root:
                if not (root / "chromium").exists():
                    raise browser.login_required()
                return await services.read_with_jwgl_session(root, request, read_grades)
        except p.SourceError as error:
            return GradesResult(status=error.status, message=str(error), semester_id=request.semester_id)
        except (browser.BrowserError, OSError, ValueError):
            return GradesResult(status="request_failed", message="教务成绩查询连接失败或超时。", semester_id=request.semester_id)


async def query_curriculum(request: live.CurriculumQuery) -> CurriculumResult:
    async with services.QUERY_LOCK:
        try:
            active = await live.relay(browser.state_dir(), request, CurriculumResult)
            if active is not None:
                return active
            with browser.profile_lock() as root:
                if not (root / "chromium").exists():
                    raise browser.login_required()
                return await services.read_with_jwgl_session(root, request, read_curriculum)
        except p.SourceError as error:
            return CurriculumResult(status=error.status, message=str(error))
        except (browser.BrowserError, OSError, ValueError):
            return CurriculumResult(status="request_failed", message="培养方案查询连接失败或超时。")
