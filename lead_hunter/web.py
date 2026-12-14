from __future__ import annotations

import json
import hashlib
import logging
import math
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .browser_source import INCOMPLETE_SEARCH, MapsBrowserAgent
from .browser_metrics import COUNTERS, DURATIONS, empty_stats
from .config import discovery_category_groups, load_config, project_path
from .db import LeadStore
from .lead_rules import Evidence, LeadFilters, assess, public_channels
from .models import SearchParams
from .contacts import contact_channel, normalize_contact_url
from .smart_discovery import PLAN_LABEL, PLAN_VERSION, all_categories, build_plan, category_for, inspect_candidate


JOBS: dict[str, dict[str, object]] = {}
JOBS_LOCK = threading.Lock()
logger = logging.getLogger(__name__)
SOCIAL_LABELS = (
    ("t.me", "Telegram"),
    ("telegram.me", "Telegram"),
    ("wa.me", "WhatsApp"),
    ("whatsapp", "WhatsApp"),
    ("vk.com", "VK"),
    ("viber", "Viber"),
)


def _social_links(value: str | None) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    for url in (value or "").split(", "):
        url = normalize_contact_url(url.strip())
        if not url:
            continue
        label = contact_channel(url)
        if label and not any(item["url"] == url for item in links):
            links.append({"label": label, "url": url})
    return links


def _source_label(row) -> str:
    source = row["lead_source"] or row["source"]
    if "2gis" in source:
        return "2ГИС"
    if "yandex" in source:
        return "Яндекс Карты"
    return source


def _lead_row(row) -> dict[str, object]:
    evidence = Evidence.from_row(row)
    rating = assess(evidence)
    category = category_for(row["smart_category"])
    candidate = inspect_candidate(evidence, rating, category) if category else None
    return {
        "smart_category": row["smart_category"],
        "smart_reason": candidate.reason if candidate else None,
        "smart_next_action": candidate.next_action if candidate else None,
        "fit_score": rating.score,
        "fit_priority": rating.priority,
        "verified": rating.verified,
        "has_contact": bool(rating.channels),
        "is_chain": rating.is_chain,
        "site_status": rating.site_status,
        "site_issues": list(rating.issues),
        "score_breakdown": [{"label": label, "points": points} for label, points in rating.breakdown],
        "id": row["id"],
        "name": row["company_name"],
        "address": row["address"],
        "website": row["website"],
        "phone": row["phone"],
        "email": row["email"],
        "social_links": _social_links(', '.join(filter(None, [row["social_links"], row['external_profiles']]))),
        "source": _source_label(row),
        "score": row["score"],
        "business_fit_score": row["business_opportunity_score"],
        "city": row["city"],
        "category": row["category"],
        "website_status": row["website_status"],
        "manual_website_status": row["manual_website_status"] if row["is_relevant"] else None,
        "website_score": row["website_score"],
        "is_one_page": bool(row["is_one_page"]) if row["is_one_page"] is not None else None,
        "mobile_friendly": bool(row["mobile_friendly"]) if row["mobile_friendly"] is not None else None,
        "lead_score": row["lead_score"],
        "lead_priority": row["lead_priority"],
        "lead_reasons": rating.reasons,
        "website_problems": row["website_problems"],
        "outreach_score": row["outreach_score"],
        "outreach_channel": row["outreach_channel"],
        "outreach_angle": row["outreach_angle"],
        "next_action": rating.next_action,
        "outreach_message": row["outreach_message"],
        "source_url": row["source_url"],
        "is_relevant": bool(row["is_relevant"]),
        "rating": row['rating'],
        "reviews_count": row['reviews_count'],
        "coordinates": row['coordinates'],
        "description": row['description'],
        "page_count": row['page_count'],
        "https_enabled": row['https_enabled'],
    }


def _matches_search_filters(lead, filters: dict[str, object]) -> bool:
    return LeadFilters.parse(filters).matches(Evidence.from_lead(lead))


def _qualified_no_site_candidate(lead, minimum_score: int) -> tuple[bool, int, str]:
    """Require a public contact and corroborating business details."""
    channels = public_channels(Evidence.from_lead(lead))
    parts = []
    if channels:
        parts.append((40, "есть публичный контакт"))
    if len(channels) > 1:
        parts.append((15, "есть дополнительный канал"))
    if lead.address and re.search(r"\d", lead.address):
        parts.append((20, "есть адрес с номером"))
    if lead.category or lead.description:
        parts.append((10, "указана услуга"))
    if lead.company_name and len(lead.company_name.strip()) >= 3 and lead.company_name != "Unknown":
        parts.append((10, "есть название компании"))
    score = sum(points for points, _ in parts)
    return bool(channels) and score >= minimum_score, score, ", ".join(label for _, label in parts)


def _export_snapshot(store: LeadStore) -> bool:
    """A spreadsheet may lock the CSV after the SQLite transaction succeeded."""
    try:
        store.export_csv(store.db_path.with_name("leads.csv"))
        return True
    except OSError:
        logger.warning("CSV unavailable; changes saved in SQLite", exc_info=True)
        return False


def _wait_for_search_retry(job_id: str, should_stop, delay: int) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        job.update({
            "status": "waiting",
            "message": (job.get("source_message") or "Новых подходящих карточек пока нет.")
                       + f" Сохранено {job.get('inserted', 0)}; повторная проверка через {delay} с.",
        })
    deadline = time.monotonic() + delay
    while time.monotonic() < deadline and not should_stop():
        time.sleep(min(.25, max(0, deadline - time.monotonic())))


def _job_snapshot(job: dict) -> dict:
    snapshot = dict(job)
    snapshot['metrics'] = {source: dict(stats) for source, stats in job.get('metrics', {}).items()}
    if job.get('status') in {'queued', 'running', 'waiting'} and job.get('metrics_started_at'):
        elapsed = max(.001, time.time() - job['metrics_started_at'])
        for stats in snapshot['metrics'].values():
            stats['elapsed_seconds'] = round(elapsed, 3)
            stats['leads_per_minute'] = round(stats.get('new_leads', 0) * 60 / elapsed, 3)
    return snapshot


def _values(payload: dict, key: str, fallback: str):
    raw = payload.get(key)
    if raw is None:
        return [fallback] if fallback else []
    if not isinstance(raw, list) or len(raw) > 20 or any(not isinstance(x, str) for x in raw):
        raise ValueError("Выберите не более 20 значений в каждом списке")
    return list(dict.fromkeys(x.strip() for x in raw if x.strip()))


def _scope(payload: dict):
    source = str(payload.get("source") or "2gis")
    if source not in {"2gis", "yandex"}:
        raise ValueError("Неизвестный источник")
    city = str(payload.get("city") or "").strip()
    cities = _values(payload, "cities", city)
    geo_mode = str(payload.get("geo_mode") or "city")
    if geo_mode not in {"city", "area"}:
        raise ValueError("Неизвестный режим географии")
    if geo_mode == "area" and not payload.get("search_area"):
        raise ValueError("Выделите область на карте")
    locations = [""] if geo_mode == "area" else cities or [city]
    params = [
        SearchParams(niche="услуги", city=location,
                     search_area=payload.get("search_area") if geo_mode == "area" else None)
        for location in locations
    ]
    return source, geo_mode, params


def smart_plan(payload: dict) -> dict:
    source, mode, locations = _scope(payload)
    return {
        "version": PLAN_VERSION, "evidence_label": PLAN_LABEL,
        "plan": [category.to_json() for category in build_plan(payload.get("smart_categories"))],
        "available_categories": all_categories(),
        "source": source, "geo_mode": mode,
        "cities": [location.city for location in locations if location.city],
    }


def _area_rejection(params: SearchParams, coords: str | None) -> str | None:
    if params.search_area is None:
        return None
    try:
        point = json.loads(coords or "{}")
        lon, lat = point["lon"], point["lat"]
        if (type(lon) not in (float, int) or type(lat) not in (float, int)
                or not math.isfinite(lon) or not math.isfinite(lat)
                or not -180 <= lon <= 180 or not -90 <= lat <= 90):
            return "coordinates_missing"
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return "coordinates_missing"
    return None if params.search_area.contains((lon, lat)) else "outside_area"


def start_search(payload: dict[str, object]) -> str:
    job_id = uuid.uuid4().hex
    source, geo_mode, locations = _scope(payload)
    niche = str(payload.get("niche") or "").strip()
    categories = _values(payload, "categories", niche)
    smart = payload.get("smart") is True
    plan = build_plan(payload.get("smart_categories")) if smart else ()
    if smart:
        categories = [category.query for category in plan]
    discovery = bool(payload.get("discovery")) and not smart
    normal_cards_only = bool(payload.get("normal_cards_only", True))
    workers = max(1, min(int(payload.get("workers") or 1), 2))
    search_filters = payload.get("search_filters", {})
    if not isinstance(search_filters, dict):
        raise ValueError("Некорректные фильтры")
    criteria = LeadFilters.parse(search_filters)
    limit = max(1, min(int(payload.get("limit") or 20), 500))
    visible = bool(payload.get("visible", True))
    if not categories and not discovery:
        raise ValueError("Укажите категорию или включите режим «Разнобой услуг»")
    topics = ["услуги"] if discovery else categories
    pairs = ([(location, category) for category in topics for location in locations] if smart
             else [(location, category) for location in locations for category in topics])
    contexts = []
    for location, category in pairs:
        params = SearchParams(niche=category, city=location.city, search_area=location.search_area)
        prefix = f"smart-{PLAN_VERSION}:" if smart else "commercial-v5-area:" if geo_mode == "area" else "commercial-v4:"
        key = prefix + hashlib.sha256(json.dumps({
            "params": params.model_dump(), "filters": search_filters, "normal_cards_only": normal_cards_only,
        }, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
        contexts.append((params, key))
    with JOBS_LOCK:
        if any(item["status"] in {"queued", "running", "waiting"} for item in JOBS.values()):
            raise ValueError("Один браузерный подбор уже выполняется")
        JOBS[job_id] = {
            "status": "queued", "message": "Ожидание запуска", "mode": "smart" if smart else "manual",
            "geo_mode": geo_mode, "target": limit, "plan": [category.to_json() for category in plan],
            "run_reviewed": 0, "scanned": 0, "run_eligible": 0, "run_discovered": 0,
            "started_at": datetime.now().isoformat(timespec="seconds"), "cancel_requested": False,
        }

    def worker() -> None:
        search_params, scope_key = contexts[0]
        def progress(message: str) -> None:
            logger.info('search_progress job=%s source=%s message=%s', job_id, source, message[:500])
            with JOBS_LOCK:
                JOBS[job_id].update({"message": message, "status": "running"})

        def should_stop() -> bool:
            with JOBS_LOCK:
                return bool(JOBS.get(job_id, {}).get("cancel_requested"))

        try:
            config = load_config()
            store = LeadStore(project_path(config.database_path))
            try:
                rejected_duplicates = 0
                rejected_no_site = 0
                accepted_no_site = 0
                rejection_counts: dict[str, int] = {}
                deferred_urls: set[str] = set()
                inserted_total = 0
                reviewed_urls: set[str] = set()
                discovered_urls: set[str] = set()
                batch_target = limit
                metrics_total = empty_stats()
                outcomes = {}
                metrics_started = time.perf_counter()
                metrics_saved_at = 0.0
                with JOBS_LOCK:
                    JOBS[job_id]['metrics_started_at'] = time.time()

                def metrics(snapshot: dict) -> None:
                    nonlocal metrics_saved_at
                    merged = {key: metrics_total.get(key, 0) + snapshot.get(key, 0) for key in (*COUNTERS, *DURATIONS)}
                    elapsed = max(.001, time.perf_counter() - metrics_started)
                    merged.update(source=source, new_leads=inserted_total,
                                  elapsed_seconds=round(elapsed, 3), phase=snapshot.get('phase', 'search'),
                                  avg_card_seconds=round(merged['card_seconds'] / max(1, merged['cards_attempted']), 3),
                                  leads_per_minute=round(inserted_total * 60 / elapsed, 3))
                    merged['duplicates_skipped'] += rejected_duplicates
                    outcomes.update(snapshot.get('query_outcomes', {}))
                    merged['query_outcomes'] = dict(outcomes)
                    with JOBS_LOCK:
                        JOBS[job_id]['metrics'] = {source: merged}
                    if time.perf_counter() - metrics_saved_at >= 2 or snapshot.get('phase') in {'finished', 'done', 'cancelled', 'blocked', 'error'}:
                        store.save_browser_run(job_id, source, merged)
                        metrics_saved_at = time.perf_counter()

                def record_reviewed(urls) -> None:
                    keys = [store._card_url(url) for url in urls if url]
                    reviewed_urls.update(keys)
                    discovered_urls.update(keys)
                    with JOBS_LOCK:
                        JOBS[job_id].update(
                            run_reviewed=len(reviewed_urls), scanned=len(reviewed_urls),
                            run_discovered=len(discovered_urls),
                        )

                def remember(urls) -> None:
                    urls = list(urls)
                    record_reviewed(urls)
                    store.record_browser_reviews([url for url in urls if store._card_url(url) not in deferred_urls], scope_key)

                def discovered(url: str, query: str) -> None:
                    discovered_urls.add(store._card_url(url))
                    with JOBS_LOCK:
                        JOBS[job_id]["run_discovered"] = len(discovered_urls)
                    store.enqueue_browser_cards([url], scope_key, source, query)
                    store.mark_browser_attempt(url, scope_key)

                def query_complete(query: str, outcome: str) -> None:
                    if discovery and outcome in {'end', 'exhausted', 'empty'}:
                        store.advance_discovery_query(source, scope_key, directions, query)
                    logger.info('query_finished job=%s source=%s query=%s outcome=%s', job_id, source, query, outcome)

                def checkpoint(query: str, state: dict) -> None:
                    store.enqueue_browser_cards(state.get('pending_urls', []), scope_key, source, query)
                    store.save_browser_checkpoint(scope_key, source, query, state['url'], state['scroll_top'], state['outcome'])

                def reject(reason: str) -> bool:
                    rejection_counts[reason] = rejection_counts.get(reason, 0) + 1
                    with JOBS_LOCK:
                        JOBS[job_id]["rejection_counts"] = dict(rejection_counts)
                    return False

                max_no_site = max(
                    1,
                    limit * int(config.browser.get("max_no_site_share_percent", 35)) // 100,
                )
                if smart or criteria.site_status == "absent":
                    max_no_site = limit
                min_no_site_score = int(config.browser.get("min_no_site_score", 70))

                def accept(lead) -> bool:
                    nonlocal rejected_duplicates, rejected_no_site, accepted_no_site, inserted_total
                    # A parsed card counts even if it is out of area or rejected.
                    if lead.source_url:
                        record_reviewed([lead.source_url])
                    if should_stop() or inserted_total >= batch_target:
                        return False
                    if reason := _area_rejection(search_params, lead.coordinates):
                        return reject(reason)
                    evidence = Evidence.from_lead(lead)
                    rating = assess(evidence)
                    is_no_site = rating.site_status == "absent"
                    if not lead.location_match:
                        return reject("location_mismatch")
                    if not rating.fit.eligible or rating.score == 0:
                        return reject("low_business_fit")
                    if is_no_site and not _qualified_no_site_candidate(lead, min_no_site_score)[0]:
                        rejected_no_site += 1
                        return reject("contact_or_site_evidence")
                    if rating.site_status == "unknown" and not (
                        rating.channels and lead.address and (lead.category or lead.description)
                    ):
                        return reject("contact_or_site_evidence")
                    category = category_for(search_params.niche) if smart else None
                    candidate = inspect_candidate(evidence, rating, category) if category else None
                    if smart and not candidate:
                        return reject("smart_insufficient_evidence")
                    if not criteria.matches(evidence):
                        return reject("selected_filters")
                    if store.is_duplicate(lead):
                        rejected_duplicates += 1
                        return reject("duplicate")
                    if is_no_site and accepted_no_site >= max_no_site:
                        rejected_no_site += 1
                        deferred_urls.add(store._card_url(lead.source_url or ""))
                        return reject("no_site_quota")
                    lead.business_opportunity_score = rating.fit.score
                    lead.lead_score = rating.score
                    lead.is_good_fit = rating.priority == "HIGH"
                    lead.lead_priority = rating.priority
                    lead.reasons = lead.lead_reasons = rating.reasons
                    lead.next_action = candidate.next_action if candidate else rating.next_action
                    if not store.upsert(lead, smart_category=category.query if category else None):
                        rejected_duplicates += 1
                        return reject("duplicate")
                    inserted_total += 1
                    if is_no_site:
                        accepted_no_site += 1
                    with JOBS_LOCK:
                        JOBS[job_id].update({"inserted": inserted_total, "found": inserted_total,
                                             "run_eligible": inserted_total})
                    return True

                duplicates_total = 0
                discovered_total = 0
                opened_total = 0
                skipped_total = 0
                last_messages: list[str] = []
                blocked = False
                cancelled = False
                batch_number = 0
                idle_batches = 0
                idle_cycles = 0
                exhausted = False
                source_failure = ""
                smart_failures = []
                batch_size = max(1, int(config.browser.get("discovery_batch_size", 80)))
                directions = discovery_category_groups()
                cycle_batches = len(contexts) * ((len(directions) + batch_size - 1) // batch_size if discovery else 1)

                # A batch ending with duplicates, rejected cards, or navigation
                # timeouts is not a completed search. Keep advancing through new
                # categories until the requested number of newly saved leads exists.
                while inserted_total < limit:
                    if should_stop():
                        cancelled = True
                        break
                    batch_number += 1
                    search_params, scope_key = contexts[(batch_number - 1) % len(contexts)]
                    with JOBS_LOCK:
                        JOBS[job_id].update(current_city=search_params.city or 'Область карты', current_category=search_params.niche, combinations=len(contexts), target=limit)
                    inserted_before_batch = inserted_total
                    batch_target = min(
                        limit, inserted_total + max(1, math.ceil(limit / len(contexts))),
                    ) if smart and batch_number <= len(contexts) else limit
                    discovery_queries = None
                    if discovery:
                        discovery_queries = store.next_discovery_queries(
                            source,
                            scope_key,
                            directions,
                            batch_size,
                            advance=False,
                        )
                        progress(
                            f"Разнобой: серия {batch_number}, {len(discovery_queries)} направлений; "
                            f"новых {inserted_total}/{limit}"
                        )
                    else:
                        # The same category is retried after a partial map load;
                        # persistent card memory still prevents known cards from
                        # consuming the requested-new-lead limit.
                        progress(f"Категория: серия {batch_number}; новых {inserted_total}/{limit}")

                    result = MapsBrowserAgent(config).search(
                        search_params,
                        source=source,
                        limit=batch_target - inserted_total,
                        visible=visible,
                        on_progress=progress,
                        accept_lead=accept,
                        discovery=discovery,
                        normal_cards_only=normal_cards_only,
                        workers=workers,
                        is_card_seen=lambda url: store._card_url(url) in deferred_urls or store.browser_card_seen(url, scope_key) or not store.browser_card_retry_due(url, scope_key),
                        remember_cards=remember,
                        discovery_queries=discovery_queries,
                        should_stop=should_stop,
                        on_metrics=metrics,
                        on_discovered=discovered,
                        on_query_complete=query_complete,
                        pending_urls=store.pending_browser_cards(scope_key, source),
                        load_checkpoint=lambda query: store.browser_checkpoint(scope_key, source, query),
                        on_checkpoint=checkpoint,
                    )
                    metrics({**result.stats, 'phase': 'finished'})
                    for key in (*COUNTERS, *DURATIONS):
                        metrics_total[key] += result.stats.get(key, 0)
                    for reason, count in result.rejection_counts.items():
                        rejection_counts[reason] = rejection_counts.get(reason, 0) + count
                    discovered_total += result.discovered
                    duplicates_total += result.duplicates
                    opened_total += result.cards_opened
                    skipped_total += result.skipped
                    last_messages = result.messages
                    if inserted_total > inserted_before_batch:
                        _export_snapshot(store)

                    with JOBS_LOCK:
                        job = JOBS[job_id]
                        job.update({
                            "status": "running",
                            "message": f"Серия {batch_number} завершена; новых {inserted_total}/{limit}. Продолжаю подбор.",
                            "found": inserted_total,
                            "discovered": discovered_total,
                            "opened": opened_total,
                            "inserted": inserted_total,
                            "duplicates": duplicates_total + rejected_duplicates,
                            "rejected_no_site": rejected_no_site,
                            "no_site_saved": accepted_no_site,
                            "skipped": skipped_total,
                            "rejection_counts": dict(rejection_counts),
                        })
                    if result.cancelled or should_stop():
                        cancelled = True
                        break
                    if result.blocked:
                        blocked = True
                        break

                    if inserted_total > inserted_before_batch:
                        idle_batches = idle_cycles = 0
                    else:
                        idle_batches += 1
                    incomplete = next((INCOMPLETE_SEARCH[outcome] for outcome in
                                       result.stats.get("query_outcomes", {}).values()
                                       if outcome in INCOMPLETE_SEARCH), "")
                    if smart:
                        if incomplete:
                            smart_failures.append(last_messages[-1] if last_messages else incomplete)
                        # One balanced first pass, then a single pass for leftover slots.
                        if inserted_total < limit and batch_number >= 2 * len(contexts):
                            source_failure = smart_failures[-1] if smart_failures else ""
                            exhausted = not source_failure
                            break
                        continue
                    if inserted_total < limit and (idle_batches >= cycle_batches or incomplete):
                        reason = last_messages[-1] if incomplete and last_messages else incomplete
                        if idle_cycles >= 2 or (
                            geo_mode == "area" and incomplete == INCOMPLETE_SEARCH.get("coordinates_unavailable")
                            and batch_number >= cycle_batches
                        ):
                            source_failure = reason
                            exhausted = not source_failure
                            break
                        with JOBS_LOCK:
                            JOBS[job_id]["source_message"] = reason
                        _wait_for_search_retry(job_id, should_stop, 30 * 2 ** idle_cycles)
                        idle_cycles += 1
                        idle_batches = 0

                saved = f"Сохранено {inserted_total}/{limit}."
                if cancelled:
                    status, message = "cancelled", f"Подбор остановлен пользователем. {saved}"
                elif blocked:
                    status, message = "blocked", (last_messages[-1] if last_messages else "Ограничение доступа")
                elif source_failure:
                    status, message = "error", f"{source_failure} {saved}"
                elif exhausted:
                    reason = "В этом прогоне больше новых совпадений не найдено."
                    if geo_mode == "area":
                        reason = "В этом прогоне не найдено больше новых совпадений внутри выделенной области."
                        missing = rejection_counts.get("coordinates_missing", 0)
                        if missing:
                            reason += f" Пропущено без точных координат: {missing}."
                    status, message = "done", f"{reason} {saved} Измените категорию или фильтры."
                else:
                    status, message = "done", f"Подбор выполнил лимит: {inserted_total}/{limit} новых лидов"
                metrics({"phase": status})
            finally:
                store.close()
            with JOBS_LOCK:
                JOBS[job_id].update(
                    {
                        "status": status,
                        "message": message,
                        "found": inserted_total,
                        "discovered": discovered_total,
                        "opened": opened_total,
                        "inserted": inserted_total,
                        "duplicates": duplicates_total + rejected_duplicates,
                        "skipped": skipped_total,
                        "rejected_no_site": rejected_no_site,
                        "no_site_saved": accepted_no_site,
                    }
                )
        except Exception as exc:
            logger.exception('search_failed job=%s source=%s', job_id, source)
            with JOBS_LOCK:
                JOBS[job_id].update({"status": "error", "message": str(exc)})

    threading.Thread(target=worker, name=f"lead-search-{job_id[:8]}", daemon=True).start()
    return job_id


class LeadHunterHandler(BaseHTTPRequestHandler):
    def _local_request(self) -> bool:
        port = self.server.server_address[1]
        hosts = {f'127.0.0.1:{port}', f'localhost:{port}'}
        if self.headers.get('Host', '').lower() not in hosts:
            self._json({'error': 'Недопустимый адрес локального приложения'}, HTTPStatus.FORBIDDEN)
            return False
        origin = self.headers.get('Origin')
        if self.command == 'POST' and (self.headers.get('Sec-Fetch-Site') == 'cross-site' or (origin and origin not in {f'http://{host}' for host in hosts})):
            self._json({'error': 'Запрос из другого сайта запрещён'}, HTTPStatus.FORBIDDEN)
            return False
        return True

    def do_GET(self) -> None:
        if not self._local_request():
            return
        try:
            self._get()
        except (ValueError, KeyError) as exc:
            self._json({'error': str(exc)}, HTTPStatus.BAD_REQUEST)

    def _get(self) -> None:
        parsed = urlparse(self.path)
        from .demo_http import handle_demo_request
        from .publishing import handle_publishing_request
        if handle_demo_request(self, 'GET', self.path) or handle_publishing_request(self, 'GET', parsed.path):
            return
        if parsed.path == "/":
            self._html((Path(__file__).parent / 'static/index.html').read_text(encoding='utf-8'))
            return
        if parsed.path.startswith('/static/'):
            name = parsed.path.removeprefix('/static/')
            static_types = {
                'app.js': 'application/javascript; charset=utf-8',
                'lucide.min.js': 'application/javascript; charset=utf-8',
                'app.css': 'text/css; charset=utf-8',
                'paxomcore-mark.svg': 'image/svg+xml',
                'paxom-galaxy.jpg': 'image/jpeg',
                'vendor/leaflet/leaflet.css': 'text/css; charset=utf-8',
                'vendor/leaflet/leaflet.draw.css': 'text/css; charset=utf-8',
                'vendor/leaflet/leaflet.js': 'application/javascript; charset=utf-8',
                'vendor/leaflet/leaflet.draw.js': 'application/javascript; charset=utf-8',
                'vendor/leaflet/Leaflet.LICENSE': 'text/plain; charset=utf-8',
                'vendor/leaflet/Leaflet.Draw.LICENSE': 'text/plain; charset=utf-8',
                **{f'vendor/leaflet/images/{name}': 'image/png' for name in (
                    'layers-2x.png', 'layers.png', 'marker-icon-2x.png', 'marker-icon.png',
                    'marker-shadow.png', 'spritesheet-2x.png', 'spritesheet.png',
                )},
                'vendor/leaflet/images/spritesheet.svg': 'image/svg+xml',
            }
            if name not in static_types:
                self.send_error(404)
                return
            path = Path(__file__).parent / 'static' / name
            if not path.is_file():
                self.send_error(404)
                return
            data = path.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', static_types[name])
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if parsed.path == '/api/options':
            config = load_config()
            store = LeadStore(project_path(config.database_path))
            try:
                lead_cities = [row[0] for row in store.conn.execute("SELECT DISTINCT city FROM leads WHERE source LIKE 'browser:%' ORDER BY city")]
            finally:
                store.close()
            self._json({
                'cities': list(config.locations.get(config.country, {})), 'default_city': config.default_city,
                'lead_cities': lead_cities, 'categories': discovery_category_groups(),
            })
            return
        if parsed.path == '/api/export':
            store = LeadStore(project_path(load_config().database_path))
            try:
                with tempfile.TemporaryDirectory() as directory:
                    output = Path(directory) / 'leads.csv'
                    store.export_csv(output)
                    data = output.read_bytes()
            finally:
                store.close()
            self.send_response(200)
            self.send_header('Content-Type', 'text/csv; charset=utf-8')
            self.send_header('Content-Disposition', 'attachment; filename="leads.csv"')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)
            return
        if parsed.path == "/api/leads":
            query = parse_qs(parsed.query)
            view = query.get("view", ["candidates"])[0]
            filters = {
                'q': query.get('q', [''])[0],
                'city': query.get('city', [''])[0],
                'channel': query.get('channel', [''])[0],
                'sort': query.get('sort', ['score'])[0],
                **{key: query[key][0] for key in LeadFilters.__dataclass_fields__ if key in query},
            }
            LeadStore._browser_view(view)
            LeadFilters.parse(filters)
            store = LeadStore(project_path(load_config().database_path))
            try:
                page = max(1, int(query.get('page', ['1'])[0]))
                page_size = max(1, min(100, int(query.get('page_size', ['40'])[0])))
                if (page - 1) * page_size > 2**63 - 1:
                    raise ValueError('Номер страницы слишком велик')
                total = store.browser_leads(view=view, filters=filters, count_only=True)
                rows = [_lead_row(row) for row in store.browser_leads(page_size, view=view, filters=filters, offset=(page-1)*page_size)]
            finally:
                store.close()
            self._json({"leads": rows, "view": view, 'total': total, 'page': page, 'page_size': page_size})
            return
        if parsed.path == "/api/stats":
            store = LeadStore(project_path(load_config().database_path))
            try:
                self._json(store.browser_stats())
            finally:
                store.close()
            return
        if parsed.path == '/api/search_stats':
            store = LeadStore(project_path(load_config().database_path))
            try:
                self._json({'runs': store.browser_run_stats(20)})
            finally:
                store.close()
            return
        if parsed.path == "/api/jobs/active":
            with JOBS_LOCK:
                active = next(((key, _job_snapshot(job)) for key, job in JOBS.items() if job["status"] in {"queued", "running", "waiting"}), None)
            self._json({"job_id": active[0], "job": active[1]} if active else {"job_id": None, "job": None})
            return
        if parsed.path.startswith("/api/jobs/"):
            job_id = parsed.path.rsplit("/", 1)[-1]
            with JOBS_LOCK:
                stored_job = JOBS.get(job_id)
                job = _job_snapshot(stored_job) if stored_job else None
            self._json(job or {"error": "Задача не найдена"}, HTTPStatus.OK if job else HTTPStatus.NOT_FOUND)
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._local_request():
            return
        parsed = urlparse(self.path)
        try:
            payload = self._payload()
            from .demo_http import handle_demo_request
            from .publishing import handle_publishing_request
            if handle_demo_request(self, 'POST', parsed.path, payload) or handle_publishing_request(self, 'POST', parsed.path, payload):
                return
            if parsed.path == "/api/smart-plan":
                self._json(smart_plan(payload))
                return
            if parsed.path == "/api/search":
                self._json({"job_id": start_search(payload)}, HTTPStatus.ACCEPTED)
                return
            cancel_match = re.fullmatch(r"/api/jobs/([a-f0-9]+)/cancel", parsed.path)
            if cancel_match:
                with JOBS_LOCK:
                    job = JOBS.get(cancel_match.group(1))
                    if job and job.get("status") in {"queued", "running", "waiting"}:
                        job["cancel_requested"] = True
                        job["message"] = "Остановка запрошена; закрываю текущую карточку"
                        self._json({"ok": True})
                        return
                self._json({"ok": False}, HTTPStatus.NOT_FOUND)
                return
            match = re.fullmatch(r"/api/leads/(\d+)/relevant", parsed.path)
            if match:
                if not isinstance(payload.get("is_relevant"), bool):
                    raise ValueError("Не указана вкладка назначения")
                store = LeadStore(project_path(load_config().database_path))
                try:
                    changed = store.set_relevant(int(match.group(1)), bool(payload.get("is_relevant")))
                    csv_updated = _export_snapshot(store)
                finally:
                    store.close()
                self._json({"ok": changed, "csv_updated": csv_updated}, HTTPStatus.OK if changed else HTTPStatus.NOT_FOUND)
                return
            site_match = re.fullmatch(r"/api/leads/(\d+)/website-label", parsed.path)
            if site_match:
                if set(payload) != {"status"}:
                    raise ValueError("Укажите только метку сайта")
                store = LeadStore(project_path(load_config().database_path))
                try:
                    changed = store.set_manual_website_status(int(site_match.group(1)), payload["status"])
                finally:
                    store.close()
                self._json(
                    {"ok": True} if changed else {"error": "Компании нет во вкладке «К связи»"},
                    HTTPStatus.OK if changed else HTTPStatus.NOT_FOUND,
                )
                return
            if parsed.path == "/api/leads/delete":
                ids = payload.get("ids")
                if not isinstance(ids, list) or any(type(i) is not int or not 0 < i < 2**63 for i in ids):
                    raise ValueError("Нужен список идентификаторов")
                if "relevant" in payload and not isinstance(payload["relevant"], bool):
                    raise ValueError("Не указана вкладка")
                store = LeadStore(project_path(load_config().database_path))
                try:
                    deleted = store.delete_browser_leads(ids, relevant=payload.get("relevant"), view=payload.get("view"))
                    csv_updated = _export_snapshot(store)
                finally:
                    store.close()
                self._json({"deleted": deleted, "csv_updated": csv_updated})
                return
            if parsed.path == "/api/leads/clear":
                if not isinstance(payload.get("relevant"), bool):
                    raise ValueError("Явно укажите вкладку для очистки")
                relevant = payload["relevant"]
                store = LeadStore(project_path(load_config().database_path))
                try:
                    view = payload.get("view")
                    if view is not None and (view == "relevant") != relevant:
                        raise ValueError("Указаны разные вкладки")
                    deleted = store.clear_browser_leads(relevant, view=view)
                    csv_updated = _export_snapshot(store)
                finally:
                    store.close()
                self._json({"deleted": deleted, "csv_updated": csv_updated})
                return
            self.send_error(HTTPStatus.NOT_FOUND)
        except (ValueError, json.JSONDecodeError) as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def _payload(self) -> dict[str, object]:
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0 or length > 12_000_000:
            raise ValueError('Слишком большой запрос')
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Ожидался JSON-объект")
        return payload

    def _json(self, payload: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _html(self, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args) -> None:
        return


# Keep the legacy page import available without shipping a second UI.
PAGE = PAGE_V2 = (Path(__file__).parent / "static/index.html").read_text(encoding="utf-8")


def configure_logging() -> None:
    from logging.handlers import RotatingFileHandler

    log_path = project_path('diagnostics/browser.log')
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_path, maxBytes=3_000_000, backupCount=3, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
    logging.getLogger('lead_hunter').setLevel(logging.INFO)
    logging.getLogger('lead_hunter').addHandler(handler)


def main() -> None:
    configure_logging()
    server = ThreadingHTTPServer(("127.0.0.1", 8000), LeadHunterHandler)
    print("Lead Hunter UI: http://127.0.0.1:8000")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
