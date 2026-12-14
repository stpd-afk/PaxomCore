"""Deterministic synthetic tests. No map requests or working database required."""
import csv
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from lead_hunter import web
from lead_hunter.browser_source import BrowserSearchResult
from lead_hunter.config import AppConfig
from lead_hunter.db import LeadStore
from lead_hunter.lead_rules import Evidence, assess
from lead_hunter.models import Lead
from lead_hunter.website_analyzer import WebsiteAnalyzer


def fixture(i=1, **updates):
    values = dict(
        company_name=f"Мастер {i}", category="Ремонт", city="Абинск", location_match=True,
        address=f"Абинск, улица Тестовая {i}", source="browser:2gis",
        source_url=f"https://2gis.ru/firm/{i}", phone=f"+786100{i:05d}", website_status="NO_WEBSITE",
    )
    values.update(updates)
    return Lead(**values)


def evaluate(**updates):
    return assess(Evidence.from_lead(fixture(**updates)))


class AssessmentTests(unittest.TestCase):
    def test_card_and_domain_have_independent_states(self):
        for status, website, expected in (
            ("WEBSITE_VERIFIED", "https://business.example", "verified"),
            ("NO_WEBSITE", None, "absent"),
            ("NO_WEBSITE", "https://business.example", "unknown"),
            ("WEBSITE_BLOCKED", "https://business.example", "unknown"),
            ("WEBSITE_UNKNOWN", None, "unknown"),
            ("WEBSITE_UNCERTAIN", "https://business.example", "unknown"),
            ("WEBSITE_VERIFIED", "https://vk.com/company", "unknown"),
            (None, None, "unknown"),
        ):
            for location, phone, verified in ((False, "+78610000001", False), (True, None, False), (True, "+78610000001", True)):
                with self.subTest(status=status, website=website, verified=verified):
                    result = evaluate(website_status=status, website=website, location_match=location, phone=phone)
                    self.assertEqual((result.site_status, result.verified), (expected, verified))
                    self.assertEqual(result.score, sum(points for _, points in result.breakdown))
                    if expected == "unknown" or not verified:
                        self.assertNotEqual(result.priority, "HIGH")

    def test_quality_guardrails_and_contacts(self):
        self.assertTrue(evaluate(phone=None, email="owner@studio.example").verified)
        self.assertTrue(evaluate(phone=None, social_links="https://t.me/testcompany").verified)
        bad = evaluate(phone="00000000", email="not-an-email", social_links="https://t.me/yandexmaps")
        self.assertFalse(bad.verified)
        self.assertLess(bad.score, 40)
        self.assertEqual(evaluate(company_name="ГБУ Пример").score, 0)
        self.assertEqual(evaluate(legal_status="inactive").score, 0)
        self.assertEqual(evaluate().priority, "HIGH")
        for chain in (evaluate(branch_count=3), evaluate(company_name="Сеть салонов Пример")):
            self.assertTrue(chain.is_chain)
            self.assertLess(chain.score, 60)
        self.assertFalse(evaluate(company_name="Ремонт сети электроснабжения").is_chain)

    def test_issues_require_observed_fields(self):
        site = dict(website="https://business.example", website_status="WEBSITE_VERIFIED")
        self.assertFalse(evaluate(**site, is_one_page=True, website_score=15).issues)
        good = evaluate(**site, website_score=95, mobile_friendly=True, https_enabled=True)
        poor = evaluate(**site, website_score=23, mobile_friendly=False, https_enabled=False,
                        js_errors=2, broken_links=1, load_time=5.25)
        self.assertGreater(poor.score, good.score)
        self.assertEqual(len(poor.issues), 5)
        self.assertEqual(sum(x[1] for x in poor.breakdown), poor.score)
        self.assertNotEqual(good.priority, "HIGH")
        self.assertFalse(evaluate(website_status="WEBSITE_BLOCKED", website_score=0, mobile_friendly=False).issues)
        self.assertFalse(web._matches_search_filters(fixture(), {"website_max": 99}))

    def test_contradictions_are_caught_before_opening_browser(self):
        for invalid in (
            {"site_status": "absent", "one_page": True}, {"site_status": "unknown", "no_https": True},
            {"site_status": "unknown", "priority": "HIGH"}, {"lead_min": 101},
            {"website_min": "32", "website_max": 6}, {"verified_only": "yes"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                web.start_search({"niche": "сервис", "city": "Абинск", "search_filters": invalid})

    def test_count_list_collector_and_export_agree_without_rewriting_history(self):
        leads = [
            fixture(1, lead_score=1, lead_priority="LOW"),
            fixture(2, website_status="WEBSITE_UNCERTAIN", website="https://two.example", website_score=0),
            fixture(3, website_status="WEBSITE_VERIFIED", website="https://three.example",
                    website_score=24, mobile_friendly=False, https_enabled=False, is_one_page=True),
            fixture(4, phone=None, website_status="WEBSITE_VERIFIED", website="https://four.example", website_score=18),
            fixture(5, branch_count=4, company_name="=1+1"),
            fixture(6, website_status="WEBSITE_UNKNOWN", phone=None, email="team@studio.example"),
            fixture(7, website_status="WEBSITE_VERIFIED", website="https://seven.example", website_score=96),
        ]
        with tempfile.TemporaryDirectory() as directory, closing(LeadStore(Path(directory) / "test.sqlite")) as store:
            self.assertTrue(all(store.upsert(lead) for lead in leads))
            for filters in (
                {"verified_only": 1}, {"has_contact": 1}, {"site_status": "absent", "verified_only": True},
                {"site_status": "unknown"}, {"site_status": "verified"}, {"issues_only": True, "has_contact": True},
                {"stale": True}, {"exclude_chains": True}, {"priority": "HIGH"}, {"one_page": 1},
                {"no_mobile": True}, {"no_https": True}, {"lead_min": 40, "lead_max": 69}, {"website_max": 50},
            ):
                with self.subTest(filters=filters):
                    expected = {lead.company_name for lead in leads if web._matches_search_filters(lead, filters)}
                    rows = store.browser_leads(filters=filters)
                    self.assertEqual({r["company_name"] for r in rows}, expected)
                    self.assertEqual(store.browser_leads(filters=filters, count_only=True), len(expected))
                    scores = [web._lead_row(row)["fit_score"] for row in rows]
                    self.assertEqual(scores, sorted(scores, reverse=True))
            stats = store.browser_stats()
            self.assertEqual([stats[key] for key in ("verified", "no_site", "site_unknown", "issues_count", "stale")],
                             [3, 2, 2, 1, 1])
            self.assertEqual(store.conn.execute("SELECT lead_score FROM leads WHERE id=1").fetchone()[0], 1)
            target = Path(directory) / "leads.csv"
            store.export_csv(target)
            with target.open(encoding="utf-8-sig", newline="") as stream:
                records = {row["name"]: row for row in csv.DictReader(stream)}
            self.assertIn("'=1+1", records)
            self.assertEqual(int(records["Мастер 1"]["lead_score"]), evaluate().score)

    def test_phone_duplicates_across_maps_and_locked_csv(self):
        with tempfile.TemporaryDirectory() as directory, closing(LeadStore(Path(directory) / "test.sqlite")) as store:
            self.assertTrue(store.upsert(fixture(1, phone="8 (861) 200-10-11")))
            self.assertFalse(store.upsert(fixture(2, source="browser:yandex", phone="+78612001011")))
            self.assertTrue(store.set_relevant(1, True))
            with patch.object(store, "export_csv", side_effect=PermissionError("locked")), self.assertLogs(web.logger):
                self.assertFalse(web._export_snapshot(store))
            self.assertEqual(store.browser_leads(relevant=True, count_only=True), 1)


class CollectorTests(unittest.TestCase):
    def run_collector(self, search, filters, limit, status="done"):
        with tempfile.TemporaryDirectory() as directory:
            config = AppConfig(database_path=str(Path(directory) / "test.sqlite"))
            with patch.object(web, "load_config", return_value=config), patch.object(web, "MapsBrowserAgent") as browser, \
                    patch.object(web, "_wait_for_search_retry") as wait:
                browser.return_value.search.side_effect = search
                job_id = web.start_search({"niche": "ремонт", "city": "Абинск", "limit": limit, "search_filters": filters})
                deadline = time.monotonic() + 10
                while web.JOBS[job_id]["status"] in {"queued", "running", "waiting"} and time.monotonic() < deadline:
                    time.sleep(.01)
                job = web.JOBS.pop(job_id)
                self.assertEqual(job["status"], status, job)
                return job, wait.call_count

    def test_no_site_filter_not_limited_to_mixed_35_percent_quota(self):
        def search(params, **kwargs):
            for i in range(1, 6):
                kwargs["accept_lead"](fixture(i, phone=None, email=f"team{i}@studio.example"))
            return BrowserSearchResult()

        job, waits = self.run_collector(search, {"verified_only": True, "site_status": "absent"}, 5)
        self.assertEqual((job["inserted"], job["no_site_saved"], waits), (5, 5, 0))

    def test_exhausted_search_is_not_a_navigation_failure(self):
        job, waits = self.run_collector(lambda params, **kwargs: BrowserSearchResult(), {}, 5)
        self.assertEqual((job["inserted"], waits), (0, 2))
        self.assertIn("Измените категорию", job["message"])

    def test_failed_batches_stop_and_expose_source_reason(self):
        def search(params, **kwargs):
            result = BrowserSearchResult()
            result.messages.append("Проверка не завершена")
            result.stats["query_outcomes"] = {"ремонт": "navigation_error"}
            return result

        job, waits = self.run_collector(search, {}, 5, status="error")
        self.assertEqual((job["inserted"], waits), (0, 2))
        self.assertIn("Проверка не завершена", job["message"])


class AnalyzerTests(unittest.TestCase):
    def test_website_cannot_confirm_itself(self):
        page = Mock(url="https://business.example")
        page.goto.return_value = Mock(status=200)
        page.title.return_value = "Тестовый сервис"
        page.content.return_value = '<h1>Тестовый сервис</h1><a href="tel:+78610000001">+78610000001</a>'
        context = Mock()
        context.new_page.return_value = page
        with patch.object(WebsiteAnalyzer, "_mobile_check", return_value=None):
            result = WebsiteAnalyzer(AppConfig()).analyze(context, {"company_name": "Тестовый сервис", "website": page.url})
        self.assertEqual(result["website_status"], "WEBSITE_UNCERTAIN")
        self.assertIsNone(result["mobile_friendly"])
        self.assertNotIn("мобильн", result["website_problems"] or "")

    def test_secondary_block_stops_browser_work_and_does_not_mark_site_as_weak(self):
        page = Mock(url="https://business.example")
        page.goto.side_effect = [Mock(status=200), Mock(status=429)]
        page.title.return_value = "Мастер"
        page.content.return_value = '<a href="/contacts">Контакты</a><a href="/other">Дальше</a>'
        context = Mock()
        context.new_page.return_value = page
        with patch.object(WebsiteAnalyzer, "_mobile_check") as mobile:
            result = WebsiteAnalyzer(AppConfig()).analyze(context, {"company_name": "Мастер", "website": page.url})
        mobile.assert_not_called()
        self.assertEqual(page.goto.call_count, 2)
        self.assertEqual(result["website_status"], "WEBSITE_BLOCKED")
        self.assertIsNone(result["website_score"])


if __name__ == "__main__":
    unittest.main()
