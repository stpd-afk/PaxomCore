"""Provider regression tests: synthetic HTML only, no live queries or saved contacts."""
import json
import os
import unittest
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from lead_hunter.browser_source import BrowserSearchResult, MapsBrowserAgent
from lead_hunter.config import AppConfig
from lead_hunter.models import SearchParams


class ProviderStatusTests(unittest.TestCase):
    def test_late_challenge_in_background_stops_without_reload(self):
        agent = MapsBrowserAgent(AppConfig())
        agent._source = "2gis"
        result, page = BrowserSearchResult(), Mock()
        with patch.object(agent, "_is_blocked", side_effect=[False, True, True]), \
             patch.object(agent, "_wait_for_cards", return_value=True):
            self.assertFalse(agent._listing_ready(page, "2gis", False, Mock(), None, result))
        self.assertTrue(result.blocked)
        self.assertEqual(result.stats["blocked_listing"], 1)
        page.wait_for_timeout.assert_not_called()
        page.goto.assert_not_called()
        agent._finish(result, Mock())
        self.assertIn("с окном браузера", result.messages[-1])

    def test_visible_late_challenge_waits_once_for_user_without_refresh(self):
        agent = MapsBrowserAgent(AppConfig())
        result, page = BrowserSearchResult(), Mock()
        with patch.object(agent, "_is_blocked", side_effect=[False, True, True, False, False, False]), \
             patch.object(agent, "_wait_for_cards", return_value=True) as waited:
            self.assertTrue(agent._listing_ready(page, "2gis", True, Mock(), None, result))
        self.assertFalse(result.blocked)
        self.assertEqual(waited.call_count, 2)
        page.wait_for_timeout.assert_called_once_with(2000)
        page.goto.assert_not_called()

    def test_429_is_not_a_request_to_switch_browser_mode(self):
        agent = MapsBrowserAgent(AppConfig())
        agent._source = "yandex"
        result = BrowserSearchResult()
        result.mark_blocked("listing", 429)
        agent._finish(result, Mock())
        self.assertIn("HTTP 429", result.messages[-1])
        self.assertIn("позже", result.messages[-1])
        self.assertNotIn("с окном", result.messages[-1])

    def test_blank_sidebar_without_explicit_end_is_not_empty(self):
        agent = MapsBrowserAgent(AppConfig())
        state = dict(root_found=True, end=False, cards=[], at_bottom=True, ids=[], loading=False)
        result = BrowserSearchResult()
        with patch.object(agent, "_result_state", return_value=state), \
             patch.object(agent, "_is_blocked", return_value=False), \
             patch.object(agent, "_scroll_results", return_value=False), \
             patch.object(agent, "_wait_result_growth", return_value=False), \
             patch.object(agent, "_next_results_page", return_value=False):
            self.assertEqual(list(agent._iter_card_urls(Mock(url="https://2gis.ru/search/"), "2gis", result=result)), [])
        self.assertEqual(agent._query_outcome, "container_missing")

    def test_unverified_site_never_supplies_missing_contact_or_replaces_card(self):
        agent = MapsBrowserAgent(AppConfig())
        entity = {
            "name": "Сервис", "url": "https://site.example/",
            "address": {"addressLocality": "Краснодар", "streetAddress": "Тестовая, 1"},
            "aggregateRating": {"ratingValue": "4,8", "reviewCount": "16", "ratingCount": 93},
        }
        page = Mock(url="https://2gis.ru/krasnodar/firm/101")
        page.content.return_value = (
            '<article><h1>Сервис</h1><a href="/geo/81">Тестовая, 1</a><button>Все 3 филиала</button>'
            '<a href="mailto:card@example.test">Email</a></article>'
            '<script type="application/ld+json">' + json.dumps(entity) + '</script>'
        )
        external = {
            "website_status": "WEBSITE_UNCERTAIN", "discovered_phone": "+79990000001",
            "discovered_social_links": "https://vk.com/unverified", "discovered_email": "other@example.test",
        }
        with patch("lead_hunter.browser_source.WebsiteAnalyzer.analyze", return_value=external):
            lead = agent._lead_from_card(page, SearchParams(city="Краснодар", niche="автосервис"), "2gis",
                                         Mock(), BrowserSearchResult(), Mock())
        self.assertIsNone(lead.phone)
        self.assertIsNone(lead.social_links)
        self.assertEqual(lead.email, "card@example.test")
        self.assertEqual(lead.enrichment_status, "partial")
        self.assertEqual((lead.branch_count, lead.rating, lead.reviews_count), (3, 4.8, 16))

    def test_invalid_or_incomparable_rating_is_not_invented(self):
        for rating in ({"ratingCount": 80}, {"ratingValue": 4, "bestRating": 10},
                       {"ratingValue": "nan", "reviewCount": "-12"}):
            self.assertEqual(MapsBrowserAgent._ratings({"aggregateRating": rating}), {})

    def test_refused_contact_links_stop_further_requests_and_distinguish_provider(self):
        agent = MapsBrowserAgent(AppConfig())
        html = BeautifulSoup('<a href="https://link.2gis.ru/first">Сайт</a>'
                             '<a href="https://link.2gis.ru/second">Сайт</a>', "html.parser")
        for final_url, provider_blocked in (("https://link.2gis.ru/first", True),
                                             ("https://company.example/", False)):
            with self.subTest(final_url=final_url):
                result, context = BrowserSearchResult(), Mock()
                page = context.new_page.return_value
                page.url = final_url
                page.goto.return_value.status = 429
                site, *_ = agent._links(html, "2gis", "https://2gis.ru/firm/1", context, result)
                self.assertIsNone(site)
                self.assertEqual(result.blocked, provider_blocked)
                self.assertEqual(result.stats["http_429"], int(provider_blocked))
                page.goto.assert_called_once()
                page.close.assert_called_once()


@unittest.skipUnless(os.environ.get("PAXOM_BROWSER_QA") == "1", "requires a local browser")
class HeadlessDOMTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent = MapsBrowserAgent(AppConfig())
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        browser = cls.agent._launch_browser(pw, False, lambda _: None)
        cls.addClassCleanup(browser.close)
        context = cls.agent._new_context(browser)
        cls.addClassCleanup(context.close)
        context.route("**/*", lambda route: route.abort())
        cls.page = context.new_page()

    def test_robots_metadata_is_not_access_denial(self):
        self.page.set_content('<meta name="robots" content="index"><script>let robots="captcha";</script>'
                              '<div>Проверка автомобилей</div>')
        self.assertFalse(self.agent._is_blocked(self.page))
        for html in ("<h1>Доступ ограничен</h1>", "<section>Подтвердите, что вы не робот</section>",
                     '<div id="captcha">Check</div>', '<h1>Access denied</h1>'):
            self.page.set_content(html)
            self.assertTrue(self.agent._is_blocked(self.page))

    def test_static_2gis_list_keeps_only_visible_company_links(self):
        self.page.set_content("""
           <main><div role="list">
             <div><a href="https://2gis.ru/krasnodar/firm/800">Лидер</a>
                  <a href="https://2gis.ru/geo/444">Адрес</a></div>
             <a href="https://not2gis.ru/firm/11">Не карточка</a>
             <a href="https://2gis.ru/firm/14" hidden>Скрытая</a>
             <a href="https://2gis.ru/firm/800/tab/reviews">Отзывы</a>
           </div></main>""")
        state = self.agent._result_state(self.page, "2gis")
        self.assertEqual(state["ids"], ["firm:800"])
        self.assertEqual(self.agent._card_urls(state, True), ["https://2gis.ru/krasnodar/firm/800"])

    def test_empty_yandex_scroller_does_not_win_over_results(self):
        self.page.set_content("""
          <div class="scroll__container" style="height:90px;overflow:auto"></div>
          <div class="search-list-view">
            <div><a href="https://yandex.ru/maps/org/acme/12/">Платная</a><span class="advert"></span></div>
            <div><a href="https://yandex.ru/maps/org/13/">Гараж</a></div>
          </div>""")
        self.assertTrue(self.agent._wait_for_cards(self.page, "yandex"))
        state = self.agent._result_state(self.page, "yandex")
        self.assertEqual(state["ids"], ["org:12", "org:13"])
        self.assertEqual(self.agent._card_urls(state, True), ["https://yandex.ru/maps/org/13/"])

    def test_explicit_empty_message_is_terminal(self):
        self.page.set_content('<div role="feed">По вашему запросу ничего не нашлось</div>')
        self.assertTrue(self.agent._result_state(self.page, "2gis")["end"])
