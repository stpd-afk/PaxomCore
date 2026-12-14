from __future__ import annotations

import base64
import json
import logging
import os
import re
from datetime import datetime
from dataclasses import dataclass
from urllib import request
from urllib.parse import parse_qs, quote_plus, urlencode, unquote, urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from .config import AppConfig
from .contacts import CONTACT_HOSTS, extract_contact_links, normalize_contact_url, normalize_web_url
from .db import company_similarity
from .lead_rules import is_own_website
from .models import Lead, SearchParams


logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Zа-яА-Я]{2,}")
PHONE_RE = re.compile(
    r"(?:\+7|8)?[\s(.-]*\d{3,5}[\s).-]*\d{2,3}[\s.-]*\d{2}[\s.-]*\d{2}"
)
BLOCK_MARKERS = ("captcha", "robot", "access denied", "доступ ограничен", "проверка")
SKIP_HOST_PARTS = (
    "bing.com",
    "duckduckgo.com",
    "google.com",
    "youtube.com",
    "microsoft.com",
    "live.com",
    "apple.com",
    "apk",
)
RUSKUBAN_BASE_URL = "https://ruskuban.ru"
RUSKUBAN_BRANCH_URL = f"{RUSKUBAN_BASE_URL}/branches/49-stroitelstvo-stroitelnyie-materialyi"
TWOGIS_ITEMS_URL = "https://catalog.api.2gis.com/3.0/items"
TWOGIS_BYID_URL = "https://catalog.api.2gis.com/3.0/items/byid"
TWOGIS_DETAIL_FIELDS = (
    "items.contact_groups,items.rubrics,items.point,items.schedule,"
    "items.reviews,items.links,items.org"
)
RUSKUBAN_NICHE_WORDS = (
    "строит",
    "ремонт",
    "монтаж",
    "материал",
    "кров",
    "бетон",
    "окн",
    "отдел",
    "коттедж",
    "техника",
    "электромонтаж",
    "изоляц",
)
LARGE_COMPANY_MARKERS = (
    "федераль",
    "холдинг",
    "группа компаний",
    "девелопер",
    "застройщик",
    "сеть",
    "франшиза",
    "филиал",
    "представительство",
    "инвесторам",
    "пресс-центр",
    "личный кабинет",
    "вакансии",
    "карьера",
)
FEDERAL_MARKERS = ("8 (800)", "8-800", "+7 (800)", "по всей россии", "в регионах")
MESSENGER_MARKERS = ("whatsapp", "wa.me", "telegram", "t.me", "viber", "вайбер", "ватсап")
BAD_LEAD_MARKERS = (
    "лицей",
    "колледж",
    "университет",
    "администрация",
    "банк",
    "муниципаль",
    "государствен",
)
CONTACT_PATHS = ("", "/contacts", "/kontakty", "/contact", "/about", "/o-kompanii", "/company", "/rekvizity")
OTHER_SOCIAL_HOSTS = {
    "instagram.com", "www.instagram.com", "facebook.com", "www.facebook.com", "m.facebook.com",
    "ok.ru", "www.ok.ru", "m.ok.ru", "youtube.com", "www.youtube.com", "youtu.be",
}
EXTERNAL_PROFILE_HOSTS = (
    "2gis.",
    "yandex.",
    "ruskuban.ru",
)
AGGREGATOR_HOSTS = (
    "ruskuban.ru",
    "2gis.",
    "yandex.",
    "avito.",
    "spravka",
    "zoon.",
    "flamp.",
    "list-org.",
    "rusprofile.",
    "facebook.",
    "instagram.",
    "youtube.",
)
LEGAL_PROFILE_HOSTS = ("rusprofile.ru", "list-org.com", "zachestnyibiznes.ru", "checko.ru")
INACTIVE_LEGAL_MARKERS = (
    "ликвидировано",
    "ликвидирована",
    "прекратило деятельность",
    "прекращение деятельности",
    "недействующее",
    "исключено из егрюл",
    "юрлицо ликвидировано",
    "организация ликвидирована",
)
ACTIVE_LEGAL_MARKERS = (
    "действующая организация",
    "действующее",
    "статус: действует",
    "организация действует",
    "юридическое лицо является действующим",
)
AUTOMATION_NICHE_WORDS = (
    "строит",
    "монтаж",
    "ремонт",
    "окн",
    "кондиционер",
    "грузоперевоз",
    "спецтехника",
    "кров",
    "бетон",
    "отдел",
)
IT_TEAM_MARKERS = ("it-отдел", "разработчик", "api", "интеграция", "crm-отдел", "собственная платформа")


@dataclass(frozen=True)
class PageData:
    url: str
    html: str


@dataclass(frozen=True)
class SourceResult:
    leads: list[Lead]
    pages_processed: int
    companies_found: int
    errors: int = 0


@dataclass(frozen=True)
class TwoGisDebugResult:
    leads: list[Lead]
    request_urls: list[str]
    request_params: list[dict[str, object]]
    search_requests: int
    detail_requests: int
    companies_found: int
    raw_search_item_example: dict[str, object] | None
    raw_details_item_example: dict[str, object] | None
    available_fields: list[str]


@dataclass(frozen=True)
class EnrichmentResult:
    processed: int
    updated: int
    failed: int


def clean_text(value: str | None, limit: int = 240) -> str | None:
    if not value:
        return None
    text = re.sub(r"\s+", " ", value).strip()
    return text[:limit] if text else None


def normalize_phone(value: str | None) -> str | None:
    if not value:
        return None
    text = re.sub(r"[^\d+]", "", value)
    if text.startswith("8") and len(text) == 11:
        text = "+7" + text[1:]
    return text or None


def unwrap_search_url(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.netloc.endswith("bing.com") and parsed.path == "/ck/a":
        raw = parse_qs(parsed.query).get("u", [None])[0]
        url = decode_bing_url(raw) if raw else ""
        parsed = urlparse(url)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return url
    return None


def decode_bing_url(value: str) -> str:
    text = unquote(value)
    if not text.startswith("a1"):
        return text
    payload = text[2:].replace("-", "+").replace("_", "/")
    payload += "=" * (-len(payload) % 4)
    try:
        return base64.b64decode(payload).decode("utf-8", errors="ignore")
    except ValueError:
        return text


def looks_blocked(html: str) -> bool:
    lowered = html[:5000].lower()
    return any(marker in lowered for marker in BLOCK_MARKERS)


class TwoGisSourceAgent:
    def __init__(self, config: AppConfig):
        self.config = config
        self.api_key = os.getenv("DGIS_API_KEY")
        if not self.api_key:
            raise RuntimeError("DGIS_API_KEY is not set in .env")

    def search(self, params: SearchParams, debug: bool = False) -> TwoGisDebugResult:
        request_urls: list[str] = []
        request_params: list[dict[str, object]] = []
        search_requests = 0
        detail_requests = 0
        raw_search_item_example: dict[str, object] | None = None
        raw_details_item_example: dict[str, object] | None = None
        ids: list[str] = []
        leads: list[Lead] = []
        available_fields: set[str] = set()

        query = f"{params.city} {params.niche}"
        for page in range(1, 6):
            payload = {
                "q": query,
                "type": "branch",
                "page_size": 10,
                "page": page,
                "key": self.api_key,
            }
            try:
                url, data = self._get_json(TWOGIS_ITEMS_URL, payload)
            except Exception as exc:
                logger.warning("Cannot load 2GIS search page %s: %s", page, exc)
                request_urls.append(self._safe_url(TWOGIS_ITEMS_URL, payload))
                request_params.append(self._safe_params(payload) | {"error": str(exc)})
                continue
            search_requests += 1
            request_urls.append(url)
            request_params.append(self._safe_params(payload))
            items = self._items_from_response(data)
            if items and raw_search_item_example is None:
                raw_search_item_example = items[0]
            for item in items:
                item_id = item.get("id")
                if item_id and str(item_id) not in ids:
                    ids.append(str(item_id))
            if not items:
                break

        for item_id in ids:
            payload = {
                "id": item_id,
                "fields": TWOGIS_DETAIL_FIELDS,
                "key": self.api_key,
            }
            try:
                url, data = self._get_json(TWOGIS_BYID_URL, payload)
            except Exception as exc:
                logger.warning("Cannot load 2GIS details for %s: %s", item_id, exc)
                continue
            detail_requests += 1
            request_urls.append(url)
            request_params.append(self._safe_params(payload))
            items = self._items_from_response(data)
            if not items:
                continue
            detail = items[0]
            if raw_details_item_example is None:
                raw_details_item_example = detail
            available_fields.update(self._flatten_keys(detail))
            lead = self._lead_from_detail(detail, params.city)
            if lead:
                leads.append(lead)

        return TwoGisDebugResult(
            leads=leads,
            request_urls=request_urls,
            request_params=request_params,
            search_requests=search_requests,
            detail_requests=detail_requests,
            companies_found=len(leads),
            raw_search_item_example=raw_search_item_example,
            raw_details_item_example=raw_details_item_example,
            available_fields=sorted(available_fields),
        )

    def _get_json(self, base_url: str, params: dict[str, object]) -> tuple[str, dict[str, object]]:
        url = f"{base_url}?{urlencode(params)}"
        req = request.Request(url, headers={"User-Agent": self.config.user_agent})
        timeout = max(self.config.request_timeout_ms / 1000, 30)
        with request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            final_url = resp.geturl()
        return final_url, json.loads(body.decode("utf-8"))

    def _safe_url(self, base_url: str, params: dict[str, object]) -> str:
        return f"{base_url}?{urlencode(self._safe_params(params))}"

    def _safe_params(self, params: dict[str, object]) -> dict[str, object]:
        return {key: ("***" if key == "key" else value) for key, value in params.items()}

    def _items_from_response(self, data: dict[str, object]) -> list[dict[str, object]]:
        result = data.get("result")
        if not isinstance(result, dict):
            return []
        items = result.get("items")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def _lead_from_detail(self, item: dict[str, object], city: str) -> Lead | None:
        name = clean_text(str(item.get("name") or ""), 180)
        if not name:
            return None
        address = self._first_text(item, ("address_name", "full_name", "address_comment"))
        phone, website, email, links = self._contacts(item)
        rubrics = item.get("rubrics")
        category = self._rubrics_text(rubrics)
        coordinates = self._coordinates(item)
        rating = self._rating(item)
        reviews_count = self._reviews_count(item)
        schedule = self._schedule(item)
        org = item.get("org") if isinstance(item.get("org"), dict) else {}
        branch_count = self._int_value(org.get("branch_count") or org.get("branch_count_total")) if org else None
        source_url = self._source_url(item)
        score, reasons, size_guess, is_good_fit = self._score_2gis(
            phone=phone,
            website=website,
            rating=rating,
            reviews_count=reviews_count,
            city=city,
            address=address,
            branch_count=branch_count,
            name=name,
            schedule=schedule,
        )
        return Lead(
            company_name=name,
            phone=phone,
            website=website,
            email=email,
            address=address,
            city=city,
            category=category,
            coordinates=coordinates,
            rating=rating,
            reviews_count=reviews_count,
            branch_count=branch_count,
            schedule=schedule,
            lead_source="2gis",
            source="2gis",
            source_url=source_url,
            social_links=links,
            external_profiles=source_url,
            score=score,
            final_score=score,
            business_opportunity_score=score,
            reasons="; ".join(reasons),
            is_good_fit=is_good_fit,
            size_guess=size_guess,
            freshness_status="alive" if rating or reviews_count or phone or website else "unknown",
        )

    def _contacts(self, item: dict[str, object]) -> tuple[str | None, str | None, str | None, str | None]:
        phones: list[str] = []
        websites: list[str] = []
        emails: list[str] = []
        links: list[str] = []
        groups = item.get("contact_groups")
        if isinstance(groups, list):
            for group in groups:
                contacts = group.get("contacts") if isinstance(group, dict) else None
                if not isinstance(contacts, list):
                    continue
                for contact in contacts:
                    if not isinstance(contact, dict):
                        continue
                    contact_type = str(contact.get("type") or "").lower()
                    value = self._contact_value(contact)
                    if not value:
                        continue
                    normalized = self._social_url(value)
                    if normalized:
                        links.append(normalized)
                    elif "phone" in contact_type:
                        phones.append(normalize_phone(value) or value)
                    elif "website" in contact_type or "site" in contact_type:
                        candidate = self._normalize_website(value)
                        normalized = normalize_contact_url(candidate)
                        if normalized:
                            links.append(normalized)
                        elif is_own_website(candidate):
                            websites.append(candidate)
                    elif "email" in contact_type or "mail" in contact_type:
                        emails.append(value)
        links.extend(self._links(item))
        return (
            ", ".join(dict.fromkeys(phones)) or None,
            next(iter(dict.fromkeys(websites)), None),
            next(iter(dict.fromkeys(emails)), None),
            ", ".join(dict.fromkeys(links)) or None,
        )

    def _normalize_website(self, value: str) -> str:
        text = value.strip()
        return text if text.startswith(("http://", "https://")) else f"https://{text}"

    def _contact_value(self, contact: dict[str, object]) -> str | None:
        for key in ("value", "text", "url"):
            value = contact.get(key)
            if value:
                return str(value)
        value = contact.get("formatted_value")
        return str(value) if value else None

    def _links(self, item: dict[str, object]) -> list[str]:
        raw = item.get("links")
        links: list[str] = []
        if isinstance(raw, list):
            for link in raw:
                if isinstance(link, dict):
                    value = link.get("url") or link.get("href")
                    normalized = self._social_url(value)
                    if normalized:
                        links.append(normalized)
        return links

    @staticmethod
    def _social_url(value: str) -> str | None:
        contact = normalize_contact_url(value)
        if contact:
            return contact
        # Retain legacy public social profiles without assigning a messenger label.
        web_url = normalize_web_url(value)
        if web_url and urlparse(web_url).hostname in OTHER_SOCIAL_HOSTS and urlparse(web_url).path.strip("/"):
            return web_url
        return None

    def _rubrics_text(self, rubrics: object) -> str | None:
        if not isinstance(rubrics, list):
            return None
        names = [str(item.get("name")) for item in rubrics if isinstance(item, dict) and item.get("name")]
        return ", ".join(names) or None

    def _coordinates(self, item: dict[str, object]) -> str | None:
        point = item.get("point")
        if not isinstance(point, dict):
            return None
        lon = point.get("lon")
        lat = point.get("lat")
        return f"{lat},{lon}" if lat is not None and lon is not None else None

    def _rating(self, item: dict[str, object]) -> float | None:
        for key in ("rating", "reviews_rating"):
            value = item.get(key)
            if isinstance(value, (int, float)):
                return float(value)
        reviews = item.get("reviews")
        if isinstance(reviews, dict):
            value = reviews.get("rating")
            if isinstance(value, (int, float)):
                return float(value)
        return None

    def _reviews_count(self, item: dict[str, object]) -> int | None:
        reviews = item.get("reviews")
        if isinstance(reviews, dict):
            for key in ("count", "review_count", "items_count"):
                value = self._int_value(reviews.get(key))
                if value is not None:
                    return value
        return self._int_value(item.get("reviews_count"))

    def _int_value(self, value: object) -> int | None:
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
        return None

    def _source_url(self, item: dict[str, object]) -> str | None:
        item_id = item.get("id")
        return f"https://2gis.ru/firm/{item_id}" if item_id else None

    def _schedule(self, item: dict[str, object]) -> str | None:
        schedule = item.get("schedule")
        if schedule is None:
            return None
        if isinstance(schedule, str):
            return schedule
        return json.dumps(schedule, ensure_ascii=False)

    def _first_text(self, item: dict[str, object], keys: tuple[str, ...]) -> str | None:
        for key in keys:
            value = item.get(key)
            if value:
                return clean_text(str(value), 220)
        return None

    def _score_2gis(
        self,
        phone: str | None,
        website: str | None,
        rating: float | None,
        reviews_count: int | None,
        city: str,
        address: str | None,
        branch_count: int | None,
        name: str,
        schedule: str | None,
    ) -> tuple[int, list[str], str, bool]:
        score = 0
        reasons: list[str] = []

        def add(points: int, reason: str) -> None:
            nonlocal score
            score += points
            reasons.append(f"{points:+d} {reason}")

        if website:
            add(30, "есть сайт")
        else:
            add(-20, "нет сайта")
        if phone:
            add(30, "есть телефон")
        else:
            add(-20, "нет телефона")
        if rating is not None:
            add(20, "есть рейтинг")
        if reviews_count:
            add(20, "есть отзывы")
        if schedule:
            add(20, "есть график работы")
        if address and city.lower() in address.lower():
            add(20, "Краснодар")
        if not branch_count or branch_count == 1:
            add(20, "один адрес")
            add(20, "малый бизнес")
            size_guess = "small_business"
        elif branch_count <= 3:
            add(10, "несколько филиалов")
            size_guess = "medium_business"
        else:
            add(-40, "много филиалов/сеть")
            size_guess = "large_business"
        large_markers = ("холдинг", "федераль", "девелопер", "группа компаний", "сеть")
        if any(marker in name.lower() for marker in large_markers):
            add(-30, "крупная компания")
            size_guess = "large_business"
        is_good_fit = score >= 60 and size_guess != "large_business"
        return score, reasons, size_guess, is_good_fit

    def _flatten_keys(self, value: object, prefix: str = "") -> set[str]:
        keys: set[str] = set()
        if isinstance(value, dict):
            for key, nested in value.items():
                path = f"{prefix}.{key}" if prefix else str(key)
                keys.add(path)
                keys.update(self._flatten_keys(nested, path))
        elif isinstance(value, list) and value:
            keys.update(self._flatten_keys(value[0], f"{prefix}[]"))
        return keys


def is_mobile_phone(phone: str | None) -> bool:
    digits = re.sub(r"\D", "", phone or "")
    return bool(re.search(r"(?:79|89)\d{9}", digits))


def phone_variants(phone: str | None) -> list[str]:
    digits = re.sub(r"\D", "", phone or "")
    if not digits:
        return []
    if len(digits) > 11:
        digits = digits[:11]
    variants = [digits]
    if len(digits) == 11:
        if digits.startswith("7"):
            variants.extend([f"+{digits}", "8" + digits[1:], digits[1:]])
        elif digits.startswith("8"):
            variants.extend(["+7" + digits[1:], digits[1:]])
    return list(dict.fromkeys(variants))


def merge_text_values(*values: str | None) -> str:
    return " ".join(value for value in values if value).lower()


class LeadQualityAgent:
    def evaluate(
        self,
        lead: dict[str, object],
        updates: dict[str, object] | None = None,
        site_info: dict[str, object] | None = None,
    ) -> dict[str, object]:
        updates = updates or {}
        site_info = site_info or {}
        website = str(updates.get("website") or lead.get("website") or "")
        email = str(updates.get("email") or lead.get("email") or "")
        phone = str(lead.get("phone") or "")
        social_links = str(updates.get("social_links") or lead.get("social_links") or "")
        external_profiles = str(updates.get("external_profiles") or lead.get("external_profiles") or "")
        category = str(lead.get("category") or "")
        description = str(lead.get("description") or "")
        name = str(lead.get("company_name") or "")
        base_score = int(lead.get("score") or 0)
        text = merge_text_values(name, phone, website, email, social_links, external_profiles, category, description, str(site_info.get("text") or ""))

        large_hits = [marker for marker in LARGE_COMPANY_MARKERS if marker in text]
        corporate = bool(site_info.get("corporate"))
        simple_site = bool(site_info.get("simple"))
        forms_count = int(site_info.get("forms", 0) or 0)
        links_count = int(site_info.get("links", 0) or 0)
        has_https = website.startswith("https://")
        has_contacts = bool(phone or email or social_links or external_profiles)

        business_size_score = 50
        if simple_site:
            business_size_score += 25
        if is_mobile_phone(phone):
            business_size_score += 15
        if links_count and links_count < 45:
            business_size_score += 10
        if large_hits:
            business_size_score -= 45
        if corporate:
            business_size_score -= 35
        business_size_score = max(0, min(100, business_size_score))

        if business_size_score >= 75 and not large_hits:
            size_guess = "small_business"
        elif business_size_score >= 45 and not corporate:
            size_guess = "medium_business"
        else:
            size_guess = "large_business"

        freshness_score = 0
        if website and site_info.get("site_alive"):
            freshness_score += 35
        if has_https:
            freshness_score += 15
        if has_contacts:
            freshness_score += 20
        if forms_count > 0:
            freshness_score += 15
        if social_links or external_profiles:
            freshness_score += 15
        freshness_score = max(0, min(100, freshness_score))
        if freshness_score >= 75:
            freshness_status = "alive"
        elif freshness_score >= 45:
            freshness_status = "probably_alive"
        elif freshness_score >= 20:
            freshness_status = "stale"
        else:
            freshness_status = "dead"

        owner_access_score = 35
        if is_mobile_phone(phone):
            owner_access_score += 25
        if social_links or external_profiles:
            owner_access_score += 20
        if email:
            owner_access_score += 10
        if large_hits or corporate:
            owner_access_score -= 35
        if "личный кабинет" in text or "тендер" in text or "закуп" in text:
            owner_access_score -= 20
        owner_access_score = max(0, min(100, owner_access_score))

        automation_fit_score = 0
        if website:
            automation_fit_score += 15
        if phone:
            automation_fit_score += 15
        if forms_count:
            automation_fit_score += 20
        if any(word in text for word in AUTOMATION_NICHE_WORDS):
            automation_fit_score += 30
        if social_links or external_profiles:
            automation_fit_score += 10
        if size_guess == "small_business":
            automation_fit_score += 15
        if large_hits or corporate:
            automation_fit_score -= 30
        if any(marker in text for marker in IT_TEAM_MARKERS):
            automation_fit_score -= 25
        automation_fit_score = max(0, min(100, automation_fit_score))

        final_score = round(
            base_score * 0.25
            + business_size_score * 0.2
            + freshness_score * 0.2
            + owner_access_score * 0.15
            + automation_fit_score * 0.2
        )
        reasons = [
            f"lead_score={base_score}",
            f"business_size_score={business_size_score}",
            f"freshness_score={freshness_score}",
            f"owner_access_score={owner_access_score}",
            f"automation_fit_score={automation_fit_score}",
        ]
        if large_hits:
            reasons.append("large markers: " + ", ".join(large_hits[:3]))
        if simple_site:
            reasons.append("simple website")
        if forms_count:
            reasons.append("has lead forms")
        if social_links or external_profiles:
            reasons.append("has social/messenger contacts")

        return {
            "business_size_score": business_size_score,
            "freshness_score": freshness_score,
            "freshness_status": freshness_status,
            "owner_access_score": owner_access_score,
            "automation_fit_score": automation_fit_score,
            "final_score": final_score,
            "size_guess": size_guess,
            "website_complexity_guess": str(site_info.get("complexity") or lead.get("website_complexity_guess") or "unknown"),
            "is_good_fit": int(final_score >= 65 and size_guess != "large_business"),
            "reasons": "; ".join(reasons),
        }


class EnrichmentAgent:
    def __init__(self, config: AppConfig):
        self.config = config
        self.quality = LeadQualityAgent()

    def enrich(self, lead: dict[str, object]) -> dict[str, object]:
        updates: dict[str, object] = {}
        sources: list[str] = []
        errors: list[str] = []
        website = str(lead.get("website") or "").strip()
        trace = self._new_trace(lead)

        if not website:
            found = self._find_official_site(lead, trace=trace)
            if found:
                website = found
                updates["website"] = found
                sources.append(found)

        site_info: dict[str, object] = {}
        if website:
            try:
                site_info = self._scan_site(website)
                sources.extend(site_info.get("sources", []))
                if not str(lead.get("email") or "") and site_info.get("email"):
                    updates["email"] = site_info["email"]
                if site_info.get("social_links"):
                    updates["social_links"] = self._join_unique(str(lead.get("social_links") or ""), str(site_info["social_links"]))
            except Exception as exc:
                errors.append(str(exc))
                logger.warning("Cannot enrich website %s: %s", website, exc)

        external_profiles = self._trace_urls(trace, "external_profiles")
        if external_profiles or site_info.get("social_links"):
            updates["external_profiles"] = ", ".join(
                dict.fromkeys([*external_profiles, *str(site_info.get("social_links") or "").split(", ")])
            ).strip(", ")
        sources.extend(trace.get("opened_pages", []))
        updates["enrichment_sources"] = "; ".join(dict.fromkeys(str(item) for item in sources if item))
        updates["search_queries_used"] = "; ".join(str(item) for item in trace["queries"])
        updates["found_candidates"] = "; ".join(self._format_candidate(item) for item in trace["found_candidates"])
        updates["rejected_candidates"] = "; ".join(self._format_candidate(item) for item in trace["rejected_candidates"])
        updates["enrichment_confidence"] = self._confidence(trace, bool(website), bool(site_info.get("email")))
        if website and site_info.get("site_alive"):
            updates["enrichment_status"] = "enriched"
        elif external_profiles:
            updates["enrichment_status"] = "partially_enriched"
        else:
            updates["enrichment_status"] = "failed" if errors else "partial"
        updates.update(self.quality.evaluate(lead, updates, site_info))
        return updates

    def enrich_2gis_contacts(
        self,
        lead: dict[str, object],
        ruskuban_candidates: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        updates: dict[str, object] = {}
        sources: list[str] = []
        trace = self._new_trace(lead)
        matched = self._best_ruskuban_match(lead, ruskuban_candidates or [])
        if matched and matched["similarity"] >= 0.72:
            candidate = matched["candidate"]
            for field in ("phone", "website", "email", "address"):
                if not str(lead.get(field) or "").strip() and candidate.get(field):
                    updates[field] = candidate[field]
            updates["merged_from"] = "2gis+ruskuban"
            sources.append(str(candidate.get("source_url") or candidate.get("source") or "ruskuban"))
            trace["found_candidates"].append(
                {
                    "url": candidate.get("source_url") or candidate.get("source"),
                    "decision": "accepted",
                    "reason": f"ruskuban fuzzy match similarity={matched['similarity']}",
                    "query": "local ruskuban match",
                }
            )

        website = str(updates.get("website") or lead.get("website") or "").strip()
        site_info: dict[str, object] = {}
        if not website:
            found = self._find_official_site_with_queries(lead, self._build_2gis_contact_queries(lead), trace)
            if found:
                website = found
                updates["website"] = found
                sources.append(found)

        if website:
            try:
                site_info = self._scan_site(website, trace=trace)
                sources.extend(site_info.get("sources", []))
                if not str(lead.get("email") or updates.get("email") or "") and site_info.get("email"):
                    updates["email"] = site_info["email"]
                if site_info.get("social_links"):
                    updates["social_links"] = self._join_unique(str(lead.get("social_links") or ""), str(site_info["social_links"]))
            except Exception as exc:
                logger.warning("Cannot enrich 2GIS contact site %s: %s", website, exc)
                trace["email_debug"].append(f"site scan failed: {exc}")

        external_profiles = self._trace_urls(trace, "external_profiles")
        if external_profiles:
            updates["external_profiles"] = self._join_unique(
                str(lead.get("external_profiles") or ""),
                ", ".join(external_profiles),
            )
        updates["enrichment_sources"] = self._join_unique(
            str(lead.get("enrichment_sources") or ""),
            "; ".join(dict.fromkeys(str(item) for item in [*sources, *trace.get("opened_pages", [])] if item)),
            separator="; ",
        )
        updates["search_queries_used"] = "; ".join(str(item) for item in trace["queries"])
        updates["found_candidates"] = "; ".join(self._format_candidate(item) for item in trace["found_candidates"])
        updates["rejected_candidates"] = "; ".join(self._format_candidate(item) for item in trace["rejected_candidates"])
        updates["enrichment_confidence"] = max(
            int(lead.get("enrichment_confidence") or 0),
            self._confidence(trace, bool(website), bool(updates.get("email") or lead.get("email"))),
            35 if matched and matched["similarity"] >= 0.72 else 0,
        )
        has_contacts = bool(updates.get("phone") or lead.get("phone") or updates.get("website") or lead.get("website"))
        updates["enrichment_status"] = "enriched" if has_contacts else "partially_enriched" if external_profiles else "partial"
        quality_input = {**lead, **updates}
        updates.update(self.quality.evaluate(quality_input, updates, site_info))
        return updates

    def debug_match(self, lead: dict[str, object], candidates: list[dict[str, object]]) -> dict[str, object]:
        rows: list[dict[str, object]] = []
        for candidate in candidates:
            score = self._match_similarity(lead, candidate)
            fields = [
                field
                for field in ("phone", "website", "email", "address")
                if not str(lead.get(field) or "").strip() and candidate.get(field)
            ]
            rows.append(
                {
                    "company_name": candidate.get("company_name"),
                    "phone": candidate.get("phone"),
                    "website": candidate.get("website"),
                    "email": candidate.get("email"),
                    "address": candidate.get("address"),
                    "similarity": score,
                    "mergeable_fields": fields,
                    "decision": "accepted" if score >= 0.72 and fields else "rejected",
                    "reason": "name/category/city match" if score >= 0.72 else "similarity below threshold",
                }
            )
        return {"lead": dict(lead), "candidates": sorted(rows, key=lambda item: item["similarity"], reverse=True)}

    def debug_company(self, lead: dict[str, object], company_query: str) -> dict[str, object]:
        trace = self._new_trace(lead, company_query)
        website = str(lead.get("website") or "").strip()
        if website:
            trace["found_candidates"].append({"url": website, "decision": "accepted", "reason": "site already exists in database"})
        else:
            found = self._find_official_site(lead, trace=trace)
            if found:
                website = found

        site_info: dict[str, object] = {}
        if website:
            try:
                site_info = self._scan_site(website, trace=trace)
            except Exception as exc:
                trace["email_debug"].append(f"site scan failed: {exc}")

        updates: dict[str, object] = {}
        if website and not lead.get("website"):
            updates["website"] = website
        if site_info.get("email"):
            updates["email"] = site_info["email"]
        if site_info.get("social_links"):
            updates["social_links"] = self._join_unique(str(lead.get("social_links") or ""), str(site_info["social_links"]))
        external_profiles = self._trace_urls(trace, "external_profiles")
        if external_profiles:
            updates["external_profiles"] = ", ".join(external_profiles)
        quality = self.quality.evaluate(lead, updates, site_info)

        if not website:
            trace["decision"] = "site was not saved: no acceptable official-site candidate found"
        elif not site_info.get("site_alive"):
            trace["decision"] = "site candidate exists, but pages could not be opened for enrichment"
        else:
            trace["decision"] = (
                f"site accepted; email {'found' if site_info.get('email') else 'not found'}; "
                f"final_score={quality['final_score']}; size={quality['size_guess']}; "
                f"freshness={quality['freshness_status']}"
            )
        trace["found_emails"] = [site_info["email"]] if site_info.get("email") else []
        trace["found_social_links"] = str(site_info.get("social_links") or "").split(", ") if site_info.get("social_links") else []
        trace["external_profiles"] = external_profiles
        trace["enrichment_confidence"] = self._confidence(trace, bool(website), bool(site_info.get("email")))
        trace["quality"] = quality
        return trace

    def _new_trace(self, lead: dict[str, object], fallback_name: str | None = None) -> dict[str, object]:
        return {
            "company": lead.get("company_name") or fallback_name or "",
            "queries": [],
            "opened_pages": [],
            "search_results": [],
            "found_candidates": [],
            "rejected_candidates": [],
            "external_profiles": [],
            "email_debug": [],
            "found_emails": [],
            "found_social_links": [],
            "decision": "",
            "enrichment_confidence": 0,
        }

    def _fetch(
        self,
        url: str,
        limit: int | None = 250_000,
        trace: dict[str, object] | None = None,
    ) -> tuple[str, str]:
        req = request.Request(
            url,
            headers={
                "User-Agent": self.config.user_agent,
                "Accept": "text/html,application/xhtml+xml",
            },
        )
        with request.urlopen(req, timeout=self.config.request_timeout_ms / 1000) as resp:
            data = resp.read(limit)
            final_url = resp.geturl()
        if trace is not None:
            trace["opened_pages"].append(final_url)
        return data.decode("utf-8", errors="replace"), final_url

    def _find_official_site(
        self,
        lead: dict[str, object],
        trace: dict[str, object] | None = None,
    ) -> str | None:
        return self._find_official_site_with_queries(lead, self._build_search_queries(lead), trace)

    def _find_official_site_with_queries(
        self,
        lead: dict[str, object],
        queries: list[str],
        trace: dict[str, object] | None = None,
    ) -> str | None:
        name = str(lead.get("company_name") or "")
        if not name:
            return None
        for query_text in queries:
            query = quote_plus(query_text)
            search_url = f"https://www.bing.com/search?cc=ru&setlang=ru-RU&q={query}"
            if trace is not None:
                trace["queries"].append(query_text)
            try:
                html, _ = self._fetch(search_url, limit=180_000, trace=trace)
            except Exception as exc:
                logger.warning("Cannot search official site for %s: %s", name, exc)
                if trace is not None:
                    trace["rejected_candidates"].append({"url": search_url, "query": query_text, "decision": "rejected", "reason": f"search failed: {exc}"})
                continue
            soup = BeautifulSoup(html, "html.parser")
            for link in soup.select("li.b_algo h2 a[href], h2 a[href]")[:6]:
                href = unwrap_search_url(link.get("href", ""))
                if not href:
                    continue
                title = clean_text(link.get_text(" ", strip=True), 120)
                candidate = {"url": href, "title": title, "query": query_text}
                if trace is not None:
                    trace["search_results"].append(candidate)
                reject_reason = self._candidate_reject_reason(href, name)
                if reject_reason:
                    candidate.update({"decision": "external_profile" if self._is_external_profile(href) else "rejected", "reason": reject_reason})
                    if trace is not None:
                        if self._is_external_profile(href):
                            trace["external_profiles"].append(candidate)
                        else:
                            trace["rejected_candidates"].append(candidate)
                    continue

                verified, reason = self._verify_official_candidate(href, lead, trace)
                candidate.update({"decision": "accepted" if verified else "rejected", "reason": reason})
                if trace is not None:
                    trace["found_candidates"].append(candidate)
                if verified:
                    return href.split("#", 1)[0]
        return None

    def _build_2gis_contact_queries(self, lead: dict[str, object]) -> list[str]:
        name = str(lead.get("company_name") or "").strip()
        city = str(lead.get("city") or "Краснодар").strip() or "Краснодар"
        category = str(lead.get("category") or "").split(",", 1)[0].strip()
        queries = [
            f'"{name}" {city} телефон',
            f'"{name}" {city} официальный сайт',
            f'"{name}" {category} {city}' if category else "",
            f'"{name}" 2gis',
            f'"{name}" ruskuban',
            f'"{name}" сайт',
            f'"{name}" контакты',
        ]
        return [query for query in dict.fromkeys(q.strip() for q in queries if q.strip())]

    def _best_ruskuban_match(
        self,
        lead: dict[str, object],
        candidates: list[dict[str, object]],
    ) -> dict[str, object] | None:
        best: dict[str, object] | None = None
        for candidate in candidates:
            similarity = self._match_similarity(lead, candidate)
            if best is None or similarity > float(best["similarity"]):
                best = {"candidate": candidate, "similarity": similarity}
        return best

    def _match_similarity(self, lead: dict[str, object], candidate: dict[str, object]) -> float:
        score = company_similarity(str(lead.get("company_name") or ""), str(candidate.get("company_name") or ""))
        lead_city = str(lead.get("city") or "").lower()
        candidate_text = " ".join(
            str(candidate.get(field) or "") for field in ("city", "address", "category")
        ).lower()
        if lead_city and lead_city in candidate_text:
            score += 0.08
        lead_category_words = set(re.findall(r"[a-zA-Zа-яА-ЯёЁ]{5,}", str(lead.get("category") or "").lower()))
        candidate_category_words = set(re.findall(r"[a-zA-Zа-яА-ЯёЁ]{5,}", str(candidate.get("category") or "").lower()))
        if lead_category_words and candidate_category_words and lead_category_words & candidate_category_words:
            score += 0.06
        return round(min(score, 1.0), 3)

    def _join_unique(self, left: str, right: str, separator: str = ", ") -> str:
        values: list[str] = []
        for chunk in (left, right):
            for item in chunk.split(separator):
                text = item.strip()
                if text and text not in values:
                    values.append(text)
        return separator.join(values)

    def _build_search_queries(self, lead: dict[str, object]) -> list[str]:
        full_name = str(lead.get("company_name") or "").strip()
        city = str(lead.get("city") or "").strip()
        address = str(lead.get("address") or "").strip()
        phone = str(lead.get("phone") or "").split(",", 1)[0].strip()
        category = str(lead.get("category") or "").split(",", 1)[0].strip()
        phone_values = phone_variants(phone)
        queries = [
            f"{full_name} {city} официальный сайт контакты",
            f"{full_name} {address} контакты" if address else "",
            f"{full_name} {phone_values[0]}" if phone_values else "",
            phone_values[0] if phone_values else "",
            f"{full_name} {category} {city}" if category else "",
            f"{full_name} {city} 2гис",
            f"{full_name} {city} яндекс карты",
            f"{full_name} {city} vk",
            f"{full_name} {city} telegram",
            f"{full_name} {city} whatsapp",
        ]
        for value in phone_values[1:3]:
            queries.append(f"{full_name} {value}")
            queries.append(value)
        return [query for query in dict.fromkeys(q.strip() for q in queries if q.strip())][:14]

    def _is_bad_candidate(self, url: str) -> bool:
        return self._candidate_reject_reason(url, "") is not None

    def _candidate_reject_reason(self, url: str, name: str) -> str | None:
        normalized = normalize_web_url(url)
        if not normalized:
            return "invalid URL"
        if urlparse(normalized).hostname in CONTACT_HOSTS:
            return "external profile or aggregator; not saved as official website"
        host = urlparse(normalized).netloc.lower()
        if not host:
            return "invalid URL"
        if any(part in host for part in AGGREGATOR_HOSTS):
            return "external profile or aggregator; not saved as official website"
        return None

    def _is_external_profile(self, url: str) -> bool:
        normalized = normalize_web_url(url)
        if not normalized:
            return False
        if urlparse(normalized).hostname in CONTACT_HOSTS:
            return True
        host = urlparse(normalized).netloc.lower()
        return any(part in host for part in EXTERNAL_PROFILE_HOSTS)

    def _candidate_matches(self, url: str, name: str) -> bool:
        host = urlparse(url).netloc.lower()
        words = [word for word in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}", name.lower()) if word not in {"ooo", "ооо", "зао", "ип"}]
        return not words or any(word in host for word in words[:4])

    def _verify_official_candidate(
        self,
        url: str,
        lead: dict[str, object],
        trace: dict[str, object] | None = None,
    ) -> tuple[bool, str]:
        name = str(lead.get("company_name") or "")
        if self._candidate_matches(url, name):
            return True, "domain looks related to company name"
        try:
            html, final_url = self._fetch(url, limit=140_000, trace=trace)
        except Exception as exc:
            return False, f"candidate page could not be opened: {exc}"
        if looks_blocked(html):
            return False, "candidate page looks blocked/protected"
        text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True).lower()
        phone_hits = [value for value in phone_variants(str(lead.get("phone") or "")) if value and value.replace("+", "") in re.sub(r"\D", "", text)]
        name_words = [
            word
            for word in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{4,}", name.lower())
            if word not in {"ooo", "ооо", "зао", "ип", "компания"}
        ]
        if phone_hits:
            return True, "candidate page contains company phone"
        if name_words and any(word in text for word in name_words[:3]):
            return True, "candidate page contains company name"
        return False, "candidate page does not confirm name or phone"

    def _scan_site(
        self,
        website: str,
        trace: dict[str, object] | None = None,
    ) -> dict[str, object]:
        base = website if website.startswith(("http://", "https://")) else f"http://{website}"
        parsed = urlparse(base)
        root = f"{parsed.scheme}://{parsed.netloc}"
        pages: list[tuple[str, str]] = []
        sources: list[str] = []

        for path in CONTACT_PATHS:
            url = urljoin(root, path)
            try:
                html, final_url = self._fetch(url, trace=trace)
            except Exception:
                if trace is not None:
                    trace["email_debug"].append(f"{url}: cannot open")
                continue
            if looks_blocked(html):
                if trace is not None:
                    trace["email_debug"].append(f"{final_url}: skipped as blocked/protected")
                continue
            pages.append((final_url, html))
            sources.append(final_url)
            if len(pages) >= 5:
                break

        combined = "\n".join(html for _, html in pages)
        soup = BeautifulSoup(combined, "html.parser")
        text = soup.get_text(" ", strip=True).lower()
        links = {link.get("href") for link in soup.select("a[href]") if link.get("href")}
        forms = len(soup.select("form"))
        email = next(iter(EMAIL_RE.findall(combined)), None)
        if trace is not None:
            if email:
                trace["email_debug"].append(f"email found: {email}")
                trace["found_emails"].append(email)
            elif pages:
                trace["email_debug"].append("email not found in opened contact/about pages")
            else:
                trace["email_debug"].append("email not found because no site pages were opened")
        social_links = self._extract_social_links(links, root)
        if trace is not None:
            trace["found_social_links"].extend(social_links)
        corporate = any(marker in text for marker in LARGE_COMPANY_MARKERS) or len(links) > 120 or forms > 5
        simple = len(combined) < 180_000 and len(links) < 60 and forms <= 2 and not corporate
        complexity = "corporate" if corporate else "simple" if simple else "medium"

        return {
            "site_alive": bool(pages),
            "email": email,
            "social_links": ", ".join(social_links),
            "sources": sources,
            "links": len(links),
            "forms": forms,
            "corporate": corporate,
            "simple": simple,
            "complexity": complexity,
            "text": text[:6000],
        }

    def _extract_social_links(self, links: set[str], root: str) -> list[str]:
        soup = BeautifulSoup("", "html.parser")
        for href in links:
            anchor = soup.new_tag("a", href=href)
            soup.append(anchor)
        return extract_contact_links(soup, root)[:8]

    def _trace_urls(self, trace: dict[str, object], key: str) -> list[str]:
        urls: list[str] = []
        for item in trace.get(key, []):
            if isinstance(item, dict):
                url = str(item.get("url") or "")
            else:
                url = str(item or "")
            if url and url not in urls:
                urls.append(url)
        return urls

    def _format_candidate(self, item: object) -> str:
        if not isinstance(item, dict):
            return str(item)
        parts = [str(item.get("url") or "")]
        if item.get("decision"):
            parts.append(str(item["decision"]))
        if item.get("reason"):
            parts.append(str(item["reason"]))
        if item.get("query"):
            parts.append("query=" + str(item["query"]))
        return " | ".join(part for part in parts if part)

    def _confidence(self, trace: dict[str, object], has_website: bool, has_email: bool) -> int:
        confidence = 0
        if has_website:
            confidence += 40
        if has_email:
            confidence += 20
        if trace.get("external_profiles"):
            confidence += 20
        if trace.get("found_social_links"):
            confidence += 10
        if any("phone" in str(item.get("reason", "")) for item in trace.get("found_candidates", []) if isinstance(item, dict)):
            confidence += 20
        return max(0, min(100, confidence))


class LegalStatusAgent:
    def __init__(self, config: AppConfig):
        self.config = config

    def verify(self, lead: dict[str, object], trace: dict[str, object] | None = None) -> dict[str, object]:
        trace = trace if trace is not None else self._new_trace(lead)
        checked_at = datetime.utcnow().isoformat(timespec="seconds")
        status = "unknown"
        source = None
        reason = "no legal status page found"

        for query_text in self._build_queries(lead):
            trace["queries"].append(query_text)
            try:
                html, opened = self._fetch_search(query_text)
            except Exception as exc:
                trace["pages"].append({"url": f"search:{query_text}", "error": str(exc)})
                continue
            trace["pages"].append({"url": opened, "kind": "search"})
            for result_url in self._extract_legal_results(html):
                trace["results"].append(result_url)
                try:
                    page_html, final_url = self._fetch(result_url)
                except Exception as exc:
                    trace["pages"].append({"url": result_url, "error": str(exc)})
                    continue
                trace["pages"].append({"url": final_url, "kind": "legal_profile"})
                status, reason = self._detect_status(page_html)
                source = final_url
                if status != "unknown":
                    break
            if status != "unknown":
                break

        updates: dict[str, object] = {
            "legal_status": status,
            "legal_status_source": source,
            "legal_status_checked_at": checked_at,
            "legal_status_reason": reason,
        }
        if status == "inactive":
            old_reasons = str(lead.get("reasons") or "")
            updates.update(
                {
                    "is_good_fit": 0,
                    "final_score": 0,
                    "business_opportunity_score": 0,
                    "reasons": (old_reasons + "; company inactive").strip("; "),
                }
            )
        else:
            final_score = int(lead.get("final_score") or 0)
            updates["business_opportunity_score"] = final_score

        trace["status"] = status
        trace["source"] = source
        trace["reason"] = reason
        return updates

    def debug(self, lead: dict[str, object]) -> dict[str, object]:
        trace = self._new_trace(lead)
        updates = self.verify(lead, trace)
        trace["updates"] = updates
        return trace

    def _new_trace(self, lead: dict[str, object]) -> dict[str, object]:
        return {
            "company": lead.get("company_name") or "",
            "queries": [],
            "pages": [],
            "results": [],
            "status": "unknown",
            "source": None,
            "reason": "",
        }

    def _build_queries(self, lead: dict[str, object]) -> list[str]:
        name = str(lead.get("company_name") or "").strip()
        city = str(lead.get("city") or "").strip()
        address = str(lead.get("address") or "").strip()
        phone = str(lead.get("phone") or "").split(",", 1)[0].strip()
        variants = phone_variants(phone)
        queries = [
            f'{name} статус юрлица site:rusprofile.ru',
            f'{name} {city} rusprofile',
            f'{name} {city} list-org',
            f'{name} {address} статус' if address else "",
            f'{name} {variants[0]} rusprofile' if variants else "",
            f'{variants[0]} rusprofile' if variants else "",
            f'{name} {city} ЕГРЮЛ',
        ]
        return [query for query in dict.fromkeys(q.strip() for q in queries if q.strip())][:8]

    def _fetch_search(self, query_text: str) -> tuple[str, str]:
        query = quote_plus(query_text)
        url = f"https://www.bing.com/search?cc=ru&setlang=ru-RU&q={query}"
        return self._fetch(url, limit=180_000)

    def _fetch(self, url: str, limit: int | None = 220_000) -> tuple[str, str]:
        req = request.Request(
            url,
            headers={"User-Agent": self.config.user_agent, "Accept": "text/html,application/xhtml+xml"},
        )
        with request.urlopen(req, timeout=self.config.request_timeout_ms / 1000) as resp:
            data = resp.read(limit)
            final_url = resp.geturl()
        return data.decode("utf-8", errors="replace"), final_url

    def _extract_legal_results(self, html: str) -> list[str]:
        soup = BeautifulSoup(html, "html.parser")
        urls: list[str] = []
        for link in soup.select("li.b_algo h2 a[href], h2 a[href]")[:8]:
            href = unwrap_search_url(link.get("href", ""))
            if not href:
                continue
            host = urlparse(href).netloc.lower()
            if any(part in host for part in LEGAL_PROFILE_HOSTS) and href not in urls:
                urls.append(href)
        return urls

    def _detect_status(self, html: str) -> tuple[str, str]:
        text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True).lower()
        for marker in INACTIVE_LEGAL_MARKERS:
            if marker in text:
                return "inactive", f"found inactive marker: {marker}"
        for marker in ACTIVE_LEGAL_MARKERS:
            if marker in text:
                return "active", f"found active marker: {marker}"
        if "огрн" in text and "инн" in text:
            return "unknown", "legal profile found, but status marker is unclear"
        return "unknown", "no legal markers found"


class RuskubanSourceAgent:
    def __init__(self, config: AppConfig):
        self.config = config
        self.quality = LeadQualityAgent()

    def search(self, params: SearchParams, max_leads: int = 50) -> SourceResult:
        pages_processed = 0
        companies_found = 0
        errors = 0
        leads: list[Lead] = []
        seen_cards: set[str] = set()

        try:
            rubric_urls = self._discover_rubrics(params.niche)
            pages_processed += 1
        except Exception as exc:
            logger.warning("Cannot discover Ruskuban rubrics: %s", exc)
            return SourceResult([], pages_processed, companies_found, 1)

        for rubric_url, category in rubric_urls:
            for page_url in self._rubric_pages(rubric_url, limit=3):
                if len(leads) >= max_leads:
                    break
                try:
                    html = self._fetch(page_url)
                    pages_processed += 1
                    card_urls = self._extract_card_urls(html)
                    companies_found += len(card_urls)
                except Exception as exc:
                    errors += 1
                    logger.warning("Cannot parse Ruskuban list page %s: %s", page_url, exc)
                    continue

                for card_url in card_urls:
                    if len(leads) >= max_leads:
                        break
                    if card_url in seen_cards:
                        continue
                    seen_cards.add(card_url)
                    try:
                        html = self._fetch(card_url)
                        pages_processed += 1
                        lead = self._parse_card(html, card_url, params, category)
                    except Exception as exc:
                        errors += 1
                        logger.warning("Cannot parse Ruskuban card %s: %s", card_url, exc)
                        continue
                    if lead and lead.is_good_fit:
                        leads.append(lead)
            if len(leads) >= max_leads:
                break

        return SourceResult(leads, pages_processed, companies_found, errors)

    def _fetch(self, url: str, limit: int | None = None) -> str:
        req = request.Request(
            url,
            headers={
                "User-Agent": self.config.user_agent,
                "Accept": "text/html,application/xhtml+xml",
            },
        )
        with request.urlopen(req, timeout=self.config.request_timeout_ms / 1000) as resp:
            data = resp.read(limit)
        return data.decode("utf-8", errors="replace")

    def _discover_rubrics(self, niche: str) -> list[tuple[str, str]]:
        html = self._fetch(RUSKUBAN_BRANCH_URL)
        soup = BeautifulSoup(html, "html.parser")
        rubrics: list[tuple[str, str]] = []
        niche_text = niche.lower()
        for link in soup.select('a[href^="/rubrics/"]'):
            name = clean_text(link.get_text(" ", strip=True), 120) or ""
            lowered = name.lower()
            if any(word in lowered or word in niche_text for word in RUSKUBAN_NICHE_WORDS):
                rubrics.append((urljoin(RUSKUBAN_BASE_URL, link["href"]), name))
        priority = (
            "Строительные организации",
            "Строительные материалы",
            "Строительные и отделочные материалы",
            "Кровельные материалы",
            "Коттеджи - проектирование и строительство",
            "Электромонтажные работы",
        )
        rubrics.sort(key=lambda item: priority.index(item[1].replace("**", "")) if item[1].replace("**", "") in priority else 99)
        return rubrics[:8]

    def _rubric_pages(self, rubric_url: str, limit: int) -> list[str]:
        return [rubric_url] + [f"{rubric_url}?page={page}" for page in range(2, limit + 1)]

    def _extract_card_urls(self, html: str) -> list[str]:
        soup = BeautifulSoup(html, "html.parser")
        urls: list[str] = []
        for link in soup.select('tr.firm-header a[href^="/firms/"]'):
            url = urljoin(RUSKUBAN_BASE_URL, link["href"])
            if url not in urls:
                urls.append(url)
        return urls

    def _parse_card(
        self,
        html: str,
        card_url: str,
        params: SearchParams,
        fallback_category: str,
    ) -> Lead | None:
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()

        name = clean_text(soup.select_one("h1").get_text(" ", strip=True) if soup.select_one("h1") else None, 180)
        if not name:
            return None

        address = clean_text(self._value_after_dt(soup, "Адрес"), 220)
        phones = [normalize_phone(item.get_text(" ", strip=True)) for item in soup.select('[itemprop="telephone"]')]
        phones = [phone for phone in phones if phone]
        phone = ", ".join(dict.fromkeys(phones)) or None
        website = self._extract_website(soup)
        email = self._extract_email(soup)
        social_links = ", ".join(extract_contact_links(soup, card_url)) or None

        if not phone and not website and not social_links:
            return None

        categories = [clean_text(link.get_text(" ", strip=True), 80) for link in soup.select('a[href^="/rubrics/"]')]
        categories = [item for item in categories if item]
        category = ", ".join(dict.fromkeys(categories)) or fallback_category
        description = self._extract_description(soup)
        city = self._guess_city(address, params.city)
        website_info = self._inspect_website(str(website) if website else None)
        score, reasons, size_guess, complexity, is_good_fit = self._score_ruskuban(
            name=name,
            phone=phone,
            email=email,
            website=str(website) if website else None,
            address=address,
            city=city,
            category=category,
            description=description,
            website_info=website_info,
        )

        lead = Lead(
            company_name=name,
            website=website,
            phone=phone,
            email=email,
            address=address,
            city=city,
            category=category,
            source="ruskuban",
            social_links=social_links,
            source_url=card_url,
            description=description,
            score=score,
            lead_type="smb_automation",
            reasons="; ".join(reasons),
            is_good_fit=is_good_fit,
            size_guess=size_guess,
            website_complexity_guess=complexity,
            created_at=datetime.utcnow(),
        )
        quality = self.quality.evaluate(
            {
                "company_name": lead.company_name,
                "phone": lead.phone,
                "email": lead.email,
                "website": str(lead.website) if lead.website else "",
                "category": lead.category,
                "description": lead.description,
                "score": lead.score,
                "size_guess": lead.size_guess,
                "website_complexity_guess": lead.website_complexity_guess,
            },
            site_info={
                "site_alive": bool(lead.website),
                "simple": website_info.get("simple"),
                "corporate": website_info.get("corporate"),
                "complexity": complexity,
                "forms": 0,
                "links": 0,
                "text": description or "",
            },
        )
        for field, value in quality.items():
            setattr(lead, field, value)
        return lead

    def _value_after_dt(self, soup: BeautifulSoup, label: str) -> str | None:
        for dt in soup.select("dl.firm_data dt"):
            if label.lower() in dt.get_text(" ", strip=True).lower():
                dd = dt.find_next_sibling("dd")
                return dd.get_text(" ", strip=True) if dd else None
        return None

    def _extract_website(self, soup: BeautifulSoup) -> str | None:
        value = self._value_after_dt(soup, "Сайт")
        if not value:
            return None
        match = re.search(r"https?://[^\s<]+", value)
        candidate = match.group(0).rstrip(".,") if match else None
        return candidate if is_own_website(candidate) else None

    def _extract_email(self, soup: BeautifulSoup) -> str | None:
        text = soup.get_text(" ", strip=True)
        match = EMAIL_RE.search(text)
        return match.group(0) if match else None

    def _extract_description(self, soup: BeautifulSoup) -> str | None:
        parts = [
            self._value_after_dt(soup, "Описание"),
            self._value_after_dt(soup, "Деятельность"),
        ]
        text = " ".join(part for part in parts if part)
        return clean_text(text or None, 420)

    def _guess_city(self, address: str | None, default_city: str) -> str:
        if not address:
            return default_city
        for city in ("Краснодар", "Новороссийск", "Сочи", "Анапа", "Ейск", "Армавир", "Туапсе"):
            if city.lower() in address.lower():
                return city
        match = re.search(r"([А-ЯЁA-Z][а-яёa-z-]+)\s+г\.", address)
        return match.group(1) if match else "Краснодарский край"

    def _inspect_website(self, website: str | None) -> dict[str, int | bool | str]:
        if not website:
            return {"complexity": "unknown", "simple": False, "corporate": False, "messengers": False}
        try:
            html = self._fetch(website, limit=180_000)
        except Exception:
            return {"complexity": "unknown", "simple": False, "corporate": False, "messengers": False}

        lowered = html.lower()
        soup = BeautifulSoup(html, "html.parser")
        links = len({link.get("href") for link in soup.select("a[href]")})
        forms = len(soup.select("form"))
        corporate = any(marker in lowered for marker in LARGE_COMPANY_MARKERS) or links > 90 or forms > 4
        simple = len(html) < 120_000 and links < 45 and forms <= 2 and not corporate
        complexity = "corporate" if corporate else "simple" if simple else "medium"
        return {
            "complexity": complexity,
            "simple": simple,
            "corporate": corporate,
            "messengers": any(marker in lowered for marker in MESSENGER_MARKERS),
        }

    def _score_ruskuban(
        self,
        name: str,
        phone: str | None,
        email: str | None,
        website: str | None,
        address: str | None,
        city: str,
        category: str | None,
        description: str | None,
        website_info: dict[str, int | bool | str],
    ) -> tuple[int, list[str], str, str, bool]:
        text = " ".join([name, phone or "", email or "", website or "", address or "", category or "", description or ""]).lower()
        score = 0
        reasons: list[str] = []

        def add(points: int, reason: str) -> None:
            nonlocal score
            score += points
            reasons.append(f"{points:+d} {reason}")

        if website:
            add(25, "есть сайт")
        if phone:
            add(25, "есть телефон")
        if email:
            add(20, "есть email")
        if "краснодар" in text or "краснодарский край" in text or city.lower() in text:
            add(20, "Краснодар или Краснодарский край")
        if description and len(description) > 30:
            add(20, "есть описание услуг")
        if website_info.get("simple"):
            add(30, "сайт выглядит простым")
        phone_digits = re.sub(r"\D", "", phone or "")
        if phone and re.search(r"(?:79|89)\d{9}", phone_digits):
            add(20, "есть мобильный телефон")
        if any(marker in text for marker in MESSENGER_MARKERS) or website_info.get("messengers"):
            add(15, "найден мессенджер")
        if any(word in text for word in RUSKUBAN_NICHE_WORDS):
            add(15, "строительная/ремонтная ниша")

        large_hits = [marker for marker in LARGE_COMPANY_MARKERS if marker in text]
        if large_hits:
            add(-50, "признаки крупной компании: " + ", ".join(large_hits[:3]))
        if any(marker in text for marker in FEDERAL_MARKERS):
            add(-40, "похоже на федеральную сеть")
        bad_hits = [marker for marker in BAD_LEAD_MARKERS if marker in text]
        if bad_hits:
            add(-35, "непрофильная организация или учреждение")
        if "застройщик" in text or "девелопер" in text:
            add(-30, "похоже на крупного застройщика")
        if website_info.get("corporate"):
            add(-25, "сайт похож на корпоративный портал")
        if any(marker in text for marker in ("личный кабинет", "франшиза", "много филиалов", "вакансии", "пресс-центр")):
            add(-20, "есть признаки сложной структуры")
        if not phone and not email:
            add(-20, "нет прямого контакта")

        complexity = str(website_info.get("complexity") or "unknown")
        if bad_hits:
            score = min(score, 60)
            reasons.append("score capped: неподходящий тип организации")

        if score >= 90 and not large_hits and not bad_hits and complexity != "corporate":
            size_guess = "small_business"
        elif score >= 65 and not bad_hits and complexity != "corporate":
            size_guess = "medium_business"
        else:
            size_guess = "large_or_unclear" if large_hits or bad_hits or complexity == "corporate" else "unknown"
        is_good_fit = score >= 75 and not bad_hits and size_guess in {"small_business", "medium_business"}
        return score, reasons, size_guess, complexity, is_good_fit


class LeadSearchAgent:
    def __init__(self, config: AppConfig):
        self.config = config

    def search(self, params: SearchParams) -> list[Lead]:
        query = quote_plus(f'{params.niche} {params.city} контакты сайт телефон email')
        leads: list[Lead] = []
        seen_urls: set[str] = set()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=self.config.headless)
            context = browser.new_context(user_agent=self.config.user_agent)
            page = context.new_page()
            page.set_default_timeout(self.config.request_timeout_ms)

            try:
                for search_url in self._search_urls(query):
                    for url in self._collect_result_urls(page, search_url):
                        if url in seen_urls or len(leads) >= self.config.max_results:
                            continue
                        seen_urls.add(url)
                        data = self._fetch_page(page, url)
                        if not data:
                            continue
                        lead = self._extract_lead(data, params)
                        if lead:
                            leads.append(lead)
                    if len(leads) >= self.config.max_results:
                        break
            finally:
                context.close()
                browser.close()

        return leads

    def _search_urls(self, query: str) -> list[str]:
        urls: list[str] = []
        for template in self.config.search_urls:
            for page_num in range(self.config.max_search_pages):
                urls.append(template.format(query=query, offset=page_num * 10 + 1))
        return urls

    def _collect_result_urls(self, page, search_url: str) -> list[str]:
        data = self._fetch_page(page, search_url)
        if not data:
            return []

        soup = BeautifulSoup(data.html, "html.parser")
        links = soup.select("li.b_algo h2 a[href], a.result__a[href], h2 a[href]")
        urls: list[str] = []
        for link in links:
            href = unwrap_search_url(link.get("href", ""))
            if not href:
                continue
            host = urlparse(href).netloc.lower()
            if any(blocked in host for blocked in SKIP_HOST_PARTS):
                continue
            if href not in urls:
                urls.append(href)
        return urls[: self.config.max_results]

    def _fetch_page(self, page, url: str) -> PageData | None:
        try:
            response = page.goto(url, wait_until="domcontentloaded")
            status = response.status if response else 0
            html = page.content()
        except PlaywrightTimeoutError:
            logger.warning("Timeout while loading %s", url)
            return None
        except PlaywrightError as exc:
            logger.warning("Cannot load %s: %s", url, exc)
            return None

        if status in {401, 403, 429} or looks_blocked(html):
            logger.warning("Blocked or protected page skipped: %s status=%s", url, status)
            return None
        if status >= 500:
            logger.warning("Server error skipped: %s status=%s", url, status)
            return None
        return PageData(url=page.url, html=html)

    def _extract_lead(self, data: PageData, params: SearchParams) -> Lead | None:
        soup = BeautifulSoup(data.html, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()

        title = clean_text(
            (soup.find("meta", property="og:site_name") or {}).get("content")
            or (soup.title.string if soup.title else None)
        )
        description = clean_text(
            (soup.find("meta", attrs={"name": "description"}) or {}).get("content")
            or soup.get_text(" ", strip=True),
        )
        text = soup.get_text(" ", strip=True)
        if not self._is_relevant(text, params):
            return None

        email = next(iter(EMAIL_RE.findall(text)), None)
        phone = normalize_phone(next(iter(PHONE_RE.findall(text)), None))

        if not any([title, email, phone]):
            return None

        website = data.url.split("#", 1)[0]
        score = self._score(website, phone, email, params.city, text)
        return Lead(
            company_name=title or urlparse(website).netloc,
            website=website,
            phone=phone,
            email=email,
            city=params.city,
            source=data.url,
            description=description,
            score=score,
        )

    def _is_relevant(self, text: str, params: SearchParams) -> bool:
        lowered = text.lower()
        if params.city.lower() in lowered:
            return True
        words = re.findall(r"[a-zA-Zа-яА-ЯёЁ]{5,}", params.niche.lower())
        stems = {word[:6] for word in words}
        return any(stem in lowered for stem in stems)

    def _score(
        self,
        website: str | None,
        phone: str | None,
        email: str | None,
        city: str,
        text: str,
    ) -> int:
        score = 0
        lowered = text.lower()
        if website:
            score += 20
        if phone:
            score += 20
        if email:
            score += 20
        if city.lower() in lowered:
            score += 20
        if any(keyword.lower() in lowered for keyword in self.config.b2b_keywords):
            score += 20
        return score


class OutreachPlannerAgent:
    """Converts a qualified lead into a concrete first-touch sales task without an LLM."""

    def plan(self, lead: dict[str, object]) -> dict[str, object]:
        social = str(lead.get("social_links") or "").lower()
        phone = str(lead.get("phone") or "")
        email = str(lead.get("email") or "")
        website_score = int(lead.get("website_score") or 0)
        name = str(lead.get("company_name") or "компания")

        if any(marker in social for marker in ("wa.me", "whatsapp")):
            channel = "WhatsApp"
            action = "Отправить короткое сообщение в WhatsApp и предложить разбор сайта."
            contact_points = 45
        elif any(marker in social for marker in ("t.me", "telegram")):
            channel = "Telegram"
            action = "Написать в Telegram и предложить показать 2-3 быстрых улучшения."
            contact_points = 42
        elif email:
            channel = "Email"
            action = "Отправить персональное письмо с одним конкретным наблюдением по сайту."
            contact_points = 32
        elif phone:
            channel = "Телефон"
            action = "Позвонить и спросить, кто отвечает за заявки с сайта."
            contact_points = 28
        else:
            channel = "Нет прямого канала"
            action = "Найти публичный канал связи вручную перед первым касанием."
            contact_points = 0

        observations: list[str] = []
        if lead.get("is_one_page"):
            observations.append("сайт-визитка: можно усилить сбор заявок и доверие")
        if lead.get("mobile_friendly") is False:
            observations.append("мобильная версия мешает части посетителей оставить заявку")
        if lead.get("https_enabled") is False:
            observations.append("нет HTTPS, из-за чего сайт выглядит менее надёжно")
        if website_score < 50:
            observations.append("сайт выглядит технически слабым")
        if lead.get("js_errors"):
            observations.append("на сайте есть технические ошибки")
        if not observations:
            observations.append("можно проверить путь клиента от первого визита до заявки")

        angle = observations[0]
        message = (
            f"Здравствуйте! Посмотрел сайт «{name}». Заметил, что {angle}. "
            "Мы помогаем небольшим компаниям сделать приём заявок понятнее: сайт, Telegram и CRM без тяжёлой разработки. "
            "Могу прислать короткий разбор с конкретными улучшениями?"
        )
        urgency = min(55, max(0, 70 - website_score))
        score = min(100, contact_points + urgency + (15 if lead.get("is_one_page") else 0))
        status = "ready" if contact_points else "needs_contact"
        return {
            "outreach_score": score,
            "outreach_channel": channel,
            "outreach_angle": angle,
            "next_action": action,
            "outreach_message": message,
            "outreach_status": status,
            "outreach_prepared_at": datetime.utcnow(),
        }
