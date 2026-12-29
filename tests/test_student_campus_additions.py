import asyncio
import json
import unittest
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fdu_mcp import ecard_balance, electricity, live, student_record
from fdu_mcp.parsers import SourceError


class RankViews(unittest.IsolatedAsyncioTestCase):
    index = """
        <input name="grade" value="2025"><input name="departmentAssoc" value="42">
        <input name="majorAssoc" value="17">
        <select name="startDate">
          <option value="2026-09-06">秋</option><option value="2026-03-01">春</option>
        </select>
        <select name="endDate">
          <option value="2026-07-04">春</option><option value="2027-01-09">秋</option>
        </select>"""

    async def asyncSetUp(self):
        self.requests = []
        self.running = self.peak = 0
        self.fail = self.unmatched = False
        self.loader = self.enterContext(patch.object(
            student_record, "_load_student_context",
            return_value=("https://example.edu", "7", "myself", {"72": "秋", "81": "春"}, ["81", "72"]),
        ))
        self.enterContext(patch.object(student_record.browser, "get_body", self.fetch))
        clock = self.enterContext(patch.object(student_record, "datetime"))
        clock.now.return_value = datetime(2026, 11, 1)

    async def fetch(self, ctx, url, referer, **kwargs):
        self.requests.append(url)
        if "/search-index/" in url:
            return self.index
        if "/sheet/" in url:
            return json.dumps({"semesterId2studentGrades": {
                "72": [{"courseName": "A", "credits": 2, "gp": 3}],
                "81": [{"courseName": "B", "credits": 3, "gp": 4}]}})
        args = parse_qs(urlsplit(url).query, keep_blank_values=True)
        self.assertEqual(args["departmentAssoc"], ["42"])
        self.running += 1
        self.peak = max(self.peak, self.running)
        await asyncio.sleep(0)
        self.running -= 1
        major = args["majorAssoc"] == ["17"]
        if major and self.fail:
            raise SourceError("request_failed", "timeout")
        return json.dumps({"_page_": {"totalRows": 4 if major else 12},
                           "data": [{"code": "other" if self.unmatched else "myself",
                                     "gpa": 3.5, "credit": 3, "ranking": 1 if major else 3}]})

    async def run_view(self, view, **kwargs):
        request = live.GradesQuery(source="grades", view=view, **kwargs)
        return await student_record.read_grades(None, None, request, api_only=True)

    async def test_compare_reuses_index_limits_concurrency_and_skips_sheet(self):
        result = await self.run_view("compare")
        self.loader.assert_awaited_once()
        self.assertEqual((result.status, result.official_gpa, result.semesters), ("ok", None, None))
        self.assertEqual((len(self.requests), self.peak), (9, 2))
        self.assertEqual([(g.period, g.start_date, g.end_date) for g in result.rank_comparison], [
            ("上学期", "2026-03-01", "2026-07-04"), ("本学期", "2026-09-06", "2027-01-09"),
            ("两学期合并", "2026-03-01", "2027-01-09"), ("累计", None, None)])
        for i, g in enumerate(result.rank_comparison):
            self.assertEqual((g.ranking, g.total, g.major_ranking, g.major_total), (3, 12, 1, 4))
            self.assertIsNone(g.available_terms)
            for url in self.requests[1+2*i:3+2*i]:
                args = parse_qs(urlsplit(url).query)
                self.assertEqual(args.get("startDate", [None])[0], g.start_date)
                self.assertEqual(args.get("endDate", [None])[0], g.end_date)
        self.assertNotIn("myself", result.model_dump_json())

    async def test_only_one_period_and_never_substitute_cumulative_for_unknown_id(self):
        g = (await self.run_view("rank", semester_id="72")).official_gpa
        self.assertEqual((g.start_date, g.end_date), ("2026-09-06", "2027-01-09"))
        self.assertEqual(len(self.requests), 3)
        bad = await self.run_view("rank", semester_id="99")
        self.assertEqual((bad.status, bad.official_gpa, len(self.requests)), ("unsupported", None, 4))

    async def test_conflicts_and_dates_fail_before_io(self):
        cases = [("compare", {"semester_id": "72"}), ("compare", {"include_rank": False}),
                 ("rank", {"semester_id": "72", "rank_start_semester": "81"}),
                 ("grades", {"include_rank": False, "rank_end_semester": "81"}),
                 ("rank", {"rank_end_semester": "2026-02-29"}),
                 ("rank", {"rank_start_semester": "2027-01-01", "rank_end_semester": "2026-06-01"})]
        for view, kwargs in cases:
            self.assertEqual((await self.run_view(view, **kwargs)).status, "invalid_input")
        self.loader.assert_not_awaited()

    async def test_break_and_ambiguous_terms(self):
        terms = student_record.parse_gpa_index(self.index)["terms"]
        with self.assertRaises(SourceError):
            student_record.comparison_periods(terms, date(2026, 8, 1))
        extra = student_record.GpaTermRange(semester="extra", start_date="2026-09-10", end_date="2027-01-03")
        with self.assertRaises(SourceError):
            student_record.comparison_periods([*terms, extra], date(2026, 9, 11))
        self.assertEqual(len(student_record.comparison_periods(terms, date(2026, 3, 1))), 2)

    async def test_partial_stop_and_identity(self):
        self.fail = True
        result = await self.run_view("compare")
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(len(result.rank_comparison), 1)
        self.assertIsNone(result.rank_comparison[0].major_ranking)
        self.assertIn("后续区间未查询", result.message)
        self.fail, self.unmatched = False, True
        self.assertEqual((await self.run_view("rank")).status, "empty")

    async def test_grades_keep_correct_term_and_preserve_sheet_on_missing_index(self):
        self.index = "<html></html>"
        result = await self.run_view("grades", semester_id="72")
        self.assertEqual([s.semester_id for s in result.semesters], ["72"])
        self.assertEqual(result.weighted_gpa, 3)
        self.assertIn("structure_changed", result.message)
        self.assertIsNone(result.official_gpa)

    async def test_summary_avoids_rank_and_does_not_return_courses(self):
        result = await self.run_view("summary")
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(result.semesters)
        self.assertIsNone(result.official_gpa)
        self.assertEqual([r.gpa_credits for r in result.summary], [3, 2])
        self.assertEqual(result.total_credits, 5)
        self.assertTrue(all(r.passed_credits is None for r in result.summary))
        self.assertIsNotNone((await self.run_view("summary", include_rank=True)).official_gpa)

    async def test_filtered_empty_makes_one_request_and_skips_unrelated_rank(self):
        result = await self.run_view("grades", course_keyword="no-match")
        self.assertEqual((result.status, len(self.requests)), ("empty", 1))
        result = await self.run_view("grades", course_keyword=" a ")
        self.assertEqual((result.total_credits, len(self.requests)), (2, 2))
        self.assertIsNone(result.official_gpa)
        self.assertEqual(result.semesters[0].semester_id, "72")

    async def test_invalid_views_are_local(self):
        for kwargs in [dict(course_keyword=" "), dict(course_keyword="A", include_rank=True),
                       dict(course_keyword="A", view="compare"), dict(view="summary", rank_end_semester="81")]:
            result = await self.run_view(kwargs.pop("view", "grades"), **kwargs)
            self.assertEqual(result.status, "invalid_input")
        self.loader.assert_not_called()


class StudentRecordTest(unittest.TestCase):
    def test_summary_historical_label_grade_points_and_published_only(self):
        body = json.dumps({"semesters": [{"id": 12, "nameZh": "往年春季"}],
            "semesterId2studentGrades": {"12": [
                {"courseName": "案例", "gp": 4, "credits": 2, "passed": True, "published": True,
                 "courseCode": "CS 01", "lessonCode": "class.1"},
                {"courseName": "通识", "gaGrade": "P", "credits": 1, "passed": True},
                {"courseName": "重修", "gp": 0, "credits": 2, "passed": False},
                {"courseName": "待发布", "gp": 3, "credits": 3, "published": False},
            ]}})
        t, = student_record.parse_grade_sheet(body, {})
        summary = student_record.term_summary(t)
        self.assertEqual(summary.semester_name, "往年春季")
        self.assertEqual((summary.course_count, summary.gpa, summary.gpa_credits, summary.passed_credits),
                         (3, 2, 4, 3))
        self.assertNotIn("待发布", t.model_dump_json())
        self.assertNotIn("passed", t.model_dump_json())
        for keyword in ["CS01", "class.1", "案 例"]:
            t, = student_record.parse_grade_sheet(body, {}, course_keyword=keyword)
            self.assertEqual(t.credits, 2)

    def test_parse_grade_sheet_and_weighted_gpa(self):
        payload = json.dumps({
            "semesterId2studentGrades": {
                "527": [
                    {"courseName": "工程数学", "lessonCode": "EST20006.01", "credits": 4, "gaGrade": "A", "gp": 4.0, "courseModuleTypeName": "专业必修"},
                    {"courseName": "篮球（一）", "lessonCode": "GEPE10021.19", "credits": 1, "gaGrade": "P", "gp": None},
                ],
                "505": [
                    {"courseName": "高等数学", "courseCode": "MATH101", "credit": "5", "gaGrade": "A-", "gp": "3.7"},
                ],
            }
        })
        sems = student_record.parse_grade_sheet(payload, {"527": "2026-2027学年第一学期", "505": "2025-2026学年第二学期"})
        self.assertEqual([s.semester_id for s in sems], ["527", "505"])
        self.assertEqual(sems[0].gpa, 4.0)
        self.assertEqual(sems[0].credits, 5.0)
        all_courses = [c for s in sems for c in s.courses]
        gpa, total_credits = student_record.weighted_gpa(all_courses)
        self.assertEqual(total_credits, 10.0)
        self.assertAlmostEqual(gpa, round((4.0 * 4 + 3.7 * 5) / 9, 3))

    def test_parse_gpa_rank(self):
        body = json.dumps({
            "_page_": {"totalRows": 12},
            "data": [
                {"code": "25300000001", "gpa": "3.85", "credit": "42", "ranking": 3, "major": "电子信息", "department": "信息学院", "grade": 2025},
                {"code": "25300000002", "gpa": "3.60", "credit": "40", "ranking": 12},
            ]
        })
        rank = student_record.parse_gpa_rank(body, "25300000001")
        self.assertIsNotNone(rank)
        self.assertEqual((rank.gpa, rank.ranking, rank.total, rank.major), (3.85, 3, 12, "电子信息"))

    def test_gpa_rank_requires_an_exact_student_match(self):
        body = json.dumps({"data": [{"code": "student-b", "gpa": 3.85, "ranking": 1}]})
        self.assertIsNone(student_record.parse_gpa_rank(body, "student-a"))
        self.assertIsNone(student_record.parse_gpa_rank(body, None))
        self.assertEqual(student_record.parse_gpa_rank(body, "student-b").ranking, 1)

    def test_parse_gpa_index_and_major_range_merge(self):
        html = """
        <form id="search-form">
          <select name="startDate">
            <option value="">...</option>
            <option value="2026-03-01">2025-2026学年2学期</option>
            <option value="2025-09-07">2025-2026学年1学期</option>
          </select>
          <select name="endDate">
            <option value="">...</option>
            <option value="2026-07-04">2025-2026学年2学期</option>
            <option value="2026-01-10">2025-2026学年1学期</option>
          </select>
          <input name="grade" value="2025" type="hidden" />
          <input name="departmentAssoc" value="5223" type="hidden" />
        </form>
        <script>
          var majorId = 509;
        </script>
        """
        meta = student_record.parse_gpa_index(html)
        self.assertEqual((meta["grade"], meta["department_id"], meta["major_id"]), ("2025", "5223", "509"))
        self.assertEqual(len(meta["terms"]), 2)
        self.assertEqual((meta["terms"][0].semester, meta["terms"][0].start_date, meta["terms"][0].end_date),
                         ("2025-2026学年2学期", "2026-03-01", "2026-07-04"))

        names = {"505": "2025-2026学年第二学期", "485": "2025-2026学年第一学期"}
        # Automatic semester_id linkage
        self.assertEqual(
            student_record.resolve_rank_dates(meta["terms"], names, "505", None, None),
            ("2026-03-01", "2026-07-04"),
        )
        # Explicit cross-semester range
        self.assertEqual(
            student_record.resolve_rank_dates(meta["terms"], names, None, "2025-2026学年1学期", "2025-2026学年2学期"),
            ("2025-09-07", "2026-07-04"),
        )
        # Direct ISO dates
        self.assertEqual(
            student_record.resolve_rank_dates(meta["terms"], names, None, "2025-09-07", "2026-01-10"),
            ("2025-09-07", "2026-01-10"),
        )
        # Reversed range raises invalid_input
        with self.assertRaises(SourceError) as ctx:
            student_record.resolve_rank_dates(meta["terms"], names, None, "2026-03-01", "2026-01-10")
        self.assertEqual(ctx.exception.status, "invalid_input")
        with self.assertRaises(SourceError) as error:
            student_record.resolve_rank_dates(meta["terms"], names, None, "2026-02-30", None)
        self.assertEqual(error.exception.status, "invalid_input")
        # Unknown explicit semester raises invalid_input
        with self.assertRaises(SourceError) as ctx2:
            student_record.resolve_rank_dates(meta["terms"], names, None, "不存在学期", None)
        self.assertEqual(ctx2.exception.status, "invalid_input")

        dept_rank = student_record.GpaRank(gpa=3.78, credits=50.0, ranking=74, total=215, major="电子信息", department="未来院", grade="2025")
        major_rank = student_record.GpaRank(gpa=3.78, credits=50.0, ranking=29, total=114, major="电子信息", department="未来院", grade="2025")
        merged = student_record.merge_gpa_ranks(
            dept_rank, major_rank, start_date="2025-09-07", end_date="2026-07-04", terms=meta["terms"],
        )
        self.assertIsNotNone(merged)
        self.assertEqual((merged.ranking, merged.total, merged.major_ranking, merged.major_total), (74, 215, 29, 114))
        self.assertEqual((merged.start_date, merged.end_date), ("2025-09-07", "2026-07-04"))
        self.assertEqual(len(merged.available_terms or []), 2)

    def test_parse_curriculum_json_and_html(self):
        j = json.dumps({
            "nameZh": "本科培养方案",
            "requiredCredits": 140,
            "passedCredits": 56,
            "children": [
                {"nameZh": "通识教育", "requiredCredits": 30, "passedCredits": 18, "takingCredits": 4},
                {"nameZh": "专业核心", "requiredCredits": 60, "passedCredits": 20},
            ],
        })
        modules, text = student_record.parse_curriculum_payload(j)
        self.assertEqual(len(modules), 3)
        self.assertEqual(modules[1].remaining_credits, 12.0)
        self.assertEqual(modules[1].taking_credits, 4.0)
        self.assertIn("通识教育", text)

        html = """
        <h2>学分汇总</h2>
        <table>
          <tr><th>模块名称</th><th>要求学分</th><th>已修学分</th><th>尚需学分</th></tr>
          <tr><td>通识基础</td><td>24</td><td>16</td><td>8</td></tr>
          <tr><td>专业必修</td><td>50</td><td>30</td><td>20</td></tr>
        </table>
        """
        h_modules, h_text = student_record.parse_curriculum_payload(html)
        self.assertEqual(len(h_modules), 2)
        self.assertEqual((h_modules[0].name, h_modules[0].remaining_credits), ("通识基础", 8.0))
        self.assertIn("通识基础", h_text)

        fudan_html = """
        <table>
          <tr><th>序号</th><th>代码</th><th>名称</th><th>是否必修</th><th>学分</th><th>完成学分</th><th>成绩</th><th>是否通过</th><th>在读状态</th><th>备注</th></tr>
          <tr><td colspan="4">2+X+Y方案整体修读情况</td><td>123</td><td>50</td><td></td><td>否</td><td></td><td></td></tr>
          <tr><td>1</td><td>GEIP20006</td><td>中国近现代史纲要</td><td>是</td><td>3</td><td>0</td><td>--</td><td>否</td><td></td><td></td></tr>
        </table>
        """
        f_modules, _ = student_record.parse_curriculum_payload(fudan_html)
        self.assertEqual(len(f_modules), 1)
        self.assertEqual((f_modules[0].name, f_modules[0].required_credits, f_modules[0].earned_credits, f_modules[0].remaining_credits),
                         ("2+X+Y方案整体修读情况", 123.0, 50.0, 73.0))


class CurriculumViews(unittest.IsolatedAsyncioTestCase):
    intro = """<h2>姓名 EXAMPLE</h2>
    <table><tr><th>学号</th><th>姓名</th></tr><tr><td>123123123</td><td>EXAMPLE</td></tr></table>
    <table><caption>EXAMPLE</caption>
    <tr><th>序号</th><th>代码</th><th>名称</th><th>是否必修</th><th>学分</th>
        <th>完成学分</th><th>成绩</th><th>是否通过</th><th>在读状态</th><th>备注</th></tr>
    <tr><td colspan="4">方案整体修读情况</td><td>100</td><td>40</td><td></td><td>否</td><td></td><td></td></tr>
    <tr><td colspan="4">子模块</td><td>15</td><td>5</td><td></td><td>否</td><td></td><td></td></tr>"""
    row = """<tr><td>1</td><td>AA</td><td>示例课</td><td>是</td><td>4</td><td>0</td>
    <td>--</td><td>否</td><td>在读</td><td>EXAMPLE</td></tr>"""

    async def query(self, view, html=None):
        body = html or self.intro + self.row * 2 + self.row.replace("在读", "").replace("AA", "BB") + "</table>"
        with (patch.object(student_record, "_load_student_context", return_value=("https://example.edu", 7, None, {}, [])),
              patch.object(student_record.browser, "get_body", return_value=body) as get):
            result = await student_record.read_curriculum(
                None, None, live.CurriculumQuery(source="curriculum", view=view), api_only=True)
        get.assert_awaited_once()
        self.assertNotIn("EXAMPLE", result.model_dump_json())
        self.assertNotIn("123123123", result.model_dump_json())
        return result

    async def test_default_and_detail_do_not_publish_profile_or_remarks(self):
        plain = await self.query("modules")
        self.assertEqual(len(plain.modules), 2)
        self.assertIsNone(plain.text)
        detail = await self.query("detail")
        self.assertIn("示例课", detail.text)
        self.assertNotIn("备注", detail.text)
        self.assertEqual(detail.modules, plain.modules)
        raw = json.dumps({"nameZh": "通识", "requiredCredits": 10, "passedCredits": 5,
                          "student": {"code": "123123123", "name": "EXAMPLE"}})
        self.assertEqual((await self.query("detail", raw)).text, "通识")

    async def test_summary_does_not_sum_nested_modules(self):
        result = await self.query("summary")
        self.assertEqual([row.remaining_credits for row in result.modules], [60])
        self.assertIsNone(result.text)
        for label in ["全校课程", "方案整体修读情况"]:
            html = self.intro.replace("方案整体修读情况", label).replace("子模块", label) + "</table>"
            self.assertEqual((await self.query("summary", html)).status, "unsupported")

    async def test_ongoing_is_explicit_and_deduplicated(self):
        result = await self.query("ongoing")
        self.assertEqual([(row.code, row.credits) for row in result.ongoing], [("AA", 4)])
        self.assertIsNone(result.modules)
        self.assertIsNone(result.text)
        empty = await self.query("ongoing", self.intro + "</table>")
        self.assertEqual(empty.status, "empty")
        bad = await self.query("ongoing", self.intro.replace("在读状态", "其他") + "</table>")
        self.assertEqual(bad.status, "structure_changed")
        conflict = await self.query("ongoing", self.intro + self.row + self.row.replace(">4<", ">1<") + "</table>")
        self.assertIsNone(conflict.ongoing[0].credits)


class ElectricityAndCardBalanceTest(unittest.TestCase):
    def test_parse_zlapp_info_and_recharges(self):
        info = electricity.parse_zlapp_info(json.dumps({
            "e": 0,
            "d": {"xq": "邯郸", "ssmc": "北区10号楼", "fjmc": "305", "fj_surplus": "42.5", "fj_used": 120.2, "fj_all": 162.7, "fj_update_time": "2026-12-06 20:00:00"},
        }))
        self.assertEqual((info.campus, info.building, info.room, info.surplus_kwh), ("邯郸", "北区10号楼", "305", 42.5))

        recharges = electricity.parse_zlapp_recharges(json.dumps({
            "e": 0,
            "d": {
                "0": {"JYSJ": "2026-11-20 12:00:00", "money": 50, "room": "邯郸/北区10号楼/305", "xq": "邯郸"},
                "1": {"JYSJ": "2026-10-01 09:30:00", "money": 100, "room": "邯郸/北区10号楼/305", "xq": "邯郸"},
            },
        }), limit=5)
        self.assertEqual(len(recharges), 2)
        self.assertEqual(recharges[0].amount_cny, 50.0)

    def test_parse_my_usage(self):
        usage = electricity.parse_my_usage(json.dumps({
            "data": [["2026-12-05", "北区10号楼 305", "3.45"], ["2026-12-04", "北区10号楼 305", "2.80"]],
        }), limit=5)
        self.assertEqual(len(usage), 2)
        self.assertEqual((usage[0].date, usage[0].kwh), ("2026-12-05", 3.45))

        usage6 = electricity.parse_my_usage(json.dumps({
            "data": [["邯郸校区", "南区", "21号楼", "502", "2026-12-05 00:00:00", 0.41]],
        }), limit=5)
        self.assertEqual(len(usage6), 1)
        self.assertEqual((usage6[0].date, usage6[0].dorm, usage6[0].kwh), ("2026-12-05", "邯郸校区 南区 21号楼 502", 0.41))

    def test_parse_card_balance(self):
        res = ecard_balance.parse_card_info(json.dumps({
            "data": [["123456", "张三", "正常", "邯郸,江湾", "2029-07-01", "128.50"]],
        }))
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.balance_cny, Decimal("128.50"))
        self.assertEqual(res.card_status, "正常")

        empty = ecard_balance.parse_card_info(json.dumps({"data": []}))
        self.assertEqual(empty.status, "empty")

        with self.assertRaises(SourceError):
            ecard_balance.parse_card_info("not json")


if __name__ == "__main__":
    unittest.main()
