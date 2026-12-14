import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from lead_hunter.db import LeadStore
from lead_hunter.lead_rules import canonical_card_url
from lead_hunter.models import Lead


def card(number):
    return f"https://2gis.ru/firm/{number}"


class BrowserPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="browser-persistence-test-")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "isolated.db"
        self.store = LeadStore(self.path)
        self.addCleanup(lambda: self.store.close())

    def reopen(self):
        self.store.close()
        self.store = LeadStore(self.path)

    def test_legacy_migration_preserves_rows_and_backfills_index_keys_once(self):
        self.store.close()
        self.path.unlink()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE leads (
                    id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
                    company_name TEXT NOT NULL, website TEXT, phone TEXT, email TEXT,
                    city TEXT NOT NULL, source TEXT NOT NULL, source_url TEXT,
                    description TEXT, score INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
                );
                CREATE TABLE browser_card_reviews (
                    url TEXT NOT NULL, scope_key TEXT NOT NULL, reviewed_at TEXT NOT NULL,
                    PRIMARY KEY(url, scope_key)
                );
            """)
            aliases = [
                "https://2gis.ru/old-region/firm/1/tab/reviews?old=1",
                "https://2gis.ru/another-region/firm/1/tab/info?old=2",
            ]
            conn.executemany("INSERT INTO browser_card_reviews VALUES (?, 'policy', 'old')",
                             [(url,) for url in aliases])
            legacy_lead = "https://yandex.kz/maps/region/org/old_name/2/reviews?old=1"
            conn.execute(
                "INSERT INTO leads (fingerprint, company_name, city, source, source_url, created_at) "
                "VALUES ('legacy', 'Original name', 'Original city', 'browser:yandex', ?, 'old')",
                (legacy_lead,),
            )
        self.store = LeadStore(self.path)
        self.assertTrue(self.store.browser_card_seen(card(1), "policy"))
        self.assertFalse(self.store.browser_card_seen(card(1), "other"))
        self.assertTrue(self.store.browser_card_seen("https://yandex.ru/maps/org/new_name/2", "any"))
        self.assertTrue(self.store.is_duplicate(Lead(
            company_name="Renamed", city="New city", source="browser:yandex",
            source_url="https://yandex.ru/maps/org/2",
        )))
        self.assertEqual([row[0] for row in self.store.conn.execute(
            "SELECT url FROM browser_card_reviews ORDER BY url")], sorted(aliases))
        self.assertEqual(self.store.conn.execute("SELECT source_url FROM leads").fetchone()[0], legacy_lead)
        self.store.close()
        with patch("lead_hunter.db.canonical_card_url", side_effect=AssertionError("repeated backfill")):
            self.store = LeadStore(self.path)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM browser_card_reviews").fetchone()[0], 2)

    def test_legacy_writes_are_backfilled_on_reopen_and_api_updates_maintain_keys(self):
        self.store.conn.execute("INSERT INTO browser_card_reviews (url, scope_key, reviewed_at) VALUES (?, ?, ?)",
                                ("https://2gis.ru/region/firm/3/tab/info", "policy", "old"))
        self.store.conn.commit()
        self.reopen()
        self.assertTrue(self.store.browser_card_seen(card(3), "policy"))
        self.store.upsert(Lead(company_name="Company", city="City", source="browser:2gis", source_url=card(4)))
        self.store.update_lead(1, {"source_url": "https://2gis.ru/region/firm/5"})
        self.assertFalse(self.store.browser_card_seen(card(4)))
        self.assertTrue(self.store.browser_card_seen(card(5)))
        self.assertEqual(self.store.conn.execute("SELECT canonical_url FROM leads").fetchone()[0], card(5))
        self.store.update_lead(1, {"source_url": None})
        self.assertFalse(self.store.browser_card_seen(card(5)))
        self.assertIsNone(self.store.conn.execute("SELECT canonical_url FROM leads").fetchone()[0])

    def test_raw_sqlite_readers_and_writers_need_no_registered_function(self):
        self.store.upsert(Lead(company_name="Existing", city="City", source="browser:2gis", source_url=card(1)))
        self.store.record_browser_reviews([card(1)], "policy")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(len(conn.execute("SELECT * FROM leads").fetchall()), 1)
            self.assertEqual(len(conn.execute("SELECT * FROM browser_card_reviews").fetchall()), 1)
            for table in ("leads", "browser_card_reviews"):
                column = next(row for row in conn.execute(f"PRAGMA table_xinfo({table})")
                              if row[1] == "canonical_url")
                self.assertEqual(column[2], "TEXT")
                self.assertEqual(column[6], 0)
            schema = " ".join(row[0] or "" for row in conn.execute("SELECT sql FROM sqlite_master"))
            self.assertNotIn("browser_canonical_url", schema)
            self.assertNotIn("GENERATED ALWAYS", schema)
            conn.execute(
                "INSERT INTO leads (fingerprint, company_name, city, source, source_url, created_at) "
                "VALUES ('raw', 'Raw writer', 'City', 'browser:2gis', ?, 'old')",
                ("https://2gis.ru/old-region/firm/2/tab/info",),
            )
            conn.execute(
                "INSERT INTO browser_card_reviews (url, scope_key, reviewed_at) VALUES (?, 'policy', 'old')",
                ("https://2gis.ru/old-region/firm/3/tab/info",),
            )
            conn.execute("UPDATE leads SET phone = 'updated by raw writer' WHERE fingerprint = 'raw'")
            self.assertIsNone(conn.execute("SELECT canonical_url FROM leads WHERE fingerprint = 'raw'").fetchone()[0])
        self.store.close()
        with patch("lead_hunter.db.canonical_card_url", wraps=canonical_card_url) as canonicalize:
            self.store = LeadStore(self.path)
            self.assertEqual(canonicalize.call_count, 2)
        self.assertTrue(self.store.browser_card_seen(card(2), "any"))
        self.assertTrue(self.store.browser_card_seen(card(3), "policy"))
        self.store.close()
        with patch("lead_hunter.db.canonical_card_url", side_effect=AssertionError("repeated backfill")):
            self.store = LeadStore(self.path)

    def test_already_open_sqlite_connection_can_write_after_migration(self):
        path = Path(self.directory.name) / "legacy-open.db"
        with closing(sqlite3.connect(path)) as old, old:
            old.execute("""
                CREATE TABLE browser_card_reviews (
                    url TEXT NOT NULL, scope_key TEXT NOT NULL, reviewed_at TEXT NOT NULL,
                    PRIMARY KEY(url, scope_key)
                )
            """)
            old.execute("SELECT * FROM browser_card_reviews").fetchall()
            old.commit()
            with closing(LeadStore(path)) as migrated:
                old.execute(
                    "INSERT INTO browser_card_reviews (url, scope_key, reviewed_at) VALUES (?, 'scope', 'old')",
                    ("https://2gis.ru/old-region/firm/7",),
                )
                old.commit()
                self.assertEqual(old.execute("SELECT * FROM browser_card_reviews").fetchone()[0],
                                 "https://2gis.ru/old-region/firm/7")
                self.assertTrue(migrated.browser_card_seen(card(7), "scope"))

    def test_lookup_repairs_only_new_external_null_keys_without_reopening(self):
        self.store.record_browser_reviews([card(number) for number in range(100, 300)], "scope")
        lead_alias = "https://2gis.ru/old-region/firm/501/tab/info"
        review_alias = "https://yandex.kz/maps/org/old_name/502/reviews?old=1"
        with closing(sqlite3.connect(self.path)) as external, external:
            external.execute(
                "INSERT INTO leads (fingerprint, company_name, city, source, source_url, created_at) "
                "VALUES ('late', 'Old writer', 'City', 'browser:2gis', ?, 'old')", (lead_alias,),
            )
            external.execute(
                "INSERT INTO browser_card_reviews (url, scope_key, reviewed_at) VALUES (?, 'scope', 'old')",
                (review_alias,),
            )
        with patch("lead_hunter.db.canonical_card_url", wraps=canonical_card_url) as canonicalize:
            self.assertTrue(self.store.browser_card_seen(card(501), "any"))
            self.assertEqual(canonicalize.call_count, 3)
            self.assertEqual({call.args[0] for call in canonicalize.call_args_list},
                             {card(501), lead_alias, review_alias})
            canonicalize.reset_mock()
            self.assertTrue(self.store.browser_card_seen("https://yandex.ru/maps/org/502", "scope"))
            self.assertFalse(self.store.browser_card_seen("https://yandex.ru/maps/org/502", "other"))
            self.assertEqual(canonicalize.call_count, 2)
        self.assertFalse(self.store.conn.in_transaction)
        with closing(sqlite3.connect(self.path)) as external, external:
            self.assertEqual(external.execute(
                "SELECT canonical_url FROM leads WHERE fingerprint = 'late'"
            ).fetchone()[0], card(501))
            external.execute("UPDATE leads SET phone = 'still writable' WHERE fingerprint = 'late'")

    def test_duplicate_lookup_repairs_external_null_lead_keys(self):
        alias = "https://2gis.ru/old-region/firm/503/tab/info"
        with closing(sqlite3.connect(self.path)) as external, external:
            external.execute(
                "INSERT INTO leads (fingerprint, company_name, city, source, source_url, created_at) "
                "VALUES ('late', 'Old writer', 'City', 'browser:2gis', ?, 'old')", (alias,),
            )
        with patch("lead_hunter.db.canonical_card_url", wraps=canonical_card_url) as canonicalize:
            self.assertTrue(self.store.is_duplicate(Lead(
                company_name="Renamed", city="Another city", source="browser:2gis", source_url=card(503),
            )))
            self.assertEqual(canonicalize.call_count, 2)
        self.assertFalse(self.store.conn.in_transaction)
        self.assertFalse(self.store.upsert(Lead(
            company_name="Renamed", city="Another city", source="browser:2gis", source_url=card(503),
        )))

    def test_lookup_backfill_preserves_uncommitted_caller_transaction(self):
        self.store.conn.execute(
            "INSERT INTO browser_card_reviews (url, scope_key, reviewed_at) VALUES (?, 'scope', 'old')",
            ("https://2gis.ru/old-region/firm/504",),
        )
        self.assertTrue(self.store.conn.in_transaction)
        self.assertTrue(self.store.browser_card_seen(card(504), "scope"))
        self.assertTrue(self.store.conn.in_transaction)
        with closing(sqlite3.connect(self.path)) as external:
            self.assertEqual(external.execute("SELECT COUNT(*) FROM browser_card_reviews").fetchone()[0], 0)
        self.store.conn.rollback()
        self.assertFalse(self.store.browser_card_seen(card(504), "scope"))

    def test_enqueue_ignores_external_review_written_after_initialization(self):
        with closing(sqlite3.connect(self.path)) as external, external:
            external.execute(
                "INSERT INTO browser_card_reviews (url, scope_key, reviewed_at) VALUES (?, 'scope', 'old')",
                ("https://2gis.ru/old-region/firm/505",),
            )
        self.assertEqual(self.store.enqueue_browser_cards([card(505)], "scope", "2gis"), 0)
        self.assertEqual(self.store.enqueue_browser_cards([card(505)], "other", "2gis"), 1)

    def test_record_reviews_repairs_existing_null_key(self):
        self.store.conn.execute(
            "INSERT INTO browser_card_reviews (url, scope_key, reviewed_at) VALUES (?, 'scope', 'old')",
            (card(8),),
        )
        self.store.conn.commit()
        self.store.record_browser_reviews([card(8)], "scope")
        self.assertEqual(self.store.conn.execute(
            "SELECT canonical_url FROM browser_card_reviews WHERE url = ?", (card(8),)
        ).fetchone()[0], card(8))
        self.assertTrue(self.store.browser_card_seen(card(8), "scope"))

    def test_canonical_lookups_use_indexes_without_per_row_canonicalization(self):
        self.store.record_browser_reviews([card(1)], "policy")
        self.store.upsert(Lead(company_name="Existing", city="City", source="browser:2gis", source_url=card(2)))
        def forbidden(url):
            raise AssertionError("canonical SQL function evaluated during indexed lookup")
        self.store.conn.create_function("browser_canonical_url", 1, forbidden, deterministic=True)
        statements = []
        self.store.conn.set_trace_callback(statements.append)
        self.assertTrue(self.store.browser_card_seen(card(1), "policy"))
        self.assertTrue(self.store.browser_card_seen(card(2), "other"))
        self.assertFalse(self.store.browser_card_seen(card(3), "policy"))
        for number, expected in ((2, True), (3, False)):
            self.assertEqual(self.store.is_duplicate(Lead(
                company_name="Probe", city="City", source="browser:2gis", source_url=card(number),
                phone="unique", website="https://unique.example", address="Unique address",
            )), expected)
        self.store.conn.set_trace_callback(None)
        for statement in statements:
            if statement.lstrip().upper().startswith("SELECT"):
                plan = [row[3] for row in self.store.conn.execute("EXPLAIN QUERY PLAN " + statement)]
                scans = [detail for detail in plan if "SCAN " in detail]
                self.assertTrue(all(
                    "USING INDEX idx_browser_leads_missing_canonical" in detail
                    or "USING INDEX idx_browser_reviews_missing_canonical" in detail
                    for detail in scans
                ), plan)
                self.assertTrue(any("INDEX" in detail for detail in plan), plan)

    def test_phone_website_name_address_semantics_are_unchanged(self):
        self.store.upsert(Lead(company_name="Stored Name", city="City", source="directory",
                              phone="ABC123", website="https://example.test", address="Main Street"))
        for values, expected in (
            ({"phone": " abc123 "}, True),
            ({"website": "https://example.test"}, True),
            ({"company_name": " stored name ", "address": " MAIN STREET "}, True),
            ({"company_name": "Stored Name", "address": "Other street"}, False),
            ({"company_name": "Stored Name"}, False),
            ({"phone": "ABC-123"}, False),
            ({"website": "https://example.test/else"}, False),
        ):
            with self.subTest(values=values):
                fields = {"company_name": "Unrelated", "city": "Elsewhere", "source": "directory", **values}
                self.assertEqual(self.store.is_duplicate(Lead(**fields)), expected)
        self.store.update_lead(1, {"phone": " NEW ", "website": "https://new.test/"})
        self.assertFalse(self.store.is_duplicate(Lead(city="City", source="directory", phone="new")))
        self.assertFalse(self.store.is_duplicate(Lead(city="City", source="directory", phone="ABC123")))
        self.assertTrue(self.store.is_duplicate(Lead(city="City", source="directory", website="https://new.test")))

    def test_nonbrowser_urls_do_not_create_canonical_duplicates(self):
        self.store.upsert(Lead(company_name="Directory", city="City", source="directory", source_url=card(1)))
        self.assertFalse(self.store.browser_card_seen(card(1), "scope"))
        self.assertFalse(self.store.is_duplicate(Lead(
            company_name="Browser", city="City", source="browser:2gis", source_url=card(1))))

    def test_queue_is_canonical_unique_scoped_and_durable(self):
        alias = "https://2gis.ru/region/firm/1/tab/reviews?old=1"
        self.assertEqual(self.store.enqueue_browser_cards([alias, card(1), card(2)], "a", "2gis", "builders"), 2)
        self.assertEqual(self.store.enqueue_browser_cards([card(1)], "a", "2gis", "later"), 0)
        self.assertEqual(self.store.enqueue_browser_cards([card(1)], "b", "2gis"), 1)
        self.store.enqueue_browser_cards(["https://yandex.ru/maps/org/3"], "a", "yandex")
        self.reopen()
        self.assertEqual(self.store.pending_browser_cards("a", "2gis"), [card(1), card(2)])
        self.assertEqual(self.store.pending_browser_cards("b", "2gis"), [card(1)])
        self.assertEqual(self.store.pending_browser_cards("a", "2gis", limit=1), [card(1)])
        self.assertEqual(self.store.pending_browser_cards("a", "2gis", limit=0), [])
        self.assertEqual(self.store.conn.execute(
            "SELECT query FROM browser_card_queue WHERE url = ? AND scope_key = 'a'", (card(1),)
        ).fetchone()[0], "builders")

    def test_pending_excludes_over_200_stale_saved_identities_before_limit(self):
        stale = [card(number) for number in range(1000, 1205)]
        later = card(2000)
        self.store.enqueue_browser_cards([*stale, later], "waiting-policy", "2gis")
        self.store.enqueue_browser_cards(stale, "saving-policy", "2gis")
        # Simulate an old connection saving the same identities under another
        # policy after they were queued, leaving ordinary canonical keys NULL.
        with closing(sqlite3.connect(self.path)) as external, external:
            external.executemany(
                "INSERT INTO leads (fingerprint, company_name, city, source, source_url, created_at) "
                "VALUES (?, ?, 'City', 'browser:2gis', ?, 'old')",
                [(f"saved-{number}", f"Saved {number}",
                  f"https://2gis.ru/region/firm/{number}/tab/info")
                 for number in range(1000, 1205)],
            )
        self.store.record_browser_reviews(stale, "saving-policy")
        self.assertEqual(self.store.pending_browser_cards("waiting-policy", "2gis"), [later])
        self.assertEqual(self.store.pending_browser_cards("waiting-policy", "2gis", limit=1), [later])
        self.assertEqual(self.store.conn.execute(
            "SELECT COUNT(*) FROM browser_card_queue "
            "WHERE scope_key = 'waiting-policy' AND status = 'pending'"
        ).fetchone()[0], 206)

    def test_pending_excludes_scoped_legacy_reviews_but_not_other_policy(self):
        stale = [card(number) for number in range(3000, 3205)]
        other_policy_only = card(4000)
        later = card(4001)
        self.store.enqueue_browser_cards([*stale, other_policy_only, later], "waiting-policy", "2gis")
        with closing(sqlite3.connect(self.path)) as external, external:
            external.executemany(
                "INSERT INTO browser_card_reviews (url, scope_key, reviewed_at) VALUES (?, ?, 'old')",
                [(f"https://2gis.ru/region/firm/{number}/tab/reviews", "waiting-policy")
                 for number in range(3000, 3205)]
                + [("https://2gis.ru/region/firm/4000/tab/reviews", "other-policy")],
            )
        self.assertEqual(self.store.pending_browser_cards("waiting-policy", "2gis"),
                         [other_policy_only, later])
        self.assertEqual(self.store.pending_browser_cards("waiting-policy", "2gis", limit=1),
                         [other_policy_only])
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0], 0)

    def test_attempt_cooldown_increments_and_survives_reopen(self):
        self.store.enqueue_browser_cards([card(1), card(2)], "a", "2gis")
        self.assertTrue(self.store.browser_card_retry_due(card(1), "a"))
        self.assertTrue(self.store.browser_card_retry_due(card(999), "a"))
        self.store.mark_browser_attempt("https://2gis.ru/region/firm/1/tab/info", "a")
        self.store.mark_browser_attempt(card(1), "a")
        self.reopen()
        row = self.store.conn.execute("SELECT * FROM browser_card_queue WHERE url = ?", (card(1),)).fetchone()
        self.assertEqual(row["attempts"], 2)
        self.assertIsNotNone(row["last_attempt_at"])
        self.assertFalse(self.store.browser_card_retry_due(card(1), "a"))
        self.assertEqual(self.store.pending_browser_cards("a", "2gis"), [card(2)])
        self.assertTrue(self.store.browser_card_retry_due(card(1), "a", retry_after_seconds=0))
        self.store.conn.execute("UPDATE browser_card_queue SET last_attempt_at = ? WHERE url = ?",
                                ((datetime.now() - timedelta(seconds=61)).isoformat(), card(1)))
        self.store.conn.commit()
        self.assertTrue(self.store.browser_card_retry_due(card(1), "a"))
        self.assertEqual(self.store.pending_browser_cards("a", "2gis"), [card(1), card(2)])

    def test_completed_reviews_mark_only_matching_scope_done_without_requeue(self):
        for scope in ("a", "b"):
            self.store.enqueue_browser_cards([card(1)], scope, "2gis")
        self.store.record_browser_reviews(iter(["https://2gis.ru/region/firm/1/tab/info"]), "a")
        self.reopen()
        self.assertEqual(self.store.pending_browser_cards("a", "2gis"), [])
        self.assertEqual(self.store.pending_browser_cards("b", "2gis"), [card(1)])
        self.assertFalse(self.store.browser_card_retry_due(card(1), "a", 0))
        self.assertEqual(self.store.enqueue_browser_cards([card(1)], "a", "2gis"), 0)
        self.store.mark_browser_attempt(card(1), "a")
        self.assertEqual(self.store.conn.execute(
            "SELECT attempts FROM browser_card_queue WHERE scope_key = 'a'").fetchone()[0], 0)

    def test_enqueue_ignores_reviewed_or_saved_cards_and_empty_inputs(self):
        self.store.record_browser_reviews([card(1)], "a")
        self.store.upsert(Lead(city="City", source="browser:2gis", source_url=card(2)))
        self.assertEqual(self.store.enqueue_browser_cards([card(1), card(2), ""], "a", "2gis"), 0)
        self.assertEqual(self.store.enqueue_browser_cards([card(1)], "b", "2gis"), 1)
        self.assertEqual(self.store.enqueue_browser_cards([], "b", "2gis"), 0)
        self.store.mark_browser_attempt(card(999), "a")
        self.assertTrue(self.store.browser_card_retry_due(card(999), "a"))

    def test_review_and_queue_completion_are_atomic(self):
        self.store.enqueue_browser_cards([card(1)], "a", "2gis")
        self.store.conn.execute("""
            CREATE TEMP TRIGGER fail_queue BEFORE UPDATE ON browser_card_queue
            BEGIN SELECT RAISE(ABORT, 'test failure'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.record_browser_reviews([card(1)], "a")
        self.assertFalse(self.store.browser_card_seen(card(1), "a"))
        self.assertEqual(self.store.pending_browser_cards("a", "2gis"), [card(1)])

    def test_discovery_default_preserves_eager_advance_and_wrap(self):
        catalog = [" first ", "second", "first", "", "third"]
        self.assertEqual(self.store.next_discovery_queries("2gis", " City ", catalog, 2), ["first", "second"])
        self.reopen()
        self.assertEqual(self.store.next_discovery_queries("2gis", "city", catalog, 2), ["third", "first"])
        self.assertEqual(self.store.next_discovery_queries("2gis", "city", catalog, 1), ["second"])
        self.assertEqual(self.store.next_discovery_queries("yandex", "city", catalog, 1), ["first"])
        self.assertEqual(self.store.next_discovery_queries("2gis", "elsewhere", catalog, 1), ["first"])

    def test_discovery_peek_ack_only_current_and_is_idempotent(self):
        catalog = ["one", "two", "three"]
        for _ in range(2):
            self.assertEqual(self.store.next_discovery_queries("2gis", "City", catalog, 2, advance=False), ["one", "two"])
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM browser_search_state").fetchone()[0], 0)
        self.assertFalse(self.store.advance_discovery_query("2gis", "City", catalog, "two"))
        self.assertTrue(self.store.advance_discovery_query("2gis", "City", catalog, "one"))
        self.assertFalse(self.store.advance_discovery_query("2gis", "City", catalog, "one"))
        self.reopen()
        self.assertEqual(self.store.next_discovery_queries("2gis", "city", catalog, 2, advance=False), ["two", "three"])
        self.assertTrue(self.store.advance_discovery_query("2gis", "City", catalog, "two"))
        self.assertTrue(self.store.advance_discovery_query("2gis", "City", catalog, "three"))
        self.assertEqual(self.store.next_discovery_queries("2gis", "city", catalog, 1, advance=False), ["one"])

    def test_discovery_empty_catalog_keeps_legacy_fallback(self):
        self.assertEqual(len(self.store.next_discovery_queries("2gis", "city", [], 1)), 1)
        self.assertFalse(self.store.advance_discovery_query("2gis", "city", [], "anything"))

    def test_run_history_upserts_roundtrips_and_orders(self):
        self.store.save_browser_run("a", "2gis", {"cards": 2, "nested": {"ok": True}, "errors": []})
        self.store.save_browser_run("b", "yandex", {"cards": 3})
        self.store.save_browser_run("a", "2gis", {"cards": 4})
        self.reopen()
        rows = self.store.browser_run_stats()
        self.assertEqual([row["run_id"] for row in rows], ["a", "b"])
        self.assertEqual(rows[0]["stats"], {"cards": 4})
        self.assertEqual(rows[1]["source"], "yandex")
        self.assertTrue(rows[0]["updated_at"])
        self.assertEqual(len(self.store.browser_run_stats(1)), 1)
        self.assertEqual(self.store.browser_run_stats(0), [])
        self.assertEqual(json.loads(self.store.conn.execute(
            "SELECT stats_json FROM browser_search_runs WHERE run_id = 'a'").fetchone()[0]), {"cards": 4})

    def test_run_history_invalid_json_does_not_overwrite_last_good_stats(self):
        self.store.save_browser_run("a", "2gis", {"ok": True})
        with self.assertRaises(ValueError):
            self.store.save_browser_run("a", "2gis", {"value": float("nan")})
        self.assertEqual(self.store.browser_run_stats()[0]["stats"], {"ok": True})

    def test_checkpoints_are_scoped_upserted_and_durable(self):
        self.assertIsNone(self.store.browser_checkpoint("a", "2gis", "builders"))
        self.store.save_browser_checkpoint("a", "2gis", "builders", "https://2gis.ru/city/search/builders", 123.5, "budget")
        self.store.save_browser_checkpoint("b", "2gis", "builders", "https://2gis.ru/other/search/builders", 20, "stalled")
        self.store.save_browser_checkpoint("a", "yandex", "builders", "https://yandex.ru/maps/?text=builders", 30, "limit")
        self.store.save_browser_checkpoint("a", "2gis", "roofers", "https://2gis.ru/city/search/roofers", 40, "cancel")
        self.store.save_browser_checkpoint("a", "2gis", "builders", "https://2gis.ru/city/search/builders?page=2", 456.75, "end")
        self.reopen()
        saved = self.store.browser_checkpoint("a", "2gis", "builders")
        self.assertEqual(saved["scroll_top"], 456.75)
        self.assertEqual(saved["outcome"], "end")
        self.assertEqual(saved["url"], "https://2gis.ru/city/search/builders?page=2")
        self.assertTrue(saved["updated_at"])
        self.assertEqual(self.store.browser_checkpoint("b", "2gis", "builders")["scroll_top"], 20)
        self.assertEqual(self.store.browser_checkpoint("a", "yandex", "builders")["scroll_top"], 30)
        self.assertEqual(self.store.browser_checkpoint("a", "2gis", "roofers")["scroll_top"], 40)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM browser_search_checkpoints").fetchone()[0], 4)


if __name__ == "__main__":
    unittest.main()
