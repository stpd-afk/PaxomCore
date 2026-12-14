"""Public organization coordinates, independent of a viewer's map viewport."""
from __future__ import annotations

import json
import math
import re
from urllib.parse import parse_qs, urljoin, urlparse

from .lead_rules import canonical_card_url, normalize_text


def map_point(longitude: object, latitude: object) -> tuple[float, float] | None:
    """Return GeoJSON order: longitude first. Never infer or swap axes."""
    if isinstance(longitude, bool) or isinstance(latitude, bool):
        return None
    try:
        lon, lat = float(longitude), float(latitude)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -85 <= lat <= 85):
        return None
    return (lon, lat) if (lon, lat) != (0, 0) else None


def viewport_center(url: str, source: str) -> tuple[float, float] | None:
    """A URL center can detect a redirect; it is NOT a company's coordinates."""
    try:
        query = parse_qs(urlparse(url).query)
        val = query.get("m" if source == "2gis" else "ll", [""])[0]
        lon, lat = val.split("/", 1)[0].split(",")
    except ValueError:
        return None
    return map_point(lon, lat)


def _map_identity(reference: object, page_url: str) -> str | None:
    """Only explicit public card URLs can tie coordinates to a provider's branch."""
    if isinstance(reference, dict):
        reference = reference.get("@id") or reference.get("url")
    if not isinstance(reference, str) or not reference or reference.startswith(("#", "?")):
        return None
    try:
        url = urlparse(urljoin(page_url, reference))
        host = url.hostname or ""
        if url.scheme != "https" or url.username or url.password or url.port:
            return None
    except ValueError:
        return None
    if (host == "2gis.ru" or host.endswith(".2gis.ru")) and re.search(r"/firm/\d+(?:/|$)", url.path):
        return canonical_card_url(url.geturl())
    if (host == "yandex.ru" or host.endswith(".yandex.ru")) and re.search(r"/org/(?:[^/]+/)?\d+(?:/|$)", url.path):
        return canonical_card_url(url.geturl())
    return None


def _json_entities(value):
    if isinstance(value, list):
        for node in value:
            yield from _json_entities(node)
    elif isinstance(value, dict):
        yield value
        yield from _json_entities(value.get("@graph"))
        yield from _json_entities(value.get("mainEntity"))


def _typed_non_business(node: dict) -> bool:
    value = node.get("@type", [])
    types = value if isinstance(value, list) else [value]
    return bool({"WebSite", "WebPage", "SearchResultsPage", "ItemList", "Person", "GeoCoordinates",
                 "PostalAddress", "City", "Country", "AdministrativeArea", "Map", "Product"}
                & {str(x).rsplit("/", 1)[-1] for x in types})


def _micro_point(scope) -> tuple[float, float] | None:
    """Read a labelled GeoCoordinates item, never raw lat/lon on map widgets."""
    if scope.parent is None or scope.find_parent(itemprop="geo"):
        return None
    values = {}
    for name in ("longitude", "latitude"):
        nodes = scope.select(f'[itemprop="{name}"]')
        if len(nodes) != 1:
            return None
        values[name] = nodes[0].get("content") or nodes[0].get("value") or nodes[0].get_text(strip=True)
    return map_point(**values)


def company_point(soup, card, page_url: str, name: str) -> tuple[float, float] | None:
    """Read matching public card metadata. Missing or contradictory points stay unknown."""
    identity, key = _map_identity(page_url, page_url), normalize_text(name)
    if not identity or not key:
        return None
    points: list[tuple[float, float]] = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            payload = json.loads(script.get_text())
        except (ValueError, TypeError, RecursionError):
            continue
        for node in _json_entities(payload):
            geo = node.get("geo")
            if not isinstance(geo, dict) or _typed_non_business(node):
                continue
            refs = {_map_identity(node.get(prop), page_url) for prop in ("@id", "url", "mainEntityOfPage")}
            refs.discard(None)
            if refs and refs != {identity}:
                continue
            if not refs and normalize_text(str(node.get("name") or "")) != key:
                continue
            if point := map_point(geo.get("longitude"), geo.get("latitude")):
                points.append(point)

    heading = soup.select_one("h1")
    scope = card
    # A contact sub-section may be narrow; include an enclosing business article
    # with this heading, but not the whole page (which can include nearby cards).
    if heading is not None:
        article = heading.find_parent("article")
        if article is not None and len(article.select("h1")) == 1:
            scope = article
    if scope is not soup and len(scope.select("h1")) == 1:
        for geo in scope.select('[itemprop="geo"][itemtype$="/GeoCoordinates"],[itemprop="geo"][itemtype$=":GeoCoordinates"]'):
            if point := _micro_point(geo):
                points.append(point)

    head = soup.head
    if head:
        references = [*head.select('link[rel~="canonical"]'), *head.select('meta[property="og:url"]')]
        ids = {_map_identity(ref.get("href") or ref.get("content"), page_url) for ref in references}
        if ids == {identity}:
            for prefix in ("place:location", "business:contact_data"):
                lon = head.select_one(f'meta[property="{prefix}:longitude"]')
                lat = head.select_one(f'meta[property="{prefix}:latitude"]')
                if lon is not None and lat is not None:
                    if point := map_point(lon.get("content"), lat.get("content")):
                        points.append(point)

    if not points:
        return None
    first = points[0]
    # Allow trivial rounding discrepancies (<2 metres); don't choose whichever
    # coordinate happens to fit the requested polygon if branches disagree.
    return first if all(abs(x - first[0]) <= .000015 and abs(y - first[1]) <= .000015 for x, y in points) else None
