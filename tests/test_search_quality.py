import json
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup
from pydantic import ValidationError

from lead_hunter.browser_source import BrowserSearchResult, MapsBrowserAgent
from lead_hunter.config import AppConfig
from lead_hunter.db import LeadStore
from lead_hunter.lead_rules import commercial_fit, is_public_organization
from lead_hunter.map_geo import company_point
from lead_hunter.models import Lead, SearchArea, SearchParams


def selection():
    return SearchArea(coordinates=[[(38.9, 45.0), (39.1, 45.0), (39.1, 45.2), (38.9, 45.2), (38.9, 45.0)]])


class SearchQualityTests(unittest.TestCase):
    def test_search_accepts_two_hundred_and_five_hundred_new_leads(self):
        import lead_hunter.web as web

        received_limits = []

        class FakeBrowser:
            def __init__(self, config):
                pass

            def search(self, params, **kwargs):
                received_limits.append(kwargs["limit"])
                return BrowserSearchResult(cancelled=True)

        with tempfile.TemporaryDirectory() as directory:
            config = AppConfig(database_path=str(Path(directory) / "test.db"))
            with patch.object(web, "load_config", return_value=config), patch.object(web, "MapsBrowserAgent", FakeBrowser), patch.object(LeadStore, "export_csv", return_value=0):
                for limit in (200, 500):
                    job_id = web.start_search({"niche": "ремонт", "city": "Абинск", "limit": limit})
                    deadline = time.monotonic() + 5
                    while web.JOBS[job_id]["status"] in {"queued", "running", "waiting"} and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertEqual(web.JOBS[job_id]["status"], "cancelled")
                    web.JOBS.pop(job_id)
        self.assertEqual(received_limits, [200, 500])
        self.assertIn('name="limit" type="number" min="1" max="500"', web.PAGE_V2)

    def test_polygon_includes_boundary_but_not_outside_or_unknown(self):
        area = selection()
        self.assertTrue(area.contains((39.0, 45.1)))
        self.assertTrue(area.contains((38.9, 45.1)))
        self.assertFalse(area.contains((37.6, 55.7)))
        self.assertFalse(area.contains(None))

    def test_invalid_self_intersecting_polygon_rejected(self):
        with self.assertRaises(ValidationError):
            SearchArea(coordinates=[[(0, 0), (1, 1), (0, 1), (1, 0), (0, 0)]])

    def test_area_mode_does_not_require_city(self):
        params = SearchParams(niche="услуги", search_area=selection())
        self.assertEqual(params.city, "")
        with self.assertRaises(ValidationError):
            SearchParams(niche="услуги")

    def test_both_map_urls_carry_coordinates_without_city(self):
        agent = MapsBrowserAgent(AppConfig())
        params = SearchParams(niche="стройматериалы", search_area=selection())
        for source in ("2gis", "yandex"):
            url = agent._search_url(params, source)
            self.assertIn("39.0000000", url)
            self.assertIn("45.1000000", url)
            self.assertNotIn("krasnodar", url)

    def test_public_organization_does_not_match_substrings(self):
        for name in ("ГБУ Центр реабилитации", "МФЦ", "МБУ Спорт"):
            self.assertTrue(is_public_organization(name), name)
        for name in ("Тамбур", "Югбур", "Частный реабилитационный центр"):
            self.assertFalse(is_public_organization(name), name)

    def test_material_supplier_has_more_fit_than_recycling_intake(self):
        supplier = commercial_fit("Кубань", "Щебень и песок", "Доставка стройматериалов", has_contact=True, website_status="NO_WEBSITE")
        recycling = commercial_fit("Кубань", "Пункт приёма картона", "Приём вторсырья", has_contact=True, website_status="NO_WEBSITE")
        self.assertTrue(supplier.eligible)
        self.assertGreaterEqual(supplier.score, 70)
        self.assertTrue(supplier.reasons)
        self.assertFalse(recycling.eligible)
        self.assertFalse(commercial_fit("МФЦ", None, None).eligible)

    def test_packaging_manufacturer_is_not_recycling(self):
        self.assertTrue(commercial_fit("Картон", "Производство картонной упаковки", None, has_contact=True).eligible)

    def test_tab_counts_use_all_rows_not_visible_limit(self):
        with tempfile.TemporaryDirectory() as directory, closing(LeadStore(Path(directory) / "test.db")) as store:
            store.add_many([
                Lead(company_name="Подбор", city="Абинск", source="browser:2gis", source_url="https://2gis.ru/firm/1"),
                Lead(company_name="К связи", city="Абинск", source="browser:yandex", is_relevant=True, source_url="https://yandex.ru/maps/org/2"),
                Lead(company_name="Старый источник", city="Абинск", source="ruskuban"),
            ])
            stats = store.browser_stats()
            self.assertEqual((stats["candidates_count"], stats["relevant_count"]), (1, 1))
            store.set_relevant(1, True)
            self.assertEqual(store.browser_stats()["relevant_count"], 2)
            store.delete_browser_leads([1])
            self.assertEqual(store.browser_stats()["relevant_count"], 1)

    def test_discovery_does_not_permanently_mark_cards_as_reviewed(self):
        with tempfile.TemporaryDirectory() as directory, closing(LeadStore(Path(directory) / "test.db")) as store:
            url = "https://2gis.ru/firm/123"
            store.remember_browser_cards([url], "browser:2gis", "Абинск", "услуги")
            self.assertFalse(store.browser_card_seen(url, "new-policy"))
            store.record_browser_reviews([url], "new-policy")
            self.assertTrue(store.browser_card_seen(url, "new-policy"))
            self.assertFalse(store.browser_card_seen(url, "other-filters"))
            store.record_browser_reviews([url], "other-filters")
            self.assertEqual(store.browser_stats()["unique_reviewed"], 1)

    def test_coordinates_belong_to_company_not_map_viewport(self):
        soup = BeautifulSoup('<script type="application/ld+json">' + json.dumps([
            {"name": "Другая компания", "geo": {"longitude": 37.6, "latitude": 55.7}},
            {"name": "Щебень", "geo": {"longitude": 39.0, "latitude": 45.1}},
        ]) + '</script>', "html.parser")
        url = "https://2gis.ru/firm/123?m=37.6,55.7%2F13"
        self.assertEqual(company_point(soup, soup, url, "Щебень"), (39.0, 45.1))
        self.assertIsNone(company_point(soup, soup, url, "Неизвестная компания"))
        unrelated = BeautifulSoup('<div itemscope><meta itemprop="longitude" content="39"><meta itemprop="latitude" content="45.1"></div>', "html.parser")
        self.assertIsNone(company_point(unrelated, unrelated, url, "Щебень"))

    def test_card_identity_matches_legacy_reviews_and_saved_regional_urls(self):
        with tempfile.TemporaryDirectory() as directory, closing(LeadStore(Path(directory) / "test.db")) as store:
            legacy = "https://2gis.ru/krasnodar/firm/123/tab/reviews?campaign=old"
            store.conn.execute("INSERT INTO browser_card_reviews (url, scope_key, reviewed_at) VALUES (?, ?, ?)", (legacy, "policy", "2026-01-01"))
            store.conn.commit()
            self.assertTrue(store.browser_card_seen("https://2gis.ru/firm/123", "policy"))
            self.assertFalse(store.browser_card_seen("https://2gis.ru/firm/123", "other-filters"))
            store.record_browser_reviews(["https://2gis.ru/firm/123"], "other-filters")
            self.assertEqual(store.browser_stats()["unique_reviewed"], 1)
            store.upsert(Lead(company_name="Старое название", city="Абинск", source="browser:yandex", source_url="https://yandex.ru/maps/35/krasnodar/org/supplier/456/?from=search"))
            self.assertTrue(store.browser_card_seen("https://yandex.ru/maps/org/new_slug/456/reviews", "any-policy"))
            renamed = Lead(company_name="Новое название", city="Абинск", source="browser:yandex", source_url="https://yandex.ru/maps/org/new_slug/456")
            self.assertFalse(store.upsert(renamed))

    def test_failed_website_redirect_does_not_mean_no_site(self):
        agent = MapsBrowserAgent(AppConfig())
        soup = BeautifulSoup('<a href="https://redirect.2gis.com/example">Сайт</a>', "html.parser")
        with patch.object(agent, "_resolve_website", return_value=None):
            website, _, _, unresolved = agent._links(soup, "2gis", "https://2gis.ru/firm/123", None, BrowserSearchResult())
        self.assertIsNone(website)
        agent._links(BeautifulSoup("", "html.parser"), "2gis", "https://2gis.ru/firm/2", None, BrowserSearchResult())
        self.assertTrue(unresolved)

    def test_cancelled_accept_does_not_retire_unsaved_card(self):
        agent = MapsBrowserAgent(AppConfig())
        cancelled = threading.Event()
        lead = Lead(company_name="Поставщик", city="Абинск", source="browser:2gis", website_status="NO_WEBSITE")

        def accept(_):
            cancelled.set()
            return False

        result = BrowserSearchResult()
        page = type("Page", (), {"url": "https://2gis.ru/firm/1"})()
        with patch.object(agent, "_open", return_value=True), patch.object(agent, "_is_blocked", return_value=False), patch.object(agent, "_lead_from_card", return_value=lead), patch("lead_hunter.browser_source.time.sleep"):
            remembered = []
            agent._process_cards_on_page(page, None, ["https://2gis.ru/firm/1"], SearchParams(niche="услуги", city="Абинск"), "2gis", 1, False, result, lambda _: None, accept, cancelled.is_set, remembered.extend)
        self.assertEqual(remembered, [])
        self.assertEqual(result.leads, [])

    def test_unknown_website_score_is_not_a_weak_website(self):
        from lead_hunter.web import _matches_search_filters

        lead = Lead(company_name="Поставщик", city="Абинск", source="browser:2gis", website_score=None)
        self.assertFalse(_matches_search_filters(lead, {"stale": True}))
        with tempfile.TemporaryDirectory() as directory, closing(LeadStore(Path(directory) / "test.db")) as store:
            store.upsert(lead)
            self.assertEqual(store.browser_leads(filters={"stale": True}), [])

    def test_drawing_is_used_by_browser_parser_and_outside_never_analyzed(self):
        agent = MapsBrowserAgent(AppConfig())
        params = SearchParams(niche="стройматериалы", search_area=selection())
        page = type("Page", (), {"url": "https://2gis.ru/firm/1", "content": lambda _: '<h1>Щебень</h1><script type="application/ld+json">{"name":"Щебень","geo":{"longitude":37.6,"latitude":55.7}}</script>'})()
        result = BrowserSearchResult()
        with patch.object(agent, "_links") as links:
            self.assertIsNone(agent._lead_from_card(page, params, "2gis", None, result, lambda _: None))
            links.assert_not_called()
        self.assertEqual(result.rejection_counts, {"outside_area": 1})

    def test_search_saves_new_leads_incrementally_and_ignores_batch_duplicates(self):
        import lead_hunter.web as web

        class FakeBrowser:
            calls = 0

            def __init__(self, config):
                pass

            def search(self, params, **kwargs):
                FakeBrowser.calls += 1
                result = BrowserSearchResult()
                if FakeBrowser.calls > 4:
                    result.cancelled = True
                    return result
                for index in (1, 1, 2, 3, 4):
                    lead = Lead(
                        company_name=f"Стройматериалы {index}", city="Абинск",
                        address=f"Абинск, ул. Ленина, {index}", category="Щебень и песок",
                        phone=f"+7861000000{index}", website=f"https://supplier{index}.example" if index >= 3 else None,
                        source="browser:2gis", source_url=f"https://2gis.ru/firm/{index}",
                        website_status="WEBSITE_VERIFIED" if index >= 3 else "NO_WEBSITE", location_match=True, lead_score=55,
                    )
                    if kwargs["accept_lead"](lead):
                        result.leads.append(lead)
                    if len(result.leads) >= kwargs["limit"]:
                        break
                return result

        with tempfile.TemporaryDirectory() as directory:
            config = AppConfig(database_path=str(Path(directory) / "test.db"))
            with patch.object(web, "load_config", return_value=config), patch.object(web, "MapsBrowserAgent", FakeBrowser), patch.object(LeadStore, "export_csv", return_value=0):
                job_id = web.start_search({"niche": "стройматериалы", "city": "Абинск", "limit": 3})
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if web.JOBS[job_id]["status"] not in {"queued", "running"}:
                        break
                    time.sleep(.01)
                self.assertEqual(web.JOBS[job_id]["status"], "done", web.JOBS[job_id])
                self.assertEqual(web.JOBS[job_id]["inserted"], 3)
                self.assertEqual(web.JOBS[job_id]["duplicates"], 1)
                self.assertEqual(web.JOBS[job_id]["no_site_saved"], 1)
                self.assertEqual(web.JOBS[job_id]["rejected_no_site"], 1)
                with closing(LeadStore(Path(config.database_path))) as store:
                    self.assertEqual(len(store.all()), 3)
                    self.assertTrue(all(row["business_opportunity_score"] >= 55 for row in store.all()))
                web.JOBS.pop(job_id)

    def test_final_priority_is_filtered_before_saving(self):
        import lead_hunter.web as web

        class FakeBrowser:
            def __init__(self, config):
                pass

            def search(self, params, **kwargs):
                result = BrowserSearchResult()
                for index, status in enumerate(("WEBSITE_UNCERTAIN", "WEBSITE_VERIFIED"), start=1):
                    lead = Lead(company_name=f"Поставщик {index}", city="Абинск", address=f"Абинск, дом {index}", category="Щебень", phone=f"+7861000000{index}", website=f"https://supplier{index}.example", source="browser:2gis", source_url=f"https://2gis.ru/firm/{index}", website_status=status, lead_priority="HIGH", location_match=True)
                    if kwargs["accept_lead"](lead):
                        result.leads.append(lead)
                return result

        with tempfile.TemporaryDirectory() as directory:
            config = AppConfig(database_path=str(Path(directory) / "test.db"))
            with patch.object(web, "load_config", return_value=config), patch.object(web, "MapsBrowserAgent", FakeBrowser), patch.object(LeadStore, "export_csv", return_value=0):
                job_id = web.start_search({"niche": "щебень", "city": "Абинск", "limit": 1, "search_filters": {"priority": "HIGH"}})
                deadline = time.monotonic() + 5
                while web.JOBS[job_id]["status"] in {"queued", "running", "waiting"} and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(web.JOBS[job_id]["status"], "done")
                with closing(LeadStore(Path(config.database_path))) as store:
                    self.assertEqual([(row["company_name"], row["lead_priority"]) for row in store.all()], [("Поставщик 2", "HIGH")])
                web.JOBS.pop(job_id)

    def test_quota_exhaustion_waits_without_reopening_deferred_cards(self):
        import lead_hunter.web as web

        class FakeBrowser:
            calls = 0
            opened = 0

            def __init__(self, config):
                pass

            def search(self, params, **kwargs):
                FakeBrowser.calls += 1
                result = BrowserSearchResult()
                for index in (1, 2):
                    url = f"https://2gis.ru/firm/{index}"
                    if kwargs["is_card_seen"](url):
                        continue
                    FakeBrowser.opened += 1
                    lead = Lead(company_name=f"Поставщик {index}", city="Абинск", address=f"Абинск, дом {index}", category="Щебень", phone=f"+7861000000{index}", source="browser:2gis", source_url=url, website_status="NO_WEBSITE", location_match=True)
                    if kwargs["accept_lead"](lead):
                        result.leads.append(lead)
                return result

        pauses = []
        original_wait = web._wait_for_search_retry

        def wait_then_cancel(job_id, should_stop, delay):
            pauses.append(delay)
            original_wait(job_id, lambda: True, delay)
            self.assertEqual(web.JOBS[job_id]["status"], "waiting")
            self.assertEqual(web.JOBS[job_id]["inserted"], 1)
            web.JOBS[job_id]["cancel_requested"] = True

        with tempfile.TemporaryDirectory() as directory:
            config = AppConfig(database_path=str(Path(directory) / "test.db"))
            with patch.object(web, "load_config", return_value=config), patch.object(web, "MapsBrowserAgent", FakeBrowser), patch.object(LeadStore, "export_csv", return_value=0), patch.object(web, "_wait_for_search_retry", side_effect=wait_then_cancel):
                job_id = web.start_search({"niche": "щебень", "city": "Абинск", "limit": 2})
                deadline = time.monotonic() + 5
                while web.JOBS[job_id]["status"] in {"queued", "running", "waiting"} and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(web.JOBS[job_id]["status"], "cancelled", web.JOBS[job_id])
                self.assertEqual(FakeBrowser.calls, 2)
                self.assertEqual(FakeBrowser.opened, 2)
                self.assertEqual(pauses, [30])
                web.JOBS.pop(job_id)


if __name__ == "__main__":
    unittest.main()
