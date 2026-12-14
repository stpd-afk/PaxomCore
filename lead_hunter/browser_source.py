from __future__ import annotations

import logging
import json
import math
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from threading import Event
from typing import Callable, Iterable, Iterator
from urllib.parse import quote, urlencode, urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from .agents import EMAIL_RE, PHONE_RE, clean_text, normalize_phone
from .config import AppConfig
from .contacts import extract_contact_links, extract_entity_contact_links, normalize_contact_url, normalize_web_url
from .browser_metrics import BrowserMetrics, empty_stats
from .map_dom import ACCESS_BLOCKED, CARD_READY, GROWTH, LIST_CHANGED, LIST_READY, PROBE
from .map_geo import company_point, viewport_center
from .lead_rules import canonical_card_url, commercial_fit, is_own_website, is_requested_location, normalize_text
from .models import Lead, SearchParams
from .website_analyzer import WebsiteAnalyzer


logger = logging.getLogger(__name__)

DIRECTORY_HOSTS = (
    "2gis.ru", "2gis.com", "2gis.by", "2gis.kz", "2gis.kg", "2gis.uz", "2gis.ae",
    "yandex.ru", "yandex.com", "yandex.by", "yandex.kz", "yandex.uz", "ya.ru",
)
INCOMPLETE_SEARCH = {
    "container_missing": "Не удалось распознать список организаций. Выдача не считается пустой.",
    "loading_timeout": "Список организаций не успел загрузиться.",
    "navigation_error": "Страница поиска не открылась. Проверьте подключение к картам.",
    "wrong_context": "Карты сместили поиск за пределы выбранного места. Выдача не использована.",
    "coordinates_unavailable": "Не у всех карточек есть подтверждённые координаты. Пустая область не подтверждена.",
    "pagination_error": "Следующая страница не открылась. Текущая позиция сохранена.",
    "load_error": "Карты вернули ошибку при загрузке списка.",
    "stalled": "Список не обновился. Сбор по этой категории не завершён.",
    "budget": "Достигнут предел прокрутки. Сбор по этой категории не завершён.",
}


def _is_directory_host(host: str) -> bool:
    return any(host == domain or host.endswith(f".{domain}") for domain in DIRECTORY_HOSTS)


@dataclass
class BrowserSearchResult(BrowserMetrics):
    leads: list[Lead] = field(default_factory=list)
    discovered: int = 0
    cards_opened: int = 0
    skipped: int = 0
    duplicates: int = 0
    blocked: bool = False
    card_reviewed: bool = False
    contact_denied: bool = False
    cancelled: bool = False
    permanent_rejection: bool = False
    rejection_counts: dict[str, int] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=empty_stats)
    _started: float = field(default_factory=time.perf_counter, repr=False)

    def mark_blocked(self, stage: str, status: int | None = None) -> None:
        self.blocked = True
        self.count(f'blocked_{stage}')
        if status is not None:
            self.count(f'http_{status}')


ProgressCallback = Callable[[str], None]
LeadAcceptor = Callable[[Lead], bool]
CardSeen = Callable[[str], bool]
CardRemember = Callable[[list[str]], None]
CardReviewed = Callable[[str], None]
StopCheck = Callable[[], bool]


class MapsBrowserAgent:
    """Collects only public card data displayed in a local Playwright browser."""

    def __init__(self, config: AppConfig):
        self.config = config
        self._on_metrics = None
        self._source = ''
        self._stop_check = None
        self._on_checkpoint = None
        self._load_checkpoint = None
        self._query_outcome = 'incomplete'
        self._visible = False
        self._report = lambda message: None

    def _publish(self, result: BrowserSearchResult, phase: str) -> None:
        snapshot = result.snapshot(self._source, len(result.leads))
        snapshot['phase'] = phase
        if self._on_metrics:
            self._on_metrics(snapshot)

    @staticmethod
    def _log_url(url: str) -> str:
        parsed = urlparse(url)
        if (parsed.hostname or '').startswith(('link.2gis.', 'redirect.2gis.')):
            return f'{parsed.scheme}://{parsed.netloc}/<redirect>'
        return canonical_card_url(url)

    def search(
        self,
        params: SearchParams,
        source: str,
        limit: int = 20,
        visible: bool = True,
        on_progress: ProgressCallback | None = None,
        accept_lead: LeadAcceptor | None = None,
        discovery: bool = False,
        normal_cards_only: bool | None = None,
        workers: int | None = None,
        is_card_seen: CardSeen | None = None,
        remember_cards: CardRemember | None = None,
        discovery_queries: list[str] | None = None,
        should_stop: StopCheck | None = None,
        on_metrics: Callable[[dict], None] | None = None,
        on_discovered: Callable[[str, str], None] | None = None,
        on_query_complete: Callable[[str, str], None] | None = None,
        pending_urls: Iterable[str] | None = None,
        load_checkpoint: Callable[[str], dict | None] | None = None,
        on_checkpoint: Callable[[str, dict], None] | None = None,
        on_card_reviewed: CardReviewed | None = None,
    ) -> BrowserSearchResult:
        if source not in {"2gis", "yandex"}:
            raise ValueError("source must be '2gis' or 'yandex'")

        result = BrowserSearchResult()
        self._on_metrics = on_metrics
        self._source = source
        self._stop_check = should_stop
        self._on_checkpoint = on_checkpoint
        self._load_checkpoint = load_checkpoint
        report = on_progress or (lambda _: None)
        self._visible, self._report = visible, report
        normal_cards_only = (
            bool(self.config.browser.get("normal_cards_only", True))
            if normal_cards_only is None else normal_cards_only
        )
        workers = max(1, min(int(workers or self.config.browser.get("parallel_workers", 1)), 2))
        queries = self._search_queries(params, discovery, discovery_queries)
        report(f"Запуск браузера: {'в окне' if visible else 'в фоне'}. Запросов: {len(queries)}, обработчиков: {workers}")

        seen_cards: set[str] = set()
        reviewed_cards: set[str] = set()

        def reviewed(url: str) -> None:
            if on_card_reviewed:
                identity = canonical_card_url(url)
                if identity not in reviewed_cards:
                    reviewed_cards.add(identity)
                    on_card_reviewed(identity)

        def unique_candidates(urls, query) -> Iterator[str]:
            for url in urls:
                identity = canonical_card_url(url)
                if identity in seen_cards or (is_card_seen and is_card_seen(url)):
                    result.duplicates += 1
                    result.count('duplicates_skipped')
                    continue
                seen_cards.add(identity)
                result.discovered += 1
                result.count('unique_organizations')
                if on_discovered:
                    on_discovered(url, query)
                yield url

        def resume() -> None:
            report(f"{source}: продолжаю обработку карточек из очереди")
            process(unique_candidates(pending_urls, 'resume'))
            result.count('resume_attempted', result.stats['cards_attempted'])
            if result.blocked:
                result.count('blocked_resume')
                result.stats.setdefault('query_outcomes', {})['resume'] = 'blocked'

        def process(urls) -> None:
            if workers > 1:
                self._process_parallel_cards(urls, params, source, limit, visible, workers,
                                             result, report, accept_lead, should_stop, remember_cards, reviewed)
            else:
                self._process_cards_on_page(card_page, context, urls, params, source, limit,
                                            visible, result, report, accept_lead, should_stop, remember_cards, reviewed)

        # Parallel workers own their browsers. A blocked or sufficient queue needs no listing window.
        if pending_urls and workers > 1:
            resume()
            if result.blocked or result.cancelled or len(result.leads) >= limit:
                return self._finish(result, report)

        with sync_playwright() as playwright:
            launch_started = time.perf_counter()
            browser = self._launch_browser(playwright, visible, report)
            result.count('browser_launches')
            result.count('browser_seconds', time.perf_counter() - launch_started)
            context = self._new_context(browser)
            page = context.new_page()
            page.set_default_timeout(self.config.request_timeout_ms)
            card_page = context.new_page() if workers == 1 else None
            if card_page is not None:
                card_page.set_default_timeout(self.config.request_timeout_ms)
            try:
                if pending_urls and workers == 1:
                    resume()
                navigation_failures = 0
                for query in queries:
                    self._current_query = query
                    if should_stop and should_stop():
                        result.cancelled = True
                        result.messages.append("Search stopped by user.")
                        break
                    if len(result.leads) >= limit or result.blocked:
                        break
                    search_url = self._search_url(params, source, query)
                    checkpoint = load_checkpoint(query) if load_checkpoint else None
                    if checkpoint and self._valid_checkpoint(checkpoint, search_url):
                        search_url = checkpoint['url']
                    report(f"Поиск: {query}; новых лидов {len(result.leads)}/{limit}")
                    listing_started = time.perf_counter()
                    opened = self._open(page, search_url, result)
                    result.count('listing_seconds', time.perf_counter() - listing_started)
                    if not opened:
                        if result.blocked or result.cancelled:
                            outcome = 'blocked' if result.blocked else 'cancelled'
                            result.stats.setdefault('query_outcomes', {})[query] = outcome
                            break
                        navigation_failures += 1
                        result.stats.setdefault('query_outcomes', {})[query] = 'navigation_error'
                        self._publish(result, 'navigation_error')
                        if navigation_failures >= int(self.config.browser.get('navigation_failure_limit', 2)):
                            result.messages.append(f'Navigation circuit paused: {source}; unfinished queries retained')
                            break
                        continue
                    navigation_failures = 0
                    ready_started = time.perf_counter()
                    ready = self._listing_ready(page, source, visible, report, should_stop, result)
                    result.count('listing_seconds', time.perf_counter() - ready_started)
                    if not ready:
                        result.stats.setdefault('query_outcomes', {})[query] = 'cancelled' if result.cancelled else 'blocked'
                        break
                    if self._wrong_map_context(page, params, source):
                        result.stats.setdefault('query_outcomes', {})[query] = 'wrong_context'
                        result.messages.append(f"Wrong map context skipped: {page.url}")
                        report(INCOMPLETE_SEARCH["wrong_context"])
                        continue
                    if source == "2gis" and params.search_area is not None:
                        if self._restrict_2gis_viewport(page):
                            if not self._listing_ready(page, source, visible, report, should_stop, result):
                                result.stats.setdefault('query_outcomes', {})[query] = 'cancelled' if result.cancelled else 'blocked'
                                break
                            if self._wrong_map_context(page, params, source):
                                result.stats.setdefault('query_outcomes', {})[query] = 'wrong_context'
                                report(INCOMPLETE_SEARCH["wrong_context"])
                                continue
                    if checkpoint and self._valid_checkpoint(checkpoint, self._search_url(params, source, query)):
                        self._restore_listing_position(page, source, checkpoint, result, should_stop)
                    self._query_outcome = 'incomplete'
                    self._last_listing_url = None
                    def candidates() -> Iterator[str]:
                        yield from unique_candidates(self._iter_card_urls(page, source, normal_cards_only,
                                                       should_stop, report, result), query)
                    stream = candidates()
                    try:
                        process(stream)
                    except PlaywrightError as exc:
                        result.count('errors')
                        self._query_outcome = 'load_error'
                        result.messages.append(f'Listing error: {source}: {exc}')
                        logger.exception('listing_exception source=%s query=%s', source, query)
                    finally:
                        stream.close()
                    if result.blocked:
                        self._query_outcome = 'blocked'
                    elif len(result.leads) >= limit:
                        self._query_outcome = 'limit'
                    elif result.cancelled or (should_stop and should_stop()):
                        self._query_outcome = 'cancelled'
                    elif params.search_area is not None and self._query_outcome in {'empty', 'end', 'exhausted'}:
                        # Missing points are not proof that the area is empty.
                        if result.rejection_counts.get('coordinates_missing') and not result.leads:
                            self._query_outcome = 'coordinates_unavailable'
                    if on_checkpoint and not result.blocked:
                        try:
                            state = self._result_state(page, source)
                            checkpoint_url = self._last_listing_url if self._query_outcome == 'pagination_error' else page.url
                            self._checkpoint(query, checkpoint_url, state, normal_cards_only, self._query_outcome)
                        except PlaywrightError:
                            logger.warning('checkpoint_unavailable source=%s query=%s', source, query)
                    result.stats.setdefault('query_outcomes', {})[query] = self._query_outcome
                    if on_query_complete:
                        on_query_complete(query, self._query_outcome)
                    self._publish(result, 'query_finished')
                    if self._query_outcome not in {'end', 'exhausted', 'empty'} and len(result.leads) < limit:
                        break
            finally:
                context.close()
                browser.close()

        return self._finish(result, report)

    def _finish(self, result: BrowserSearchResult, report: ProgressCallback) -> BrowserSearchResult:
        source = self._source
        label = '2ГИС' if source == '2gis' else 'Яндекс Карты'
        incomplete = next((INCOMPLETE_SEARCH[v] for v in result.stats.get("query_outcomes", {}).values()
                           if v in INCOMPLETE_SEARCH), None)
        if result.blocked:
            stage = 'карточка' if result.stats['blocked_card'] else 'выдача'
            if result.stats['blocked_resume']:
                stage = 'карточка из очереди'
            reason = ', '.join(f'HTTP {code}' for code in (401, 403, 429) if result.stats.get(f'http_{code}'))
            hint = "Поиск остановлен."
            if result.stats["http_429"]:
                hint = "Карты ограничили частоту запросов. Поиск остановлен, повторите позже."
            elif not self._visible and not reason:
                hint = "Фоновый поиск остановлен. Запустите поиск с окном браузера для ручной проверки."
            result.messages.append(f"{label}, {stage}: доступ ограничен ({reason or 'проверка доступа'}). {hint}")
            report(result.messages[-1])
        elif result.cancelled:
            report("Поиск остановлен пользователем")
        elif incomplete:
            result.messages.append(f"{label}: {incomplete}")
            report(result.messages[-1])
        else:
            report(f"Поиск завершён. Подходящих лидов: {len(result.leads)}")
        self._publish(result, 'blocked' if result.blocked else 'finished')
        result.stats = result.snapshot(source, len(result.leads))
        return result

    @staticmethod
    def _valid_checkpoint(checkpoint: dict, search_url: str) -> bool:
        if checkpoint.get('outcome') in {'end', 'exhausted', 'empty', 'blocked'}:
            return False
        parsed, expected = urlparse(str(checkpoint.get('url', ''))), urlparse(search_url)
        root = re.sub(r'/page/\d+/?$', '', parsed.path).rstrip('/')
        return parsed.scheme == 'https' and parsed.hostname == expected.hostname and root == expected.path.rstrip('/')

    def _checkpoint(self, query: str, url: str, state: dict, normal_only: bool, outcome: str) -> None:
        if self._on_checkpoint:
            urls = [card['href'] for card in state.get('cards', []) if not (normal_only and card.get('promoted'))]
            self._on_checkpoint(query, {'url': url, 'scroll_top': state.get('scroll_top', 0),
                                        'outcome': outcome, 'pending_urls': urls})

    def _restore_listing_position(self, page, source, checkpoint, result, should_stop) -> None:
        target = max(0, float(checkpoint.get('scroll_top', 0)))
        if not target:
            return
        started = time.perf_counter()
        try:
            for _ in range(30):
                if should_stop and should_stop():
                    return
                state = self._result_state(page, source)
                if not state.get('root_found') or state.get('error') or self._is_blocked(page):
                    return
                if state.get('scroll_top', 0) >= target - 5:
                    return
                moved = page.evaluate(PROBE, {'source': source, 'scroll': True, 'target_top': target})
                if moved.get('scroll_top', 0) >= target - 5:
                    return
                self._wait_result_growth(page, source, state.get('ids', []), 1500)
                next_state = self._result_state(page, source)
                if next_state.get('scroll_top', 0) == state.get('scroll_top', 0) and next_state.get('ids') == state.get('ids'):
                    return
        finally:
            result.count('listing_seconds', time.perf_counter() - started)

    def _search_queries(
        self, params: SearchParams, discovery: bool, discovery_queries: list[str] | None = None
    ) -> list[str]:
        if not discovery:
            return [params.niche]
        candidates = discovery_queries or self.config.browser.get("discovery_queries", [])
        candidates = [str(value).strip() for value in candidates]
        return [value for value in candidates if value] or ["услуги"]

    def _search_url(self, params: SearchParams, source: str, niche: str | None = None) -> str:
        niche = niche or params.niche
        if params.search_area is not None:
            west, south, east, north = params.search_area.bounds
            lon, lat = (west + east) / 2, (south + north) / 2
            # Leave room for the results sidebar and the higher map scale at
            # higher latitudes. The displayed rectangle is only a search hint.
            lat_scale = max(.1, math.cos(math.radians(lat)))
            extent = max(east - west, (north - south) / lat_scale * 1.25, .001)
            zoom = max(3, min(18, int(math.log2(1012 / extent))))
            if source == "2gis":
                return f"https://2gis.ru/search/{quote(niche, safe='')}?" + urlencode({"m": f"{lon:.7f},{lat:.7f}/{zoom}"})
            return "https://yandex.ru/maps/?" + urlencode({
                "text": niche, "ll": f"{lon:.7f},{lat:.7f}", "sll": f"{lon:.7f},{lat:.7f}",
                "spn": f"{east-west:.7f},{north-south:.7f}",
                "sspn": f"{east-west:.7f},{north-south:.7f}", "z": zoom, "rspn": 1,
            })
        query = f"{params.city} {niche}"
        context = self._location_context(params.city)
        if source == "2gis":
            return f"https://2gis.ru/{context['2gis']}/search/{quote(query)}"
        return f"https://yandex.ru{context['yandex']}?" + urlencode({"text": query})

    def _location_context(self, locality: str) -> dict[str, str]:
        """Resolve a map region without falling back to a global/Moscow search."""
        locations = self.config.locations.get(self.config.country, {})
        requested = locality.strip().casefold()
        match: dict[str, object] | None = None
        for name, item in locations.items():
            aliases = [name, *list(item.get("aliases", []))] if isinstance(item, dict) else [name]
            if any(requested == str(alias).strip().casefold() for alias in aliases):
                match = item if isinstance(item, dict) else None
                break
        browser = self.config.browser
        return {
            "2gis": str((match or {}).get("map_context") or browser.get("default_2gis_context") or "krasnodar"),
            "yandex": str((match or {}).get("yandex_path") or browser.get("default_yandex_path") or "/maps/35/krasnodar"),
        }

    def _wrong_map_context(self, page, params: SearchParams, source: str) -> bool:
        """Catch explicit viewport jumps; company coordinates remain authoritative."""
        if params.search_area is not None:
            center = viewport_center(page.url, source) if isinstance(page.url, str) else None
            if center is None:
                # Some provider URLs do not expose the map view. Rely on proven
                # coordinates in each card, not a guessed administrative region.
                return False
            west, south, east, north = params.search_area.bounds
            x_pad = max((east - west) / 2, .02)
            y_pad = max((north - south) / 2, .02)
            return not (west - x_pad <= center[0] <= east + x_pad and south - y_pad <= center[1] <= north + y_pad)
        expected = self._location_context(params.city)
        expected_is_moscow = expected["2gis"] == "moscow" if source == "2gis" else "/moscow" in expected["yandex"]
        try:
            title = (page.title() or "").lower()
        except PlaywrightError:
            return False
        return not expected_is_moscow and "в москве" in title

    def _launch_browser(self, playwright, visible: bool, report: ProgressCallback):
        options: dict[str, object] = {"headless": not visible, "slow_mo": 0}
        if self.config.browser.get("engine") == "yandex":
            executable = Path(str(self.config.browser.get("yandex_executable_path", "")))
            if executable.is_file():
                report("Используется установленный Яндекс Браузер")
                try:
                    return playwright.chromium.launch(executable_path=str(executable), **options)
                except PlaywrightError:
                    report("Яндекс Браузер не запустился. Запускаю Chromium")
            else:
                report("Яндекс Браузер не найден. Запускаю Chromium")
        try:
            return playwright.chromium.launch(**options)
        except PlaywrightError:
            if sys.platform != "win32":
                raise
            report("Chromium не запустился. Запускаю Microsoft Edge")
            return playwright.chromium.launch(channel="msedge", **options)

    def _new_context(self, browser):
        # The same desktop layout and native engine UA in both modes.
        return browser.new_context(locale="ru-RU", viewport={"width": 1366, "height": 840})

    def _open(self, page, url: str, result: BrowserSearchResult, should_stop: StopCheck | None = None) -> bool:
        retries = max(0, int(self.config.browser.get("navigation_retries", 2)))
        stop = should_stop or self._stop_check
        parsed = urlparse(url)
        is_map = _is_directory_host(parsed.hostname or '')
        is_card = is_map and re.search(r'/(firm|geo|org)/', parsed.path)
        stage = 'card' if is_card else 'listing'
        for attempt in range(retries + 1):
            response = None
            http_error = False
            if stop and stop():
                result.cancelled = True
                return False
            if attempt:
                result.count('navigation_retries')
            try:
                response = page.goto(url, wait_until="domcontentloaded")
                if stop and stop():
                    result.cancelled = True
                    return False
                if response and response.status in {401, 403, 429}:
                    result.messages.append(f"Access restricted (HTTP {response.status}): {self._log_url(url)}")
                    result.mark_blocked(stage, response.status)
                    result.count('errors')
                    return False
                if response and response.status >= 400:
                    result.count('errors')
                    http_error = True
                    result.messages.append(f"HTTP {response.status} ({attempt + 1}/{retries + 1}): {self._log_url(url)}")
                    if response.status < 500:
                        return False
                    raise PlaywrightError(f"HTTP {response.status}")
                if is_card:
                    if self._is_blocked(page) and not self._wait_for_manual_clear(page, self._visible, self._report, stop):
                        if stop and stop():
                            result.cancelled = True
                            return False
                        result.mark_blocked('card')
                        return False
                    page.wait_for_function(CARD_READY, timeout=int(self.config.browser.get('card_ready_timeout_ms', 5000)), polling=100)
                return True
            except PlaywrightTimeoutError:
                result.count('timeouts')
                result.count('errors')
                result.messages.append(f"Timeout ({attempt + 1}/{retries + 1}): {self._log_url(url)}")
            except PlaywrightError as exc:
                if not http_error:
                    result.count('errors')
                result.messages.append(f"Cannot open ({attempt + 1}/{retries + 1}): {self._log_url(url)}: {str(exc).split('Call log:', 1)[0]}")
            logger.warning('browser_navigation_failed source=%s attempt=%s url=%s reason=%s', self._source, attempt + 1, self._log_url(url), result.messages[-1].split(': https:', 1)[0])
            if stop and stop():
                result.cancelled = True
                return False
            if is_map and self._is_blocked(page):
                result.mark_blocked(stage)
                return False
            if attempt < retries:
                delay = min(1200, 350 * (attempt + 1))
                for offset in range(0, delay, 100):
                    if stop and stop():
                        result.cancelled = True
                        return False
                    try:
                        page.wait_for_timeout(min(100, delay - offset))
                    except PlaywrightError:
                        break
        return False

    def _is_blocked(self, page) -> bool:
        try:
            return "captcha" in page.title().lower() or page.evaluate(ACCESS_BLOCKED) is True
        except PlaywrightError:
            return False

    def _wait_for_manual_clear(
        self, page, visible: bool, report: ProgressCallback, should_stop: StopCheck | None = None
    ) -> bool:
        if not self._is_blocked(page):
            return True
        if not visible:
            return False
        report("Карты запросили проверку. Подтвердите её в окне браузера в течение 90 секунд.")
        for _ in range(45):
            if should_stop and should_stop():
                return False
            page.wait_for_timeout(2000)
            if not self._is_blocked(page):
                report("Проверка пройдена, продолжаю подбор")
                return True
        return False

    def _wait_for_cards(self, page, source: str | None = None) -> bool:
        try:
            timeout = max(500, min(30000, int(self.config.browser.get("listing_ready_timeout_ms", self.config.request_timeout_ms))))
            page.wait_for_function(LIST_READY, arg={'source': source or self._source or '2gis'}, timeout=timeout, polling=200)
            return True
        except PlaywrightTimeoutError:
            return False

    def _listing_ready(self, page, source, visible, report, should_stop, result) -> bool:
        """A challenge may appear during hydration. Never reload it automatically."""
        for attempt in range(2):
            if should_stop and should_stop():
                result.cancelled = True
                return False
            if not self._is_blocked(page):
                if not self._wait_for_cards(page, source):
                    result.count("timeouts")
                if not self._is_blocked(page):
                    return True  # the collector will distinguish a slow/empty/missing list
            if attempt or not self._wait_for_manual_clear(page, visible, report, should_stop):
                if should_stop and should_stop():
                    result.cancelled = True
                else:
                    result.mark_blocked("listing")
                return False
        return False

    def _restrict_2gis_viewport(self, page) -> bool:
        """Use 2GIS' labelled viewport filter if the public control is available."""
        try:
            toggle = page.get_by_role("checkbox", name="На карте", exact=True)
            if toggle.count() != 1 or not toggle.is_visible():
                toggle = page.get_by_role("button", name="На карте", exact=True)
                # An unlabeled state could be a navigation action, not a filter.
                if toggle.count() != 1 or not toggle.is_visible() or toggle.get_attribute("aria-pressed") != "false":
                    return False
            elif toggle.is_checked(timeout=1000):
                return False
            before = self._result_state(page, "2gis").get("ids", [])
            toggle.click(timeout=2500)
            try:
                page.wait_for_function(LIST_CHANGED, arg={"source": "2gis", "ids": before}, timeout=2500, polling=200)
            except PlaywrightTimeoutError:
                pass  # Identical rows can also already fit the viewport.
            return True
        except PlaywrightError:
            # Providers can omit or re-render the control. Exact local polygon
            # validation is still required and does not depend on this filter.
            return False

    @staticmethod
    def _card_urls(state: dict, normal_cards_only: bool = False) -> list[str]:
        urls, known = [], set()
        for candidate in state.get('cards', []):
            href = candidate.get('href')
            if not isinstance(href, str) or not href.startswith(('http://', 'https://')):
                continue
            if normal_cards_only and candidate.get('promoted'):
                continue
            identity = canonical_card_url(href)
            if identity not in known:
                known.add(identity)
                urls.append(href)
        return urls

    def _result_state(self, page, source: str) -> dict:
        return page.evaluate(PROBE, {'source': source})

    def _scroll_results(self, page, source: str) -> bool:
        return bool(page.evaluate(PROBE, {'source': source, 'scroll': True}).get('moved'))

    def _next_results_page(self, page, source: str, visited: set[str], result: BrowserSearchResult | None = None) -> bool:
        self._pagination_failed = False
        current = urlparse(page.url)
        match = re.search(r"/page/(\d+)", current.path)
        number = int(match[1]) if match else 1
        root = re.sub(r"/page/\d+/?$", "", current.path).rstrip("/")
        candidates = page.locator('a[rel="next"], a[href*="/page/"]').evaluate_all(
            "nodes => nodes.map(node => ({href:node.href, next:node.rel === 'next'}))"
        )
        targets = []
        for candidate in candidates:
            href = candidate.get("href", "")
            parsed = urlparse(href)
            if parsed.hostname != current.hostname or href in visited:
                continue
            page_match = re.search(r"/page/(\d+)/?$", parsed.path)
            same_search = re.sub(r"/page/\d+/?$", "", parsed.path).rstrip("/") == root
            if candidate.get("next") and same_search and (not page_match or int(page_match[1]) > number):
                targets.append((number + 1, href))
            elif source == "2gis" and same_search and page_match and int(page_match[1]) > number:
                targets.append((int(page_match[1]), href))
        if not targets:
            return False
        target = min(targets)[1]
        visited.add(target)
        self._last_listing_url = page.url
        result = result if result is not None else BrowserSearchResult()
        if not self._open(page, target, result):
            self._pagination_failed = not (result.blocked or result.cancelled)
            return False
        if self._is_blocked(page):
            result.mark_blocked('listing')
            result.messages.append(f"Access protection on results page: {target}")
            return False
        return True

    def _collect_card_urls(self, page, source: str, normal_cards_only: bool = False, should_stop: StopCheck | None = None, report: ProgressCallback | None = None, result: BrowserSearchResult | None = None) -> list[str]:
        return list(self._iter_card_urls(page, source, normal_cards_only, should_stop, report, result))

    def _wait_result_growth(self, page, source: str, known: list[str], timeout: int) -> bool:
        try:
            page.wait_for_function(GROWTH, arg={'source': source, 'known': known}, timeout=timeout, polling=150)
            return True
        except PlaywrightTimeoutError:
            return False

    def _iter_card_urls(self, page, source: str, normal_cards_only: bool = False, should_stop: StopCheck | None = None, report: ProgressCallback | None = None, result: BrowserSearchResult | None = None) -> Iterator[str]:
        """Read only result-list rows; bound stalls without declaring them exhaustion."""
        result = result if result is not None else BrowserSearchResult()
        known: set[str] = set()
        visited = {page.url}
        settings = self.config.browser.get(source, {})
        settings = settings if isinstance(settings, dict) else {}
        wait_ms = int(settings.get('growth_wait_ms', 2500 if source == '2gis' else 2000))
        max_idle = int(settings.get('stalled_rounds', 3))
        max_scrolls = int(settings.get('max_scrolls', 400))
        idle = quiet = missing = errors = 0
        self._query_outcome = 'budget'
        for number in range(max_scrolls):
            if should_stop and should_stop():
                result.cancelled = True
                self._query_outcome = 'cancelled'
                return
            before = len(known)
            started = time.perf_counter()
            state = self._result_state(page, source)
            urls = self._card_urls(state, normal_cards_only) if state.get('root_found') else []
            result.count('listing_seconds', time.perf_counter() - started)
            self._checkpoint(getattr(self, '_current_query', ''), page.url, state, normal_cards_only, 'incomplete')
            for url in urls:
                identity = canonical_card_url(url)
                if identity not in known:
                    known.add(identity)
                    result.count('cards_found')
                    yield url
                    if should_stop and should_stop():
                        result.cancelled = True
                        self._query_outcome = 'cancelled'
                        return
            if state.get('end'):
                self._query_outcome = 'end' if known else 'empty'
                return
            if state.get('error'):
                errors += 1
                result.count('errors')
                logger.warning('listing_error source=%s error=%s retry=%s', source, state['error'], errors)
                if errors >= 2:
                    self._query_outcome = 'load_error'
                    return
            else:
                errors = 0
            started = time.perf_counter()
            moved = self._scroll_results(page, source) if state.get('root_found') else False
            result.count('scrolls')
            result.count('listing_waits')
            self._wait_result_growth(page, source, list(state.get('ids', [])), wait_ms)
            if should_stop and should_stop():
                result.count('listing_seconds', time.perf_counter() - started)
                result.cancelled = True
                self._query_outcome = 'cancelled'
                return
            if self._is_blocked(page):
                result.count('listing_seconds', time.perf_counter() - started)
                result.mark_blocked('listing')
                self._query_outcome = 'blocked'
                result.messages.append(f'Access protection while loading results: {page.url}')
                return
            state = self._result_state(page, source)
            urls = self._card_urls(state, normal_cards_only) if state.get('root_found') else []
            result.count('listing_seconds', time.perf_counter() - started)
            for url in urls:
                identity = canonical_card_url(url)
                if identity not in known:
                    known.add(identity)
                    result.count('cards_found')
                    yield url
                    if should_stop and should_stop():
                        result.cancelled = True
                        self._query_outcome = 'cancelled'
                        return
            growth = len(known) - before
            if report:
                report(f'{source}: карточек {len(known)}, новых в выдаче {growth}; прокрутка {number + 1}')
            logger.info('listing_progress source=%s round=%s unique=%s growth=%s root=%s loading=%s bottom=%s top=%s',
                        source, number + 1, len(known), growth, state.get('root_found'),
                        state.get('loading'), state.get('at_bottom'), state.get('scroll_top'))
            self._publish(result, 'listing')
            if state.get('end'):
                self._query_outcome = 'end' if known else 'empty'
                return
            missing = missing + 1 if not state.get('root_found') else 0
            if missing >= 2:
                self._query_outcome = 'container_missing'
                return
            if growth or (moved and not state.get('at_bottom')):
                idle = quiet = 0
                continue
            idle += 1
            if state.get('root_found') and state.get('at_bottom') and not state.get('loading') and not state.get('error'):
                started = time.perf_counter()
                advanced = self._next_results_page(page, source, visited, result)
                result.count('listing_seconds', time.perf_counter() - started)
                if result.blocked:
                    self._query_outcome = 'blocked'
                    return
                if getattr(self, '_pagination_failed', False):
                    self._query_outcome = 'pagination_error'
                    return
                if advanced:
                    result.count('pagination_steps')
                    idle = quiet = 0
                    continue
                quiet += 1
                if quiet >= 2:
                    # A blank panel is not evidence of an empty search. Keep it
                    # resumable unless the provider actually signalled the end.
                    self._query_outcome = 'exhausted' if known or state.get('ids') else 'container_missing'
                    return
            if idle >= max_idle:
                self._query_outcome = 'loading_timeout' if state.get('loading') else 'stalled'
                result.count('timeouts')
                result.messages.append(f'Incomplete results: {source}: {self._query_outcome}')
                return
        result.messages.append(f'Listing scroll budget reached: {source}; query remains resumable')

    def _process_cards_on_page(
        self, page, context, card_urls: Iterable[str], params: SearchParams, source: str,
        limit: int, visible: bool, result: BrowserSearchResult, report: ProgressCallback,
        accept_lead: LeadAcceptor | None, should_stop: StopCheck | None,
        remember_cards: CardRemember | None,
        on_card_reviewed: CardReviewed | None = None,
    ) -> None:
        cards = iter(card_urls)
        index = 0
        while len(result.leads) < limit and not result.blocked:
            if should_stop and should_stop():
                result.cancelled = True
                result.messages.append("Search stopped by user.")
                break
            try:
                card_url = next(cards)
            except StopIteration:
                break
            index += 1
            report(f"Компания {index}; новых лидов {len(result.leads)}/{limit}")
            lead, local = self._read_card(page, context, card_url, params, source, visible, should_stop)
            result.cards_opened += local.cards_opened
            result.skipped += local.skipped
            result.messages.extend(local.messages)
            result.merge_stats(local)
            result.blocked = result.blocked or local.blocked
            result.cancelled = result.cancelled or local.cancelled
            for reason, count in local.rejection_counts.items():
                result.rejection_counts[reason] = result.rejection_counts.get(reason, 0) + count
            if on_card_reviewed and local.card_reviewed and not local.blocked and not local.cancelled:
                on_card_reviewed(card_url)
            if should_stop and should_stop():
                result.cancelled = True
                break
            self._accept_candidate(lead, result, accept_lead)
            if remember_cards and not (should_stop and should_stop()) and ((lead is not None and lead.website_status != "WEBSITE_UNKNOWN") or local.permanent_rejection):
                remember_cards([card_url])
            self._publish(result, 'card')
            if result.blocked or result.cancelled or len(result.leads) >= limit:
                break
            time.sleep(max(0, int(self.config.browser.get('card_pause_ms', 150))) / 1000)

    def _process_parallel_cards(
        self, card_urls: Iterable[str], params: SearchParams, source: str, limit: int,
        visible: bool, workers: int, result: BrowserSearchResult, report: ProgressCallback,
        accept_lead: LeadAcceptor | None, should_stop: StopCheck | None,
        remember_cards: CardRemember | None,
        on_card_reviewed: CardReviewed | None = None,
    ) -> None:
        """Claim unique cards from one queue; each worker owns one reusable browser."""
        pending: Queue = Queue()
        identities: set[str] = set()
        cards = iter(card_urls)
        stop = Event()

        def enqueue() -> bool:
            while not stop.is_set() and not result.blocked and not (should_stop and should_stop()):
                try:
                    url = next(cards)
                except StopIteration:
                    return False
                if stop.is_set() or result.blocked or (should_stop and should_stop()):
                    return False
                identity = canonical_card_url(url)
                if identity in identities:
                    result.duplicates += 1
                    continue
                identities.add(identity)
                pending.put(url)
                return True
            return False

        if len(result.leads) >= limit or result.blocked or (should_stop and should_stop()):
            result.cancelled = bool(should_stop and should_stop())
            return
        for _ in range(max(1, min(workers, 2))):
            if not enqueue():
                break
        if pending.empty() or len(result.leads) >= limit or result.blocked:
            return
        if should_stop and should_stop():
            result.cancelled = True
            return
        completed: Queue = Queue()
        workers = max(1, min(workers, 2, pending.qsize()))

        def worker(number: int) -> None:
            failure = BrowserSearchResult()
            try:
                with sync_playwright() as playwright:
                    launch_started = time.perf_counter()
                    browser = self._launch_browser(playwright, visible, report)
                    failure.count('browser_launches')
                    failure.count('browser_seconds', time.perf_counter() - launch_started)
                    try:
                        context = self._new_context(browser)
                        try:
                            page = context.new_page()
                            page.set_default_timeout(self.config.request_timeout_ms)
                            while not stop.is_set() and not (should_stop and should_stop()):
                                try:
                                    url = pending.get_nowait()
                                except Empty:
                                    break
                                report(f"Окно {number}: {canonical_card_url(url)}; в очереди {pending.qsize()}")
                                try:
                                    lead, local = self._read_card(page, context, url, params, source, visible, should_stop)
                                except Exception as exc:
                                    lead, local = None, BrowserSearchResult(skipped=1, messages=[f"Card error: {url}: {exc}"])
                                if local.blocked:
                                    stop.set()
                                acknowledged = Event()
                                completed.put((url, lead, local, acknowledged))
                                # Do not claim another card until the coordinator
                                # has committed/rejected this one and checked the limit.
                                while not acknowledged.wait(.1):
                                    if stop.is_set() or (should_stop and should_stop()):
                                        break
                        finally:
                            context.close()
                    finally:
                        browser.close()
            except Exception as exc:
                failure.count('errors')
                failure.skipped = 1
                failure.messages.append(f"Window {number} error: {exc}")
            finally:
                completed.put((None, None, failure, None))

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="lead-card") as pool:
            futures = [pool.submit(worker, index + 1) for index in range(workers)]
            finished = 0
            try:
                while finished < workers:
                    if should_stop and should_stop():
                        result.cancelled = True
                        stop.set()
                    try:
                        url, lead, local, acknowledged = completed.get(timeout=.2)
                    except Empty:
                        continue
                    if url is None:
                        finished += 1
                    if local is None:
                        continue
                    result.cards_opened += local.cards_opened
                    result.skipped += local.skipped
                    result.messages.extend(local.messages)
                    result.merge_stats(local)
                    for reason, count in local.rejection_counts.items():
                        result.rejection_counts[reason] = result.rejection_counts.get(reason, 0) + count
                    result.blocked = result.blocked or local.blocked
                    try:
                        if url is not None and on_card_reviewed and local.card_reviewed and not local.blocked and not local.cancelled:
                            on_card_reviewed(url)
                        if url is not None and not (should_stop and should_stop()) and len(result.leads) < limit:
                            self._accept_candidate(lead, result, accept_lead)
                            if remember_cards and not (should_stop and should_stop()) and ((lead is not None and lead.website_status != "WEBSITE_UNKNOWN") or local.permanent_rejection):
                                remember_cards([url])
                        if len(result.leads) >= limit or result.blocked:
                            stop.set()
                        elif url is not None and not (should_stop and should_stop()):
                            enqueue()
                            if result.blocked:
                                stop.set()
                    finally:
                        if should_stop and should_stop():
                            result.cancelled = True
                            stop.set()
                        if acknowledged:
                            acknowledged.set()
                    self._publish(result, 'card')
            finally:
                stop.set()
            for future in futures:
                future.result()

    def _read_card(
        self, page, context, card_url: str, params: SearchParams, source: str, visible: bool,
        should_stop: StopCheck | None = None,
    ) -> tuple[Lead | None, BrowserSearchResult]:
        local = BrowserSearchResult()
        started = time.perf_counter()
        local.count('cards_attempted')
        try:
            if should_stop and should_stop():
                local.cancelled = True
                return None, local
            if not self._open(page, card_url, local, should_stop):
                local.skipped = 1
                return None, local
            if self._is_blocked(page):
                local.mark_blocked('card')
                local.messages.append(f"Access protection on card: {card_url}")
                return None, local
            if canonical_card_url(page.url) != canonical_card_url(card_url):
                local.skipped = 1
                local.messages.append(f"Card redirected to a different company: {card_url} -> {page.url}")
                return None, local
            local.cards_opened = 1
            lead = self._lead_from_card(page, params, source, context, local, lambda _: None)
            local.count('cards_processed')
            return lead, local
        except Exception as exc:
            local.count('errors')
            local.count('parse_errors')
            local.card_reviewed = False
            local.permanent_rejection = False
            local.skipped = 1
            local.messages.append(f'Card parse error: {card_url}: {exc}')
            logger.exception('card_parse_error source=%s url=%s', source, card_url)
            return None, local
        finally:
            local.count('card_seconds', time.perf_counter() - started)

    @staticmethod
    def _accept_candidate(lead: Lead | None, result: BrowserSearchResult, accept_lead: LeadAcceptor | None) -> None:
        if lead and (accept_lead is None or accept_lead(lead)):
            if not result.leads:
                result.stats['first_lead_seconds'] = round(time.perf_counter() - result._started, 3)
            result.leads.append(lead)
        elif lead:
            result.skipped += 1

    def _lead_from_card(self, page, params: SearchParams, source: str, context, result: BrowserSearchResult, report: ProgressCallback) -> Lead | None:
        result.permanent_rejection = False
        html = page.content()
        soup = BeautifulSoup(html, "html.parser")
        name = self._title(soup)
        if not name:
            result.messages.append(f"Skipped card without a company name: {page.url}")
            return None

        entity = self._business_entity(soup, name)
        card = self._card_scope(soup)
        card_text = card.get_text(' ', strip=True)
        phone = normalize_phone(str(entity.get("telephone") or "")) or self._phone(card, card_text)
        email = clean_text(str(entity.get("email") or ""), 180) or self._email(card, card_text)
        address = self._structured_address(entity) or self._address(card)
        if source == '2gis' and not entity:
            address_link = card.select_one('a[href*="/geo/"]')
            if address_link:
                address = clean_text(address_link.get_text(' ', strip=True), 240)
        category = self._category(card)
        description = self._description(soup)
        coordinates = company_point(soup, card, page.url, name)
        # A readable organization card is reviewed even if its point is
        # missing or it's ineligible. Review events don't persist exclusions.
        result.card_reviewed = True
        detected_city = None
        if isinstance(entity.get("address"), dict):
            detected_city = entity["address"].get("addressLocality")
        if source == '2gis' and not detected_city:
            meta = soup.select_one('meta[property="og:title"]')
            title = str(meta.get('content') or '') if meta else ''
            if match := re.search(r',\s*([^,—]+)\s*[—–-]\s*2ГИС\s*$', title):
                detected_city = match[1].strip()
                if address and normalize_text(detected_city) not in normalize_text(address):
                    address = f'{detected_city}, {address}'
        if params.search_area is not None:
            location_match = params.search_area.contains(coordinates)
            if not location_match:
                reason = "outside_area" if coordinates else "coordinates_missing"
                result.rejection_counts[reason] = result.rejection_counts.get(reason, 0) + 1
                result.permanent_rejection = bool(coordinates)
                return None
        else:
            location_match, detected_city = is_requested_location(
                self.config.country, params.city, detected_city, address, self.config.locations
            )
            if not location_match:
                result.rejection_counts["location_mismatch"] = result.rejection_counts.get("location_mismatch", 0) + 1
                result.permanent_rejection = bool(address)
                return None
        preliminary = commercial_fit(name, category, description)
        if not preliminary.eligible:
            reason = "public_organization" if preliminary.score == 0 else "low_business_fit"
            result.rejection_counts[reason] = result.rejection_counts.get(reason, 0) + 1
            result.permanent_rejection = True
            return None

        website, social_links, external_profiles, unresolved_site = self._links(card, source, page.url, context, result, entity)
        if result.blocked:
            return None
        values: dict[str, object] = {
            "company_name": name,
            "phone": phone,
            "website": website,
            "email": email,
            "address": address,
            "city": str(detected_city or params.city or "Выбранная область"),
            "requested_city": params.city or "Выбранная область",
            "coordinates": json.dumps({"lon": coordinates[0], "lat": coordinates[1]}) if coordinates else None,
            "detected_city": detected_city,
            "location_match": location_match,
            "category": category,
            "branch_count": self._branch_count(card),
            **self._ratings(entity),
            "lead_source": f"browser_{source}",
            "source": f"browser:{source}",
            "source_url": page.url,
            "description": description,
            "social_links": social_links or None,
            "external_profiles": external_profiles or None,
            "enrichment_sources": website or page.url,
            "enrichment_status": "enriched" if website else "partial",
            "enrichment_confidence": 50 if website else 0,
            "score": 0,
            "final_score": 0,
            "reasons": "публичная карточка карты",
        }
        if website:
            report(f"Analyzing official site: {name}")
            analysis_started = time.perf_counter()
            try:
                analysis = WebsiteAnalyzer(self.config).analyze(context, values)
            finally:
                result.count('website_seconds', time.perf_counter() - analysis_started)
            site_phone = analysis.pop("discovered_phone", None)
            site_email = analysis.pop("discovered_email", None)
            site_social = analysis.pop("discovered_social_links", None)
            if analysis.get("website_status") == "WEBSITE_VERIFIED":
                phone = phone or site_phone
                email = email or site_email
                social_links = self._join(social_links, site_social)
            else:
                # A directory redirect may land on an unrelated business. Never
                # silently import its contact details or credit it as verified.
                values.update(enrichment_status="partial", enrichment_sources=page.url, enrichment_confidence=0)
            values.update(analysis)
            values["phone"] = phone
            values["email"] = email
            values["social_links"] = social_links or None
            values["reasons"] = str(analysis.get("lead_reasons") or values["reasons"])
        elif unresolved_site:
            values.update({
                "website_status": "WEBSITE_UNKNOWN",
                "website_confidence": 0.0,
                "lead_priority": "LOW",
                "lead_type": "website_unknown",
                "lead_reasons": "Не удалось проверить ссылку на сайт в карточке.",
                "reasons": "Нужна ручная проверка ссылки на сайт.",
            })
        else:
            values.update({
                "website_status": "NO_WEBSITE",
                "website_confidence": 0.0,
                "lead_score": 75 if (phone or email or social_links) else 0,
                "lead_priority": "HIGH" if (phone or email or social_links) else "LOW",
                "lead_type": "potential_no_website",
                "lead_reasons": "сайт не найден в карточке; есть прямой контакт" if (phone or email or social_links) else "не найден официальный сайт и прямой контакт",
                "website_problems": "официальный сайт не найден",
                "reasons": "потенциальный лид без сайта" if (phone or email or social_links) else values["reasons"],
            })
        return Lead(**values)

    @staticmethod
    def _branch_count(card) -> int | None:
        """Take explicit counts from this business only, not the whole page."""
        if len(card.select("h1")) != 1:
            return None
        for node in card.select('a,button,[data-testid*="branch"],[class*="branch"]'):
            label = " ".join(node.stripped_strings)
            match = re.fullmatch(r"(?:все\s+)?(\d{1,6})\s+филиал(?:а|ов)?|филиалы\s*[:(·]?\s*(\d{1,6})\)?",
                                 label, flags=re.I)
            if match:
                count = int(match[1] or match[2])
                if count:
                    return count
        return None

    @staticmethod
    def _ratings(entity: dict) -> dict:
        """Only explicit public ratings for the matched JSON-LD business."""
        data = entity.get("aggregateRating")
        if not isinstance(data, dict):
            return {}
        values = {}
        try:
            rating = float(str(data.get("ratingValue")).replace(",", "."))
            if 0 < rating <= 5 and float(data.get("bestRating", 5)) == 5:
                values["rating"] = rating
        except (ValueError, TypeError):
            pass
        # The number of ratings is not necessarily the number of reviews.
        raw_count = str(data.get("reviewCount", "")).strip()
        if re.fullmatch(r"\d{1,9}", raw_count):
            values["reviews_count"] = int(raw_count)
        return values

    @staticmethod
    def _card_scope(soup):
        heading = soup.select_one('h1')
        if heading:
            parents = []
            for parent in heading.parents:
                if parent.name in {'body', 'html', '[document]'}:
                    break
                parents.append(parent)
                if parent.select_one('a[href*="/geo/"],[itemprop="address"],[class*="address"],[data-testid*="address"]'):
                    return parent
            for parent in parents:
                if parent.select_one('a[href^="tel:"],a[href^="mailto:"]') and len(parent.select('h1')) == 1 and len(parent.get_text()) < 10000:
                    return parent
        return soup

    def _business_entity(self, soup: BeautifulSoup, name: str) -> dict:
        def candidates(value):
            if isinstance(value, list):
                for item in value:
                    yield from candidates(item)
            elif isinstance(value, dict):
                yield value
                if "@graph" in value:
                    yield from candidates(value["@graph"])

        expected = normalize_text(name)
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                payload = json.loads(script.get_text())
            except (ValueError, TypeError):
                continue
            for entity in candidates(payload):
                actual = normalize_text(str(entity.get("name") or ""))
                if actual and expected and (actual == expected or actual.startswith(expected + " ")):
                    if entity.get("address") or entity.get("geo") or entity.get("telephone"):
                        return entity
        return {}

    def _title(self, soup: BeautifulSoup) -> str | None:
        h1 = soup.select_one("h1")
        title = h1.get_text(" ", strip=True) if h1 else None
        if not title:
            meta = soup.select_one('meta[property="og:title"], meta[name="title"]')
            title = meta.get("content") if meta else None
        return clean_text(title, 180)

    def _phone(self, soup: BeautifulSoup, text: str) -> str | None:
        phones = [normalize_phone(link.get("href", "").removeprefix("tel:")) for link in soup.select('a[href^="tel:"]')]
        phones = [value for value in phones if value]
        if phones:
            return ", ".join(dict.fromkeys(phones))
        match = PHONE_RE.search(text)
        return normalize_phone(match.group(0)) if match else None

    def _email(self, soup: BeautifulSoup, text: str) -> str | None:
        email_link = soup.select_one('a[href^="mailto:"]')
        if email_link:
            return email_link.get("href", "").removeprefix("mailto:").split("?", 1)[0]
        match = EMAIL_RE.search(text)
        return match.group(0) if match else None

    def _address(self, soup: BeautifulSoup) -> str | None:
        selectors = ('[itemprop="address"]', '[class*="address"]', '[data-testid*="address"]')
        for selector in selectors:
            element = soup.select_one(selector)
            if element:
                value = clean_text(element.get_text(" ", strip=True), 240)
                if value:
                    return value
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                payload = json.loads(script.get_text(strip=True))
            except json.JSONDecodeError:
                continue
            address = self._structured_address(payload)
            if address:
                return address
        text = soup.get_text(" ", strip=True)
        match = re.search(r"(?:адрес|расположение)\s*[:.]?\s*([^|]{8,180})", text, flags=re.IGNORECASE)
        if match:
            return clean_text(match.group(1), 240)
        return None

    def _structured_address(self, value: object) -> str | None:
        if isinstance(value, list):
            for item in value:
                found = self._structured_address(item)
                if found:
                    return found
            return None
        if not isinstance(value, dict):
            return None
        address = value.get("address")
        if isinstance(address, str):
            return clean_text(address, 240)
        if isinstance(address, dict):
            parts = [
                str(address.get(key) or "").strip()
                for key in ("postalCode", "addressLocality", "streetAddress", "addressRegion")
            ]
            text = ", ".join(dict.fromkeys(part for part in parts if part))
            if text:
                return clean_text(text, 240)
        for child in value.values():
            found = self._structured_address(child)
            if found:
                return found
        return None

    def _category(self, soup: BeautifulSoup) -> str | None:
        values: list[str] = []
        for selector in ('a[href*="rubric"]', 'a[href*="category"]', '[class*="rubric"]'):
            for item in soup.select(selector)[:8]:
                text = item.get_text(" ", strip=True)
                if len(text) > 90:
                    continue
                value = clean_text(text, 80)
                if value and value not in values:
                    values.append(value)
        return ", ".join(values)[:400] or None

    def _description(self, soup: BeautifulSoup) -> str | None:
        meta = soup.select_one('meta[name="description"]')
        return clean_text(meta.get("content") if meta else None, 420)

    def _links(self, soup: BeautifulSoup, source: str, card_url: str, context, result: BrowserSearchResult, entity: dict | None = None) -> tuple[str | None, str, str, bool]:
        unresolved_site = False
        website = None
        social: list[str] = []
        profiles: list[str] = []
        entity = entity or {}
        social.extend(extract_entity_contact_links(entity))
        aliases = entity.get("sameAs")
        for value in [entity.get("url"), *(aliases if isinstance(aliases, list) else [aliases])]:
            if not isinstance(value, str):
                continue
            if not website and not normalize_contact_url(value) and is_own_website(value):
                website = value
        social.extend(extract_contact_links(soup, card_url))
        for link in soup.select("a[href]"):
            raw = link.get("href", "")
            if not isinstance(raw, str) or any(ord(char) < 32 or (char.isspace() and char != " ") for char in raw):
                continue
            try:
                href = normalize_web_url(urljoin(card_url, raw.strip(" ")))
            except ValueError:
                continue
            if not href or normalize_contact_url(href):
                continue
            host = urlparse(href).hostname
            label = " ".join(
                value
                for value in (link.get_text(" ", strip=True), link.get("aria-label"), link.get("title"))
                if value
            ).lower()
            domain_label = bool(re.fullmatch(r'(?:https?://)?(?:www\.)?[a-zа-я0-9][a-zа-я0-9.-]+\.[a-zа-я]{2,}(?:/\S*)?', label, flags=re.IGNORECASE))
            social_label = any(word in label for word in ('telegram', 'whatsapp', 'viber', 'телеграм', 'вконтакте')) or bool(re.search(r'\b(?:max|макс|vk)\b', label))
            if (not website and ("сайт" in label or "website" in label or "веб" in label or domain_label)) or social_label:
                candidate = self._resolve_website(context, href, result) if _is_directory_host(host) else href
                if result.blocked:
                    break
                if result.contact_denied:
                    unresolved_site = True
                    break
                if candidate:
                    contact = normalize_contact_url(candidate)
                    if contact:
                        social.append(contact)
                    elif not social_label and is_own_website(candidate):
                        website = candidate
                else:
                    unresolved_site = True
            elif _is_directory_host(host) and href != card_url:
                # Directory navigation and analytics links are not contact profiles.
                continue
        return website, self._join(*social), self._join(*profiles), unresolved_site

    def _resolve_website(self, context, href: str, result: BrowserSearchResult) -> str | None:
        page = context.new_page()
        page.set_default_timeout(min(self.config.request_timeout_ms, 7000))
        try:
            navigation = BrowserSearchResult()
            try:
                response = page.goto(href, wait_until='commit', timeout=min(self.config.request_timeout_ms, 4000))
                if response and response.status in {401, 403, 429}:
                    navigation.count('errors')
                    # A refusal from a directory redirect is a provider block.
                    # A declined external destination affects that site only.
                    if _is_directory_host(urlparse(page.url).hostname or ""):
                        result.mark_blocked("card", response.status)
                    else:
                        result.contact_denied = True
                    result.messages.append(f'HTTP {response.status} on public contact redirect: {self._log_url(href)}')
                    return None
            except PlaywrightTimeoutError:
                navigation.count('timeouts')
                navigation.count('errors')
            except PlaywrightError:
                navigation.count('errors')
                return None
            finally:
                result.merge_stats(navigation)
            final_url = normalize_contact_url(page.url) or normalize_web_url(page.url)
            host = urlparse(final_url).hostname if final_url else None
            return final_url if host and not _is_directory_host(host) else None
        finally:
            page.close()

    def _join(self, *values: str | None) -> str:
        items: list[str] = []
        for value in values:
            if not value:
                continue
            for item in str(value).split(", "):
                item = item.strip()
                if item and item not in items:
                    items.append(item)
        return ", ".join(items)
