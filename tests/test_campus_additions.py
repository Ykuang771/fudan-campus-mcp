from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fdu_mcp import academic, canteen, live, student_record


class CampusAdditionsTest(unittest.TestCase):
    def test_canteen_maps_sources_and_ignores_missing_capacity(self):
        html = """<script>
a=['虚构一'];b=[5];c=[10];a=['虚构二'];b=[6];c=[''];
a=['虚构三'];b=[7];c=[10];a=['虚构四'];b=[8];c=[10];
</script>"""
        result = canteen.present(html, "枫林")
        self.assertEqual((result.items[0].current, result.items[0].capacity), (6, None))
        self.assertFalse(canteen.present("<p>仅在用餐时段开放</p>", None).available)

    def test_selected_groups_by_lesson_code(self):
        courses = academic.selected_courses({"activities": [
            {"courseName": "虚构", "lessonCode": "A.01"},
            {"courseName": "虚构", "lessonCode": "A.01", "credits": "2.5"},
            {"courseName": "虚构", "lessonCode": "A.02"},
        ]})
        self.assertEqual([(item.lesson_code, item.credits) for item in courses],
                         [("A.01", 2.5), ("A.02", None)])

class SelectedCourseTests(unittest.IsolatedAsyncioTestCase):
    html = """<table>
        <tr><th>名称</th><th>代码</th><th>完成学分</th><th>学分</th></tr>
        <tr><td>虚构</td><td>A</td><td>0</td><td>2.5</td></tr>
        <tr><td>虚构</td><td>A</td><td>0</td><td>2.5</td></tr>
        <tr><td>同名</td><td>B</td><td>2</td><td>2</td></tr>
        <tr><td>同名</td><td>B</td><td>3</td><td>3</td></tr>
        <tr><td>更名</td><td>C</td><td>1</td><td>1</td></tr>
    </table>"""

    def setUp(self):
        base = {"courseName": "虚构", "lessonCode": "A.01", "lessonId": 17, "courseCode": "A"}
        self.table = {"id": 7, "activities": [
            {**base, "teachers": ["甲"]}, {**base, "teachers": ["甲", "乙", None]},
            {"courseName": "同名", "courseCode": "B", "lessonId": 18},
            {"courseName": "同名", "courseCode": "C", "lessonId": 19},
            {"courseName": "另一门", "lessonId": "bad", "credits": 0},
        ]}

    async def test_syllabus_and_teachers_without_extra_requests(self):
        query = live.AcademicQuery(source="academic", operation="selected")
        with (patch.object(academic.browser, "read_routes", return_value={}),
              patch.object(academic.browser, "configured_jwgl", return_value="https://example.edu"),
              patch.object(academic.services, "timetable_data", return_value=(self.table, "55", None)),
              patch.object(academic.browser, "get_body", return_value=self.html) as fetch):
            result = await academic.read(None, None, query, api_only=True)
            fetch.assert_not_awaited()
            self.assertEqual(result.status, "ok")
            a, b, c, d = result.selected_courses
            self.assertEqual((a.teachers, a.lesson_id, a.course_code), (["甲", "乙"], "17", "A"))
            self.assertEqual((b.lesson_id, c.lesson_id, d.lesson_id), ("18", "19", None))
            query.include_credits = True
            result = await academic.read(None, None, query, api_only=True)
            fetch.assert_awaited_once()
            self.assertEqual([c.program_credits for c in result.selected_courses], [2.5, None, None, None])
            self.assertIn("2 门", result.message)

    async def test_credit_conflict_after_200_rows_is_detected(self):
        row = "<tr><td>虚构</td><td>A</td><td>0</td><td>2.5</td></tr>"
        html = self.html.replace("</table>", row * 201 + row.replace("2.5", "1") + "</table>")
        self.assertNotIn(("A", "虚构"), student_record.program_credits(html))

    async def test_conflicting_lesson_ids_are_not_guessed(self):
        self.table["activities"][1]["lessonId"] = 19
        with self.assertRaises(academic.parsers.SourceError):
            academic.selected_courses(self.table)

    async def test_partial_and_complete_credits(self):
        courses = academic.selected_courses(self.table)
        with patch.object(academic.browser, "get_body", return_value="<html></html>") as fetch:
            self.assertIn("structure_changed", await academic.supplement_credits(None, "", self.table, courses))
            self.assertEqual(await academic.supplement_credits(None, "", self.table, [courses[-1]]), "")
            fetch.assert_awaited_once()


class CanteenLoginTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_verified_canteen_page_clears_failed_login(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / canteen.ATTEMPT
            marker.touch()
            html = AsyncMock(return_value="<p>仅在用餐时段开放</p>")
            page = SimpleNamespace(url="https://my.fudan.edu.cn.example/simple_list/stqk", content=html)
            context = SimpleNamespace(pages=[page])
            with self.assertRaises(canteen.p.SourceError) as error:
                await canteen.save_from_browser(context, root)
            self.assertEqual(error.exception.status, "login_required")
            self.assertTrue(marker.exists())
            html.assert_not_awaited()

            page.url = canteen.URL
            result = await canteen.save_from_browser(context, root)
            self.assertEqual(result.status, "empty")
            self.assertFalse(marker.exists())
