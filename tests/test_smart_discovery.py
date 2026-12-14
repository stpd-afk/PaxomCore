import json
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
from lead_hunter.smart_discovery import build_plan, category_for, inspect_candidate

from tests.test_lead_assessment import fixture


POLYGON = {"type": "Polygon", "coordinates": [[
    [38.9, 45.0], [39.1, 45.0], [39.1, 45.2], [38.9, 45.2], [38.9, 45.0],
]]}


def classify(query, **updates):
    e = Evidence.from_lead(fixture(**updates))
    return inspect_candidate(e, assess(e), category_for(query))


class PlanTests(unittest.TestCase):
    def test_order_is_explainable_and_not_forecast(self):
        response = web.smart_plan({"city": "Абинск", "source": "yandex"})
        self.assertEqual(response["cities"], ["Абинск"])
        self.assertEqual(len(response["plan"]), 4)
        self.assertEqual(len(response["available_categories"]), 6)
        self.assertIn("не прогноз", response["evidence_label"])
        self.assertEqual([row["query"] for row in response["plan"]], [
            "Изготовление мебели", "Ремонт квартир", "Окна и монтаж", "Автодиагностика",
        ])
        for row in response["plan"]:
            self.assertEqual(row["score"], sum(item["points"] for item in row["evidence"]))
            self.assertTrue(row["reasons"])
        self.assertEqual([*map(lambda x: x.query, build_plan(["Клининг", "Окна и монтаж"]))],
                         ["Клининг", "Окна и монтаж"])
        for bad in ([], ["Чужая категория"], ["Клининг", "Клининг"], "Клининг", [12]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                build_plan(bad)

    def test_healthy_site_and_observed_booking_arent_automatic_leads(self):
        self.assertIsNone(classify("Изготовление мебели", category="Изготовление мебели",
                                   website="https://furniture.example", website_status="WEBSITE_VERIFIED",
                                   website_score=91, mobile_friendly=True))
        self.assertIsNone(classify("Автодиагностика", category="Автосервис",
                                   description="Онлайн-запись доступна", website_status="NO_WEBSITE"))
        likely = classify("Изготовление мебели", category="Мебель на заказ", website_status="NO_WEBSITE")
        self.assertIn("эскиз", likely.next_action)
        self.assertIn("В карточке нет ссылки", likely.reason)

    def test_verified_site_can_qualify_and_unknown_means_check(self):
        candidate = classify("Окна и монтаж", category="Монтаж окон", website="https://windows.example",
                             website_status="WEBSITE_VERIFIED", https_enabled=False)
        self.assertIn("техническое наблюдение", candidate.reason)
        self.assertIn("замер", candidate.next_action)
        unknown = classify("Ремонт квартир", category="Капитальный ремонт квартир", website_status="WEBSITE_UNKNOWN")
        self.assertIn("не установлено", unknown.reason)
        self.assertNotIn("нет ссылки", unknown.reason)
        self.assertIsNone(classify("Окна и монтаж", category="Изготовление икон", description="Окончил курсы"))
        self.assertIsNone(classify("Окна и монтаж", category="Изготовление окон", branch_count=3))


class PersistenceTests(unittest.TestCase):
    def test_tabs_and_delete_boundaries(self):
        with closing(LeadStore(Path(":memory:"))) as store:
            store.upsert(fixture(1))
            store.upsert(fixture(2), smart_category="Ремонт квартир")
            store.upsert(fixture(3, is_relevant=True), smart_category="Изготовление мебели")
            self.assertEqual([row["id"] for row in store.browser_leads(view="candidates")], [1])
            self.assertEqual([row["id"] for row in store.browser_leads(view="potential")], [2])
            self.assertEqual([row["id"] for row in store.browser_leads(view="relevant")], [3])
            stats = store.browser_stats()
            self.assertEqual([stats[key] for key in ("candidates_count", "potential_count", "relevant_count")], [1, 1, 1])
            self.assertEqual(store.delete_browser_leads([1, 2], view="candidates"), 1)
            self.assertEqual(store.clear_browser_leads(False), 0)
            self.assertEqual([row["id"] for row in store.browser_leads(view="potential")], [2])
            self.assertEqual(store.clear_browser_leads(False, view="potential"), 1)
            self.assertEqual([row["id"] for row in store.browser_leads()], [3])


class CollectorTests(unittest.TestCase):
    def _run(self, search, request):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "test.sqlite"
            with patch.object(web, "load_config", return_value=AppConfig(database_path=str(db))), \
                    patch.object(web, "MapsBrowserAgent", return_value=Mock(search=search)), \
                    patch.object(web, "_wait_for_search_retry") as wait:
                payload = {"smart": True, "limit": 2, "city": "Абинск", **request}
                job_id = web.start_search(payload)
                deadline = time.monotonic() + 15
                while web.JOBS[job_id]["status"] in {"running", "queued", "waiting"} and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertNotIn(web.JOBS[job_id]["status"], {"running", "queued", "waiting"})
                with web.JOBS_LOCK:
                    snapshot = web._job_snapshot(web.JOBS.pop(job_id))
                with closing(LeadStore(db)) as store:
                    data = [web._lead_row(row) for row in store.browser_leads(view="potential")]
                    self.assertEqual(len(data), store.browser_stats()["potential_count"])
                    self.assertEqual(store.browser_leads(view="candidates", count_only=True), 0)
                return snapshot, data, wait.call_count

    def test_selected_polygon_and_counts_include_reviewed_nonqualifiers(self):
        def search(params, **kwargs):
            self.assertEqual(params.city, "")
            self.assertTrue(params.search_area.contains((39., 45.1)))
            self.assertEqual(params.niche, "Окна и монтаж")
            r = BrowserSearchResult()
            for i, coords in ((1, {"lon": 38, "lat": 45.1}), (2, None), (3, {"lon": 39., "lat": 45.1}),
                              (4, {"lon": 39.1, "lat": 45.2})):
                lead = fixture(i, category="Изготовление окон", coordinates=json.dumps(coords), location_match=True)
                kwargs["on_discovered"](lead.source_url, params.niche)
                kwargs["on_card_reviewed"](lead.source_url)
                if kwargs["accept_lead"](lead):
                    r.leads.append(lead)
            # Successfully parsed, but unknown/conflicting coords can stop the
            # provider before accept_lead; still count it without retiring it.
            unknown = "https://2gis.ru/firm/5"
            kwargs["on_discovered"](unknown, params.niche)
            kwargs["on_card_reviewed"](unknown)
            kwargs["on_card_reviewed"]("https://2gis.ru/krasnodar/firm/5/tab/reviews?again=1")
            # A timeout or challenge produces no semantic review.
            kwargs["on_discovered"]("https://2gis.ru/firm/6", params.niche)
            kwargs["remember_cards"](["https://2gis.ru/firm/1?again=1"])
            r.rejection_counts["coordinates_missing"] = 1
            return r
        job, rows, waits = self._run(search, {"geo_mode": "area", "search_area": POLYGON, "smart_categories": ["Окна и монтаж"]})
        self.assertEqual(job["mode"], "smart")
        self.assertEqual(job["status"], "done", job)
        self.assertEqual((job["run_discovered"], job["run_reviewed"], job["run_eligible"], waits), (6, 5, 2, 0))
        self.assertEqual(job["rejection_counts"], {"outside_area": 1, "coordinates_missing": 2})
        self.assertEqual({row["name"] for row in rows}, {"Мастер 3", "Мастер 4"})
        self.assertTrue(all(row["smart_reason"] and row["smart_next_action"] for row in rows))

    def test_search_is_bounded_and_leaves_healthy_sites_in_manual_only(self):
        calls = []
        def search(params, **kwargs):
            calls.append((params.niche, kwargs["limit"]))
            lead = fixture(len(calls), category="Клининг", website=f"https://cleaning{len(calls)}.example",
                           website_status="WEBSITE_VERIFIED", https_enabled=True)
            kwargs["on_card_reviewed"](lead.source_url)
            self.assertFalse(kwargs["accept_lead"](lead))
            return BrowserSearchResult()
        job, rows, waits = self._run(search, {"smart_categories": ["Клининг"]})
        self.assertEqual(calls, [("Клининг", 2), ("Клининг", 2)])
        self.assertEqual((job["run_reviewed"], job["run_eligible"], rows, waits), (2, 0, [], 0))

    def test_coordinates_unavailable_and_blocks_are_distinct_from_no_companies(self):
        def uncertain(params, **kwargs):
            r = BrowserSearchResult()
            r.stats["query_outcomes"] = {params.niche: "coordinates_unavailable"}
            r.rejection_counts["coordinates_missing"] = 4
            return r
        job, _, waits = self._run(uncertain, {"geo_mode": "area", "search_area": POLYGON, "smart_categories": ["Клининг"]})
        self.assertEqual((job["status"], job["run_eligible"], waits), ("error", 0, 0))
        self.assertIn("координат", job["message"])
        blocked, _, waits = self._run(lambda *_args, **_kwargs: BrowserSearchResult(blocked=True), {})
        self.assertEqual((blocked["status"], blocked["run_eligible"], waits), ("blocked", 0, 0))


if __name__ == "__main__":
    unittest.main()
