import base64
import copy
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from PIL import Image

from lead_hunter.demo_http import handle_demo_request
from lead_hunter.demos import (
    DemoDocument, DemoError, DemoStore, build_demo_bundle,
    _accent_foreground, get_publication_bundle, parse_import, render_demo, validate_contact,
)


class FakeHandler:
    def __init__(self, store):
        self.demo_store = store
        self.headers = {}
        self.wfile = io.BytesIO()
        self.response_headers = {}
        self.status = None
        self.body = None

    def _json(self, body, status=200):
        self.body, self.status = body, status

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass


def photo(mode="RGB", image_format="PNG"):
    image = Image.new(mode, (32, 24), (48, 155, 116, 255) if mode == "RGBA" else (48, 155, 116))
    output = io.BytesIO()
    image.save(output, format=image_format)
    return base64.b64encode(output.getvalue()).decode("ascii")


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="lead-hunter-demo-test-")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "isolated.db"
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TABLE leads(id INTEGER PRIMARY KEY,company_name TEXT,city TEXT,address TEXT,category TEXT,phone TEXT,email TEXT,website TEXT,social_links TEXT,is_relevant INTEGER)")
            conn.execute("INSERT INTO leads VALUES(1,?,?,?,?,?,?,?,?,1)", (
                "Test Company", "Test City", "Test Street", "Services", "+7 (999) 123-45-67",
                "contact@example.com", "https://example.com", "https://t.me/test_company, viber://chat?number=%2B79991234567, https://max.ru/u/test-company",
            ))
            conn.execute("INSERT INTO leads(id,company_name,city,is_relevant) VALUES(2,'Other Company','Other City',0)")
        self.store = DemoStore(self.path)
        self.demo = self.store.create(1, "business")

    def test_migration_repeated_and_leads_unchanged(self):
        with closing(sqlite3.connect(self.path)) as conn:
            before = conn.execute("SELECT * FROM leads ORDER BY id").fetchall()
        for _ in range(3):
            DemoStore(self.path)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(before, conn.execute("SELECT * FROM leads ORDER BY id").fetchall())
        self.assertEqual(self.demo["document"], self.store.get(self.demo["id"])["document"])

    def test_schema_and_prompt_example_are_valid_and_specific(self):
        for style in ("beauty", "construction", "business"):
            demo = self.store.create(1, style)
            result = self.store.prompt(demo["id"])
            self.assertEqual(DemoDocument.model_validate(result["example"]).style, style)
            self.assertIn("$defs", result["schema"])
            self.assertIn("Test Company", result["prompt"])
            self.assertIn("ПРИМЕР", result["prompt"])
            self.assertEqual([], demo["document"]["services"])
            self.assertEqual([], demo["document"]["advantages"])

    def test_initial_public_description_is_in_document_and_prompt_with_length_limit(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("ALTER TABLE leads ADD COLUMN description TEXT")
        for description in ("Public service description", None, "a" * 4000):
            with self.subTest(description_length=len(description or "")):
                with closing(sqlite3.connect(self.path)) as conn, conn:
                    conn.execute("UPDATE leads SET description=? WHERE id=1", (description,))
                demo = self.store.create(1)
                expected = (description or "")[:3000]
                self.assertEqual(expected, demo["document"]["company"]["description"])
                prompt = self.store.prompt(demo["id"])
                self.assertEqual(expected, prompt["example"]["company"]["description"])
                if expected:
                    self.assertIn(expected, prompt["prompt"])

    def test_legacy_company_field_validation_reports_fields_without_saving_bad_draft(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE leads SET city=? WHERE id=1", ("x" * 241,))
        with self.assertRaises(DemoError) as error:
            self.store.create(1)
        self.assertEqual(422, error.exception.status)
        self.assertEqual("company.city", error.exception.errors[0]["field"])
        self.assertEqual(1, len(self.store.list()))

    def test_fenced_import_then_invalid_preserves_raw_and_last_good_after_restart(self):
        document = copy.deepcopy(self.demo["document"])
        document["hero"]["title"] = "Updated Company"
        raw = "```json\n" + json.dumps(document) + "\n```"
        good = self.store.import_text(self.demo["id"], raw)
        self.assertEqual([], good["errors"])
        document["schema_version"] = 999
        invalid = json.dumps(document)
        bad = self.store.import_text(self.demo["id"], invalid)
        self.assertTrue(any(e["field"] == "schema_version" for e in bad["errors"]))
        self.assertEqual(good["document"], bad["document"])
        restarted = DemoStore(self.path).get(self.demo["id"])
        self.assertEqual(invalid, restarted["raw_import"])
        self.assertEqual(good["document"], restarted["document"])
        self.assertEqual(good["revision"], restarted["revision"])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(2, conn.execute("SELECT count(*) FROM demo_imports").fetchone()[0])

    def test_bad_json_empty_arrays_unknown_fields_and_unsafe_asset_have_field_errors(self):
        for text in ("not JSON", "[]", '{"schema_version":1,"schema_version":2}', '{"x":NaN}'):
            demo = self.store.import_text(self.demo["id"], text)
            self.assertTrue(demo["errors"], text)
            self.assertEqual(self.demo["document"], demo["document"])
        document = copy.deepcopy(self.demo["document"])
        document["script"] = "alert(1)"
        demo = self.store.import_text(self.demo["id"], json.dumps(document))
        self.assertTrue(any(e["field"] == "script" for e in demo["errors"]))
        del document["script"]
        document["hero"]["image"] = "../leads.db"
        self.assertTrue(self.store.import_text(self.demo["id"], json.dumps(document))["errors"])
        document = copy.deepcopy(self.demo["document"])
        document["schema_version"] = True
        self.assertTrue(self.store.import_text(self.demo["id"], json.dumps(document))["errors"])

    def test_import_and_ordinary_save_never_overwrite_verified_or_manually_edited_contacts(self):
        document = copy.deepcopy(self.demo["document"])
        document["contacts"] = {"phone": "+12025550199", "telegram": "https://t.me/invented_name"}
        document["company"]["address"] = "Invented address"
        imported = self.store.import_text(self.demo["id"], json.dumps(document))
        self.assertEqual([], imported["errors"])
        self.assertEqual(self.demo["document"]["contacts"], imported["document"]["contacts"])
        self.assertEqual("Test Street", imported["document"]["company"]["address"])
        saved = self.store.update(self.demo["id"], document)
        self.assertEqual(self.demo["document"]["contacts"], saved["document"]["contacts"])
        manual = self.store.update(self.demo["id"], manual_contacts={"phone": "+12025550100"})
        reimported = self.store.import_text(self.demo["id"], json.dumps(document))
        self.assertEqual("+12025550100", reimported["document"]["contacts"]["phone"])
        self.assertEqual(self.demo["verified_contacts"], manual["verified_contacts"])
        with self.assertRaises(DemoError):
            self.store.update(self.demo["id"], manual_contacts={"website": "javascript:alert(1)"})

    def test_invalid_contacts_and_deceptive_hosts_rejected(self):
        for channel, value in (
            ("website", "javascript:alert(1)"), ("website", "https://example.com/%0aevil"),
            ("telegram", "https://t.me.evil.com/company"), ("telegram", "https://evil.com/t.me/company"),
            ("max", "https://notmax.ru/u/person"), ("viber", "viber://evil?number=123"),
            ("whatsapp", "https://wa.me@evil.com/123"), ("email", "x@example.com\nBCC:evil@example.com"),
        ):
            with self.subTest(channel=channel, value=value), self.assertRaises(ValueError):
                validate_contact(channel, value)
        self.assertEqual("viber://chat?number=+79991234567", self.demo["document"]["contacts"]["viber"])
        self.assertEqual("https://max.ru/u/test-company", self.demo["document"]["contacts"]["max"])
        absent = self.store.create(2)
        self.assertTrue(all(v is None for v in absent["document"]["contacts"].values()))

    def test_email_localpart_is_data_not_mailto_headers(self):
        for address in ("sales?bcc=other@example.com", "sales#team@example.com", "sales+tag&subject=test@example.com"):
            with self.subTest(address=address):
                demo = self.store.update(self.demo["id"], manual_contacts={"email": address})
                self.assertEqual(address, demo["document"]["contacts"]["email"])
                soup = BeautifulSoup(self.store.build_bundle(demo["id"])["index.html"], "html.parser")
                link = soup.select_one('a[href^="mailto:"]')
                parsed = urlsplit(link["href"])
                self.assertEqual("", parsed.query)
                self.assertEqual("", parsed.fragment)
                self.assertEqual(address, unquote(parsed.path))
                self.assertEqual(address, link.strong.get_text())

    def test_source_phone_list_selects_one_valid_number_without_concatenation(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE leads SET phone=? WHERE id=1", ("not a phone, +78610000001, +78610000002",))
        demo = self.store.create(1)
        self.assertEqual("+78610000001", demo["document"]["contacts"]["phone"])
        soup = BeautifulSoup(self.store.build_bundle(demo["id"])["index.html"], "html.parser")
        self.assertEqual("tel:+78610000001", soup.select_one('a[href^="tel:"]')["href"])
        with self.assertRaises(DemoError):
            self.store.update(demo["id"], manual_contacts={"phone": "+78610000001, +78610000002"})

    def test_source_email_list_selects_one_valid_saved_address(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE leads SET email=? WHERE id=1", ("invalid, sales?bcc=other@example.com; backup@example.com",))
        demo = self.store.create(1)
        self.assertEqual("sales?bcc=other@example.com", demo["document"]["contacts"]["email"])
        soup = BeautifulSoup(self.store.build_bundle(demo["id"])["index.html"], "html.parser")
        href = soup.select_one('a[href^="mailto:"]')["href"]
        self.assertEqual("", urlsplit(href).query)
        self.assertEqual("sales?bcc=other@example.com", unquote(urlsplit(href).path))
        with self.assertRaises(DemoError):
            self.store.update(demo["id"], manual_contacts={"email": "one@example.com, two@example.com"})

    def test_app_contacts_and_external_profiles_use_shared_channel_validation(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("ALTER TABLE leads ADD COLUMN external_profiles TEXT")
            conn.execute("UPDATE leads SET social_links=?, external_profiles=? WHERE id=1", (
                "max://max.ru/u/Profile_hash-1, whatsapp://send?phone=79991234567",
                json.dumps([{"url": "tg://resolve?domain=test_company"}, {"url": "viber://pa?chatURI=test-company"}]),
            ))
        demo = self.store.create(1)
        contacts = demo["document"]["contacts"]
        self.assertEqual("max://max.ru/u/Profile_hash-1", contacts["max"])
        self.assertEqual("whatsapp://send?phone=79991234567", contacts["whatsapp"])
        self.assertEqual("tg://resolve?domain=test_company", contacts["telegram"])
        self.assertEqual("viber://pa?chatURI=test-company", contacts["viber"])
        with self.assertRaises(ValueError):
            validate_contact("max", "https://max.me/u/invented")

    def test_revision_conflicts_do_not_overwrite_another_save(self):
        saved = self.store.update(self.demo["id"], notes="Local note", revision=self.demo["revision"])
        with self.assertRaises(DemoError) as error:
            self.store.update(self.demo["id"], notes="Lost update", revision=self.demo["revision"])
        self.assertEqual(409, error.exception.status)
        with self.assertRaises(DemoError):
            self.store.import_text(self.demo["id"], "invalid", revision=self.demo["revision"])
        self.assertEqual(saved["notes"], self.store.get(self.demo["id"])["notes"])

    def test_escaped_html_and_no_imported_markup_execution(self):
        document = copy.deepcopy(self.demo["document"])
        document["company"]["name"] = '<img src=x onerror="alert(1)">'
        document["hero"]["title"] = '<script>alert("XSS")</script>'
        document["services"] = [{"title": "{{danger}}", "description": "<iframe src='https://evil.com'>", "price": None}]
        page, css = render_demo(document)
        self.assertNotIn("<script", page)
        self.assertNotIn("<iframe", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("{{danger}}", page)
        self.assertNotIn("https://evil.com", css)
        self.assertIn("Демонстрационная версия", page)
        self.assertNotIn("<form", page)

    def test_accent_foreground_uses_higher_contrast_black_or_white(self):
        for accent, expected in (("#c2ef38", "#000000"), ("#ffffff", "#000000"), ("#000000", "#ffffff"), ("#087f73", "#ffffff"), ("#ff0000", "#000000"), ("#777777", "#000000"), ("#757575", "#ffffff"), ("#0000FF", "#ffffff")):
            with self.subTest(accent=accent):
                self.assertEqual(expected, _accent_foreground(accent))

    def test_contact_links_open_outside_preview_but_cta_stays_in_page(self):
        bundle = self.store.build_bundle(self.demo["id"])
        soup = BeautifulSoup(bundle["index.html"], "html.parser")
        links = soup.select("a.contact")
        self.assertTrue(links)
        for link in links:
            with self.subTest(href=link["href"]):
                self.assertEqual("_blank", link["target"])
                self.assertIn("noopener", link["rel"])
                self.assertIn("noreferrer", link["rel"])
        cta = soup.select_one("a.cta")
        self.assertEqual("#contacts", cta["href"])
        self.assertIsNone(cta.get("target"))

    def test_assets_decode_real_type_strip_metadata_and_scope_paths(self):
        uploaded = self.store.upload_asset(self.demo["id"], "photo.png", photo("RGBA"))
        asset = uploaded["assets"][0]
        self.assertEqual("image/png", asset["mime"])
        content, _ = self.store.asset_bytes(self.demo["id"], asset["path"])
        with Image.open(io.BytesIO(content)) as image:
            self.assertEqual((32, 24), image.size)
        restarted = DemoStore(self.path).get(self.demo["id"])
        self.assertEqual(uploaded["assets"], restarted["assets"])
        for filename, content in (("../bad.png", photo()), ("bad.svg", base64.b64encode(b'<svg onload="alert(1)"></svg>').decode()), ("fake.png", "not base64"), ("empty.png", "")):
            with self.subTest(filename=filename), self.assertRaises(DemoError):
                self.store.upload_asset(self.demo["id"], filename, content)
        other = self.store.create(2)
        document = copy.deepcopy(other["document"])
        document["hero"]["image"] = asset["path"]
        invalid = self.store.import_text(other["id"], json.dumps(document))
        self.assertEqual("unknown_asset", invalid["errors"][0]["type"])

    def test_too_large_file_resolution_and_corrupt_images_rejected(self):
        with self.assertRaises(DemoError):
            self.store.upload_asset(self.demo["id"], "large.png", "A" * (7 * 1024 * 1024))
        with patch("lead_hunter.demos.MAX_IMAGE_PIXELS", 100):
            with self.assertRaises(DemoError):
                self.store.upload_asset(self.demo["id"], "photo.png", photo())
        truncated = base64.b64encode(base64.b64decode(photo())[:40]).decode()
        with self.assertRaises(DemoError):
            self.store.upload_asset(self.demo["id"], "photo.png", truncated)

    def test_zip_preview_and_publication_are_identical_and_only_selected_assets(self):
        uploaded = self.store.upload_asset(self.demo["id"], "selected.png", photo("RGBA"))
        selected = uploaded["assets"][0]["path"]
        uploaded = self.store.upload_asset(self.demo["id"], "unused.jpg", photo())
        other = self.store.create(2)
        self.store.upload_asset(other["id"], "other.jpg", photo())
        document = copy.deepcopy(uploaded["document"])
        document["hero"]["image"] = selected
        demo = self.store.update(self.demo["id"], document, notes="INTERNAL SECRET")
        bundle = build_demo_bundle(demo, self.store)
        self.assertEqual({"index.html", "style.css", selected}, set(bundle))
        archive = zipfile.ZipFile(io.BytesIO(self.store.export_zip(demo["id"])))
        self.assertEqual(bundle, {name: archive.read(name) for name in archive.namelist()})
        public = get_publication_bundle(demo["id"], database_path=self.path)
        self.assertEqual(str(demo["revision"]), public["version"])
        self.assertEqual(bundle, public["files"])
        self.assertNotIn(b"INTERNAL SECRET", bundle["index.html"])
        self.assertNotIn(b"Other Company", bundle["index.html"])
        for resource in ("", "index.html", "style.css", selected):
            handler = FakeHandler(self.store)
            self.assertTrue(handle_demo_request(handler, "GET", f'/demo/{demo["id"]}/{resource}'))
            self.assertEqual(200, handler.status)
            self.assertEqual(bundle[resource or "index.html"], handler.wfile.getvalue())
            if resource in ("", "index.html"):
                self.assertIn("sandbox", handler.response_headers["Content-Security-Policy"])

    def test_http_contract_and_failure_statuses(self):
        handler = FakeHandler(self.store)
        self.assertFalse(handle_demo_request(handler, "GET", "/api/leads"))
        self.assertFalse(handle_demo_request(handler, "POST", f'/api/demos/{self.demo["id"]}/publish', {}))
        self.assertTrue(handle_demo_request(handler, "GET", "/api/demos"))
        self.assertEqual(1, len(handler.body["demos"]))
        self.assertEqual(3, len(handler.body["styles"]))
        self.assertTrue(handle_demo_request(handler, "POST", "/api/demos", {"lead_id": 2, "style": "beauty"}))
        self.assertEqual(201, handler.status)
        for action in ("", "/prompt"):
            self.assertTrue(handle_demo_request(handler, "GET", f'/api/demos/{self.demo["id"]}{action}'))
            self.assertEqual(200, handler.status)
        self.assertTrue(handle_demo_request(handler, "POST", f'/api/demos/{self.demo["id"]}/import', {"text": "broken"}))
        self.assertEqual(422, handler.status)
        self.assertFalse(handler.body["ok"])
        self.assertEqual(self.demo["document"], handler.body["demo"]["document"])
        self.assertTrue(handle_demo_request(handler, "GET", "/api/demos/" + "0" * 32))
        self.assertEqual(404, handler.status)
        self.assertTrue(handle_demo_request(handler, "POST", "/api/demos", {"lead_id": True}))
        self.assertEqual(400, handler.status)


if __name__ == "__main__":
    unittest.main()
