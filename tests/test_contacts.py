import json
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

from lead_hunter.agents import EnrichmentAgent, RuskubanSourceAgent, TwoGisSourceAgent
from lead_hunter.browser_source import BrowserSearchResult, MapsBrowserAgent
from lead_hunter.config import AppConfig
from lead_hunter.contacts import (
    contact_channel, extract_contact_links, extract_entity_contact_links, normalize_contact_url, normalize_web_url,
)
from lead_hunter.db import LeadStore
from lead_hunter.demos import _lead_contacts
from lead_hunter.lead_rules import is_own_website, verify_website
from lead_hunter.models import Lead, SearchParams
from lead_hunter.web import _lead_row, _social_links
from lead_hunter.website_analyzer import WebsiteAnalyzer


def soup_with_links(*urls):
    soup = BeautifulSoup("", "html.parser")
    for url in urls:
        soup.append(soup.new_tag("a", href=url))
    return soup


class ContactURLTests(unittest.TestCase):
    def test_map_operator_accounts_never_become_company_contacts(self):
        for url in (
            "https://t.me/mapsyandex", "https://telegram.me/MapsYandex/?ref=map",
            "https://t.me/s/twogis", "https://t.me/TWOGIS/1078", "tg://resolve?domain=mapsyandex",
            "tg://resolve?domain=Business2GIS", "https://t.me/yandex_maps",
            "https://vk.com/yandex.maps", "https://m.vk.ru/2GIS/", "https://vk.me/twogis",
            "https://max.ru/yandexmaps", "max://max.ru/2gis",
            "https://2gis.ru/firm/123", "https://yandex.ru/maps/org/123?url=https://t.me/company",
        ):
            with self.subTest(url=url):
                self.assertIsNone(normalize_contact_url(url))
                self.assertIsNone(contact_channel(url))

    def test_service_actions_and_content_are_not_profiles(self):
        for url in (
            "https://vk.com/share.php?url=https://company.example", "https://vk.ru/away.php?to=example",
            "https://vk.com/al_profile.php", "https://vk.com/wall-123_456", "https://vk.com/photo123_456",
            "https://vk.com/video-123_456", "https://vk.com/app123", "https://vk.com/search",
            "https://vk.com/im?sel=0", "https://vk.me/im", "https://vk.com/logo.png",
            "https://t.me/s", "https://t.me/joinchat", "https://t.me/share?url=x",
            "https://t.me/s/share", "tg://resolve?domain=share", "https://t.me/msg_url?url=x",
            "https://max.ru/U", "https://max.ru/Join/", "https://max.ru/web", "https://max.ru/redirect?url=x",
        ):
            with self.subTest(url=url):
                self.assertIsNone(normalize_contact_url(url))

    def test_direct_profiles_are_preserved_without_substring_blocking(self):
        for url, channel in (
            ("https://vk.me/company.shop", "VK"), ("https://www.vk.me/club123", "VK"),
            ("https://vk.com/yandex.maps.shop", "VK"), ("https://t.me/twogis_shop?start=mapsyandex", "Telegram"),
            ("https://max.ru/id1234567890_bot?start=2gis", "Max"), ("https://max.ru/u/twogis", "Max"),
            ("https://t.me/joinchat/twogis", "Telegram"), ("https://chat.whatsapp.com/twogis", "WhatsApp"),
        ):
            with self.subTest(url=url):
                self.assertEqual(normalize_contact_url(url), url)
                self.assertEqual(contact_channel(url), channel)
                self.assertFalse(is_own_website(url))

    def test_http_contact_targets_and_exact_labels(self):
        examples = {
            "Telegram": ["https://t.me/company", "http://telegram.me/company", "https://t.me/+Invite_1",
                         "https://t.me/joinchat/Invite_1", "https://t.me/s/company", "https://t.me/company/12",
                         "https://t.me/business", "https://t.me/support"],
            "WhatsApp": ["https://wa.me/79001234567", "https://wa.me/message/BUSINESS_CODE",
                         "https://api.whatsapp.com/send?phone=79001234567&text=Hello%20there",
                         "https://web.whatsapp.com/send?phone=79001234567",
                         "https://chat.whatsapp.com/Invite_1", "https://www.whatsapp.com/channel/Channel_1"],
            "Viber": ["https://invite.viber.com/?g2=AQAbc%2Bdef%2Fghi%3D&lang=en", "https://chats.viber.com/company_bot"],
            "Max": ["https://max.ru/u/Profile_hash-1", "https://max.ru/join/Invite_hash-1",
                    "https://max.ru/business_bot?startapp=promo_1", "https://web.max.ru/company",
                    "https://www.max.ru/company", "https://max.ru/business", "https://max.ru/support"],
            "VK": ["https://vk.com/company", "https://m.vk.com/club123", "https://vk.ru/public123",
                   "https://vk.com/im?sel=-123"],
        }
        for channel, urls in examples.items():
            for url in urls:
                with self.subTest(url=url):
                    self.assertEqual(contact_channel(url), channel)
                    self.assertEqual(normalize_contact_url(url), url)

    def test_valid_application_schemes(self):
        examples = {
            "viber://chat?number=+79001234567": "Viber",
            "viber://pa?chatURI=company_bot&context=site&text=Hello%20there": "Viber",
            "viber://pa/info?uri=company_bot": "Viber",
            "tg://resolve?domain=company&start=site": "Telegram",
            "tg://join?invite=Invite_1": "Telegram",
            "whatsapp://send?phone=79001234567&text=Hello%20there": "WhatsApp",
            "max://max.ru/u/Profile_hash-1": "Max",
            "max://max.ru/join/Invite_hash-1": "Max",
            "max://max.ru/business_bot?startapp=promo_1": "Max",
        }
        for url, channel in examples.items():
            with self.subTest(url=url):
                self.assertEqual(contact_channel(url), channel)
                self.assertEqual(normalize_contact_url(url), url)

    def test_platform_home_and_static_pages_are_not_company_contacts(self):
        for host in ("max.ru", "t.me", "telegram.me", "whatsapp.com", "wa.me", "viber.com", "vk.com"):
            for path in ("", "/", "/download", "/downloads", "/static/app.exe", "/assets/logo.png", "/privacy"):
                with self.subTest(host=host, path=path):
                    self.assertIsNone(contact_channel(f"https://{host}{path}"))
        for url in ("https://max.ru/u/", "https://max.ru/join/", "https://t.me/share/url?url=https://example.org",
                    "https://wa.me/?text=Hello", "https://api.whatsapp.com/send?text=Hello",
                    "https://invite.viber.com/", "https://invite.viber.com/?g2=", "https://viber.com/company",
                    "https://max.ru/:share?text=Hello", "max://max.ru/downloads"):
            with self.subTest(url=url):
                self.assertIsNone(normalize_contact_url(url))

    def test_lookalike_domains_are_never_channels(self):
        for host in ("t.me", "telegram.me", "wa.me", "api.whatsapp.com", "viber.com", "max.ru", "vk.com"):
            for bad in (f"{host}.evil.example", f"evil{host}", f"evil.example/{host}", f"evil.example?site={host}", f"fake.{host}"):
                with self.subTest(host=bad):
                    self.assertIsNone(contact_channel(f"https://{bad}/company"))
                    self.assertIsNone(normalize_contact_url(f"https://{bad}/company"))
        self.assertIsNone(contact_channel("https://m\u0430x.ru/company"))

    def test_unsafe_schemes_credentials_and_malformed_urls(self):
        urls = (None, 123, "", " ", "max.ru/company", "//max.ru/company", "javascript:alert(1)",
                "data:text/html,https://max.ru/company", "file://max.ru/company", "ftp://max.ru/company",
                "javascript://max.ru/company", "https://user:password@max.ru/company",
                "https://evil.example@max.ru/company", "https://max.ru@evil.example/company",
                "https://@max.ru/company", "https://max.ru:bad/company", "https://max.ru:99999/company",
                "https://max.ru:444/company", "https://max.ru:/company", "https://[max.ru/company",
                "https://max.ru./company", "https://max.ru\\@evil.example/company",
                "https://max.ru/%5ccompany", "https://max.ru/%zzcompany", "https://max.ru/company\"onclick=bad",
                "maxapp://max.ru/company", "max://evil.example/company", "max://user@max.ru/company",
                "max://max.ru:443/company", "max://max.ru/", "viber://chat:443?number=+79001234567")
        for url in urls:
            with self.subTest(url=url):
                self.assertIsNone(contact_channel(url))
                self.assertIsNone(normalize_contact_url(url))

    def test_controls_and_internal_whitespace_are_rejected_before_parsing(self):
        for control in ("\n", "\r", "\t", "\0", "\x1f", "\x7f", "\u200b", "\u202e", "\u00a0"):
            for url in (f"{control}https://max.ru/company", f"https://ma{control}x.ru/company", f"https://max.ru/comp{control}any"):
                with self.subTest(url=repr(url)):
                    self.assertIsNone(normalize_contact_url(url))
        for url in ("https://max.ru/comp any", "https://max.ru/%0acompany", "https://max.ru/%00company",
                    "viber://pa?chatURI=shop&text=Hello%0d%0athere"):
            self.assertIsNone(normalize_contact_url(url))

    def test_normalization_is_idempotent_and_preserves_payloads(self):
        examples = {
            "  HTTPS://MAX.RU:443/u/Profile_hash-1?ref=One#Two  ": "https://max.ru/u/Profile_hash-1?ref=One#Two",
            "viber://chat?number=%2B79001234567": "viber://chat?number=+79001234567",
            "viber://pa?text=Hello+there&chatURI=company_bot": "viber://pa?chatURI=company_bot&text=Hello%20there",
        }
        for raw, expected in examples.items():
            self.assertEqual(normalize_contact_url(raw), expected)
            self.assertEqual(normalize_contact_url(expected), expected)

    def test_viber_required_parameters_and_targets_are_validated(self):
        for url in ("viber://chat", "viber://chat?number=", "viber://chat?number=abc",
                    "viber://chat?number=+123", "viber://chat?number=+0000000", "viber://chat?number=+79001234567x",
                    "viber://chat?number=+79001234567&number=+79007654321",
                    "viber://chat?number=+79001234567&url=https://evil.example",
                    "viber://pa?chatURI=", "viber://pa?chatURI=javascript%3Aalert(1)",
                    "viber://pa?chatURI=https%3A%2F%2Fevil.example", "viber://pa?chatURI=shop&chatURI=other",
                    "viber://pa?chatURI=shop&redirect=https://evil.example", "viber://pa?uri=shop",
                    "viber://pa/info?chatURI=shop", "viber://chat/evil?number=+79001234567"):
            with self.subTest(url=url):
                self.assertIsNone(normalize_contact_url(url))

    def test_other_application_parameters_are_validated(self):
        for url in ("tg://resolve?domain=", "tg://resolve?domain=https%3A%2F%2Fevil.example",
                    "tg://resolve?domain=evil.example", "tg://resolve?domain=not-a-username",
                    "tg://resolve?domain=shop&domain=other", "tg://resolve?domain=shop&url=https://evil.example",
                    "tg://join?invite=", "whatsapp://send?phone=abc", "whatsapp://send?text=Hello",
                    "whatsapp://send?phone=79001234567&phone=79007654321"):
            with self.subTest(url=url):
                self.assertIsNone(normalize_contact_url(url))

    def test_web_validation_preserves_real_website_ports(self):
        self.assertEqual(normalize_web_url("https://company.example:8443/contact"), "https://company.example:8443/contact")
        self.assertTrue(is_own_website("https://company.example:8443/contact"))
        for url in ("javascript://company.example/contact", "https://user@company.example", "https://[invalid", None):
            self.assertIsNone(normalize_web_url(url))
            self.assertFalse(is_own_website(url))

    def test_no_platform_is_an_own_website_even_if_target_is_missing(self):
        for url in ("https://max.ru", "https://max.ru/company", "max://max.ru/company",
                    "https://web.max.ru/company", "https://wa.me/79001234567", "https://viber.com/download",
                    "viber://chat?number=+79001234567", "https://t.me/company", "https://vk.com/company"):
            with self.subTest(url=url):
                self.assertFalse(is_own_website(url))
        verification = verify_website(company_name="Company", website="https://max.ru/company", title="Company",
                                      page_text="Company", phone=None, email=None, address=None)
        self.assertEqual(verification.status, "WEBSITE_UNCERTAIN")
        self.assertEqual(verification.confidence, 0)


class ContactExtractionTests(unittest.TestCase):
    def test_structured_targets_are_limited_to_the_selected_entity(self):
        entity = {
            "url": "https://company.example",
            "sameAs": [{"@id": "https://vk.me/company"}, "https://vk.me/company",
                       {"url": "https://max.ru/u/Profile-1"}, "https://vk.com/share.php", None],
            "contactPoint": [{"url": "max://max.ru/company"}, {"url": "https://t.me/twogis"}],
            "employee": {"sameAs": "https://vk.com/person"},
            "description": "https://max.ru/unrelated",
        }
        self.assertEqual(extract_entity_contact_links(entity), [
            "https://vk.me/company", "https://max.ru/u/Profile-1", "max://max.ru/company",
        ])
        self.assertEqual(extract_entity_contact_links({"sameAs": "https://vk.ru/company"}), ["https://vk.ru/company"])
        self.assertEqual(extract_entity_contact_links({"sameAs": 123, "contactPoint": None}), [])

    def test_explicit_buttons_but_not_scripts_text_or_analytics(self):
        soup = BeautifulSoup("""
            <button data-href="//vk.me/company">VK</button>
            <a data-href="https://max.ru/u/hash">MAX</a>
            <a href="https://company.example" data-href="https://vk.com/other">Website</a>
            <div data-url="https://vk.com/advert">VK</div>
            <script>var ad = "https://max.ru/advert";</script>
            <p>vk.com/other</p>
        """, "html.parser")
        self.assertEqual(extract_contact_links(soup, "https://company.example"), [
            "https://vk.me/company", "https://max.ru/u/hash",
        ])

    def test_map_to_site_to_api_and_demo_with_limited_page_budget(self):
        entity = {"@type": "LocalBusiness", "name": "Company", "url": "https://company.example",
                  "sameAs": ["https://vk.ru/club123", "https://t.me/mapsyandex"],
                  "address": {"addressLocality": "Abinsk", "streetAddress": "Abinsk, Main 1"}}
        card = Mock(url="https://yandex.ru/maps/org/company/123")
        card.content.return_value = (
            '<h1>Company</h1><script type="application/ld+json">' + json.dumps(entity) + '</script>'
            '<a href="https://vk.com/yandex.maps">VK</a><a href="https://t.me/twogis">Telegram</a>'
        )
        site = Mock()
        site.title.return_value = "Company"

        def navigate(url, **kwargs):
            site.url = url
            return Mock(status=200)

        site.goto.side_effect = navigate
        graph = {"@graph": [
            {"@type": "Person", "name": "Company", "sameAs": "https://vk.com/person"},
            {"@type": "Organization", "name": "Partner", "sameAs": "https://max.ru/partner"},
            {"@type": "Organization", "name": "Company", "url": "https://other.example", "sameAs": "https://vk.com/other"},
            {"@type": "Organization", "name": "Company", "url": entity["url"],
             "sameAs": ["https://vk.ru/club123", "https://max.ru/u/Profile-1"]},
        ]}
        # Corroborate the map address before accepting additional site contacts.
        home = '<h1>Company</h1><p>Abinsk, Main 1</p>' + ''.join(f'<a href="/product/{i}">Product</a>' for i in range(15))
        home += '<a href="/contacts">Contacts</a>'
        contacts = ('<script type="application/ld+json">{invalid}</script>'
                    '<script type="application/ld+json">' + json.dumps(graph) + '</script>'
                    '<a href="https://vk.me/company">VK</a><a href="https://vk.com/share.php">Share</a>')
        site.content.side_effect = lambda: contacts if site.url.endswith("/contacts") else home
        context = Mock()
        context.new_page.return_value = site
        agent = MapsBrowserAgent(AppConfig(website={"max_pages": 2}))
        with patch.object(WebsiteAnalyzer, "_mobile_check", return_value=True):
            lead = agent._lead_from_card(card, SearchParams(niche="repair", city="Abinsk"), "yandex",
                                         context, BrowserSearchResult(), lambda _: None)
        self.assertEqual(site.goto.call_count, 2)
        self.assertEqual(site.url, "https://company.example/contacts")
        self.assertEqual(_social_links(lead.social_links), [
            {"label": "VK", "url": "https://vk.ru/club123"},
            {"label": "VK", "url": "https://vk.me/company"},
            {"label": "Max", "url": "https://max.ru/u/Profile-1"},
        ])
        demo = _lead_contacts(lead.model_dump())
        self.assertEqual(demo["vk"], "https://vk.ru/club123")
        self.assertEqual(demo["max"], "https://max.ru/u/Profile-1")
        self.assertIsNone(demo["telegram"])

    def test_saved_channel_filter_and_api_agree_without_rewriting_old_data(self):
        stale = "https://t.me/mapsyandex, https://vk.com/yandex.maps, https://vk.com/share.php?url=x"
        with closing(LeadStore(Path(":memory:"))) as store:
            store.upsert(Lead(company_name="Company", city="Abinsk", source="browser:2gis",
                              social_links=stale, external_profiles="https://t.me/twogis, https://max.ru/u/Profile"))
            row, = store.browser_leads(filters={"channel": "Max"})
            self.assertEqual(_lead_row(row)["social_links"], [{"label": "Max", "url": "https://max.ru/u/Profile"}])
            for channel in ("VK", "Telegram"):
                self.assertEqual(store.browser_leads(filters={"channel": channel}), [])
            self.assertEqual(store.all()[0]["social_links"], stale)

    def test_old_records_hide_map_and_share_links_in_api_and_demo(self):
        stale = "https://t.me/mapsyandex, https://vk.com/yandex.maps, https://vk.com/share.php?url=x"
        profiles = "https://2gis.ru/firm/123, https://t.me/twogis, https://t.me/company, https://vk.me/company"
        self.assertEqual(_social_links(stale + ", " + profiles), [
            {"label": "Telegram", "url": "https://t.me/company"},
            {"label": "VK", "url": "https://vk.me/company"},
        ])
        contacts = _lead_contacts({"social_links": stale, "external_profiles": profiles})
        self.assertEqual(contacts["telegram"], "https://t.me/company")
        self.assertEqual(contacts["vk"], "https://vk.me/company")

    def test_anchor_extraction_deduplicates_and_keeps_app_links(self):
        soup = soup_with_links(" HTTPS://MAX.RU/company ", "https://max.ru/company",
                               "viber://chat?number=%2B79001234567", "viber://chat?number=+79001234567",
                               "max://max.ru/company", "tg://resolve?domain=company", "//t.me/company",
                               "https://max.ru.evil.example/company", "javascript:alert(1)")
        self.assertEqual(extract_contact_links(soup, "https://company.example"), [
            "https://max.ru/company", "viber://chat?number=+79001234567", "max://max.ru/company",
            "tg://resolve?domain=company", "https://t.me/company",
        ])

    def test_malformed_anchors_do_not_abort_extraction_or_become_relative_links(self):
        soup = soup_with_links("https://[broken", "\0https://max.ru/company", "https://ma\nx.ru/company",
                               "", "#fragment", "?ref=1", "tel:+79001234567", "mailto:hello@example.org",
                               "https://max.ru/company")
        self.assertEqual(extract_contact_links(soup, "https://max.ru/company"), ["https://max.ru/company"])
        self.assertEqual(extract_contact_links(soup_with_links("/u/Profile_hash-1"), "https://max.ru"),
                         ["https://max.ru/u/Profile_hash-1"])
        self.assertEqual(extract_contact_links(soup_with_links("/company"), "https://ma\nx.ru"), [])

    def test_phone_and_messenger_text_do_not_create_accounts(self):
        soup = BeautifulSoup('<p>Max Telegram WhatsApp Viber +7 900 123-45-67</p><a href="tel:+79001234567">Call</a>', "html.parser")
        self.assertEqual(extract_contact_links(soup), [])

    def test_map_card_json_and_anchors_preserve_website_and_social_storage(self):
        agent = MapsBrowserAgent(AppConfig())
        soup = soup_with_links("https://max.ru/company", "viber://pa?chatURI=company_bot", "https://t.me/company")
        entity = {"url": "https://company.example", "sameAs": [" HTTPS://MAX.RU/company ", "max://max.ru/company"]}
        website, social, profiles, unresolved = agent._links(soup, "2gis", "https://2gis.ru/firm/1", None, BrowserSearchResult(), entity)
        self.assertEqual(website, "https://company.example")
        self.assertEqual(social, "https://max.ru/company, max://max.ru/company, viber://pa?chatURI=company_bot, https://t.me/company")
        self.assertEqual(profiles, "")
        self.assertFalse(unresolved)

    def test_public_max_wrappers_are_resolved_without_an_api(self):
        agent = MapsBrowserAgent(AppConfig())
        for source, wrapper in (("2gis", "https://link.2gis.ru/contact"), ("yandex", "https://yandex.ru/maps/contact")):
            for target in ("https://max.ru/u/Profile_hash-1", "max://max.ru/company"):
                for label in ("Max", "MAX", "\u041c\u0430\u043a\u0441"):
                    with self.subTest(source=source, target=target, label=label):
                        soup = soup_with_links(wrapper)
                        soup.a["aria-label"] = label
                        page = Mock(url=target)
                        page.goto.return_value = Mock(status=200)
                        context = Mock()
                        context.new_page.return_value = page
                        website, social, _, unresolved = agent._links(soup, source, "https://2gis.ru/firm/1", context, BrowserSearchResult())
                        self.assertIsNone(website)
                        self.assertEqual(social, target)
                        self.assertFalse(unresolved)
                        page.goto.assert_called_once_with(wrapper, wait_until="commit", timeout=4000)
                        page.close.assert_called_once()

    def test_social_labels_cannot_promote_unrecognized_target_to_official_site(self):
        agent = MapsBrowserAgent(AppConfig())
        soup = BeautifulSoup('<a title="Max" href="https://link.2gis.ru/contact">Max</a>', "html.parser")
        with patch.object(agent, "_resolve_website", return_value="https://max.ru.evil.example/company"):
            self.assertEqual(agent._links(soup, "2gis", "https://2gis.ru/firm/1", None, BrowserSearchResult()), (None, "", "", False))

    def test_lookalike_directory_hosts_are_not_followed_as_contact_wrappers(self):
        agent = MapsBrowserAgent(AppConfig())
        soup = BeautifulSoup('<a title="Max" href="https://link.2gis.ru.evil.example/contact">Max</a>', "html.parser")
        context = Mock()
        self.assertEqual(agent._links(soup, "2gis", "https://2gis.ru/firm/1", context, BrowserSearchResult()), (None, "", "", False))
        context.new_page.assert_not_called()

    def test_unsafe_redirect_destinations_are_rejected(self):
        agent = MapsBrowserAgent(AppConfig())
        for target in ("javascript://max.ru/company", "https://user@max.ru/company", "https://ma\nx.ru/company"):
            with self.subTest(target=target):
                page = Mock(url=target)
                page.goto.return_value = Mock(status=200)
                context = Mock()
                context.new_page.return_value = page
                self.assertIsNone(agent._resolve_website(context, "https://link.2gis.ru/contact", BrowserSearchResult()))
                page.close.assert_called_once()

    def test_max_only_map_card_is_a_contactable_no_website_lead(self):
        entity = {"@type": "LocalBusiness", "name": "Company", "sameAs": ["https://max.ru/company"],
                  "address": {"addressLocality": "Abinsk", "streetAddress": "Abinsk, Main 1"}}
        html = '<h1>Company</h1><script type="application/ld+json">' + json.dumps(entity) + '</script><a href="https://max.ru/company">Max</a>'
        page = Mock(url="https://2gis.ru/firm/1")
        page.content.return_value = html
        agent = MapsBrowserAgent(AppConfig())
        with patch("lead_hunter.browser_source.WebsiteAnalyzer.analyze") as analyze:
            lead = agent._lead_from_card(page, SearchParams(niche="repair", city="Abinsk"), "2gis", None, BrowserSearchResult(), lambda _: None)
        self.assertIsNotNone(lead)
        self.assertIsNone(lead.website)
        self.assertEqual(lead.social_links, "https://max.ru/company")
        self.assertEqual(lead.website_status, "NO_WEBSITE")
        self.assertEqual(lead.lead_score, 75)
        analyze.assert_not_called()

    def test_browser_site_analyzer_extracts_actual_links_only(self):
        html = '<!doctype html><h1>Company</h1><p>Max +7 900 123-45-67</p>' + str(soup_with_links(
            "https://max.ru/u/Profile_hash-1", "max://max.ru/company", "viber://chat?number=+79001234567",
            "https://max.ru/u/Profile_hash-1", "https://max.ru.evil.example/company", "https://max.ru/download", "https://[broken"))
        page = Mock(url="https://company.example")
        page.content.return_value = html
        page.title.return_value = "Company"
        page.goto.return_value = Mock(status=200)
        context = Mock()
        context.new_page.return_value = page
        analyzer = WebsiteAnalyzer(AppConfig(website={"max_pages": 1}))
        with patch.object(analyzer, "_mobile_check", return_value=True):
            analysis = analyzer.analyze(context, {"company_name": "Company", "website": page.url})
        self.assertEqual(analysis["discovered_social_links"],
                         "https://max.ru/u/Profile_hash-1, max://max.ru/company, viber://chat?number=+79001234567")
        page.close.assert_called_once()
        page.content.return_value = '<h1>Company</h1><p>Max Telegram WhatsApp Viber +7 900 123-45-67</p>'
        with patch.object(analyzer, "_mobile_check", return_value=True):
            self.assertIsNone(analyzer.analyze(context, {"website": page.url})["discovered_social_links"])

    def test_legacy_site_scan_uses_same_safety_rules(self):
        agent = EnrichmentAgent(AppConfig())
        links = {"https://max.ru/company", "viber://pa?chatURI=company_bot", "https://max.ru.evil.example/company"}
        with patch.object(agent, "_fetch", return_value=(str(soup_with_links(*links)), "https://company.example")):
            self.assertEqual(set(agent._scan_site("https://company.example")["social_links"].split(", ")),
                             {"https://max.ru/company", "viber://pa?chatURI=company_bot"})
        self.assertIsNotNone(agent._candidate_reject_reason("https://max.ru/company", "company"))
        self.assertIsNotNone(agent._candidate_reject_reason("https://max.ru", "max"))
        self.assertIsNotNone(agent._candidate_reject_reason(" HTTPS://MAX.RU ", "max"))
        self.assertTrue(agent._is_external_profile("https://max.ru/company"))
        self.assertFalse(agent._is_external_profile("https://max.ru.evil.example/company"))

    def test_structured_contacts_do_not_save_max_as_a_website(self):
        item = {"contact_groups": [{"contacts": [
            {"type": "website", "value": "https://max.ru/company"},
            {"type": "viber", "value": "viber://chat?number=+79001234567"},
            {"type": "phone", "value": "+79001234567"},
            {"type": "email", "value": "hello@company.example"},
            {"type": "max", "value": "javascript:alert(1)"},
            {"type": "website", "value": "https://company.example"},
        ]}], "links": [{"url": "https://max.ru/company"}, {"href": "https://vk.com/company"}]}
        agent = object.__new__(TwoGisSourceAgent)
        phone, website, email, social = agent._contacts(item)
        self.assertEqual(phone, "+79001234567")
        self.assertEqual(website, "https://company.example")
        self.assertEqual(email, "hello@company.example")
        self.assertEqual(social, "https://max.ru/company, viber://chat?number=+79001234567, https://vk.com/company")

    def test_catalog_website_field_cannot_be_a_max_profile(self):
        agent = RuskubanSourceAgent(AppConfig())
        soup = BeautifulSoup('<dl class="firm_data"><dt>\u0421\u0430\u0439\u0442</dt><dd>https://max.ru/company</dd></dl>', "html.parser")
        self.assertIsNone(agent._extract_website(soup))

    def test_existing_other_social_profiles_are_retained_but_unsafe_urls_are_not(self):
        agent = object.__new__(TwoGisSourceAgent)
        item = {"contact_groups": [{"contacts": [{"type": "social", "value": "https://instagram.com/company"}]}],
                "links": [{"href": "https://ok.ru/company"}, {"url": "https://instagram.com.evil.example/company"},
                          {"url": "javascript:alert(1)"}, {"url": "https://max.ru/downloads"}]}
        self.assertEqual(agent._contacts(item)[3], "https://instagram.com/company, https://ok.ru/company")


if __name__ == "__main__":
    unittest.main()
