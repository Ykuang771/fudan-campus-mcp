from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from fdu_mcp import __main__ as app, academic, browser, elearning, live, overview, parsers, public_cache
from fdu_mcp import runtime, services


class DeadlineTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.when = datetime(2030, 5, 1, 23, tzinfo=parsers.TZ)
        self.row = dict(id=10, course_id=3, name="fixture", due_at=self.when.isoformat(),
                        submission_types=["online_upload"], submission={"workflow_state": "submitted"})
        self.operation = live.ElearningQuery(source="elearning", operation="assignments", course_id="3")

    async def test_calendar_and_real_submission(self):
        day = self.when.date()
        event = dict(assignment=dict(self.row, submission=None), context_code="course_3",
                     start_at=self.row["due_at"])
        with patch.object(elearning, "rows", side_effect=[[event], [self.row]]) as rows:
            candidates = await elearning.calendar_assignment_courses(None, ["3"], day, day)
            items = await elearning.deadline_items(None, self.operation, candidates["3"])
            self.assertEqual(items[0].submission_status, "submitted")
            self.assertEqual(rows.await_args.args[2], [("include[]", "submission"), ("assignment_ids[]", "10")])

    async def test_disagreement_or_missing_id_uses_full_list(self):
        for result in ([], [dict(self.row, course_id=4)], [dict(self.row, due_at=None)],
                       [self.row, self.row], parsers.SourceError("unsupported", "no filter")):
            first = result if isinstance(result, Exception) else (result, "")
            with patch.object(elearning, "fetch_json", side_effect=[first, ([self.row], "")]) as fetch:
                items = await elearning.deadline_items(None, self.operation, {"10": self.when})
                self.assertEqual([item.id for item in items], ["10"])
                self.assertEqual(fetch.await_count, 2)
                self.assertIn("include%5B%5D=submission",fetch.await_args.args[1])
                self.assertNotIn("assignment_ids",fetch.await_args.args[1])

    async def test_failed_or_logged_out_is_not_replayed(self):
        for status in ("login_required", "request_failed"):
            with patch.object(elearning, "rows", side_effect=parsers.SourceError(status, "stop")) as rows:
                with self.assertRaises(parsers.SourceError):
                    await elearning.deadline_items(None, self.operation, {"10": self.when})
                rows.assert_awaited_once()

    async def test_unsupported_filter_retries_only_without_filter(self):
        request = AsyncMock()
        bad = AsyncMock(status=422, headers={})
        good = AsyncMock(status=200, headers={"content-type": "application/json"})
        good.json.return_value = [self.row]
        request.get.side_effect = [bad, good]
        result = await elearning.deadline_items(request, self.operation, {"10": self.when})
        self.assertEqual(result[0].id, "10")
        self.assertIn("assignment_ids%5B%5D=10", request.get.await_args_list[0].args[0])
        self.assertNotIn("assignment_ids", request.get.await_args_list[1].args[0])

    async def test_conflicting_calendar_dates_are_not_used(self):
        events = []
        for hour in (20, 21):
            due = self.when.replace(hour=hour).isoformat()
            events.append(dict(assignment=dict(self.row, due_at=due), context_code="course_3", start_at=due))
        with patch.object(elearning, "rows", return_value=events):
            with self.assertRaises(parsers.SourceError):
                await elearning.calendar_assignment_courses(None, ["3"], self.when.date(), self.when.date())

    async def test_ignored_filter_preserves_extra_assignments(self):
        data = [self.row, dict(self.row, id=11)]
        with patch.object(elearning, "rows", return_value=data) as rows:
            items = await elearning.deadline_items(None, self.operation, {"10": self.when})
            self.assertEqual([item.id for item in items], ["10", "11"])
            rows.assert_awaited_once()

    async def test_summary_uses_visible_pending_only(self):
        now = self.when
        items = [overview.Entry(category="作业截止", title="fixture", source=overview.ASSIGNMENTS,
                                date=now.date(), due_at=now + timedelta(hours=h), submission_status=state)
                 for h, state in [(-2, "submitted"), (-1, "pending"), (1, "unknown"),
                                  (2, "pending"), (25, "pending"), (0, "not_required")]]
        data = overview.Result(status="partial", start_date=now.date(), end_date=now.date(),
                               items=items, sources=[])
        with patch.object(overview, "query", return_value=data), patch.object(app, "datetime") as clock:
            clock.now.return_value = now
            result = await app.fudan_academic_overview(view="assignments")
        self.assertIn("仅按已读到", result.message)
        self.assertIn("05-02 01:00", result.message)
        self.assertIn("已过截止且未交 1 项", result.message)
        self.assertIn("24 小时内截止且未交 1 项", result.message)
        self.assertIn("1 项提交状态待核对", result.message)
        self.assertEqual(result.counts["pending"], 3)
        self.assertEqual(sum(result.counts.values()), len(items))


class TermCacheTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "chromium").mkdir()
        browser.save_routes(self.root, {"jwgl": browser.JWGL})
        self.enterContext(patch.object(browser, "state_dir", return_value=self.root))
        self.now = datetime.now(parsers.TZ)
        monday = self.now.date() - timedelta(days=self.now.weekday() + 7)
        self.terms = ("7", {"7": dict(name="term", startDate=(monday - timedelta(days=1)).isoformat())})
        self.scope = public_cache.academic_scope(self.root)

    async def test_default_tools_reuse_metadata_only(self):
        await app.server.prepare(serving=True)
        self.addAsyncCleanup(app.server.prepare)
        token = runtime.managed.set(True)
        try:
            with patch.object(services, "timetable_page", AsyncMock(return_value="private page")), \
                    patch.object(parsers, "semester_entries", return_value=self.terms) as parse:
                await services.timetable_terms(None, None, browser.JWGL, root=self.root)
                parse.assert_called_once()
        finally:
            runtime.managed.reset(token)
        with patch.object(academic, "query", side_effect=AssertionError("unexpected request")):
            for name in ("fudan_jw_semesters", "fudan_jw_teaching_week"):
                _, data = await app.server.call_tool(name, {})
                self.assertEqual((data["semester_id"], data["week"]), ("7", 2))
        self.assertNotIn(b"private page", (self.root / public_cache.DATABASE).read_bytes())

    async def test_grade_identity_always_live_and_only_term_names_reused(self):
        from fdu_mcp import student_record
        self.addCleanup(runtime.managed.reset, runtime.managed.set(True))
        self.terms[1]["7"].update(nameZh="本学期", unknown="private test value")
        ctx = SimpleNamespace(verified_terms=self.terms)
        responses = ['{"studentTableVms":[{"id":11,"code":"first-test"}]}',
                     '{"studentTableVms":[{"id":22,"code":"second-test"}]}']
        with (patch.object(services, "timetable_page", side_effect=AssertionError("extra term page")),
              patch.object(browser, "get_body", side_effect=responses) as fetch):
            a = await student_record._load_student_context(ctx, None, self.root)
            b = await student_record._load_student_context(ctx, None, self.root)
        self.assertEqual(a[1:], (11, "first-test", {"7": "本学期"}, ["7"]))
        self.assertEqual(b[1:], (22, "second-test", {"7": "本学期"}, ["7"]))
        self.assertEqual(fetch.await_count, 2)
        raw = (self.root / public_cache.DATABASE).read_bytes()
        for private in (b"private test value", b"first-test", b"second-test", b"studentTableVms"):
            self.assertNotIn(private, raw)

    async def test_record_cache_incomplete_labels_and_refresh_use_live_selection(self):
        self.addCleanup(runtime.managed.reset, runtime.managed.set(True))
        ctx = SimpleNamespace()
        with (patch.object(services, "timetable_terms", return_value=self.terms) as get,
              patch.object(services, "_validated_terms", return_value=(("7", None, 1), [
                  SimpleNamespace(id="7", name=None)])) as cached):
            await services.student_terms(ctx, None, browser.JWGL, self.root)
            for page, base in [(object(), browser.JWGL), (None, "https://example.edu")]:
                await services.student_terms(ctx, page, base, self.root)
            await services.student_terms(SimpleNamespace(verified_terms=self.terms), None, browser.JWGL, self.root)
            self.addCleanup(runtime.refreshing.reset, runtime.refreshing.set(True))
            await services.student_terms(ctx, None, browser.JWGL, self.root)
            self.assertEqual(get.await_count, 5)
            cached.assert_called_once()

    async def test_live_table_reuses_only_default_term_and_never_caches_table(self):
        services._seed_terms(self.root, self.scope, self.terms, self.now)
        self.addCleanup(runtime.managed.reset, runtime.managed.set(True))
        ctx = SimpleNamespace()
        with patch.object(services, "timetable_terms", return_value=self.terms) as terms, \
                patch.object(browser, "get_body", side_effect=[
                    '{"studentTableVms":[{"id":11}]}', '{"studentTableVms":[{"id":22}]}']) as get:
            for ident in (11, 22):
                table, sid, _ = await services.timetable_data(ctx, None, browser.JWGL, root=self.root)
                self.assertEqual((table["id"], sid), (ident, "7"))
            self.assertEqual(get.await_count, 2)
            self.assertTrue(get.await_args.args[1].endswith("/semester/7/print-data"))
            self.assertEqual((await services._table_term(ctx, None, browser.JWGL, None, self.root,
                                                         infer_week=True))[2], 2)
            terms.assert_not_awaited()
            for page, wanted, verified in [(object(), None, None), (None, "7", None), (None, None, "page")]:
                await services._table_term(SimpleNamespace(verified_terms=verified), page, browser.JWGL, wanted, self.root)
            self.assertEqual(terms.await_count, 3)
        self.assertNotIn(b"studentTableVms", (self.root / public_cache.DATABASE).read_bytes())

    async def test_catalog_uses_current_term_only_and_refresh_rechecks(self):
        services._seed_terms(self.root,self.scope,self.terms,self.now)
        await app.server.prepare(serving=True)
        self.addAsyncCleanup(app.server.prepare)
        name = "fudan_jw_lessons"
        calls = []

        async def direct(request):
            calls.append(runtime.refreshing.get())
            return await academic.read(SimpleNamespace(), self.root, request, api_only=True)

        async def http(_, url, *args, **kwargs):
            if "print-data" in url:
                return '{"studentTableVms":[{"id":11}]}'
            return "catalog"

        with patch.object(academic, "query", side_effect=direct), \
                patch.object(services, "timetable_terms", return_value=self.terms) as terms, \
                patch.object(browser,"get_body",side_effect=http) as get, \
                patch.object(academic,"parse_catalog",return_value=([],(1,1,0))):
            for options,count in [({},0),({"refresh":True},1),({"semester_id":"7"},2)]:
                _, result = await app.server.call_tool(name, {"keyword":"example",**options})
                self.assertEqual(result["status"],"empty")
                self.assertEqual(terms.await_count,count)
                self.assertIn("/semester/7/search/11?",get.await_args.args[1])
            self.assertEqual(calls,[False,True,False])
            self.assertEqual(get.await_count,6)
            self.assertFalse(runtime.refreshing.get())
        self.assertNotIn(b"studentTableVms",(self.root/public_cache.DATABASE).read_bytes())

    async def test_unlisted_catalog_term_rejected_before_student_lookup(self):
        services._seed_terms(self.root,self.scope,self.terms,self.now)
        self.addCleanup(runtime.managed.reset,runtime.managed.set(True))
        req = live.AcademicQuery(source="academic",operation="lessons",keyword="test",semester_id="101")
        with patch.object(services,"timetable_terms",return_value=self.terms), \
                patch.object(browser,"get_body",side_effect=AssertionError):
            result = await academic.read(SimpleNamespace(),self.root,req,api_only=True)
            self.assertEqual(result.status,"invalid_input")

    async def test_week_projection_preserves_age_and_bypasses_on_refresh(self):
        await app.server.prepare(serving=True)
        self.addAsyncCleanup(app.server.prepare)
        target = self.now.date() + timedelta(days=7)
        self.terms[1]["7"]["endDate"] = target.isoformat()
        stamp = self.now - timedelta(seconds=min(120,self.now.second))
        services._seed_terms(self.root,self.scope,self.terms,stamp)
        args = {"day":target.isoformat()}
        name = "fudan_jw_teaching_week"
        expected = academic.week_from_terms(*self.terms,target,None)
        expected.fetched_at = stamp
        count = public_cache.count(self.root)
        with patch.object(academic,"query",return_value=expected) as live_read:
            blocks,result = await app.server.call_tool(name,args)
            self.assertEqual(result,expected.model_dump(mode="json",exclude_none=True))
            self.assertEqual(blocks[0].text,expected.model_dump_json(exclude_none=True))
            self.assertEqual(public_cache.count(self.root),count)
            live_read.assert_not_awaited()
            await app.server.call_tool(name,dict(args,semester_id="7"))
            await app.server.call_tool(name,dict(args,refresh=True))
            self.assertEqual(live_read.await_count,2)

    def test_projection_rejects_stale_ambiguous_and_out_of_term_dates(self):
        self.terms[1]["7"]["endDate"] = self.now.date().isoformat()
        args = {"day":self.now.date().isoformat()}
        result = academic.semester_result(*self.terms,self.now)
        body = result.model_dump(mode="json")
        term = body["semesters"][0]
        for data in (dict(body,semesters=[term,dict(term,id="8")]),
                     dict(body,fetched_at=(self.now - timedelta(minutes=31)).isoformat()),
                     dict(body,semesters=[dict(term,end_date=None)]),
                     dict(body,semesters=[dict(term,end_date="2001-01-01")]),
                     dict(body,semesters=[dict(term,teaching_start=None)])):
            with patch.object(public_cache,"exchange",return_value=("",data)):
                self.assertIsNone(academic.cached_week(self.root,self.scope,args))

    def test_uncertain_or_stale_metadata_is_ignored(self):
        result = academic.semester_result(*self.terms, self.now)
        body = result.model_dump(mode="json")
        term = body["semesters"][0]
        for data in (dict(body, week=20), dict(body, day="2001-01-01"),
                     dict(body, fetched_at=(self.now - timedelta(hours=7)).isoformat()),
                     dict(body, semesters=[term, term]), dict(body, semesters=[]),
                     dict(body, semesters=[dict(term, current=False)]),
                     dict(body, semesters=[dict(term, end_date="2001-01-01")])):
            with patch.object(public_cache, "exchange", return_value=("", data)):
                self.assertIsNone(services._cached_term(self.root))
        services._seed_terms(self.root, self.scope, self.terms, self.now)
        self.assertIsNotNone(services._cached_term(self.root))
        browser.save_routes(self.root, {"jwgl": browser.JWGL, "test": "updated"})
        self.assertIsNone(services._cached_term(self.root))

    def test_seed_preserves_fresh_values_and_profile_boundary(self):
        services._seed_terms(self.root, "changed", self.terms, self.now)
        self.assertEqual(public_cache.count(self.root), 0)
        services._seed_terms(self.root, self.scope, self.terms, self.now)
        key = ("fudan_jw_semesters", "{}")
        before = public_cache.exchange(self.root, key, ttl=21600)
        self.assertIsNotNone(before)
        services._seed_terms(self.root, self.scope, self.terms, self.now + timedelta(minutes=5))
        self.assertEqual(before, public_cache.exchange(self.root, key, ttl=21600))

    def test_full_cache_skips_opportunistic_writes(self):
        with patch.object(public_cache, "MAX_KEYS", 1):
            key = ("fudan_jw_semesters", "{}")
            body = '{"status":"ok","fetched_at":"original"}'
            public_cache.exchange(self.root, key, body, 21600)
            services._seed_terms(self.root, self.scope, self.terms, self.now)
            self.assertEqual(public_cache.count(self.root), 1)
            self.assertEqual(public_cache.exchange(self.root, key, ttl=21600)[0], body)
