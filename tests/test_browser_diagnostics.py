"""Offline QA contracts: no real browser, network access, or database writes."""

import threading
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, Mock, patch

from bs4 import BeautifulSoup
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from lead_hunter.browser_source import BrowserSearchResult, MapsBrowserAgent
from lead_hunter.config import AppConfig
from lead_hunter.lead_rules import canonical_card_url
from lead_hunter.map_dom import CARD_READY
from lead_hunter.models import Lead, SearchParams


def card_url(number, source="2gis"):
    if source == "yandex":
        return f"https://yandex.ru/maps/org/supplier/{number}/"
    return f"https://2gis.ru/firm/{number}"


def result_state(**overrides):
    state = {
        "root_found": True, "end": False, "error": None,
        "loading": False, "at_bottom": True, "ids": [], "cards": [],
    }
    state.update(overrides)
    return state


def make_lead(url):
    return Lead(company_name="Repair supplier", city="Test city", source_url=url,
                source="browser:2gis", website_status="NO_WEBSITE")


ABINSK = "\u0410\u0431\u0438\u043d\u0441\u043a"
MOSCOW = "\u041c\u043e\u0441\u043a\u0432\u0430"
MATERIALS = "\u0421\u0442\u0440\u043e\u0439\u043c\u0430\u0442\u0435\u0440\u0438\u0430\u043b\u044b"
OWN_STREET = "\u041d\u0430\u0431\u0435\u0440\u0435\u0436\u043d\u0430\u044f, 5"
PUBLIC_ORGANIZATION = "\u041c\u0424\u0426"
PUBLIC_SITE_REDIRECT = "https://link.2gis.ru/public/opaque-site"
PUBLIC_SOCIAL_REDIRECT = "https://link.2gis.ru/public/opaque-social"


def company_fixture(city=ABINSK, name="Fixture supplier", category=MATERIALS,
                    website=False, social=False):
    """Synthetic public DOM only; deliberately contains no real tracking payloads."""
    title = (f'<meta property="og:title" content="{name}, {city} &#8212; 2&#1043;&#1048;&#1057;">'
             if city else "")
    site = f'<a href="{PUBLIC_SITE_REDIRECT}">www.supplier.example</a>' if website else ""
    social_link = f'<a href="{PUBLIC_SOCIAL_REDIRECT}">Telegram</a>' if social else ""
    return f"""<!doctype html><html><head>{title}</head><body>
        <aside class="advertisement">
          <div class="ad-address">{MOSCOW}, Advertiser street, 99</div>
          <a href="tel:+74950000000">Advertiser phone</a>
          <a href="mailto:advertiser@example.test">Advertiser email</a>
          <a href="https://advertiser.example/">www.advertiser.example</a>
        </aside>
        <article id="company"><header><h1>{name}</h1></header>
          <small class="ad-address">{MOSCOW}, Advertiser legal footnote, 99</small>
          <a href="/abinsk/geo/900000001">{OWN_STREET}</a>
          <a href="/abinsk/rubrics/123">{category}</a>
          <a href="tel:+78610000001">Company phone</a>
          <a href="mailto:office@supplier.example">Company email</a>
          {site}{social_link}
          <a href="https://redirect.2gis.com/api?language=ru">API 2GIS</a>
        </article>
        <footer class="address">{MOSCOW}, Footer street, 12</footer>
        </body></html>"""


@contextmanager
def fake_browsers(agent):
    """Keep the real search/coordinator/read-card paths; replace browser I/O only."""
    def context(browser):
        value = Mock()

        def page():
            value = Mock(url="about:blank")
            value.title.return_value = ""
            value.content.return_value = ""

            def goto(url, **kwargs):
                value.url = url
                return Mock(status=200)

            value.goto.side_effect = goto
            return value

        value.new_page.side_effect = page
        return value

    with ExitStack() as stack:
        stack.enter_context(patch("lead_hunter.browser_source.sync_playwright", return_value=MagicMock()))
        stack.enter_context(patch.object(agent, "_launch_browser", side_effect=lambda *args: Mock()))
        stack.enter_context(patch.object(agent, "_new_context", side_effect=context))
        yield


class NavigationDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.agent = MapsBrowserAgent(AppConfig(browser={"navigation_retries": 2}))
        self.page = Mock()
        self.result = BrowserSearchResult()
        logger = patch("lead_hunter.browser_source.logger")
        logger.start()
        self.addCleanup(logger.stop)

    def test_protection_status_stops_without_retry_or_readiness_probe(self):
        # Authentication is required for 401: stop rather than scan the next card.
        for status in (401, 403, 429):
            with self.subTest(status=status):
                page, result = Mock(), BrowserSearchResult()
                page.goto.return_value.status = status
                self.assertFalse(self.agent._open(page, card_url(1), result))
                self.assertTrue(result.blocked)
                self.assertEqual(result.stats[f"http_{status}"], 1)
                self.assertEqual(result.stats["errors"], 1)
                self.assertEqual(result.stats["navigation_retries"], 0)
                page.goto.assert_called_once()
                page.wait_for_function.assert_not_called()
                page.wait_for_timeout.assert_not_called()

    def test_other_client_errors_skip_without_retry(self):
        for status in (400, 404, 410, 422):
            with self.subTest(status=status):
                page, result = Mock(), BrowserSearchResult()
                page.goto.return_value.status = status
                self.assertFalse(self.agent._open(page, card_url(1), result))
                self.assertFalse(result.blocked)
                self.assertEqual(result.stats["errors"], 1)
                self.assertEqual(result.stats["navigation_retries"], 0)
                page.goto.assert_called_once()
                page.wait_for_function.assert_not_called()

    def test_server_error_then_success_counts_only_failed_attempts(self):
        self.page.goto.side_effect = [Mock(status=503), Mock(status=500), Mock(status=200)]
        self.assertTrue(self.agent._open(self.page, "https://example.test/", self.result))
        self.assertEqual(self.page.goto.call_count, 3)
        self.assertEqual(self.result.stats["navigation_retries"], 2)
        self.assertEqual(self.result.stats["errors"], 2)
        self.assertEqual(self.result.stats["timeouts"], 0)
        self.assertFalse(self.result.blocked)

    def test_repeated_server_errors_are_bounded(self):
        self.page.goto.return_value.status = 503
        self.assertFalse(self.agent._open(self.page, "https://example.test/", self.result))
        self.assertEqual(self.page.goto.call_count, 3)
        self.assertEqual(self.result.stats["navigation_retries"], 2)
        self.assertEqual(self.result.stats["errors"], 3)
        self.assertFalse(self.result.blocked)

    def test_timeout_and_transport_error_have_distinct_counters(self):
        self.page.goto.side_effect = [PlaywrightTimeoutError("slow"), PlaywrightError("reset"), Mock(status=200)]
        self.assertTrue(self.agent._open(self.page, "https://example.test/", self.result))
        self.assertEqual(self.result.stats["navigation_retries"], 2)
        self.assertEqual(self.result.stats["errors"], 2)
        self.assertEqual(self.result.stats["timeouts"], 1)

    def test_zero_retries_is_respected(self):
        self.agent.config.browser["navigation_retries"] = 0
        self.page.goto.return_value.status = 503
        self.assertFalse(self.agent._open(self.page, "https://example.test/", self.result))
        self.page.goto.assert_called_once()
        self.page.wait_for_timeout.assert_not_called()
        self.assertEqual(self.result.stats["navigation_retries"], 0)

    def test_cancel_before_navigation_does_not_touch_page(self):
        self.assertFalse(self.agent._open(self.page, card_url(1), self.result, lambda: True))
        self.assertTrue(self.result.cancelled)
        self.assertEqual(self.result.stats["errors"], 0)
        self.page.goto.assert_not_called()
        self.page.wait_for_timeout.assert_not_called()

    def test_cancel_after_timeout_prevents_backoff_and_retry(self):
        cancelled = threading.Event()

        def timeout(*args, **kwargs):
            cancelled.set()
            raise PlaywrightTimeoutError("slow")

        self.page.goto.side_effect = timeout
        self.assertFalse(self.agent._open(self.page, card_url(1), self.result, cancelled.is_set))
        self.assertTrue(self.result.cancelled)
        self.assertEqual(self.result.stats["timeouts"], 1)
        self.assertEqual(self.result.stats["navigation_retries"], 0)
        self.page.goto.assert_called_once()
        self.page.wait_for_timeout.assert_not_called()

    def test_cancel_during_backoff_prevents_next_attempt(self):
        cancelled = threading.Event()
        self.page.title.return_value = "Unavailable"
        self.page.content.return_value = ""
        self.page.goto.return_value.status = 503
        self.page.wait_for_timeout.side_effect = lambda _: cancelled.set()
        self.assertFalse(self.agent._open(self.page, card_url(1), self.result, cancelled.is_set))
        self.assertTrue(self.result.cancelled)
        self.assertEqual(self.result.stats["navigation_retries"], 0)
        self.page.goto.assert_called_once()
        self.assertEqual(self.page.wait_for_timeout.call_count, 1)
        self.assertLessEqual(self.page.wait_for_timeout.call_args.args[0], 100)

    def test_cancel_during_successful_navigation_prevents_readiness_work(self):
        cancelled = threading.Event()

        def goto(*args, **kwargs):
            cancelled.set()
            return Mock(status=200)

        self.page.goto.side_effect = goto
        with patch.object(self.agent, "_is_blocked", return_value=False):
            self.assertFalse(self.agent._open(self.page, card_url(1), self.result, cancelled.is_set))
        self.assertTrue(self.result.cancelled)
        self.page.goto.assert_called_once()
        self.page.wait_for_function.assert_not_called()

    def test_search_stop_callback_is_used_when_optional_argument_omitted(self):
        self.agent._stop_check = lambda: True
        self.assertFalse(self.agent._open(self.page, card_url(1), self.result))
        self.assertTrue(self.result.cancelled)
        self.page.goto.assert_not_called()

    def test_successful_card_navigation_waits_for_state_not_fixed_delay(self):
        for source in ("2gis", "yandex"):
            with self.subTest(source=source):
                page = Mock()
                page.goto.return_value.status = 200
                with patch.object(self.agent, "_is_blocked", return_value=False):
                    self.assertTrue(self.agent._open(page, card_url(1, source), BrowserSearchResult()))
                self.assertEqual(page.wait_for_function.call_args.args[0], CARD_READY)
                page.wait_for_timeout.assert_not_called()

    def test_card_readiness_timeouts_are_bounded_and_counted(self):
        self.page.goto.return_value.status = 200
        self.page.wait_for_function.side_effect = PlaywrightTimeoutError("card not ready")
        with patch.object(self.agent, "_is_blocked", return_value=False):
            self.assertFalse(self.agent._open(self.page, card_url(1), self.result))
        self.assertEqual(self.page.goto.call_count, 3)
        self.assertEqual(self.result.stats["timeouts"], 3)
        self.assertEqual(self.result.stats["navigation_retries"], 2)


class SearchDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.agent = MapsBrowserAgent(AppConfig(browser={"card_pause_ms": 0}))
        self.params = SearchParams(niche="repair", city="Test city")
        logger = patch("lead_hunter.browser_source.logger")
        logger.start()
        self.addCleanup(logger.stop)

    def search(self, state, parser, **kwargs):
        with fake_browsers(self.agent), patch.object(self.agent, "_result_state", return_value=state), patch.object(self.agent, "_lead_from_card", side_effect=parser):
            return self.agent.search(self.params, "2gis", visible=False, **kwargs)

    def test_parse_failure_stays_unreviewed_and_next_card_runs_in_both_modes(self):
        for workers in (1, 2):
            with self.subTest(workers=workers):
                urls = [card_url(n) for n in range(1, 5)]
                remembered, accepted, snapshots = [], [], []

                def parser(page, params, source, context, local, report):
                    if page.url == urls[0]:
                        local.permanent_rejection = True
                        raise PlaywrightError("execution context destroyed")
                    return make_lead(page.url)

                def accept(lead):
                    accepted.append(lead.source_url)
                    return True

                state = result_state(end=True, cards=[{"href": url} for url in urls])
                result = self.search(state, parser, workers=workers, remember_cards=remembered.extend,
                                     accept_lead=accept, on_metrics=snapshots.append)
                self.assertCountEqual(accepted, urls[1:])
                self.assertCountEqual(remembered, urls[1:])
                self.assertEqual(len(result.leads), 3)
                self.assertEqual(result.cards_opened, 4)
                self.assertEqual(result.skipped, 1)
                for key, expected in {"cards_attempted": 4, "cards_processed": 3,
                                      "parse_errors": 1, "errors": 1, "timeouts": 0}.items():
                    self.assertEqual(result.stats[key], expected, key)
                    self.assertEqual(snapshots[-1][key], expected, key)
                self.assertEqual(result.stats["query_outcomes"], {"repair": "end"})

    def test_metrics_and_callbacks_are_coordinator_only_without_duplicates(self):
        coordinator = threading.get_ident()
        for workers in (1, 2):
            with self.subTest(workers=workers):
                urls = [card_url(n) for n in range(1, 4)]
                alias = "https://2gis.ru/krasnodar/firm/1/tab/reviews?from=maps"
                state = result_state(end=True, cards=[{"href": url} for url in [*urls, alias]])
                discovered, completed, snapshots, remembered, accepted, threads = [], [], [], [], [], []

                def discovered_callback(url, query):
                    threads.append(threading.get_ident())
                    discovered.append((canonical_card_url(url), query))

                def complete(query, reason):
                    threads.append(threading.get_ident())
                    completed.append((query, reason))

                def metrics(snapshot):
                    threads.append(threading.get_ident())
                    snapshots.append(snapshot)

                def accept(lead):
                    threads.append(threading.get_ident())
                    accepted.append(lead.source_url)
                    return lead.source_url != urls[-1]

                def remember(values):
                    threads.append(threading.get_ident())
                    remembered.extend(values)

                result = self.search(state, lambda page, *args: make_lead(page.url), workers=workers,
                                     discovery=True, discovery_queries=["one", "two"],
                                     on_discovered=discovered_callback, on_query_complete=complete,
                                     on_metrics=metrics, accept_lead=accept, remember_cards=remember)
                self.assertEqual(discovered, [(url, "one") for url in urls])
                self.assertEqual(completed, [("one", "end"), ("two", "end")])
                self.assertCountEqual(accepted, urls)
                self.assertCountEqual(remembered, urls)
                self.assertEqual(set(threads), {coordinator})
                expected = {"cards_found": 6, "unique_organizations": 3, "duplicates_skipped": 3,
                            "cards_attempted": 3, "cards_processed": 3, "errors": 0, "parse_errors": 0}
                for key, value in expected.items():
                    self.assertEqual(result.stats[key], value, key)
                    self.assertEqual(snapshots[-1][key], value, key)
                self.assertEqual(result.discovered, 3)
                self.assertEqual(result.duplicates, 3)
                self.assertEqual(len(result.leads), 2)
                self.assertEqual(snapshots[-1]["phase"], "finished")
                self.assertEqual(sum(s["phase"] == "finished" for s in snapshots), 1)
                for snapshot in snapshots:
                    self.assertEqual(snapshot["source"], "2gis")
                    for key in ("listing_seconds", "card_seconds", "website_seconds", "avg_card_seconds",
                                "elapsed_seconds", "new_leads", "leads_per_minute"):
                        self.assertGreaterEqual(snapshot[key], 0, key)
                self.assertEqual(snapshots[-1]["new_leads"], 2)

    def test_old_search_call_can_omit_all_new_callbacks(self):
        result = self.search(result_state(end=True), lambda *args: self.fail("unexpected parser"))
        self.assertEqual(result.leads, [])
        self.assertEqual(result.stats["query_outcomes"], {"repair": "empty"})

    def test_resume_then_listing_share_deduplication_and_limit(self):
        urls = [card_url(i) for i in range(1, 4)]
        state = result_state(end=True, cards=[{"href": url} for url in urls])
        for workers in (1, 2):
            with self.subTest(workers=workers):
                discovered = []
                result = self.search(state, lambda page, *args: make_lead(page.url),
                                     workers=workers, pending_urls=iter(urls[:2]), limit=3,
                                     on_discovered=lambda url, query: discovered.append((url, query)))
                self.assertEqual(discovered, [(urls[0], "resume"), (urls[1], "resume"), (urls[2], "repair")])
                self.assertEqual(result.stats["resume_attempted"], 2)
                self.assertEqual(result.stats["cards_attempted"], 3)
                self.assertEqual(result.stats["duplicates_skipped"], 2)
                self.assertEqual(result.stats["query_outcomes"], {"repair": "limit"})
                self.assertCountEqual([lead.source_url for lead in result.leads], urls)

    def test_failed_query_navigation_pauses_batch_after_two_without_cursor_ack(self):
        completed, discovered, remembered = Mock(), Mock(), Mock()
        snapshots = []
        queries = ["one", "two", "three", "four"]
        with patch.object(self.agent, "_open", return_value=False) as opened:
            result = self.search(result_state(), lambda *args: self.fail("unexpected parser"),
                                 discovery=True, discovery_queries=queries,
                                 on_query_complete=completed, on_discovered=discovered,
                                 remember_cards=remembered, on_metrics=snapshots.append)
        self.assertEqual(opened.call_count, 2)
        self.assertEqual([call.args[1] for call in opened.call_args_list],
                         [self.agent._search_url(self.params, "2gis", query) for query in queries[:2]])
        self.assertEqual(result.stats["query_outcomes"],
                         {"one": "navigation_error", "two": "navigation_error"})
        self.assertTrue(all(reason not in {"end", "empty", "exhausted"}
                            for reason in result.stats["query_outcomes"].values()))
        self.assertEqual(sum(value["phase"] == "navigation_error" for value in snapshots), 2)
        self.assertEqual(snapshots[-1]["phase"], "finished")
        self.assertFalse(result.blocked)
        self.assertFalse(result.cancelled)
        self.assertEqual(result.stats["cards_attempted"], 0)
        completed.assert_not_called()
        discovered.assert_not_called()
        remembered.assert_not_called()

    def test_cancellation_during_parse_never_accepts_or_retires_in_flight_lead(self):
        for workers in (1, 2):
            with self.subTest(workers=workers):
                cancelled = threading.Event()
                accept, remember = Mock(return_value=True), Mock()

                def parser(page, *args):
                    cancelled.set()
                    return make_lead(page.url)

                state = result_state(end=True, cards=[{"href": card_url(1)}])
                result = self.search(state, parser, workers=workers, should_stop=cancelled.is_set,
                                     accept_lead=accept, remember_cards=remember)
                self.assertTrue(result.cancelled)
                self.assertEqual(result.leads, [])
                accept.assert_not_called()
                remember.assert_not_called()

    def test_limit_does_not_report_exhaustion_or_repeat_discovery_callbacks(self):
        for workers in (1, 2):
            with self.subTest(workers=workers):
                urls = [card_url(n) for n in range(1, 10)]
                discovered, completed, remembered = [], [], []
                state = result_state(end=True, cards=[{"href": url} for url in urls])
                result = self.search(state, lambda page, *args: make_lead(page.url), workers=workers,
                                     limit=1, on_discovered=lambda url, query: discovered.append(url),
                                     on_query_complete=lambda query, reason: completed.append(reason),
                                     remember_cards=remembered.extend)
                self.assertEqual(len(result.leads), 1)
                self.assertEqual(len(remembered), 1)
                self.assertEqual(len(discovered), len(set(discovered)))
                self.assertLessEqual(len(discovered), workers)
                self.assertEqual(len(completed), 1)
                self.assertNotIn(completed[0], {"end", "empty", "exhausted"})

    def test_incomplete_states_do_not_retire_cards_or_report_successful_exhaustion(self):
        cases = [
            ({"loading": True}, "loading_timeout"),
            ({"root_found": False, "at_bottom": False}, "container_missing"),
            ({"error": "temporary connection error"}, "load_error"),
        ]
        for changes, expected in cases:
            with self.subTest(expected=expected):
                completed, remembered = [], []
                with patch.object(self.agent, "_scroll_results", return_value=False), patch.object(self.agent, "_wait_result_growth", return_value=False), patch.object(self.agent, "_next_results_page", return_value=False) as paginate:
                    result = self.search(result_state(**changes), lambda *args: self.fail("unexpected parser"),
                                         remember_cards=remembered.extend,
                                         on_query_complete=lambda query, reason: completed.append((query, reason)))
                self.assertEqual(completed, [("repair", expected)])
                self.assertEqual(result.stats["query_outcomes"], {"repair": expected})
                self.assertEqual(remembered, [])
                self.assertEqual(result.leads, [])
                self.assertLessEqual(result.stats["listing_waits"], 3)
                paginate.assert_not_called()

    def test_failed_next_page_is_not_exhaustion_and_checkpoints_last_good_url(self):
        completed, checkpoints, acknowledged = [], [], Mock()
        initial_url = self.agent._search_url(self.params, "2gis")
        next_url = initial_url + "/page/2"

        def open_page(page, url, result, should_stop=None):
            page.url = url
            page.locator.return_value.evaluate_all.return_value = [{"href": next_url, "next": True}]
            if url == next_url:
                result.count("errors")
                return False
            return True

        def complete(query, reason):
            completed.append((query, reason))
            if reason in {"end", "empty", "exhausted"}:
                acknowledged(query)

        with patch.object(self.agent, "_open", side_effect=open_page), patch.object(self.agent, "_scroll_results", return_value=False), patch.object(self.agent, "_wait_result_growth", return_value=False):
            result = self.search(result_state(), lambda *args: self.fail("unexpected parser"),
                                 on_query_complete=complete,
                                 on_checkpoint=lambda query, state: checkpoints.append((query, state)))
        self.assertEqual(completed, [("repair", "pagination_error")])
        self.assertEqual(result.stats["query_outcomes"], {"repair": "pagination_error"})
        self.assertGreaterEqual(len(checkpoints), 2)
        self.assertEqual(checkpoints[0][1]["outcome"], "incomplete")
        self.assertEqual(checkpoints[0][1]["pending_urls"], [])
        self.assertEqual(checkpoints[-1][1]["url"], initial_url)
        self.assertEqual(checkpoints[-1][1]["outcome"], "pagination_error")
        self.assertEqual(result.stats["pagination_steps"], 0)
        acknowledged.assert_not_called()

    def test_checkpoint_persists_all_visible_normal_cards_before_first_claim(self):
        urls = [card_url(n) for n in range(1, 5)]
        checkpoints = []
        state = result_state(cards=[{"href": url} for url in urls[:3]] +
                             [{"href": urls[3], "promoted": True}])

        def discovered(url, query):
            self.assertTrue(checkpoints, "First claim preceded the durable listing checkpoint")
            self.assertEqual(checkpoints[0][1]["outcome"], "incomplete")
            self.assertEqual(checkpoints[0][1]["pending_urls"], urls[:3])

        result = self.search(state, lambda page, *args: make_lead(page.url), limit=1,
                             normal_cards_only=True, on_discovered=discovered,
                             on_checkpoint=lambda query, value: checkpoints.append((query, value)))
        self.assertEqual(len(result.leads), 1)
        self.assertGreaterEqual(len(checkpoints), 2)
        self.assertEqual(checkpoints[-1][1]["outcome"], "limit")
        self.assertEqual(checkpoints[-1][1]["pending_urls"], urls[:3])


class MetricsAndStateTests(unittest.TestCase):
    def test_stats_instances_are_independent_and_empty_snapshot_is_finite(self):
        first, second = BrowserSearchResult(), BrowserSearchResult()
        first.count("errors")
        self.assertEqual(second.stats["errors"], 0)
        with patch("lead_hunter.browser_metrics.time.perf_counter", return_value=second._started):
            snapshot = second.snapshot("2gis")
        self.assertEqual(snapshot["elapsed_seconds"], 0)
        self.assertEqual(snapshot["leads_per_minute"], 0)
        self.assertEqual(snapshot["avg_card_seconds"], 0)

    def test_snapshot_average_and_rate_use_attempts_and_elapsed_not_opened_cards(self):
        result = BrowserSearchResult()
        result._started = 70
        result.cards_opened = 1
        result.count("cards_attempted", 3)
        result.count("card_seconds", 6)
        with patch("lead_hunter.browser_metrics.time.perf_counter", return_value=100):
            snapshot = result.snapshot("yandex", 2)
        self.assertEqual(snapshot["avg_card_seconds"], 2)
        self.assertEqual(snapshot["leads_per_minute"], 4)
        self.assertEqual(snapshot["elapsed_seconds"], 30)
        self.assertEqual(snapshot["source"], "yandex")
        self.assertEqual(snapshot["new_leads"], 2)

    def test_moving_listing_hits_400_round_budget_without_false_completion(self):
        for source in ("2gis", "yandex"):
            with self.subTest(source=source):
                agent = MapsBrowserAgent(AppConfig())
                page = Mock(url="https://example.test/search")
                result = BrowserSearchResult()
                with patch.object(agent, "_result_state", return_value=result_state(at_bottom=False)), patch.object(agent, "_card_urls", return_value=[]), patch.object(agent, "_scroll_results", return_value=True) as scroll, patch.object(agent, "_wait_result_growth", return_value=False) as growth, patch.object(agent, "_is_blocked", return_value=False), patch.object(agent, "_next_results_page") as paginate:
                    self.assertEqual(list(agent._iter_card_urls(page, source, result=result)), [])
                self.assertEqual(scroll.call_count, 400)
                self.assertEqual(growth.call_count, 400)
                self.assertEqual(agent._query_outcome, "budget")
                self.assertTrue(any("resumable" in message for message in result.messages))
                paginate.assert_not_called()

    def test_explicit_empty_end_needs_no_scroll_or_growth_wait(self):
        agent = MapsBrowserAgent(AppConfig())
        page = Mock(url="https://example.test/search")
        with patch.object(agent, "_result_state", return_value=result_state(end=True)), patch.object(agent, "_scroll_results") as scroll, patch.object(agent, "_wait_result_growth") as growth:
            self.assertEqual(list(agent._iter_card_urls(page, "2gis")), [])
        self.assertEqual(agent._query_outcome, "empty")
        scroll.assert_not_called()
        growth.assert_not_called()


class CompanyCardScopeTests(unittest.TestCase):
    def setUp(self):
        self.agent = MapsBrowserAgent(AppConfig())
        self.params = SearchParams(niche=MATERIALS, city=ABINSK)
        self.page = Mock(url="https://2gis.ru/abinsk/firm/900000002")
        self.context = Mock()
        self.result = BrowserSearchResult()
        analyzer = patch("lead_hunter.browser_source.WebsiteAnalyzer")
        self.analyzer = analyzer.start().return_value.analyze
        self.addCleanup(analyzer.stop)
        opened = patch.object(self.agent, "_open", side_effect=AssertionError("redirect must not use retrying _open"))
        self.opened = opened.start()
        self.addCleanup(opened.stop)

    def parse(self, html, params=None):
        self.page.content.return_value = html
        return self.agent._lead_from_card(self.page, params or self.params, "2gis", self.context,
                                          self.result, lambda _: None)

    def redirect_page(self, final_url, status=200):
        page = Mock(url="about:blank")

        def goto(url, **kwargs):
            page.url = final_url
            return Mock(status=status)

        page.goto.side_effect = goto
        self.context.new_page.return_value = page
        return page

    def test_own_geo_address_and_og_city_exclude_advertiser_address_and_contacts(self):
        html = company_fixture()
        soup = BeautifulSoup(html, "html.parser")
        self.assertEqual(self.agent._business_entity(soup, "Fixture supplier"), {})
        self.assertEqual(self.agent._card_scope(soup).get("id"), "company")
        lead = self.parse(html)
        self.assertIsNotNone(lead)
        self.assertEqual(lead.address, f"{ABINSK}, {OWN_STREET}")
        self.assertEqual(lead.detected_city, ABINSK)
        self.assertEqual(lead.city, ABINSK)
        self.assertTrue(lead.location_match)
        self.assertEqual(lead.phone, "+78610000001")
        self.assertEqual(lead.email, "office@supplier.example")
        self.assertEqual(lead.category, MATERIALS)
        self.assertEqual(lead.website_status, "NO_WEBSITE")
        self.assertEqual(lead.lead_score, 75)
        self.assertEqual(self.result.rejection_counts, {})
        self.analyzer.assert_not_called()
        self.context.new_page.assert_not_called()

    def test_visible_domain_label_uses_public_navigation_and_preserves_analyzer_output(self):
        final_url = "https://www.supplier.example/"
        page = self.redirect_page(final_url)
        self.analyzer.return_value = {
            "website_status": "WEBSITE_VERIFIED", "website_confidence": .8,
            "website_score": 25, "lead_score": 75, "lead_priority": "HIGH",
            "lead_reasons": "fixture analysis", "mobile_friendly": False,
        }
        lead = self.parse(company_fixture(website=True))
        self.assertIsNotNone(lead)
        self.assertEqual(str(lead.website), final_url)
        self.assertEqual(lead.website_status, "WEBSITE_VERIFIED")
        self.assertEqual(lead.website_score, 25)
        self.assertEqual(lead.lead_score, 75)
        self.assertEqual(lead.lead_reasons, "fixture analysis")
        self.assertFalse(lead.mobile_friendly)
        self.assertEqual(lead.phone, "+78610000001")
        page.goto.assert_called_once_with(PUBLIC_SITE_REDIRECT, wait_until="commit", timeout=4000)
        page.wait_for_function.assert_not_called()
        page.wait_for_timeout.assert_not_called()
        page.close.assert_called_once()
        self.analyzer.assert_called_once()
        self.assertIs(self.analyzer.call_args.args[0], self.context)
        self.assertEqual(self.analyzer.call_args.args[1]["website"], final_url)
        self.assertGreaterEqual(self.result.stats["website_seconds"], 0)
        self.assertFalse(self.result.blocked)

    def test_social_label_public_redirect_is_contact_not_official_website(self):
        page = self.redirect_page("https://t.me/fixture_supplier")
        lead = self.parse(company_fixture(social=True))
        self.assertIsNotNone(lead)
        self.assertIsNone(lead.website)
        self.assertEqual(lead.social_links, "https://t.me/fixture_supplier")
        self.assertEqual(lead.website_status, "NO_WEBSITE")
        page.goto.assert_called_once_with(PUBLIC_SOCIAL_REDIRECT, wait_until="commit", timeout=4000)
        page.wait_for_function.assert_not_called()
        page.wait_for_timeout.assert_not_called()
        page.close.assert_called_once()
        self.analyzer.assert_not_called()

    def test_phone_in_nested_header_does_not_hide_sibling_address_and_website(self):
        html = company_fixture(website=True).replace(
            "</h1></header>",
            '</h1><a href="tel:+78610000001">Header company phone</a></header>',
        ).replace('<a href="tel:+78610000001">Company phone</a>', "")
        self.redirect_page("https://www.supplier.example/")
        self.analyzer.return_value = {"website_status": "WEBSITE_VERIFIED", "website_score": 25}
        soup = BeautifulSoup(html, "html.parser")
        self.assertEqual(self.agent._card_scope(soup).get("id"), "company")
        lead = self.parse(html)
        self.assertIsNotNone(lead)
        self.assertEqual(lead.address, f"{ABINSK}, {OWN_STREET}")
        self.assertEqual(lead.phone, "+78610000001")
        self.assertEqual(lead.email, "office@supplier.example")
        self.assertEqual(str(lead.website), "https://www.supplier.example/")
        self.assertTrue(lead.location_match)
        self.assertEqual(lead.detected_city, ABINSK)
        self.analyzer.assert_called_once()

    def test_official_site_protection_does_not_block_catalog_or_become_no_website(self):
        for status in (403, 429):
            with self.subTest(status=status):
                self.result = BrowserSearchResult()
                page = self.redirect_page("https://www.supplier.example/", status=status)
                lead = self.parse(company_fixture(website=True))
                self.assertIsNotNone(lead)
                self.assertFalse(self.result.blocked)
                self.assertEqual(self.result.stats["errors"], 1)
                self.assertEqual(self.result.stats["navigation_retries"], 0)
                self.assertIsNone(lead.website)
                self.assertEqual(lead.website_status, "WEBSITE_UNKNOWN")
                self.assertTrue(any(f"HTTP {status}" in message for message in self.result.messages))
                page.goto.assert_called_once_with(PUBLIC_SITE_REDIRECT, wait_until="commit", timeout=4000)
                page.wait_for_function.assert_not_called()
                page.wait_for_timeout.assert_not_called()
                page.close.assert_called_once()
                self.analyzer.assert_not_called()

    def test_redirect_timeout_keeps_only_browser_resolved_public_destination(self):
        for final_url, expected in [("https://supplier.example/", "https://supplier.example/"),
                                    (PUBLIC_SITE_REDIRECT, None)]:
            with self.subTest(final_url=final_url):
                self.result = BrowserSearchResult()
                page = self.redirect_page(final_url)

                def timeout(*args, **kwargs):
                    page.url = final_url
                    raise PlaywrightTimeoutError("commit did not finish")

                page.goto.side_effect = timeout
                destination = self.agent._resolve_website(self.context, PUBLIC_SITE_REDIRECT, self.result)
                self.assertEqual(destination, expected)
                self.assertFalse(self.result.blocked)
                self.assertEqual(self.result.stats["timeouts"], 1)
                self.assertEqual(self.result.stats["errors"], 1)
                self.assertEqual(self.result.stats["navigation_retries"], 0)
                page.goto.assert_called_once_with(PUBLIC_SITE_REDIRECT, wait_until="commit", timeout=4000)
                page.close.assert_called_once()

    def test_redirect_respects_shorter_request_timeout_and_never_saves_directory_url(self):
        self.agent.config.request_timeout_ms = 750
        page = self.redirect_page(PUBLIC_SITE_REDIRECT)
        destination = self.agent._resolve_website(self.context, PUBLIC_SITE_REDIRECT, self.result)
        self.assertIsNone(destination)
        page.goto.assert_called_once_with(PUBLIC_SITE_REDIRECT, wait_until="commit", timeout=750)
        page.close.assert_called_once()

    def test_company_city_must_not_be_inferred_from_requested_city_or_url(self):
        for city in (None, MOSCOW):
            with self.subTest(city=city):
                self.result = BrowserSearchResult()
                lead = self.parse(company_fixture(city=city))
                self.assertIsNone(lead)
                self.assertEqual(self.result.rejection_counts, {"location_mismatch": 1})
                self.analyzer.assert_not_called()
                self.context.new_page.assert_not_called()

    def test_public_organization_guard_still_rejects_local_card_with_direct_contacts(self):
        lead = self.parse(company_fixture(name=PUBLIC_ORGANIZATION, category=PUBLIC_ORGANIZATION,
                                          website=True))
        self.assertIsNone(lead)
        self.assertEqual(self.result.rejection_counts, {"public_organization": 1})
        self.assertTrue(self.result.permanent_rejection)
        self.analyzer.assert_not_called()
        self.context.new_page.assert_not_called()


if __name__ == "__main__":
    unittest.main()
