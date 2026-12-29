import json
import unittest
from datetime import date

from fdu_mcp import browser as b
from fdu_mcp import parsers as p
from fdu_mcp import published_exams


class PublishedExamTests(unittest.TestCase):
    def test_matches_only_exact_lesson_and_owns_following_exam_fields(self):
        document = """选课序号 课程名称 考试时间
DEMO10001.01 虚构课程甲 3
考试日期: 2042-12-20
考试时间: 09:00-11:00
闭卷
DEMO10002.01 虚构课程乙 4 虚构教学楼
考试日期: 2042-12-21
考试时间: 13:30-15:30
闭卷
DEMO10003.01 虚构课程丙 2
截止日期: 2042-12-22
截止时间: 12:00
"""
        items = published_exams.parse(document, {
            "demo10002.01": ("DEMO10002.01", "虚构课程乙"),
            "demo10003.01": ("DEMO10003.01", "虚构课程丙"),
        })
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].starts_at.isoformat(), "2042-12-21T13:30:00+08:00")
        self.assertIsNone(items[0].location)
        self.assertTrue(items[0].source_url.endswith("#page=1"))


def semester_page(start="2042-09-07"):
    data = json.dumps([{"id": 72, "startDate": start, "name": "虚构学期"}], ensure_ascii=False)
    return (
        '<select id="allSemesters"><option value="72">虚构学期</option></select>'
        f"<script>var semesters = JSON.parse('{data}');</script>"
    )


def activity(weekday, weeks, room="虚构楼 100"):
    return {"weekday": weekday, "weekIndexes": weeks, "startUnit": 2, "endUnit": 4,
            "courseName": "虚构课程", "room": room, "lessonCode": "EXAMPLE.01"}


class TimetableTests(unittest.TestCase):
    def test_semester_and_sunday_boundary(self):
        semester_id, monday = p.semester(semester_page())
        self.assertEqual((semester_id, monday), ("72", date(2042, 9, 8)))
        data = {"studentTableVms": [{"id": 12345, "activities": [
            activity(7, [1]), activity(7, [2], None), activity(1, [1]), activity(2, [2]),
        ]}]}
        table = p.student_table(json.dumps(data))
        self.assertEqual(p.student_id(table), 12345)
        items = p.classes(table, monday, 1)
        self.assertEqual([i.date for i in items], [date(2042, 9, 8), date(2042, 9, 14)])
        self.assertEqual(items[0].periods, [2, 3, 4])
        self.assertIsNone(items[1].location)
        self.assertNotIn("12345", str(items))

    def test_escaped_semester_json(self):
        html = '<select id="allSemesters"><option value="72"></option></select>' + (
            '<script>var semesters = JSON.parse(' +
            json.dumps(json.dumps([{"id": 72, "startDate": "2042-09-07T00:00:00"}])) + ');</script>'
        )
        self.assertEqual(p.semester(html)[0], "72")

    def test_default_skips_a_published_future_semester(self):
        data = json.dumps([{"id": 74, "startDate": "2042-09-14"}, {"id": 72, "startDate": "2042-09-07"}])
        html = '<select id="allSemesters"><option value="74"></option></select>'
        html += f"<script>var semesters = JSON.parse('{data}');</script>"
        self.assertEqual(p.semester(html, today=date(2042, 9, 10))[0], "72")
        self.assertEqual(p.semester(html, "74", today=date(2042, 9, 10))[0], "74")

    def test_empty_unknown_term_and_changed_schema(self):
        self.assertEqual(p.classes({"activities": []}, date(2042, 9, 8), 1), [])
        with self.assertRaisesRegex(p.SourceError, "未列出"):
            p.semester(semester_page(), "99")
        for bad in ("{}", '{"studentTableVms":[]}', '{"studentTableVms":[{}, {}]}'):
            with self.subTest(bad=bad), self.assertRaises(p.SourceError) as error:
                p.student_table(bad)
            self.assertEqual(error.exception.status, "structure_changed")
        with self.assertRaises(p.SourceError):
            p.semester(semester_page("2042-09-08"))


class ExamTests(unittest.TestCase):
    def regular_row(self, state="", exam_time="2042-12-22 08:30-10:30", room="虚构考场"):
        return f'''<tr {state}><td>
          <div class="time"><span>{exam_time}</span></div><span>星期一</span><span>{room}</span>
        </td><td>
          <div><span>虚构课程</span><span>EXAMPLE.01</span><span>（期末）</span></div>
          <div><span>闭卷</span></div>
        </td><td>虚构备注</td><td>虚构其他字段</td></tr>'''

    def regular_table(self, rows):
        return f'<table class="exam-table"><tbody>{rows}</tbody></table>'

    def test_regular_with_filter_and_null(self):
        html = self.regular_table(self.regular_row() + self.regular_row('data-finished="true"', "", "待定"))
        self.assertEqual(len(p.regular_exams(html)), 1)
        first, finished = p.regular_exams(html, include_finished=True)
        self.assertEqual(first.category, "普通课程考试")
        self.assertEqual(first.starts_at.isoformat(), "2042-12-22T08:30:00+08:00")
        self.assertEqual(first.ends_at.hour, 10)
        self.assertEqual(first.location, "虚构考场")
        self.assertEqual(first.sitting, "期末")
        self.assertFalse(first.finished)
        self.assertTrue(finished.finished)
        self.assertNotIn("finished", finished.model_dump())
        self.assertIsNone(finished.date)
        self.assertIsNone(finished.location)

    def test_regular_empty_vs_structure_changed(self):
        self.assertEqual(p.regular_exams(self.regular_table('<tr class="tr-empty"><td>暂无</td></tr>')), [])
        for html in ("<html>错误</html>", self.regular_table("<tr><td>未知</td></tr>")):
            with self.assertRaises(p.SourceError):
                p.regular_exams(html)

    def test_regular_new_four_column_layout(self):
        html = self.regular_table("""
            <tr><td><div><span>虚构课程</span><span>EXAMPLE.01</span>
            <span>（期末）</span><span class="tag-span">闭卷</span></div></td>
            <td><div class="time">2042-12-22 08:30-10:30</div></td>
            <td><div><span>虚构校区</span><span>虚构楼</span><span>101</span><span>座位 75</span></div></td>
            <td>虚构备注</td></tr>""")
        item, = p.regular_exams(html)
        self.assertEqual(item.title, "虚构课程")
        self.assertEqual(item.location, "虚构校区 虚构楼 101")
        self.assertEqual(item.exam_type, "闭卷")
        self.assertEqual(item.starts_at.isoformat(), "2042-12-22T08:30:00+08:00")



class RouteTests(unittest.TestCase):
    def test_school_origins(self):
        self.assertEqual(b.jwgl_base(b.JWGL + b.TIMETABLE_PATH), b.JWGL)
        prefix = b.WEBVPN + "/https/00112233445566778899aabb"
        self.assertEqual(b.jwgl_base(prefix + b.TIMETABLE_PATH + "?ticket=example"), prefix)
        self.assertTrue(b.auth_url("https://uis.fudan.edu.cn/authserver/login"))
        self.assertTrue(b.auth_url(b.JWGL + "/student/sso/login?service=example"))
    def test_login_classification(self):
        self.assertTrue(b.auth_html('<form><input type="password"></form>'))
        self.assertFalse(b.auth_html("<div>课程表</div>"))
        with self.assertRaises(p.SourceError) as error:
            b.check_status(b.WEBVPN + "/login", 200)
        self.assertEqual(error.exception.status, "login_required")
        with self.assertRaises(p.SourceError) as error:
            b.check_status(b.JWGL, 503)
        self.assertEqual(error.exception.status, "request_failed")
