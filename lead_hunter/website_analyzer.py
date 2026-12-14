from __future__ import annotations

import json
import re
import time
from datetime import datetime
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from .agents import EMAIL_RE, PHONE_RE, normalize_phone
from .config import AppConfig
from .contacts import extract_contact_links, extract_entity_contact_links, normalize_web_url
from .lead_rules import normalize_text, verify_website


_CONTACT_PAGE = re.compile(r"\b(?:contacts?|kontakty|kontakti|контакты|связаться)\b", re.IGNORECASE)


class WebsiteAnalyzer:
    """A bounded, browser-only health check for an already discovered site."""

    def __init__(self, config: AppConfig):
        self.config = config
        self.settings = config.website

    def analyze(self, context, lead: dict[str, object]) -> dict[str, object]:
        website = str(lead.get("website") or "")
        company_name = str(lead.get("company_name") or "")
        timeout = int(self.settings.get("timeout_ms", self.config.request_timeout_ms))
        max_pages = int(self.settings.get("max_pages", 4))
        desktop = self.settings.get("desktop_viewport", {"width": 1920, "height": 1080})
        page = context.new_page()
        page.set_viewport_size(desktop)
        page.set_default_timeout(timeout)
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        started = time.perf_counter()
        urls: list[str] = [website]
        visited: list[str] = []
        phones: list[str] = []
        emails: list[str] = []
        social_links: list[str] = []
        broken = 0
        root_html = ""
        title = ""
        final_url = website
        root_load_time: float | None = None
        blocked = False
        try:
            while urls and len(visited) < max_pages:
                url = urls.pop(0)
                if url in visited:
                    continue
                try:
                    request_started = time.perf_counter()
                    response = page.goto(url, wait_until="domcontentloaded")
                    page.wait_for_timeout(250)
                except PlaywrightTimeoutError:
                    broken += 1
                    continue
                except PlaywrightError:
                    broken += 1
                    continue
                current = page.url
                if not self._same_site(website, current):
                    continue
                response_status = response.status if response else None
                title_now = page.title()
                if response_status in (401, 403, 429) or re.search(r"captcha|капча", title_now, re.IGNORECASE):
                    blocked = True
                    break
                if response_status and response_status >= 400:
                    broken += 1
                    continue
                visited.append(current)
                if not root_html:
                    title = title_now
                    root_load_time = time.perf_counter() - request_started
                    root_html = page.content()
                    final_url = current
                soup = BeautifulSoup(page.content(), "html.parser")
                page_text = soup.get_text(" ", strip=True)
                phones.extend(
                    normalize_phone(item.get("href", "").removeprefix("tel:"))
                    for item in soup.select('a[href^="tel:"]')
                    if normalize_phone(item.get("href", "").removeprefix("tel:"))
                )
                if match := PHONE_RE.search(page_text):
                    phones.append(normalize_phone(match.group(0)))
                emails.extend(
                    item.get("href", "").removeprefix("mailto:").split("?", 1)[0]
                    for item in soup.select('a[href^="mailto:"]')
                )
                emails.extend(EMAIL_RE.findall(page_text))
                social_links.extend(extract_contact_links(soup, current))
                social_links.extend(self._business_contacts(soup, current, company_name))
                for link in self._internal_links(soup, current, website):
                    if link not in visited and link not in urls and len(visited) + len(urls) < max_pages:
                        urls.append(link)
        finally:
            page.close()

        if blocked or not root_html:
            return {
                "website_status": "WEBSITE_BLOCKED" if blocked else "WEBSITE_UNCERTAIN",
                "website_confidence": 0.0,
                "website_score": None,
                "lead_score": 0,
                "lead_priority": "LOW",
                "lead_reasons": "сайт ограничил проверку" if blocked else "сайт не открылся в браузере",
                "website_problems": None,
                "website_analyzed_at": datetime.utcnow(),
            }

        soup = BeautifulSoup(root_html, "html.parser")
        text = soup.get_text(" ", strip=True)
        viewport_meta = bool(soup.select_one('meta[name="viewport"]'))
        html_lower = root_html.lower()
        old_tech = bool(re.search(r"flash|frameset|jquery-[12]\.|table[^>]+layout", html_lower))
        modern_html = "<!doctype html" in html_lower and bool(soup.find_all(["main", "nav", "section", "header", "footer"]))
        load_time = round(root_load_time if root_load_time is not None else time.perf_counter() - started, 2)
        mobile_ok = self._mobile_check(context, final_url, timeout)
        one_page = len(visited) <= 1
        score = self._website_score(
            https=final_url.startswith("https://"), mobile=mobile_ok,
            responsive=mobile_ok, viewport=viewport_meta, modern_html=modern_html,
            fast=load_time <= 4, clean_js=not errors, clean_links=broken == 0,
            multipage=not one_page, modern_technology=not old_tech,
        )
        verification = verify_website(
            company_name=company_name, website=final_url, title=title,
            # Never allow a site to prove its own identity with its own phone.
            page_text=text, phone=str(lead.get("phone") or ""), email=str(lead.get("email") or ""),
            address=str(lead.get("address") or ""),
        )
        problems: list[str] = []
        if not final_url.startswith("https://"):
            problems.append("нет HTTPS")
        if mobile_ok is False:
            problems.append("не адаптирован под мобильные")
        if one_page:
            problems.append("одностраничный сайт")
        if load_time > 4:
            problems.append("медленная загрузка")
        if errors:
            problems.append(f"JS ошибок: {len(errors)}")
        if broken:
            problems.append(f"недоступных страниц: {broken}")
        lead_score, priority, lead_reasons = self._lead_score(score, final_url, mobile_ok, one_page, errors, broken, load_time)
        return {
            "website": final_url,
            "discovered_phone": self._join(phones) or None,
            "discovered_email": self._join(emails) or None,
            "discovered_social_links": self._join(social_links) or None,
            "website_status": verification.status,
            "website_confidence": verification.confidence,
            "website_score": score,
            "is_one_page": one_page,
            "page_count": len(visited),
            "https_enabled": final_url.startswith("https://"),
            "mobile_friendly": mobile_ok,
            "responsive": mobile_ok,
            "load_time": load_time,
            "js_errors": len(errors),
            "broken_links": broken,
            "website_problems": "; ".join(problems) or None,
            "lead_score": lead_score,
            "lead_priority": priority,
            "lead_reasons": "; ".join([*verification.reasons, *lead_reasons]),
            "website_analyzed_at": datetime.utcnow(),
            "score": lead_score,
            "final_score": lead_score,
        }

    def _mobile_check(self, context, url: str, timeout: int) -> bool | None:
        viewport = self.settings.get("mobile_viewport", {"width": 390, "height": 844})
        page = context.new_page()
        page.set_viewport_size(viewport)
        page.set_default_timeout(timeout)
        try:
            response = page.goto(url, wait_until="domcontentloaded")
            if (not response or response.status >= 400 or not self._same_site(url, page.url)
                    or re.search(r"captcha|капча", page.title(), re.IGNORECASE)):
                return None
            return bool(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 2"))
        except PlaywrightError:
            return None
        finally:
            page.close()

    @staticmethod
    def _same_site(root: str, candidate: str) -> bool:
        return urlparse(root).netloc.lower().removeprefix("www.") == urlparse(candidate).netloc.lower().removeprefix("www.")

    def _business_contacts(self, soup: BeautifulSoup, current: str, company_name: str) -> list[str]:
        expected = normalize_text(company_name)
        found: list[str] = []
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                payload = json.loads(script.get_text())
            except (ValueError, RecursionError):
                continue
            if isinstance(payload, dict) and "@graph" in payload:
                payload = payload["@graph"]
            for entity in payload if isinstance(payload, list) else [payload]:
                if not isinstance(entity, dict):
                    continue
                kind = entity.get("@type")
                kinds = kind if isinstance(kind, list) else [kind]
                if not any(k in ("Organization", "LocalBusiness", "Corporation", "Store") for k in kinds):
                    continue
                # A page can also describe suppliers, staff, or its web developer.
                name = normalize_text(str(entity.get("name") or ""))
                if expected and name and name != expected:
                    continue
                if entity.get("url"):
                    url = normalize_web_url(entity["url"])
                    if not url or not self._same_site(current, url):
                        continue
                elif not expected or name != expected:
                    continue
                found.extend(extract_entity_contact_links(entity))
        return found

    def _internal_links(self, soup: BeautifulSoup, current: str, root: str) -> list[str]:
        links: dict[str, bool] = {}
        for item in soup.select("a[href]"):
            try:
                href = urljoin(current, item.get("href", ""))
            except ValueError:
                continue
            if not href.startswith(("http://", "https://")) or not self._same_site(root, href):
                continue
            parsed = urlparse(href)
            if parsed.path.lower().endswith((".pdf", ".jpg", ".png", ".zip")):
                continue
            href = parsed._replace(fragment="").geturl()
            contact = _CONTACT_PAGE.search(unquote(parsed.path)) or _CONTACT_PAGE.search(item.get_text(" ", strip=True))
            links[href] = bool(contact) or links.get(href, False)
        # Prioritize contact pages before applying either crawl limit.
        return sorted(links, key=links.get, reverse=True)[:12]

    @staticmethod
    def _join(values: list[str]) -> str:
        return ", ".join(dict.fromkeys(value.strip() for value in values if value and value.strip()))

    def _website_score(self, **checks: bool | None) -> int:
        weights = self.config.website_scoring
        mapping = {
            "https": "https", "mobile": "mobile_friendly", "responsive": "responsive",
            "viewport": "viewport", "modern_html": "modern_html", "fast": "performance",
            "clean_js": "no_js_errors", "clean_links": "no_broken_links",
            "multipage": "multipage", "modern_technology": "modern_technology",
        }
        # Missing observations (e.g. a timed out mobile browser) are neutral.
        observed = sum(int(weights.get(mapping[key], 0)) for key, passed in checks.items() if passed is not None)
        passed_weight = sum(int(weights.get(mapping[key], 0)) for key, passed in checks.items() if passed)
        return max(0, min(100, round(100 * passed_weight / observed))) if observed else 0

    def _lead_score(self, website_score: int, website: str, mobile: bool | None, one_page: bool, errors: list[str], broken: int, load_time: float) -> tuple[int, str, list[str]]:
        points = max(0, 100 - website_score)
        reasons = [f"оценка сайта {website_score}/100"]
        if not website.startswith("https://"):
            reasons.append("нет HTTPS")
        if mobile is False:
            reasons.append("нет мобильной адаптации")
        if one_page:
            reasons.append("одностраничный сайт")
        if errors:
            reasons.append("есть JS ошибки")
        if broken:
            reasons.append("есть недоступные страницы")
        if load_time > 4:
            reasons.append("сайт загружается медленно")
        high = int(self.config.lead_scoring.get("high", 70))
        medium = int(self.config.lead_scoring.get("medium", 40))
        return points, "HIGH" if points >= high else "MEDIUM" if points >= medium else "LOW", reasons
