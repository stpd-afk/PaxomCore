from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import NamedTuple
from urllib.parse import urlparse

from .contacts import CONTACT_HOSTS, contact_channel, normalize_web_url

DIRECTORY_DOMAINS = (
    "2gis.", "yandex.", "ya.ru", "google.", "ok.ru",
    "instagram.com", "facebook.com", "avito.", "zoon.",
    "yell.", "flamp.", "spravka", "orgpage", "pulscen", "blizko", "tiu.",
)

PUBLIC_ORGANIZATION_MARKERS = (
    "мфц", "многофункциональный центр", "администрация", "муниципальн",
    "государственн", "бюджетное учреждение", "казенное учреждение",
    "автономное учреждение", "гбу", "мбу", "фгбу", "кгбу", "мку",
    "социального обслуживания", "центр занятости", "пенсионный фонд",
    "социальный фонд", "росреестр", "налоговая инспекция", "полиция",
    "прокуратура", "суд", "военный комиссариат", "государственная школа",
    "муниципальная школа", "государственный детский сад", "муниципальный детский сад",
)


def normalize_text(value: str | None) -> str:
    value = (value or "").lower().replace("ё", "е")
    value = re.sub(r"\b(?:г|город)\b\.?\s*", "", value)
    return re.sub(r"[^a-zа-я0-9]+", " ", value).strip()


def canonical_card_url(url: str) -> str:
    """Company identity is its map ID, not a tab, campaign or regional URL."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "2gis.ru" or host.endswith(".2gis.ru"):
        match = re.search(r"/(firm|geo)/(\d+)(?:/|$)", parsed.path)
        if match:
            return f"https://2gis.ru/{match[1]}/{match[2]}"
    if host in {"yandex.ru", "yandex.com", "yandex.by", "yandex.kz", "yandex.uz"} or host.endswith(".yandex.ru"):
        match = re.search(r"/org/(?:[^/]+/)?(\d+)(?:/|$)", parsed.path)
        if match:
            return f"https://yandex.ru/maps/org/{match[1]}"
    return parsed._replace(query="", fragment="").geturl().rstrip("/")


def is_public_organization(*values: str | None) -> bool:
    """Exclude state and municipal profiles from commercial outreach."""
    text = normalize_text(" ".join(value or "" for value in values))
    return any(
        re.search(rf"(?:^|\s){re.escape(marker)}(?:$|\s)", text) if len(marker) <= 4 else marker in text
        for marker in PUBLIC_ORGANIZATION_MARKERS
    )


@dataclass(frozen=True)
class CommercialFit:
    eligible: bool
    score: int
    reasons: list[str]
    specialty: str = ""


def commercial_fit(
    name: str | None, category: str | None, description: str | None,
    *, has_contact: bool = False, website_status: str | None = None,
    website_score: int | None = None,
) -> CommercialFit:
    """Explainable sales heuristics; this estimates fit, not company revenue or intent."""
    if is_public_organization(name, category):
        return CommercialFit(False, 0, ["государственная или муниципальная организация"])
    activity = normalize_text(f"{category or ''} {description or ''}")
    text = normalize_text(f"{name or ''} {activity}")
    intake = ("прием макулатуры", "прием картона", "прием вторсырья", "пункт приема", "сбор макулатуры", "скупка металла")
    if any(marker in text for marker in intake):
        return CommercialFit(False, 15, ["приём вторсырья: низкий приоритет продажи сайта"])
    reasons: list[str] = []
    score = 35
    specialty = ""
    if any(marker in activity for marker in (
        "щеб", "песок", "строител", "строймат", "бетон", "кровл", "монтаж",
        "ремонт", "отделоч", "окна", "кондиционер", "мебель", "сантех", "электромонтаж",
    )):
        score += 30
        specialty = "quote"
        reasons.append("направление подходит для запроса расчёта")
    elif any(marker in activity for marker in (
        "салон", "парикмахер", "космет", "стоматолог", "ветеринар", "автосервис",
        "шиномонтаж", "клининг", "грузоперевоз", "фотограф", "ателье", "двер", "питомник",
    )):
        score += 25
        specialty = "booking"
        reasons.append("локальный бизнес с записью или входящими обращениями")
    elif activity:
        reasons.append("коммерческая деятельность; специализацию стоит проверить")
    else:
        reasons.append("специализация не определена: недостаточно данных")
    if has_contact:
        score += 15
        reasons.append("есть прямой канал для связи")
    if website_status == "NO_WEBSITE":
        score += 15
        reasons.append("сайт не найден в карточке: можно предложить сайт с формой заявки")
    elif website_status == "WEBSITE_VERIFIED" and website_score is not None and 0 < website_score < 50:
        score += 20
        reasons.append("невысокая оценка сайта, требуется ручная проверка")
    if any(marker in text for marker in ("холдинг", "федеральная сеть", "группа компаний", "инвесторам", "франшиз")):
        score -= 35
        reasons.append("признаки крупной структуры: сложнее выйти на принимающего решение")
    score = max(0, min(score, 100))
    return CommercialFit(score >= 35, score, reasons, specialty)


def is_requested_location(
    country: str,
    requested_city: str,
    detected_city: str | None,
    address: str | None,
    locations: dict[str, dict[str, dict[str, list[str]]]],
) -> tuple[bool, str | None]:
    """Accept only the requested locality, not the whole surrounding region."""
    location = locations.get(country, {}).get(requested_city, {})
    aliases = location.get("aliases", []) if isinstance(location, dict) else []
    aliases = [
        requested_city,
        f"г {requested_city}",
        f"пгт {requested_city}",
        f"поселок {requested_city}",
        f"посёлок {requested_city}",
        f"станица {requested_city}",
        f"ст {requested_city}",
        f"село {requested_city}",
        f"хутор {requested_city}",
        *aliases,
    ]
    haystack = normalize_text(" ".join(filter(None, [detected_city, address])))
    for alias in aliases:
        alias_norm = normalize_text(alias)
        if alias_norm and re.search(rf"(?:^|\s){re.escape(alias_norm)}(?:$|\s)", haystack):
            return True, requested_city
    return False, detected_city


def is_own_website(url: str | None) -> bool:
    normalized = normalize_web_url(url)
    if not normalized:
        return False
    host = urlparse(normalized).hostname.removeprefix("www.")
    return host not in CONTACT_HOSTS and not any(marker in host for marker in DIRECTORY_DOMAINS)


def normalized_website(url: str | None) -> str | None:
    if not is_own_website(url):
        return None
    parsed = urlparse(url or "")
    return f"{parsed.scheme or 'https'}://{parsed.netloc}{parsed.path or '/'}"


@dataclass(frozen=True)
class WebsiteVerification:
    status: str
    confidence: float
    reasons: list[str]


def verify_website(
    *,
    company_name: str,
    website: str | None,
    title: str | None,
    page_text: str | None,
    phone: str | None,
    email: str | None,
    address: str | None,
) -> WebsiteVerification:
    if not website:
        return WebsiteVerification("NO_WEBSITE", 0.0, ["официальный сайт не найден"])
    if not is_own_website(website):
        return WebsiteVerification("WEBSITE_UNCERTAIN", 0.0, ["ссылка ведёт на каталог или соцсеть"])

    text = normalize_text(f"{title or ''} {page_text or ''}")
    score = 0.20
    reasons = ["найден отдельный домен"]
    name_tokens = [token for token in normalize_text(company_name).split() if len(token) >= 4]
    if name_tokens and any(token in text for token in name_tokens):
        score += 0.40
        reasons.append("название компании есть на сайте")
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) >= 7 and digits[-7:] in re.sub(r"\D", "", page_text or ""):
        score += 0.25
        reasons.append("телефон совпадает")
    if email and email.lower() in (page_text or "").lower():
        score += 0.20
        reasons.append("email совпадает")
    address_tokens = [token for token in normalize_text(address).split() if len(token) >= 5]
    if address_tokens and any(token in text for token in address_tokens):
        score += 0.10
        reasons.append("адрес подтверждён")
    confidence = round(min(score, 1.0), 2)
    status = "WEBSITE_VERIFIED" if confidence >= 0.70 else "WEBSITE_UNCERTAIN"
    return WebsiteVerification(status, confidence, reasons)


class Evidence(NamedTuple):
    """Column order shared by live leads and the read-only SQLite projection."""
    company_name: str
    category: str | None
    description: str | None
    location_match: bool | None
    address: str | None
    phone: str | None
    email: str | None
    social_links: str | None
    external_profiles: str | None
    branch_count: int | None
    website: str | None
    website_status: str | None
    website_score: int | None
    mobile_friendly: bool | None
    https_enabled: bool | None
    is_one_page: bool | None
    broken_links: int | None
    js_errors: int | None
    load_time: float | None
    legal_status: str | None

    @classmethod
    def from_lead(cls, lead):
        values = lead.model_dump(mode="json", include=set(cls._fields))
        return cls(*(values[field] for field in cls._fields))

    @classmethod
    def from_row(cls, row):
        return cls(*(row[field] for field in cls._fields))


def public_channels(e: Evidence) -> frozenset[str]:
    """Syntactically plausible public channels, not proof that someone will answer."""
    channels = set()
    for raw in re.split(r"[,;\n]", e.phone or ""):
        digits = re.sub(r"\D", "", raw)
        if re.fullmatch(r"[\d\s()+.\-]+", raw) and 7 <= len(digits) <= 15 and len(set(digits)) > 1:
            channels.add("phone")
    if any(re.fullmatch(r"[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+", email.strip())
           for email in re.split(r"[,;\n]", e.email or "")):
        channels.add("email")
    for field in (e.social_links, e.external_profiles):
        for link in (field or "").split(", "):
            if channel := contact_channel(link.strip()):
                channels.add(channel)
    return frozenset(channels)


def site_state(e: Evidence) -> str:
    if e.website_status == "NO_WEBSITE" and not e.website:
        return "absent"  # not listed in this card, never a claim about the whole web
    if e.website_status == "WEBSITE_VERIFIED" and e.website and is_own_website(e.website):
        return "verified"
    return "unknown"


def observed_issues(e: Evidence) -> tuple[str, ...]:
    """One landing page or a missing test is not a defect."""
    if site_state(e) != "verified":
        return ()
    issues = []
    if e.https_enabled == 0:
        issues.append("страница открылась по HTTP")
    if e.mobile_friendly == 0:
        issues.append("на мобильном экране есть горизонтальная прокрутка")
    if (e.broken_links or 0) > 0:
        issues.append(f"недоступных страниц при проверке: {e.broken_links}")
    if (e.js_errors or 0) > 0:
        issues.append(f"ошибок JavaScript при проверке: {e.js_errors}")
    if (e.load_time or 0) > 4:
        issues.append(f"разовая загрузка за {e.load_time:.1f} с")
    return tuple(issues)


@dataclass(frozen=True)
class Assessment:
    score: int
    priority: str
    verified: bool
    channels: frozenset[str]
    is_chain: bool
    site_status: str
    issues: tuple[str, ...]
    breakdown: tuple[tuple[str, int], ...]
    next_action: str
    fit: CommercialFit

    @property
    def reasons(self) -> str:
        return "; ".join(label for label, _ in self.breakdown)


# Store only a bounded in-process cache. Every input (not just row id) is part
# of the key, so edits and rechecks immediately affect sorting and filtering.
@lru_cache(maxsize=8192)
def assess(e: Evidence) -> Assessment:
    channels = public_channels(e)
    verified = bool(e.location_match and channels)
    site = site_state(e)
    issues = observed_issues(e)
    identity = normalize_text(f"{e.company_name} {e.category or ''} {e.description or ''}")
    chain = (e.branch_count or 0) > 1 or any(marker in identity for marker in (
        "федеральная сеть", "сеть магазинов", "сеть салонов", "сеть клиник",
        "сеть ресторанов", "сеть кофеен", "группа компаний", "франшиз", "холдинг",
    ))
    fit = commercial_fit(
        e.company_name, e.category, e.description, has_contact=bool(channels),
        website_status=e.website_status if site != "unknown" else None,
        website_score=e.website_score if issues else None,
    )
    parts: list[tuple[str, int]] = []
    if e.location_match:
        parts.append(("совпадение с зоной поиска", 15))
    if e.address and re.search(r"\d", e.address):
        parts.append(("адрес с номером", 5))
    if channels:
        parts.append(("публичный контакт", 20))
        if len(channels) > 1:
            parts.append(("дополнительный канал связи", 5))
    if fit.specialty:
        parts.append(("ниша для заявки на расчёт" if fit.specialty == "quote" else "ниша для записи", 25))
    elif e.category:
        parts.append(("указана категория", 10))
    if site == "absent":
        parts.append(("сайт не указан в карточке", 20))
        action = "Сверить ссылки в профилях компании. Если сайта нет, обсудить страницу с формой заявки."
    elif site == "verified":
        parts.append(("сайт сопоставлен с компанией", 5))
        if issues:
            for issue, points in zip(issues, (15, 5, 0, 0, 0)):
                parts.append((issue, points))
            action = f"Повторно проверить: {issues[0]}. Сохранить пример до обсуждения доработки."
        else:
            action = "Проверить путь до записи или заявки. Технический повод для доработки не подтверждён."
    else:
        parts.append(("принадлежность сайта не установлена", 0))
        action = "Сопоставить домен и контакты с карточкой. Не утверждать, что сайта нет."
    if chain:
        parts.append(("признаки сети или нескольких филиалов", -20))
        action = "Сверить филиалы и найти единый контакт сети, чтобы не дублировать обращение."

    # The score is a review queue, not conversion probability, revenue or intent.
    cap = 100
    cap_reason = "предел шкалы"
    if site == "unknown" or chain:
        cap, cap_reason = 59, "нужна ручная проверка"
    elif site == "verified" and e.website_score is not None and not issues:
        cap, cap_reason = 69, "не подтверждены проблемы сайта"
    if not channels:
        cap, cap_reason = 39, "нет публичного контакта"
        action = "Найти публичный контакт компании в её карточке или на официальном сайте."
    if not e.location_match:
        cap, cap_reason = 39, "зона поиска не подтверждена"
        action = "Проверить адрес и принадлежность к выбранной зоне."
    if not fit.eligible or e.legal_status in {"liquidated", "closed", "inactive"}:
        cap, cap_reason = 0, "вне целевой аудитории" if not fit.eligible else "отмечено прекращение деятельности"
        action = "Не предлагать услуги без повторной проверки статуса организации."
    total = sum(points for _, points in parts)
    score = max(0, min(cap, total))
    if score != total or cap == 0:
        parts.append((cap_reason if score <= total else "нижняя граница шкалы", score - total))
    elif not verified:
        parts.append((cap_reason, 0))
    priority = "HIGH" if score >= 70 else "MEDIUM" if score >= 40 else "LOW"
    return Assessment(score, priority, verified, channels, chain, site, issues, tuple(parts), action, fit)


@dataclass(frozen=True)
class LeadFilters:
    """Identical rules in the parser callback, SQL count and paginated list."""
    site_status: str = ""
    priority: str = ""
    verified_only: bool = False
    has_contact: bool = False
    issues_only: bool = False
    exclude_chains: bool = False
    one_page: bool = False
    stale: bool = False
    no_mobile: bool = False
    no_https: bool = False
    website_min: int | None = None
    website_max: int | None = None
    lead_min: int | None = None
    lead_max: int | None = None

    @property
    def site_checks(self):
        return (self.issues_only or self.one_page or self.stale or self.no_mobile or self.no_https
                or self.website_min is not None or self.website_max is not None)

    @classmethod
    def parse(cls, data: dict):
        values = {}
        for key in cls.__dataclass_fields__:
            value = data.get(key)
            if value in (None, ""):
                continue
            if key.endswith(("_min", "_max")):
                if not re.fullmatch(r"\d{1,3}", str(value)) or int(value) > 100:
                    raise ValueError("Оценка должна быть целым числом от 0 до 100")
                values[key] = int(value)
            elif key == "priority":
                if value not in ("HIGH", "MEDIUM", "LOW"):
                    raise ValueError("Неизвестный приоритет лида")
                values[key] = value
            elif key == "site_status":
                if value not in ("verified", "absent", "unknown"):
                    raise ValueError("Неизвестный статус сайта")
                values[key] = value
            elif value in (0, 1, "0", "1"):
                values[key] = value in (1, "1")
            else:
                raise ValueError("Укажите 1 или 0 для фильтра")
        result = cls(**values)
        for minimum, maximum in ((result.website_min, result.website_max), (result.lead_min, result.lead_max)):
            if minimum is not None and maximum is not None and minimum > maximum:
                raise ValueError("Минимальная оценка больше максимальной")
        if result.site_checks and result.site_status in ("absent", "unknown"):
            raise ValueError("Для проверки параметров сайта выберите «Все» или «Подтверждённый сайт»")
        if result.site_status == "unknown" and (result.priority == "HIGH" or (result.lead_min or 0) > 59):
            raise ValueError("Непроверенный сайт ограничивает приоритет до 59 баллов")
        return result

    def matches(self, e: Evidence) -> bool:
        result = assess(e)
        if self.site_status and result.site_status != self.site_status:
            return False
        if self.verified_only and not result.verified:
            return False
        if self.has_contact and not result.channels:
            return False
        if self.exclude_chains and result.is_chain:
            return False
        if self.priority and result.priority != self.priority:
            return False
        if self.site_checks and result.site_status != "verified":
            return False
        if self.issues_only and not result.issues:
            return False
        if self.stale and (not result.issues or e.website_score is None or e.website_score >= 50):
            return False
        if self.one_page and not e.is_one_page:
            return False
        if self.no_mobile and e.mobile_friendly != 0:
            return False
        if self.no_https and e.https_enabled != 0:
            return False
        for value, minimum, maximum in ((e.website_score, self.website_min, self.website_max),
                                         (result.score, self.lead_min, self.lead_max)):
            if minimum is not None and (value is None or value < minimum):
                return False
            if maximum is not None and (value is None or value > maximum):
                return False
        return True
