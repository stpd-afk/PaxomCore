from __future__ import annotations

import re
import unicodedata
from urllib.parse import SplitResult, parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup


CONTACT_HOSTS = {
    "t.me": "Telegram", "www.t.me": "Telegram",
    "telegram.me": "Telegram", "www.telegram.me": "Telegram",
    "wa.me": "WhatsApp", "www.wa.me": "WhatsApp",
    "whatsapp.com": "WhatsApp", "www.whatsapp.com": "WhatsApp",
    "api.whatsapp.com": "WhatsApp", "web.whatsapp.com": "WhatsApp",
    "chat.whatsapp.com": "WhatsApp",
    "viber.com": "Viber", "www.viber.com": "Viber", "invite.viber.com": "Viber",
    "chats.viber.com": "Viber",
    "max.ru": "Max", "www.max.ru": "Max", "web.max.ru": "Max",
    "vk.com": "VK", "www.vk.com": "VK", "m.vk.com": "VK",
    "vk.ru": "VK", "www.vk.ru": "VK", "m.vk.ru": "VK",
    "vk.me": "VK", "www.vk.me": "VK",
}
_PHONE = re.compile(r"\+?[1-9][0-9]{6,14}\Z")
_HANDLE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
_TELEGRAM_HANDLE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}\Z")
_STATIC_PATHS = {
    "about", "apps", "assets", "download", "downloads", "legal", "login", "mobile",
    "policy", "privacy", "redirect", "register", "settings", "share", "static", "terms",
}
# Map footers can be included in the card HTML and in previously stored leads.
# Match only public names, not invite hashes, query payloads or substrings.
_MAP_PROFILES = {
    "mapsyandex", "yandexmaps", "yandex_maps", "yandex.maps", "yandex",
    "2gis", "twogis", "dublgis", "business2gis", "friends2gis", "2gis.team",
}
_TELEGRAM_SERVICE_PATHS = {
    "s", "joinchat", "iv", "proxy", "socks", "addstickers", "addemoji", "setlanguage",
    "boost", "addlist", "addtheme", "confirmphone", "msg", "msg_url", "login", "share",
}
_VK_SERVICE_PATHS = {
    "away", "apps", "audio", "clips", "dev", "docs", "feed", "friends", "groups", "help",
    "join", "login", "market", "messages", "music", "photos", "search", "services", "video",
}
_VK_CONTENT = re.compile(r"(?:album|albums|app|audio|clip|doc|market|photo|photos|topic|video|videos|wall)-?\d+(?:_\d+)*")


def _url_text(url: str) -> str | None:
    if not isinstance(url, str):
        return None
    # urlsplit silently removes some control characters; inspect before parsing.
    if any(unicodedata.category(char).startswith("C") for char in url):
        return None
    url = url.strip(" ")
    if not url or any(char.isspace() or char in '\\<>"`' for char in url):
        return None
    if re.search(r"%(?![0-9a-fA-F]{2})", url):
        return None
    decoded = unquote(url)
    if any(unicodedata.category(char).startswith("C") or char == "\\" for char in decoded):
        return None
    return url


def _parts(url: str) -> SplitResult | None:
    url = _url_text(url)
    if url is None:
        return None
    try:
        parsed = urlsplit(url)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return None
        # Accessing .port also validates malformed/out-of-range ports.
        if parsed.port is not None and not 0 <= parsed.port <= 65535:
            return None
        if parsed.netloc.endswith(":"):
            return None
        return parsed
    except ValueError:
        return None


def normalize_web_url(url: str) -> str | None:
    """Validate an HTTP(S) URL without fetching it or asserting site ownership."""
    parsed = _parts(url)
    if parsed is None or parsed.scheme not in {"http", "https"}:
        return None
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    if parsed.port is not None and parsed.port != {"http": 80, "https": 443}[parsed.scheme]:
        host += f":{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment))


def _app_query(query: str) -> dict[str, str] | None:
    # Viber examples use a literal '+' in number, not form-encoded whitespace.
    query = re.sub(r"(^|&)(number|phone)=\+", r"\1\2=%2B", query)
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    params = dict(pairs)
    return params if len(params) == len(pairs) else None


def _telegram_profile(name: str) -> bool:
    key = name.lower()
    return (bool(_TELEGRAM_HANDLE.fullmatch(name)) and key not in _MAP_PROFILES
            and key not in _STATIC_PATHS and key not in _TELEGRAM_SERVICE_PATHS)


def _has_contact_target(parsed: SplitResult, channel: str) -> bool:
    host = parsed.hostname.lower().removeprefix("www.")
    path = parsed.path.removesuffix("/")
    segments = path.removeprefix("/").split("/")
    first = segments[0].lower()
    if first in _STATIC_PATHS:
        return False
    if channel == "Max":
        if len(segments) == 1 and (first in _MAP_PROFILES or first in {"u", "join", "web", "help", "faq"}):
            return False
        return bool(re.fullmatch(r"/(?:u/|join/)?[A-Za-z0-9_-]+", path))
    if channel == "Telegram":
        if first == "s":
            return len(segments) == 2 and _telegram_profile(segments[1])
        if first == "joinchat":
            return len(segments) == 2 and bool(re.fullmatch(r"[A-Za-z0-9_-]+", segments[1]))
        if re.fullmatch(r"/\+[A-Za-z0-9_-]+", path):
            return True
        return _telegram_profile(segments[0]) and (
            len(segments) == 1 or (len(segments) == 2 and bool(re.fullmatch(r"[0-9]+", segments[1])))
        )
    if channel == "WhatsApp":
        if host == "wa.me":
            return bool(re.fullmatch(r"/[1-9][0-9]{6,14}|/message/[A-Za-z0-9_-]+", path))
        if host == "chat.whatsapp.com":
            return bool(re.fullmatch(r"/[A-Za-z0-9_-]+", path))
        if path == "/send":
            params = _app_query(parsed.query)
            return bool(params and _PHONE.fullmatch(params.get("phone", "")))
        return bool(re.fullmatch(r"/channel/[A-Za-z0-9_-]+", path))
    if channel == "Viber":
        if host == "invite.viber.com":
            params = _app_query(parsed.query)
            return path == "" and bool(params and re.fullmatch(r"[A-Za-z0-9_+/=-]+", params.get("g2", "")))
        return host == "chats.viber.com" and bool(_HANDLE.fullmatch(path.lstrip("/"))) and len(segments) == 1
    if channel == "VK":
        if first == "im":
            params = _app_query(parsed.query)
            return bool(host != "vk.me" and path == "/im" and params and re.fullmatch(r"-?[1-9][0-9]*", params.get("sel", "")))
        if first in _MAP_PROFILES or first in _VK_SERVICE_PATHS or _VK_CONTENT.fullmatch(first):
            return False
        if first.endswith((".php", ".html", ".js", ".css", ".png", ".jpg", ".svg", ".ico")):
            return False
        return len(segments) == 1 and bool(_HANDLE.fullmatch(segments[0]))
    return False


def _normalize_contact(url: str) -> tuple[str, str] | None:
    parsed = _parts(url)
    if parsed is None:
        return None
    host = parsed.hostname.lower()
    if parsed.scheme in {"http", "https"}:
        channel = CONTACT_HOSTS.get(host)
        if parsed.port is not None and parsed.port != {"http": 80, "https": 443}[parsed.scheme]:
            return None
        normalized = normalize_web_url(url)
        return (channel, normalized) if channel and normalized and _has_contact_target(parsed, channel) else None
    if parsed.port is not None:
        return None
    # Verified on https://max.ru/business_bot: max://max.ru/business_bot.
    # No official evidence for a maxapp:// scheme; do not guess one.
    if parsed.scheme == "max":
        if host == "max.ru" and _has_contact_target(parsed, "Max"):
            return "Max", urlunsplit(("max", host, parsed.path, parsed.query, parsed.fragment))
        return None
    if parsed.fragment:
        return None
    params = _app_query(parsed.query)
    if params is None:
        return None
    if parsed.scheme == "viber":
        if host == "chat" and parsed.path in {"", "/"}:
            phone = params.get("number", "")
            if not _PHONE.fullmatch(phone) or not params.keys() <= {"number", "text"}:
                return None
            suffix = "&" + urlencode({"text": params["text"]}, quote_via=quote) if "text" in params else ""
            return "Viber", f"viber://chat?number=+{phone.lstrip('+')}{suffix}"
        key = "uri" if parsed.path == "/info" else "chatURI"
        if host == "pa" and parsed.path in {"", "/", "/info"}:
            if not _HANDLE.fullmatch(params.get(key, "")) or not params.keys() <= {key, "context", "text"}:
                return None
            path = "/info" if key == "uri" else ""
            ordered = {key: params[key], **{k: params[k] for k in ("context", "text") if k in params}}
            return "Viber", f"viber://pa{path}?{urlencode(ordered, quote_via=quote)}"
    elif parsed.scheme == "tg" and parsed.path in {"", "/"}:
        if host == "resolve" and _telegram_profile(params.get("domain", "")):
            if params.keys() <= {"domain", "start", "startgroup", "post", "thread", "comment", "profile"}:
                return "Telegram", f"tg://resolve?{urlencode(params, quote_via=quote)}"
        if host == "join" and re.fullmatch(r"[A-Za-z0-9_-]+", params.get("invite", "")) and params.keys() == {"invite"}:
            return "Telegram", f"tg://join?{urlencode(params, quote_via=quote)}"
    elif parsed.scheme == "whatsapp" and host == "send" and parsed.path in {"", "/"}:
        if _PHONE.fullmatch(params.get("phone", "")) and params.keys() <= {"phone", "text"}:
            return "WhatsApp", f"whatsapp://send?{urlencode(params, quote_via=quote)}"
    return None


def normalize_contact_url(url: str) -> str | None:
    """Return a validated contact URL, or None; never infer accounts or fetch URLs."""
    contact = _normalize_contact(url)
    return contact[1] if contact else None


def contact_channel(url: str) -> str | None:
    """Return Telegram, Viber, WhatsApp, Max, VK, or None for a rejected URL."""
    contact = _normalize_contact(url)
    return contact[0] if contact else None


def extract_entity_contact_links(entity: dict) -> list[str]:
    """Read explicit targets from one already matched business, never nested people or ads."""
    found: list[str] = []
    for key in ("url", "sameAs", "contactPoint"):
        value = entity.get(key)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, dict):
                item = item.get("url") or (item.get("@id") if key == "sameAs" else None)
            if isinstance(item, str):
                target = normalize_contact_url(item)
                if target and target not in found:
                    found.append(target)
    return found


def extract_contact_links(soup: BeautifulSoup, base_url: str = "") -> list[str]:
    """Extract explicit link targets in document order, without duplicates."""
    base_url = normalize_web_url(base_url) or ""
    found: list[str] = []
    for anchor in soup.select('a[href], area[href], a[data-href], button[data-href], [role="link"][data-href]'):
        href = _url_text(anchor.get("href", anchor.get("data-href", "")))
        # Validate before urljoin, which otherwise silently strips controls.
        if not href or href.startswith(("#", "?")):
            continue
        candidate = normalize_contact_url(href)
        try:
            if candidate is None and base_url and not urlsplit(href).scheme:
                candidate = normalize_contact_url(urljoin(base_url, href))
        except ValueError:
            continue
        if candidate and candidate not in found:
            found.append(candidate)
    return found
