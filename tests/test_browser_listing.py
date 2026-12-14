"""Public DOM fixtures only. Opt in to opening real browser windows with PAXOM_BROWSER_QA=1."""
import os
import sys
import unittest
from unittest.mock import Mock, call, patch

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from lead_hunter.browser_source import BrowserSearchResult, MapsBrowserAgent
from lead_hunter.config import AppConfig, load_config
from lead_hunter.models import SearchParams


class NavigationTests(unittest.TestCase):
    @patch("lead_hunter.browser_source.sys.platform", "win32")
    def test_edge_is_last_launch_option_only(self):
        agent = MapsBrowserAgent(AppConfig(browser={"engine": "yandex", "yandex_executable_path": __file__}))
        for visible in (True, False):
            options = {"headless": not visible, "slow_mo": 0}
            launches = [call(executable_path=__file__, **options), call(**options), call(channel="msedge", **options)]
            for failures in range(4):
                with self.subTest(visible=visible, failures=failures):
                    playwright, browser = Mock(), Mock()
                    launch = playwright.chromium.launch
                    launch.side_effect = [PlaywrightError("missing")] * failures + [browser]
                    if failures == 3:
                        with self.assertRaises(PlaywrightError):
                            agent._launch_browser(playwright, visible, Mock())
                    else:
                        self.assertIs(agent._launch_browser(playwright, visible, Mock()), browser)
                    self.assertEqual(launch.call_args_list, launches[:failures + 1])

    @patch("lead_hunter.browser_source.sys.platform", "linux")
    def test_no_windows_fallback_on_other_platforms(self):
        agent = MapsBrowserAgent(AppConfig(browser={"engine": "yandex"}))
        playwright = Mock()
        playwright.chromium.launch.side_effect = PlaywrightError("missing")
        with self.assertRaises(PlaywrightError):
            agent._launch_browser(playwright, False, Mock())
        playwright.chromium.launch.assert_called_once_with(headless=True, slow_mo=0)

    def test_protection_appearing_during_card_wait_stops_retries(self):
        agent = MapsBrowserAgent(AppConfig())
        result = BrowserSearchResult()
        page = Mock()
        page.goto.return_value.status = 200
        page.title.side_effect = ["Company", "Captcha", "Captcha"]
        page.content.return_value = ""
        page.wait_for_function.side_effect = PlaywrightTimeoutError("not ready")
        self.assertFalse(agent._open(page, "https://2gis.ru/firm/1", result))
        self.assertTrue(result.blocked)
        page.goto.assert_called_once()
        page.wait_for_timeout.assert_not_called()
        self.assertEqual(result.stats["navigation_retries"], 0)

    def test_visible_card_can_wait_for_manual_confirmation_without_reloading(self):
        agent = MapsBrowserAgent(AppConfig())
        agent._visible = True
        result, page = BrowserSearchResult(), Mock()
        page.goto.return_value.status = 200
        with patch.object(agent, "_is_blocked", side_effect=[True, True, False]):
            self.assertTrue(agent._open(page, "https://2gis.ru/firm/1", result))
        page.wait_for_timeout.assert_called_once_with(2000)
        page.goto.assert_called_once()
        self.assertFalse(result.blocked)


class FixtureAgent(MapsBrowserAgent):
    def __init__(self, listing_status=200, card_status=200):
        super().__init__(load_config())
        self.listing_status = listing_status
        self.card_status = card_status
        self.requests = []
        self.probes = 0

    def _result_state(self, page, source):
        self.probes += 1
        return super()._result_state(page, source)

    def _new_context(self, browser):
        context = super()._new_context(browser)

        def serve(route):
            url = route.request.url
            if route.request.resource_type != "document":
                return route.abort()
            prefix = "/firm/" if self._source == "2gis" else "/maps/org/"
            if prefix in url:
                self.requests.append(url.split(prefix)[-1])
                return route.fulfill(status=self.card_status, content_type="text/html",
                                     body='<main><h1>Supplier</h1><div itemprop="address">Test city, Main 1</div></main>')
            self.requests.append("listing")
            route.fulfill(status=self.listing_status, content_type="text/html; charset=utf-8", body=f"""
                <div data-testid="search-results" style="height:200px;overflow:auto">
                  <div><a href="{prefix}1">Paid</a><span class="advert">Ad</span></div>
                  <div><a href="{prefix}2">Supplier</a></div>
                  <div role="status">&#1050;&#1086;&#1085;&#1077;&#1094; &#1089;&#1087;&#1080;&#1089;&#1082;&#1072;</div>
                </div>""")

        context.route("**/*", serve)
        return context


@unittest.skipUnless(os.getenv("PAXOM_BROWSER_QA") == "1", "opt-in browser windows")
class BrowserListingTests(unittest.TestCase):
    params = SearchParams(city="Test city", niche="suppliers")

    @unittest.skipUnless(sys.platform == "win32", "Windows Edge")
    def test_installed_edge_with_both_other_browsers_unavailable(self):
        agent = MapsBrowserAgent(AppConfig(browser={"engine": "yandex"}))
        with sync_playwright() as playwright:
            launch = playwright.chromium.launch

            def missing_chromium(**options):
                if "channel" not in options:
                    raise PlaywrightError("Chromium not installed")
                return launch(**options)

            with patch.object(playwright.chromium, "launch", side_effect=missing_chromium) as attempted:
                for visible in (False, True):
                    browser = agent._launch_browser(playwright, visible, Mock())
                    try:
                        self.assertEqual(attempted.call_args.kwargs["channel"], "msedge")
                        page = browser.new_page()
                        page.set_content("<title>Edge fixture</title>")
                        self.assertEqual(page.title(), "Edge fixture")
                    finally:
                        browser.close()

    def test_two_pending_cards_blocked_before_listing(self):
        for visible in (False, True):
            with self.subTest(visible=visible):
                agent = FixtureAgent(card_status=429)
                remembered = []
                result = agent.search(self.params, "2gis", workers=2, visible=visible,
                                      pending_urls=["https://2gis.ru/firm/1", "https://2gis.ru/firm/2"],
                                      remember_cards=remembered.extend)
                self.assertTrue(result.blocked)
                self.assertEqual(result.stats["query_outcomes"], {"resume": "blocked"})
                self.assertEqual(result.stats["browser_launches"], 2)
                self.assertEqual(result.stats["blocked_resume"], 1)
                self.assertEqual(result.stats["resume_attempted"], len(agent.requests))
                self.assertEqual(result.stats["http_429"], len(agent.requests))
                self.assertNotIn("listing", agent.requests)
                self.assertEqual(remembered, [])
                self.assertIn("HTTP 429", result.messages[-1])

    def test_promotion_is_local_to_one_row_in_both_modes(self):
        for source in ("2gis", "yandex"):
            for visible in (False, True):
                with self.subTest(source=source, visible=visible):
                    agent = FixtureAgent()
                    result = agent.search(self.params, source, visible=visible, normal_cards_only=True)
                    self.assertEqual(agent.requests, ["listing", "2"])
                    self.assertEqual(result.cards_opened, 1)
                    self.assertEqual(result.stats["cards_processed"], 1)
                    self.assertEqual(agent.probes, 1)

    def test_restricted_listing_or_first_card_stops_in_both_modes(self):
        for visible in (False, True):
            for listing, card in ((429, 200), (200, 403)):
                with self.subTest(visible=visible, listing=listing, card=card):
                    agent = FixtureAgent(listing, card)
                    remembered = []
                    result = agent.search(self.params, "yandex", visible=visible, normal_cards_only=False,
                                          remember_cards=remembered.extend)
                    self.assertTrue(result.blocked)
                    self.assertEqual(result.stats["query_outcomes"], {"suppliers": "blocked"})
                    self.assertEqual(result.stats["navigation_retries"], 0)
                    self.assertEqual(result.stats["blocked_listing" if listing == 429 else "blocked_card"], 1)
                    self.assertEqual(remembered, [])
                    self.assertEqual(agent.requests, ["listing"] if listing == 429 else ["listing", "1"])
                    self.assertIn(f"HTTP {max(listing, card)}", result.messages[-1])
