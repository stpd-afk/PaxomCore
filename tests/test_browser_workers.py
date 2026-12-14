import threading
import unittest
from collections import Counter
from contextlib import ExitStack, contextmanager
from unittest.mock import Mock, patch

from lead_hunter.browser_source import BrowserSearchResult, MapsBrowserAgent
from lead_hunter.config import AppConfig
from lead_hunter.lead_rules import canonical_card_url
from lead_hunter.models import Lead, SearchParams


def card_url(number):
    return f"https://2gis.ru/firm/{number}"


class _OwnedResource:
    def __init__(self, harness):
        self.harness = harness
        self.owner = threading.get_ident()
        self.closed = False

    def check_owner(self):
        if self.owner != threading.get_ident():
            self.harness.violations.append("Playwright resource crossed threads")
            raise AssertionError(self.harness.violations[-1])

    def close(self):
        self.check_owner()
        self.closed = True


class _FakePage(_OwnedResource):
    def __init__(self, harness, context):
        super().__init__(harness)
        self.context = context

    def set_default_timeout(self, timeout):
        self.check_owner()


class _FakeContext(_OwnedResource):
    def __init__(self, harness, browser):
        super().__init__(harness)
        self.browser = browser
        self.pages = []

    def new_page(self):
        self.check_owner()
        page = _FakePage(self.harness, self)
        self.pages.append(page)
        return page

    def close(self):
        for page in self.pages:
            page.close()
        super().close()


class _WorkerHarness:
    def __init__(self, case, reader=None, synchronize=False):
        self.case = case
        self.agent = MapsBrowserAgent(AppConfig())
        self.reader = reader
        self.barrier = threading.Barrier(2) if synchronize else None
        self.lock = threading.Lock()
        self.sessions = []
        self.browsers = []
        self.contexts = []
        self.reads = []
        self.violations = []
        self.started_contexts = set()
        self.remembered = []

    @contextmanager
    def playwright(self):
        session = _OwnedResource(self)
        with self.lock:
            self.sessions.append(session)
        try:
            yield session
        finally:
            session.close()

    def launch_browser(self, playwright, visible, report):
        playwright.check_owner()
        browser = _OwnedResource(self)
        browser.playwright = playwright
        with self.lock:
            self.browsers.append(browser)
        return browser

    def new_context(self, browser):
        browser.check_owner()
        context = _FakeContext(self, browser)
        with self.lock:
            self.contexts.append(context)
        return context

    def read_card(self, page, context, url, params, source, visible, should_stop=None):
        page.check_owner()
        context.check_owner()
        self.case.assertIs(page.context, context)
        self.case.assertFalse(context.closed)
        with self.lock:
            self.reads.append((url, context, threading.get_ident()))
            first = id(context) not in self.started_contexts
            self.started_contexts.add(id(context))
        # Force both workers to own a live page before either can drain the queue.
        if first and self.barrier:
            self.barrier.wait(timeout=5)
        if self.reader:
            return self.reader(url, should_stop)
        return self.lead(url), BrowserSearchResult(cards_opened=1)

    @staticmethod
    def lead(url):
        return Lead(
            company_name=f"Supplier {url.rsplit('/', 1)[-1]}",
            city="Test city", source="browser:2gis", source_url=url,
            website_status="NO_WEBSITE",
        )

    def run(self, urls, limit=100, workers=2, should_stop=None, accept_lead=None, result=None):
        result = result if result is not None else BrowserSearchResult()
        with ExitStack() as stack:
            stack.enter_context(patch("lead_hunter.browser_source.sync_playwright", side_effect=self.playwright))
            stack.enter_context(patch.object(self.agent, "_launch_browser", side_effect=self.launch_browser))
            stack.enter_context(patch.object(self.agent, "_new_context", side_effect=self.new_context))
            stack.enter_context(patch.object(self.agent, "_read_card", side_effect=self.read_card, create=True))
            self.agent._process_parallel_cards(
                urls, SearchParams(niche="suppliers", city="Test city"), "2gis",
                limit, False, workers, result, lambda _: None, accept_lead,
                should_stop, self.remembered.extend,
            )
        self.case.assertEqual(self.violations, [])
        self.case.assertTrue(all(resource.closed for resource in self.sessions + self.browsers + self.contexts))
        return result


class CanonicalCardUrlTests(unittest.TestCase):
    def test_2gis_regions_tabs_and_tracking_identify_the_same_firm(self):
        aliases = [
            "https://2gis.ru/krasnodar/firm/12345",
            "https://2gis.ru/abinsk/firm/12345/tab/reviews?utm_source=test#reviews",
            "http://2gis.ru/firm/12345/tab/info/?m=39,45/12",
            "https://www.2gis.ru/another-region/firm/12345?campaign=one#details",
        ]
        for url in aliases:
            with self.subTest(url=url):
                self.assertEqual(canonical_card_url(url), "https://2gis.ru/firm/12345")

    def test_yandex_regions_slugs_tabs_and_tracking_identify_the_same_org(self):
        aliases = [
            "https://yandex.ru/maps/35/krasnodar/org/supplier/12345/?ll=39,45#reviews",
            "https://yandex.ru/maps/org/new_slug/12345/reviews?utm_source=test",
            "http://yandex.ru/maps/another-region/org/12345/?z=15",
            "https://yandex.kz/maps/org/supplier/12345/?from=maps",
        ]
        for url in aliases:
            with self.subTest(url=url):
                self.assertEqual(canonical_card_url(url), "https://yandex.ru/maps/org/12345")

    def test_distinct_branch_ids_and_map_providers_remain_distinct(self):
        urls = [
            "https://2gis.ru/krasnodar/firm/12345/tab/reviews",
            "https://2gis.ru/krasnodar/firm/12346/tab/reviews",
            "https://yandex.ru/maps/org/same_supplier/12345/",
            "https://yandex.ru/maps/org/same_supplier/12346/",
        ]
        self.assertEqual(len({canonical_card_url(url) for url in urls}), 4)
        for url in urls:
            identity = canonical_card_url(url)
            self.assertEqual(canonical_card_url(identity), identity)

    def test_other_urls_drop_query_and_fragment_without_losing_the_path(self):
        self.assertEqual(
            canonical_card_url("https://example.test/branch/12?utm_source=maps#reviews"),
            "https://example.test/branch/12",
        )


class ParallelBrowserWorkerTests(unittest.TestCase):
    def test_aliases_are_read_once_but_distinct_branches_are_not_dropped(self):
        harness = _WorkerHarness(self, synchronize=True)
        urls = [
            "https://2gis.ru/krasnodar/firm/123/tab/info?from=maps",
            "https://2gis.ru/firm/123/tab/reviews#photos",
            "https://2gis.ru/abinsk/firm/123",
            "https://2gis.ru/krasnodar/firm/124",
            "https://yandex.ru/maps/35/krasnodar/org/supplier/456/?utm_source=test",
            "https://yandex.ru/maps/org/another_slug/456/reviews",
            "https://yandex.ru/maps/org/supplier/457/",
        ]
        result = harness.run(urls)
        expected = {canonical_card_url(url) for url in urls}
        counts = Counter(canonical_card_url(url) for url, _, _ in harness.reads)
        self.assertEqual(counts, Counter({url: 1 for url in expected}))
        self.assertEqual(len(result.leads), len(expected))
        self.assertEqual(result.duplicates, len(urls) - len(expected))
        self.assertEqual({canonical_card_url(url) for url in harness.remembered}, expected)

    def test_two_thread_owned_browsers_are_reused_for_the_entire_queue(self):
        harness = _WorkerHarness(self, synchronize=True)
        urls = [card_url(number) for number in range(1, 38)]
        result = harness.run(urls)
        self.assertCountEqual([url for url, _, _ in harness.reads], urls)
        self.assertEqual(len(result.leads), 37)
        self.assertEqual(result.cards_opened, 37)
        self.assertEqual(len(harness.sessions), 2)
        self.assertEqual(len(harness.browsers), 2)
        self.assertEqual(len(harness.contexts), 2)
        self.assertEqual(len({session.owner for session in harness.sessions}), 2)
        self.assertNotIn(threading.get_ident(), {session.owner for session in harness.sessions})
        self.assertEqual({id(context) for _, context, _ in harness.reads}, {id(c) for c in harness.contexts})
        self.assertTrue(all(len(context.pages) == 1 for context in harness.contexts))
        self.assertFalse(any("Worker error" in message for message in result.messages), result.messages)

    def test_each_call_owns_a_fresh_pair_of_browsers(self):
        harness = _WorkerHarness(self, synchronize=True)
        urls = [card_url(number) for number in range(1, 15)]
        first = harness.run(urls)
        second = harness.run(urls)
        self.assertEqual((len(first.leads), len(second.leads)), (14, 14))
        self.assertEqual(len(harness.sessions), 4)
        self.assertEqual(len(harness.browsers), 4)
        self.assertEqual(len(harness.contexts), 4)
        self.assertEqual(Counter(url for url, _, _ in harness.reads), Counter({url: 2 for url in urls}))

    def test_lazy_iterator_pulls_only_the_limit_plus_bounded_in_flight_cards(self):
        for workers in (1, 2):
            with self.subTest(workers=workers):
                result = BrowserSearchResult()
                pulled = []
                limit = 3

                def candidates():
                    for number in range(1, 501):
                        pulled.append(card_url(number))
                        self.assertLessEqual(
                            len(pulled) - len(result.leads), workers,
                            "Candidate iterator was prefetched beyond worker capacity",
                        )
                        yield pulled[-1]

                harness = _WorkerHarness(self, synchronize=workers == 2)
                harness.run(candidates(), limit=limit, workers=workers, result=result)
                self.assertEqual(len(result.leads), limit)
                self.assertLessEqual(len(pulled), limit + workers)
                self.assertLessEqual(len(harness.reads), limit + workers)
                self.assertEqual(len(harness.browsers), workers)
                self.assertEqual(len(harness.contexts), workers)

    def test_first_card_is_read_before_the_lazy_iterator_is_fully_consumed(self):
        first_read = threading.Event()
        exhausted = threading.Event()
        pulled = []
        snapshots = []
        urls = [card_url(number) for number in range(1, 38)]

        def candidates():
            for url in urls:
                if len(pulled) == 2:
                    self.assertTrue(first_read.is_set(), "Prefetched a third card before any card was read")
                pulled.append(url)
                yield url
            exhausted.set()

        def reader(url, should_stop):
            with harness.lock:
                snapshots.append((len(pulled), exhausted.is_set()))
                first_read.set()
            return _WorkerHarness.lead(url), BrowserSearchResult(cards_opened=1)

        harness = _WorkerHarness(self, reader=reader, synchronize=True)
        result = harness.run(candidates())
        self.assertTrue(first_read.is_set())
        self.assertFalse(snapshots[0][1])
        self.assertLessEqual(snapshots[0][0], 2)
        self.assertTrue(exhausted.is_set())
        self.assertEqual(pulled, urls)
        self.assertEqual(len(result.leads), len(urls))
        self.assertCountEqual([url for url, _, _ in harness.reads], urls)
        self.assertEqual(len(harness.browsers), 2)

    def test_limit_stops_new_claims_and_does_not_accept_in_flight_excess(self):
        harness = _WorkerHarness(self, synchronize=True)
        accept = Mock(return_value=True)
        result = harness.run([card_url(n) for n in range(1, 41)], limit=1, accept_lead=accept)
        self.assertEqual(len(result.leads), 1)
        self.assertEqual(accept.call_count, 1)
        self.assertGreater(len(harness.reads), 0)
        self.assertLessEqual(len(harness.reads), 2)
        self.assertEqual(len(harness.remembered), 1)

    def test_cancellation_before_work_does_not_claim_any_cards(self):
        harness = _WorkerHarness(self)
        result = harness.run([card_url(n) for n in range(1, 21)], should_stop=lambda: True)
        self.assertEqual(harness.reads, [])
        self.assertEqual(result.leads, [])
        self.assertEqual(harness.remembered, [])
        self.assertTrue(result.cancelled)

    def test_cancellation_during_read_stops_claims_and_does_not_retire_cards(self):
        cancelled = threading.Event()

        def reader(url, should_stop):
            cancelled.set()
            return _WorkerHarness.lead(url), BrowserSearchResult(cards_opened=1)

        harness = _WorkerHarness(self, reader=reader, synchronize=True)
        accept = Mock(return_value=True)
        result = harness.run([card_url(n) for n in range(1, 41)], should_stop=cancelled.is_set, accept_lead=accept)
        self.assertTrue(result.cancelled)
        self.assertLessEqual(len(harness.reads), 2)
        self.assertEqual(result.leads, [])
        self.assertEqual(harness.remembered, [])
        accept.assert_not_called()

    def test_cancel_from_accept_callback_does_not_claim_more_or_retire_unsaved_cards(self):
        cancelled = threading.Event()

        def accept(_):
            cancelled.set()
            return False

        harness = _WorkerHarness(self, synchronize=True)
        result = harness.run([card_url(n) for n in range(1, 41)], should_stop=cancelled.is_set, accept_lead=accept)
        self.assertTrue(result.cancelled)
        self.assertLessEqual(len(harness.reads), 2)
        self.assertEqual(result.leads, [])
        self.assertEqual(harness.remembered, [])

    def test_blocked_card_stops_claims_after_the_already_in_flight_workers(self):
        def reader(url, should_stop):
            return None, BrowserSearchResult(blocked=True, messages=["Access protection"])

        harness = _WorkerHarness(self, reader=reader, synchronize=True)
        accept = Mock(return_value=True)
        result = harness.run([card_url(n) for n in range(1, 41)], accept_lead=accept)
        self.assertTrue(result.blocked)
        self.assertLessEqual(len(harness.reads), 2)
        self.assertEqual(result.leads, [])
        self.assertEqual(harness.remembered, [])
        accept.assert_not_called()


class CardUrlCollectorTests(unittest.TestCase):
    def setUp(self):
        self.agent = MapsBrowserAgent(AppConfig(browser={"result_scroll_rounds": 40}))
        self.page = Mock()
        self.page.url = "https://2gis.ru/krasnodar/search/suppliers"
        self.page.title.return_value = ""
        self.page.content.return_value = ""
        state = patch.object(MapsBrowserAgent, "_result_state", return_value={
            "root_found": True, "end": False, "error": None,
            "loading": False, "at_bottom": True, "ids": [],
        })
        self.result_state = state.start()
        self.addCleanup(state.stop)

        def growth(page, source, known, timeout):
            page.wait_for_timeout(0)
            return False

        growth_wait = patch.object(MapsBrowserAgent, "_wait_result_growth", side_effect=growth)
        self.growth_wait = growth_wait.start()
        self.addCleanup(growth_wait.stop)

    def test_scroll_checkpoints_do_not_truncate_more_than_100_growing_rounds(self):
        urls = [card_url(number) for number in range(1, 138)]
        for checkpoint in (3, 40):
            for collect_list in (False, True):
                with self.subTest(checkpoint=checkpoint, collect_list=collect_list):
                    agent = MapsBrowserAgent(AppConfig(browser={"result_scroll_rounds": checkpoint}))
                    page = Mock()
                    page.url = self.page.url
                    page.title.return_value = ""
                    page.content.return_value = ""
                    visible_count = 1

                    def fake_card_urls(state, normal_cards_only=False):
                        return urls[:visible_count]

                    def scroll(page, source):
                        nonlocal visible_count
                        previous = visible_count
                        visible_count = min(visible_count + 1, len(urls))
                        return visible_count > previous

                    def wait(_):
                        self.assertLessEqual(page.wait_for_timeout.call_count, len(urls) + 10)

                    page.wait_for_timeout.side_effect = wait
                    report = Mock()
                    with patch.object(agent, "_card_urls", side_effect=fake_card_urls), patch.object(agent, "_scroll_results", side_effect=scroll), patch.object(agent, "_next_results_page", return_value=False):
                        collect = agent._collect_card_urls if collect_list else agent._iter_card_urls
                        result = list(collect(page, "2gis", False, None, report))
                    self.assertEqual(result, urls)
                    self.assertGreater(page.wait_for_timeout.call_count, 100)
                    self.assertGreater(report.call_count, 1)

    def test_http_200_captcha_on_next_page_blocks_collection_without_further_pagination(self):
        initial_url = self.page.url
        next_url = initial_url + "/page/2"
        self.page.locator.return_value.evaluate_all.return_value = [{"href": next_url, "next": True}]
        result = BrowserSearchResult()
        outcomes = []
        next_results_page = self.agent._next_results_page

        def open_page(page, url, local):
            self.assertIs(local, result)
            page.url = url
            page.title.return_value = "Captcha"
            page.content.return_value = "<html><title>Captcha</title></html>"
            return True

        def next_page(*args, **kwargs):
            outcome = next_results_page(*args, **kwargs)
            outcomes.append(outcome)
            return outcome

        def fake_card_urls(state, normal_cards_only=False):
            self.assertEqual(self.page.url, initial_url, "Tried collecting cards from the captcha page")
            return [card_url(1)]

        with patch.object(self.agent, "_card_urls", side_effect=fake_card_urls), patch.object(self.agent, "_scroll_results", return_value=False), patch.object(self.agent, "_open", side_effect=open_page) as opened, patch.object(self.agent, "_is_blocked", wraps=self.agent._is_blocked) as blocked, patch.object(self.agent, "_next_results_page", side_effect=next_page) as paginate:
            collected = self.agent._collect_card_urls(self.page, "2gis", False, None, None, result)
        self.assertEqual(collected, [card_url(1)])
        self.assertTrue(result.blocked)
        self.assertEqual(outcomes, [False])
        opened.assert_called_once_with(self.page, next_url, result)
        blocked.assert_called_with(self.page)
        self.assertGreater(blocked.call_count, 1)
        self.assertEqual(paginate.call_count, 1)
        self.assertTrue(any(next_url in message for message in result.messages))

    def test_captcha_during_lazy_load_stops_before_reading_more_cards_or_paginating(self):
        result = BrowserSearchResult()

        def wait(_):
            self.page.title.return_value = "Captcha"
            self.page.content.return_value = "<html><title>Captcha</title></html>"

        self.page.wait_for_timeout.side_effect = wait
        with patch.object(self.agent, "_card_urls", return_value=[card_url(1)]) as cards, patch.object(self.agent, "_scroll_results", return_value=True) as scroll, patch.object(self.agent, "_next_results_page", return_value=False) as paginate:
            collected = list(self.agent._iter_card_urls(self.page, "2gis", False, None, None, result))
        self.assertEqual(collected, [card_url(1)])
        self.assertTrue(result.blocked)
        cards.assert_called_once_with(self.result_state.return_value, False)
        scroll.assert_called_once_with(self.page, "2gis")
        self.growth_wait.assert_called_once()
        self.page.wait_for_timeout.assert_called_once_with(0)
        paginate.assert_not_called()
        self.assertTrue(any(self.page.url in message for message in result.messages))

    def test_progress_at_start_of_round_does_not_count_as_stagnation(self):
        reads = 0
        urls = [card_url(number) for number in range(1, 19)]

        def fake_card_urls(state, normal_cards_only=False):
            nonlocal reads
            round_number = reads // 2
            reads += 1
            return [urls[min(round_number, len(urls) - 1)]]

        progress = []
        with patch.object(self.agent, "_card_urls", side_effect=fake_card_urls), patch.object(self.agent, "_scroll_results", return_value=False), patch.object(self.agent, "_next_results_page", return_value=False):
            result = self.agent._collect_card_urls(self.page, "2gis", True, None, progress.append)
        self.assertEqual([canonical_card_url(url) for url in result], urls)
        self.assertTrue(progress)
        self.assertGreaterEqual(self.page.wait_for_timeout.call_count, len(urls))

    def test_late_results_are_collected_before_a_stable_list_is_exhausted(self):
        waits = 0

        def wait(_):
            nonlocal waits
            waits += 1

        def fake_card_urls(state, normal_cards_only=False):
            return [card_url(1), card_url(2)] if waits >= 5 else [card_url(1)]

        self.page.wait_for_timeout.side_effect = wait
        self.agent.config.browser["2gis"] = {"stalled_rounds": 6}
        self.result_state.side_effect = lambda *args: {
            "root_found": True, "end": False, "error": None,
            "loading": waits < 5, "at_bottom": True, "ids": [],
        }
        with patch.object(self.agent, "_card_urls", side_effect=fake_card_urls), patch.object(self.agent, "_scroll_results", return_value=False), patch.object(self.agent, "_next_results_page", return_value=False):
            result = self.agent._collect_card_urls(self.page, "2gis", False, None)
        self.assertEqual([canonical_card_url(url) for url in result], [card_url(1), card_url(2)])
        self.assertGreaterEqual(waits, 5)
        self.assertLess(waits, 40)

    def test_collector_deduplicates_aliases_across_virtualized_reads(self):
        snapshots = [
            ["https://2gis.ru/krasnodar/firm/123/tab/info?from=search"],
            ["https://2gis.ru/firm/123/tab/reviews#reviews", card_url(124)],
        ]
        reads = 0

        def fake_card_urls(state, normal_cards_only=False):
            nonlocal reads
            snapshot = snapshots[min(reads, len(snapshots) - 1)]
            reads += 1
            return snapshot

        with patch.object(self.agent, "_card_urls", side_effect=fake_card_urls), patch.object(self.agent, "_scroll_results", return_value=False), patch.object(self.agent, "_next_results_page", return_value=False):
            result = self.agent._collect_card_urls(self.page, "2gis", True, None)
        self.assertEqual(Counter(canonical_card_url(url) for url in result), Counter({card_url(123): 1, card_url(124): 1}))

    def test_pagination_continues_collection_after_scroll_exhaustion(self):
        next_pages = []

        def next_page(page, source, visited, *args):
            next_pages.append(set(visited))
            if page.url.endswith("/page/2"):
                return False
            page.url += "/page/2"
            visited.add(page.url)
            return True

        def fake_card_urls(state, normal_cards_only=False):
            return [card_url(2 if self.page.url.endswith("/page/2") else 1)]

        with patch.object(self.agent, "_card_urls", side_effect=fake_card_urls), patch.object(self.agent, "_scroll_results", return_value=False), patch.object(self.agent, "_next_results_page", side_effect=next_page):
            result = self.agent._collect_card_urls(self.page, "2gis", False, None)
        self.assertEqual([canonical_card_url(url) for url in result], [card_url(1), card_url(2)])
        self.assertIn("https://2gis.ru/krasnodar/search/suppliers", next_pages[0])
        self.assertIn(self.page.url, next_pages[-1])

    def test_cancellation_does_not_scroll_or_read_more_results(self):
        stop = threading.Event()
        self.page.wait_for_timeout.side_effect = lambda _: stop.set()
        with patch.object(self.agent, "_card_urls", return_value=[card_url(1)]) as cards, patch.object(self.agent, "_scroll_results", return_value=True) as scroll, patch.object(self.agent, "_next_results_page", return_value=False) as next_page:
            result = self.agent._collect_card_urls(self.page, "2gis", False, stop.is_set)
        self.assertEqual(result, [card_url(1)])
        self.assertEqual(scroll.call_count, 1)
        self.assertLessEqual(cards.call_count, 2)
        next_page.assert_not_called()


if __name__ == "__main__":
    unittest.main()
