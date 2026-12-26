from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fdu_mcp import academic, canteen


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
