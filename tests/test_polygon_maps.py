"""Area mode: actual DOM and parser can be tested offline on both providers."""
import json
import os
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from lead_hunter.browser_source import MapsBrowserAgent
from lead_hunter.config import AppConfig
from lead_hunter.map_geo import company_point, map_point, viewport_center
from lead_hunter.models import SearchArea, SearchParams


ORG_URLS = {
    "2gis": "https://2gis.ru/krasnodar/firm/",
    "yandex": "https://yandex.ru/maps/org/",
}
AREA = SearchArea(type="Polygon", coordinates=[[
    (38.9, 45.0), (39.1, 45.0), (39.1, 45.1), (39, 45.1), (39, 45.2), (38.9, 45.2), (38.9, 45.0),
]])


def geo_script(*nodes):
    return '<script type="application/ld+json">' + json.dumps({"@graph": nodes}) + '</script>'


def geo_entity(name="Мастерская", lon=38.96, lat=45.14, **attrs):
    return {"name": name, "geo": {"latitude": lat, "longitude": lon}, **attrs}


def exact_micro(lon, lat):
    return (f'<div itemprop="geo" itemscope itemtype="https://schema.org/GeoCoordinates">'
            f'<meta itemprop="longitude" content="{lon}"><meta itemprop="latitude" content="{lat}"></div>')


def card(html, body="", name="Мастерская"):
    return f"<!DOCTYPE html><html><head>{html}</head><body><article><h1>{name}</h1>{body}</article></body></html>"


class CompanyGeoTests(unittest.TestCase):
    def read(self, html, provider):
        soup = BeautifulSoup(html, "html.parser")
        return company_point(soup, soup.article, ORG_URLS[provider] + "125", "Мастерская")

    def test_scope_identity_and_lon_lat(self):
        for source, base in ORG_URLS.items():
            with self.subTest(source=source):
                html = card(geo_script(
                    geo_entity(lon=39.02, lat=45.05, **{"@id": base + "126"}),  # sibling branch
                    geo_entity("Мастерская на улице", lon=39.02, lat=45.05),   # not exact org name
                    geo_entity(**{"@type": "City"}),
                    geo_entity(**{"@id": base + "125"}),
                ))
                self.assertEqual(self.read(html, source), (38.96, 45.14))
                self.assertTrue(AREA.contains(self.read(html, source)))
                self.assertEqual(self.read(card("", exact_micro(38.9, 45.0)), source), (38.9, 45.0))
                self.assertTrue(AREA.contains(self.read(card("", exact_micro(38.9, 45.0)), source)))
                self.assertFalse(AREA.contains(self.read(card("", exact_micro(39.05, 45.15)), source)))

    def test_never_infer_from_generic_map_state_or_address(self):
        misleading = '<meta name="geo.position" content="45.14;38.96"><div data-latitude="45.14" data-longitude="38.96"></div>'
        body = '<a href="?m=38.96,45.14%2F13">Адрес: Краснодар, 45.14,38.96</a>'
        for source in ORG_URLS:
            for raw in (card(misleading, body),
                        card(geo_script(geo_entity("Не та компания"))),
                        card(geo_script(geo_entity(), geo_entity(lon=38.98))),
                        card(geo_script(geo_entity(lat=190))),
                        card(geo_script(geo_entity(lon=True)))):
                with self.subTest(source=source, raw=raw):
                    self.assertIsNone(self.read(raw, source))

    def test_explicit_meta_requires_own_branches_canonical_url(self):
        point = ('<meta property="place:location:latitude" content="45.14">'
                 '<meta property="place:location:longitude" content="38.96">')
        for source, base in ORG_URLS.items():
            with self.subTest(source=source):
                self.assertEqual(self.read(card(point + f'<link rel="canonical" href="{base}125">'), source),
                                 (38.96, 45.14))
                self.assertIsNone(self.read(card(point + f'<link rel="canonical" href="{base}126">'), source))
                self.assertIsNone(self.read(card(point), source))

    def test_url_targets_bounds_and_detects_explicit_wrong_context(self):
        params = SearchParams(city="Москва", niche="детали/ремонт", search_area=AREA)
        agent = MapsBrowserAgent(AppConfig())
        for source in ORG_URLS:
            with self.subTest(source=source):
                url = agent._search_url(params, source)
                self.assertEqual(viewport_center(url, source), (39.0, 45.1))
                self.assertNotIn("moscow", url)
                self.assertNotIn("%D0%9C%D0%BE%D1%81%D0%BA%D0%B2%D0%B0", url)
                qs = parse_qs(urlparse(url).query)
                self.assertFalse(agent._wrong_map_context(Mock(url=url), params, source))
                self.assertTrue(agent._wrong_map_context(Mock(url=url.replace("39.0000000", "37.6200000")), params, source))
                if source == "yandex":
                    self.assertEqual(qs["spn"], ["0.2000000,0.2000000"])
                    self.assertEqual(qs["sspn"], qs["spn"])
                    self.assertEqual(qs["rspn"], ["1"])
                    self.assertEqual(qs["text"], ["детали/ремонт"])
                else:
                    self.assertIn("%2F", urlparse(url).path)
        self.assertIsNone(map_point("NaN", 45))
        self.assertIsNone(map_point(39, "Infinity"))

    def test_missing_coordinates_dont_persist_review(self):
        agent = MapsBrowserAgent(AppConfig())
        params = SearchParams(niche="автосервис", search_area=AREA)
        page = Mock(url="https://2gis.ru/firm/123?m=39,45.1/12")
        page.content.return_value = card("", '<div itemprop="address">Краснодар</div>')
        from lead_hunter.browser_source import BrowserSearchResult
        result = BrowserSearchResult()
        self.assertIsNone(agent._lead_from_card(page, params, "2gis", None, result, Mock()))
        self.assertEqual(result.rejection_counts, {"coordinates_missing": 1})
        self.assertFalse(result.permanent_rejection)

    def test_review_event_counts_readable_cards_only_and_keeps_unknown_transient(self):
        from test_browser_diagnostics import fake_browsers, result_state

        params = SearchParams(niche="автосервис", search_area=AREA)
        base = ORG_URLS["2gis"]
        urls = [base + str(i) for i in range(1, 6)]
        htmls = {
            urls[0]: card("", exact_micro(38.96, 45.14)),
            urls[1]: card("", exact_micro(39.05, 45.15)),
            urls[2]: card("", '<div itemprop="address">Координаты неизвестны</div>'),
            urls[3]: "<main>Карточка повреждена</main>",
        }

        def open_page(page, url, local, stop=None):
            page.url = url
            def read_html():
                if url == urls[4]:
                    raise RuntimeError("fixture parse failure")
                return htmls.get(url, "")
            page.content.side_effect = read_html
            return True

        for workers in (1, 2):
            with self.subTest(workers=workers):
                agent = MapsBrowserAgent(AppConfig(browser={"card_pause_ms": 0}))
                reviewed, remembered, accepted = [], [], []
                def accept(lead):
                    accepted.append(lead)
                    self.assertIn("https://2gis.ru/firm/1", reviewed)
                    return True
                state = result_state(end=True, cards=[{"href": u} for u in [*urls, urls[2] + "?from=alias"]])
                with fake_browsers(agent), patch.object(agent, "_open", side_effect=open_page), \
                     patch.object(agent, "_result_state", return_value=state), patch.object(agent, "_is_blocked", return_value=False):
                    result = agent.search(params, "2gis", limit=5, visible=False, workers=workers,
                                          remember_cards=remembered.extend, on_card_reviewed=reviewed.append,
                                          accept_lead=accept)
                self.assertCountEqual(reviewed, [f"https://2gis.ru/firm/{i}" for i in (1, 2, 3)])
                self.assertCountEqual(remembered, urls[:2])
                self.assertEqual(len(accepted), 1)
                self.assertEqual(result.stats["parse_errors"], 1)

    def test_denied_card_is_not_reviewed(self):
        from test_browser_diagnostics import fake_browsers, result_state

        params = SearchParams(niche="автосервис", search_area=AREA)
        url = ORG_URLS["2gis"] + "134"
        for workers in (1, 2):
            agent = MapsBrowserAgent(AppConfig())
            reviewed = []
            def open_page(page, address, local, stop=None):
                page.url = address
                if address == url:
                    local.mark_blocked("card", 429)
                    return False
                return True
            with fake_browsers(agent), patch.object(agent, "_open", side_effect=open_page), \
                 patch.object(agent, "_result_state", return_value=result_state(end=True, cards=[{"href": url}])), \
                 patch.object(agent, "_is_blocked", return_value=False):
                result = agent.search(params, "2gis", visible=False, workers=workers, on_card_reviewed=reviewed.append)
            self.assertTrue(result.blocked)
            self.assertEqual(reviewed, [])


class AreaFixtureAgent(MapsBrowserAgent):
    def __init__(self, scenario):
        config = AppConfig()
        config.browser["card_pause_ms"] = 0
        super().__init__(config)
        self.scenario = scenario
        self.opened = []

    def _new_context(self, browser):
        context = super()._new_context(browser)

        def route_url(route):
            url = route.request.url
            if route.request.resource_type != "document":
                route.abort()
                return
            path = urlparse(url).path
            marker = "/firm/" if self._source == "2gis" else "/org/"
            if marker not in path:
                self.opened.append("listing")
                query = ORG_URLS[self._source]
                items = (
                    [] if self.scenario == "empty" else [3] if self.scenario == "unknown"
                    else [1, 2, 3]
                )
                end = "Ничего не найдено" if not items else "Конец списка"
                html = ("<div role='feed'>" + "".join(f'<a href="{query}{i}">Мастерская {i}</a>' for i in items)
                        + f'<p role="status">{end}</p></div>')
                if self._source == "2gis" and self.scenario == "success":
                    html += """<button aria-pressed='false' onclick="
                      this.setAttribute('aria-pressed','true');
                      document.getElementById('outside-tile').remove();
                    ">На карте</button>"""
                    html = html.replace('<p role="status">',
                                        f'<a id="outside-tile" href="{query}4">Не в области просмотра</a><p role="status">', 1)
                if self.scenario == "wrong":
                    new_url = json.dumps(url.replace("39.0000000", "37.6200000"))
                    html += f'<script>history.replaceState(null, "", {new_url});</script>'
            else:
                n = int(path.split(marker)[1].strip("/"))
                self.opened.append(n)
                contact = '<a href="tel:+79000000000">Контакт</a><div itemprop="address">Краснодар</div>'
                if n == 1:
                    html = card("", contact + exact_micro(38.96, 45.14))
                elif n == 2:
                    html = card(geo_script(geo_entity(lon=39.05, lat=45.15)), contact)
                else:
                    html = card("", contact + '<div class="map" data-latitude="45.14" data-longitude="38.96"></div>')
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

        context.route("**/*", route_url)
        return context


@unittest.skipUnless(os.getenv("PAXOM_BROWSER_QA") == "1", "requires a local browser")
class OfflineAreaSearchTests(unittest.TestCase):
    params = SearchParams(niche="автосервис", search_area=AREA)

    def test_extent_search_exact_filter_and_disposition_both_providers(self):
        for source in ORG_URLS:
            with self.subTest(source=source):
                agent, reviewed = AreaFixtureAgent("success"), []
                result = agent.search(self.params, source, limit=5, visible=False, remember_cards=reviewed.extend)
                self.assertEqual(agent.opened, ["listing", 1, 2, 3])
                self.assertFalse(result.blocked)
                self.assertEqual(result.stats["query_outcomes"], {self.params.niche: "end"})
                self.assertEqual(result.rejection_counts, {"outside_area": 1, "coordinates_missing": 1})
                self.assertEqual(len(reviewed), 2)
                self.assertEqual(len(result.leads), 1)
                lead = result.leads[0]
                self.assertTrue(lead.location_match)
                self.assertEqual(json.loads(lead.coordinates), {"lon": 38.96, "lat": 45.14})

    def test_explicit_empty_unknown_coordinate_and_wrong_context_are_distinct(self):
        for source in ORG_URLS:
            for mode, expected in (("empty", "empty"), ("unknown", "coordinates_unavailable"), ("wrong", "wrong_context")):
                with self.subTest(source=source, mode=mode):
                    agent, reviewed = AreaFixtureAgent(mode), []
                    result = agent.search(self.params, source, visible=False, remember_cards=reviewed.extend)
                    self.assertEqual(result.leads, [])
                    self.assertEqual(reviewed, [])
                    self.assertEqual(result.stats["query_outcomes"], {self.params.niche: expected})
