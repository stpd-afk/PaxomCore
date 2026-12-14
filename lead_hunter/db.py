from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Iterable

from .models import Lead
from .lead_rules import Evidence, LeadFilters, assess, canonical_card_url


# Keep the fast exact match for every source. Add a browser-only expression
# index for equivalent Russian landline/mobile number formatting, never names
# or arbitrary strings that just happen to contain digits.
_PHONE_DIGITS = "replace(replace(replace(replace(replace(phone, '+',''),' ',''),'-',''),'(',''),')','')"


FIELDS = [
    "name",
    "phone",
    "website",
    "email",
    "address",
    "city",
    "category",
    "rating",
    "reviews_count",
    "branch_count",
    "lead_source",
    "source_url",
    "score",
    "is_relevant",
    "legal_status",
    "enrichment_confidence",
    "external_profiles",
    "social_links",
    "reasons",
    "requested_city",
    "detected_city",
    "location_match",
    "website_status",
    "website_confidence",
    "website_score",
    "is_one_page",
    "page_count",
    "https_enabled",
    "mobile_friendly",
    "load_time",
    "js_errors",
    "broken_links",
    "website_problems",
    "lead_score",
    "lead_priority",
    "lead_reasons",
    "outreach_score",
    "outreach_channel",
    "outreach_angle",
    "next_action",
    "outreach_message",
    "outreach_status",
]


def normalize(value: str | None) -> str:
    return (value or "").strip().lower()


def normalize_company_name(value: str | None) -> str:
    text = normalize(value)
    text = re.sub(r"[\"'«».,()]", " ", text)
    stop_phrases = (
        "общество с ограниченной ответственностью",
        "строительная компания",
        "многопрофильная компания",
        "компания",
        "ооо",
        "ип",
        "зао",
        "оао",
        "пао",
        "ао",
    )
    for phrase in stop_phrases:
        text = re.sub(rf"\b{re.escape(phrase)}\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def company_similarity(left: str | None, right: str | None) -> float:
    left_norm = normalize_company_name(left)
    right_norm = normalize_company_name(right)
    if not left_norm or not right_norm:
        return 0.0
    if left_norm == right_norm:
        return 1.0
    ratio = SequenceMatcher(None, left_norm, right_norm).ratio()
    left_words = set(left_norm.split())
    right_words = set(right_norm.split())
    overlap = len(left_words & right_words) / max(len(left_words | right_words), 1)
    return round(max(ratio, overlap), 3)


def lead_fingerprint(lead: Lead) -> str:
    key = "|".join(
        [
            normalize(str(lead.website) if lead.website else ""),
            normalize(lead.email),
            normalize(lead.phone),
            normalize(lead.company_name),
            normalize(lead.city),
        ]
    )
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class LeadStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        try:
            # Batch first-run DDL in a single durable transaction. Existing
            # readers must not acquire a write lock merely to inspect leads.
            if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='leads'").fetchone():
                self.conn.execute("BEGIN IMMEDIATE")
            self.init_schema()
        except Exception:
            self.conn.close()
            raise

    def init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL UNIQUE,
                company_name TEXT NOT NULL,
                website TEXT,
                phone TEXT,
                email TEXT,
                address TEXT,
                city TEXT NOT NULL,
                category TEXT,
                coordinates TEXT,
                rating REAL,
                reviews_count INTEGER,
                branch_count INTEGER,
                schedule TEXT,
                lead_source TEXT,
                merged_from TEXT,
                source TEXT NOT NULL,
                source_url TEXT,
                description TEXT,
                score INTEGER NOT NULL DEFAULT 0,
                lead_type TEXT NOT NULL DEFAULT 'unknown',
                reasons TEXT,
                is_good_fit INTEGER NOT NULL DEFAULT 0,
                is_relevant INTEGER NOT NULL DEFAULT 0,
                size_guess TEXT NOT NULL DEFAULT 'unknown',
                website_complexity_guess TEXT NOT NULL DEFAULT 'unknown',
                requested_city TEXT,
                detected_city TEXT,
                location_match INTEGER,
                website_status TEXT,
                website_confidence REAL,
                website_score INTEGER,
                is_one_page INTEGER,
                page_count INTEGER,
                https_enabled INTEGER,
                mobile_friendly INTEGER,
                responsive INTEGER,
                load_time REAL,
                js_errors INTEGER,
                broken_links INTEGER,
                website_problems TEXT,
                lead_score INTEGER,
                lead_priority TEXT,
                lead_reasons TEXT,
                website_analyzed_at TEXT,
                outreach_score INTEGER NOT NULL DEFAULT 0,
                outreach_channel TEXT,
                outreach_angle TEXT,
                next_action TEXT,
                outreach_message TEXT,
                outreach_status TEXT NOT NULL DEFAULT 'new',
                outreach_prepared_at TEXT,
                social_links TEXT,
                external_profiles TEXT,
                enrichment_sources TEXT,
                enrichment_status TEXT NOT NULL DEFAULT 'new',
                enrichment_confidence INTEGER NOT NULL DEFAULT 0,
                search_queries_used TEXT,
                rejected_candidates TEXT,
                found_candidates TEXT,
                business_size_score INTEGER NOT NULL DEFAULT 0,
                freshness_score INTEGER NOT NULL DEFAULT 0,
                freshness_status TEXT NOT NULL DEFAULT 'unknown',
                owner_access_score INTEGER NOT NULL DEFAULT 0,
                automation_fit_score INTEGER NOT NULL DEFAULT 0,
                final_score INTEGER NOT NULL DEFAULT 0,
                business_opportunity_score INTEGER NOT NULL DEFAULT 0,
                legal_status TEXT NOT NULL DEFAULT 'unknown',
                legal_status_source TEXT,
                legal_status_checked_at TEXT,
                legal_status_reason TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS browser_seen_cards (
                url TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                city TEXT NOT NULL,
                niche TEXT,
                seen_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS browser_search_state (
                state_key TEXT PRIMARY KEY,
                query_cursor INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS browser_card_reviews (
                url TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                reviewed_at TEXT NOT NULL,
                PRIMARY KEY (url, scope_key)
            )
            """
        )
        self._ensure_columns()
        self._ensure_browser_persistence()
        self.conn.commit()

    def _ensure_browser_persistence(self) -> None:
        for table in ("leads", "browser_card_reviews"):
            columns = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            if "canonical_url" not in columns:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN canonical_url TEXT")
        for sql in (
            "CREATE INDEX IF NOT EXISTS idx_browser_reviews_canonical_scope "
            "ON browser_card_reviews(canonical_url, scope_key)",
            "CREATE INDEX IF NOT EXISTS idx_browser_smart_pending "
            "ON leads(smart_category, id) WHERE source LIKE 'browser:%' AND is_relevant = 0",
            "CREATE INDEX IF NOT EXISTS idx_browser_leads_canonical "
            "ON leads(canonical_url) WHERE source LIKE 'browser:%'",
            "CREATE INDEX IF NOT EXISTS idx_browser_reviews_missing_canonical "
            "ON browser_card_reviews(url, scope_key) WHERE canonical_url IS NULL",
            "CREATE INDEX IF NOT EXISTS idx_browser_leads_missing_canonical "
            "ON leads(id) WHERE canonical_url IS NULL AND source_url IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_leads_phone_lower ON leads(lower(phone)) "
            "WHERE phone IS NOT NULL",
            f"CREATE INDEX IF NOT EXISTS idx_browser_digits ON leads({_PHONE_DIGITS}) "
            "WHERE source LIKE 'browser:%' AND phone IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_leads_website_lower ON leads(lower(website)) "
            "WHERE website IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_leads_name_address_lower "
            "ON leads(lower(company_name), lower(COALESCE(address, '')))",
        ):
            self.conn.execute(sql)
        self._backfill_browser_canonical_urls()
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS browser_card_queue (
                url TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                source TEXT NOT NULL,
                query TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt_at TEXT,
                created_at TEXT NOT NULL,
                PRIMARY KEY (url, scope_key)
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_browser_queue_pending "
            "ON browser_card_queue(scope_key, source, status, last_attempt_at)"
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS browser_search_runs (
                run_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                stats_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_browser_runs_updated "
            "ON browser_search_runs(updated_at DESC)"
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS browser_search_checkpoints (
                scope_key TEXT NOT NULL,
                source TEXT NOT NULL,
                query TEXT NOT NULL,
                url TEXT NOT NULL,
                scroll_top REAL NOT NULL,
                outcome TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (scope_key, source, query)
            )
            """
        )

    def _backfill_browser_canonical_urls(self, *, include_reviews: bool = True) -> None:
        tables = [("leads", "source_url", "idx_browser_leads_missing_canonical")]
        if include_reviews:
            tables.append(("browser_card_reviews", "url", "idx_browser_reviews_missing_canonical"))
        # Old writers omit the new key. Restrict repair to the missing-key indexes,
        # so populated history is never walked again, including during lookups.
        for table, url_column, index in tables:
            missing = f"canonical_url IS NULL AND {url_column} IS NOT NULL"
            indexed_table = f"{table} INDEXED BY {index}"
            if not self.conn.execute(
                f"SELECT 1 FROM {indexed_table} WHERE {missing} LIMIT 1"
            ).fetchone():
                continue
            rows = self.conn.execute(
                f"SELECT rowid, {url_column} FROM {indexed_table} WHERE {missing}"
            ).fetchall()
            values = [(self._card_url(row[1]), row[0], row[1]) for row in rows]
            # Release a standalone repair's write lock without committing any
            # transaction the caller already had open.
            self.conn.execute("SAVEPOINT browser_canonical_backfill")
            try:
                self.conn.executemany(
                    f"UPDATE {table} SET canonical_url = ? WHERE rowid = ? "
                    f"AND canonical_url IS NULL AND {url_column} = ?",
                    values,
                )
            except Exception:
                self.conn.execute("ROLLBACK TO browser_canonical_backfill")
                self.conn.execute("RELEASE browser_canonical_backfill")
                raise
            self.conn.execute("RELEASE browser_canonical_backfill")

    def _ensure_columns(self) -> None:
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(leads)")}
        migrations = {
            "address": "ALTER TABLE leads ADD COLUMN address TEXT",
            "category": "ALTER TABLE leads ADD COLUMN category TEXT",
            "coordinates": "ALTER TABLE leads ADD COLUMN coordinates TEXT",
            "rating": "ALTER TABLE leads ADD COLUMN rating REAL",
            "reviews_count": "ALTER TABLE leads ADD COLUMN reviews_count INTEGER",
            "branch_count": "ALTER TABLE leads ADD COLUMN branch_count INTEGER",
            "schedule": "ALTER TABLE leads ADD COLUMN schedule TEXT",
            "lead_source": "ALTER TABLE leads ADD COLUMN lead_source TEXT",
            "merged_from": "ALTER TABLE leads ADD COLUMN merged_from TEXT",
            "source_url": "ALTER TABLE leads ADD COLUMN source_url TEXT",
            "lead_type": "ALTER TABLE leads ADD COLUMN lead_type TEXT NOT NULL DEFAULT 'unknown'",
            "smart_category": "ALTER TABLE leads ADD COLUMN smart_category TEXT",
            "reasons": "ALTER TABLE leads ADD COLUMN reasons TEXT",
            "is_good_fit": "ALTER TABLE leads ADD COLUMN is_good_fit INTEGER NOT NULL DEFAULT 0",
            "is_relevant": "ALTER TABLE leads ADD COLUMN is_relevant INTEGER NOT NULL DEFAULT 0",
            "size_guess": "ALTER TABLE leads ADD COLUMN size_guess TEXT NOT NULL DEFAULT 'unknown'",
            "website_complexity_guess": "ALTER TABLE leads ADD COLUMN website_complexity_guess TEXT NOT NULL DEFAULT 'unknown'",
            "requested_city": "ALTER TABLE leads ADD COLUMN requested_city TEXT",
            "detected_city": "ALTER TABLE leads ADD COLUMN detected_city TEXT",
            "location_match": "ALTER TABLE leads ADD COLUMN location_match INTEGER",
            "website_status": "ALTER TABLE leads ADD COLUMN website_status TEXT",
            "manual_website_status": "ALTER TABLE leads ADD COLUMN manual_website_status TEXT",
            "website_confidence": "ALTER TABLE leads ADD COLUMN website_confidence REAL",
            "website_score": "ALTER TABLE leads ADD COLUMN website_score INTEGER",
            "is_one_page": "ALTER TABLE leads ADD COLUMN is_one_page INTEGER",
            "page_count": "ALTER TABLE leads ADD COLUMN page_count INTEGER",
            "https_enabled": "ALTER TABLE leads ADD COLUMN https_enabled INTEGER",
            "mobile_friendly": "ALTER TABLE leads ADD COLUMN mobile_friendly INTEGER",
            "responsive": "ALTER TABLE leads ADD COLUMN responsive INTEGER",
            "load_time": "ALTER TABLE leads ADD COLUMN load_time REAL",
            "js_errors": "ALTER TABLE leads ADD COLUMN js_errors INTEGER",
            "broken_links": "ALTER TABLE leads ADD COLUMN broken_links INTEGER",
            "website_problems": "ALTER TABLE leads ADD COLUMN website_problems TEXT",
            "lead_score": "ALTER TABLE leads ADD COLUMN lead_score INTEGER",
            "lead_priority": "ALTER TABLE leads ADD COLUMN lead_priority TEXT",
            "lead_reasons": "ALTER TABLE leads ADD COLUMN lead_reasons TEXT",
            "website_analyzed_at": "ALTER TABLE leads ADD COLUMN website_analyzed_at TEXT",
            "outreach_score": "ALTER TABLE leads ADD COLUMN outreach_score INTEGER NOT NULL DEFAULT 0",
            "outreach_channel": "ALTER TABLE leads ADD COLUMN outreach_channel TEXT",
            "outreach_angle": "ALTER TABLE leads ADD COLUMN outreach_angle TEXT",
            "next_action": "ALTER TABLE leads ADD COLUMN next_action TEXT",
            "outreach_message": "ALTER TABLE leads ADD COLUMN outreach_message TEXT",
            "outreach_status": "ALTER TABLE leads ADD COLUMN outreach_status TEXT NOT NULL DEFAULT 'new'",
            "outreach_prepared_at": "ALTER TABLE leads ADD COLUMN outreach_prepared_at TEXT",
            "social_links": "ALTER TABLE leads ADD COLUMN social_links TEXT",
            "external_profiles": "ALTER TABLE leads ADD COLUMN external_profiles TEXT",
            "enrichment_sources": "ALTER TABLE leads ADD COLUMN enrichment_sources TEXT",
            "enrichment_status": "ALTER TABLE leads ADD COLUMN enrichment_status TEXT NOT NULL DEFAULT 'new'",
            "enrichment_confidence": "ALTER TABLE leads ADD COLUMN enrichment_confidence INTEGER NOT NULL DEFAULT 0",
            "search_queries_used": "ALTER TABLE leads ADD COLUMN search_queries_used TEXT",
            "rejected_candidates": "ALTER TABLE leads ADD COLUMN rejected_candidates TEXT",
            "found_candidates": "ALTER TABLE leads ADD COLUMN found_candidates TEXT",
            "business_size_score": "ALTER TABLE leads ADD COLUMN business_size_score INTEGER NOT NULL DEFAULT 0",
            "freshness_score": "ALTER TABLE leads ADD COLUMN freshness_score INTEGER NOT NULL DEFAULT 0",
            "freshness_status": "ALTER TABLE leads ADD COLUMN freshness_status TEXT NOT NULL DEFAULT 'unknown'",
            "owner_access_score": "ALTER TABLE leads ADD COLUMN owner_access_score INTEGER NOT NULL DEFAULT 0",
            "automation_fit_score": "ALTER TABLE leads ADD COLUMN automation_fit_score INTEGER NOT NULL DEFAULT 0",
            "final_score": "ALTER TABLE leads ADD COLUMN final_score INTEGER NOT NULL DEFAULT 0",
            "business_opportunity_score": "ALTER TABLE leads ADD COLUMN business_opportunity_score INTEGER NOT NULL DEFAULT 0",
            "legal_status": "ALTER TABLE leads ADD COLUMN legal_status TEXT NOT NULL DEFAULT 'unknown'",
            "legal_status_source": "ALTER TABLE leads ADD COLUMN legal_status_source TEXT",
            "legal_status_checked_at": "ALTER TABLE leads ADD COLUMN legal_status_checked_at TEXT",
            "legal_status_reason": "ALTER TABLE leads ADD COLUMN legal_status_reason TEXT",
        }
        for column, sql in migrations.items():
            if column not in columns:
                self.conn.execute(sql)

    def upsert(self, lead: Lead, *, smart_category: str | None = None) -> bool:
        fingerprint = lead_fingerprint(lead)
        values = lead.model_dump()
        values["website"] = str(lead.website) if lead.website else None
        values["is_good_fit"] = int(lead.is_good_fit)
        values["is_relevant"] = int(lead.is_relevant)
        for field in ("location_match", "is_one_page", "https_enabled", "mobile_friendly", "responsive"):
            values[field] = int(values[field]) if values[field] is not None else None
        values["source_url"] = lead.source_url or lead.source
        values["canonical_url"] = self._card_url(values["source_url"])
        values["created_at"] = lead.created_at.isoformat(timespec="seconds")
        values["legal_status_checked_at"] = (
            lead.legal_status_checked_at.isoformat(timespec="seconds")
            if lead.legal_status_checked_at
            else None
        )
        values["website_analyzed_at"] = (
            lead.website_analyzed_at.isoformat(timespec="seconds")
            if lead.website_analyzed_at
            else None
        )
        values["outreach_prepared_at"] = (
            lead.outreach_prepared_at.isoformat(timespec="seconds")
            if lead.outreach_prepared_at
            else None
        )
        if self._duplicate_exists(lead, values["website"]):
            return False
        cur = self.conn.execute(
            """
            INSERT OR IGNORE INTO leads (
                fingerprint, company_name, website, phone, email, city,
                address, category, coordinates, rating, reviews_count,
                branch_count, schedule, lead_source, merged_from, source, source_url, description, score,
                lead_type, reasons, is_good_fit, is_relevant, size_guess,
                website_complexity_guess, requested_city, detected_city, location_match,
                website_status, website_confidence, website_score, is_one_page, page_count,
                https_enabled, mobile_friendly, responsive, load_time, js_errors, broken_links,
                website_problems, lead_score, lead_priority, lead_reasons, website_analyzed_at,
                outreach_score, outreach_channel, outreach_angle, next_action, outreach_message,
                outreach_status, outreach_prepared_at,
                social_links, external_profiles,
                enrichment_sources, enrichment_status, enrichment_confidence,
                search_queries_used, rejected_candidates, found_candidates,
                business_size_score, freshness_score,
                freshness_status, owner_access_score, automation_fit_score,
                final_score, business_opportunity_score, legal_status,
                legal_status_source, legal_status_checked_at,
                legal_status_reason, created_at, canonical_url, smart_category
            )
            VALUES (
                :fingerprint, :company_name, :website, :phone, :email, :city,
                :address, :category, :coordinates, :rating, :reviews_count,
                :branch_count, :schedule, :lead_source, :merged_from, :source, :source_url, :description, :score,
                :lead_type, :reasons, :is_good_fit, :is_relevant, :size_guess,
                :website_complexity_guess, :requested_city, :detected_city, :location_match,
                :website_status, :website_confidence, :website_score, :is_one_page, :page_count,
                :https_enabled, :mobile_friendly, :responsive, :load_time, :js_errors, :broken_links,
                :website_problems, :lead_score, :lead_priority, :lead_reasons, :website_analyzed_at,
                :outreach_score, :outreach_channel, :outreach_angle, :next_action, :outreach_message,
                :outreach_status, :outreach_prepared_at,
                :social_links, :external_profiles,
                :enrichment_sources, :enrichment_status, :enrichment_confidence,
                :search_queries_used, :rejected_candidates, :found_candidates,
                :business_size_score, :freshness_score,
                :freshness_status, :owner_access_score, :automation_fit_score,
                :final_score, :business_opportunity_score, :legal_status,
                :legal_status_source, :legal_status_checked_at,
                :legal_status_reason, :created_at, :canonical_url, :smart_category
            )
            """,
            {"fingerprint": fingerprint, **values, "smart_category": smart_category},
        )
        self.conn.commit()
        return cur.rowcount > 0

    def _duplicate_exists(self, lead: Lead, website: str | None) -> bool:
        phone = normalize(lead.phone)
        if phone and self.conn.execute(
            "SELECT 1 FROM leads WHERE phone IS NOT NULL AND lower(phone) = ? LIMIT 1",
            (phone,),
        ).fetchone():
            return True
        if lead.source.startswith("browser:") and phone:
            digits = re.sub(r"[+ ()-]", "", phone)
            if re.fullmatch(r"[78][3489]\d{9}", digits) and self.conn.execute(
                f"SELECT 1 FROM leads WHERE source LIKE 'browser:%' AND phone IS NOT NULL "
                f"AND {_PHONE_DIGITS} IN (?, ?) LIMIT 1", ("7" + digits[1:], "8" + digits[1:]),
            ).fetchone():
                return True
        site = normalize(website)
        if site and self.conn.execute(
            "SELECT 1 FROM leads WHERE website IS NOT NULL AND lower(website) = ? LIMIT 1",
            (site,),
        ).fetchone():
            return True
        if lead.source.startswith("browser:") and lead.source_url:
            identity = self._card_url(lead.source_url)
            self._backfill_browser_canonical_urls(include_reviews=False)
            if self.conn.execute(
                "SELECT 1 FROM leads WHERE source LIKE 'browser:%' AND canonical_url = ? LIMIT 1",
                (identity,),
            ).fetchone():
                return True
        name = normalize(lead.company_name)
        address = normalize(lead.address)
        if name and address and self.conn.execute(
            """
            SELECT 1 FROM leads
            WHERE lower(company_name) = ? AND lower(COALESCE(address, '')) = ?
            LIMIT 1
            """,
            (name, address),
        ).fetchone():
            return True
        return False

    def is_duplicate(self, lead: Lead) -> bool:
        """Check before browser work so duplicate cards never consume the requested limit."""
        return self._duplicate_exists(lead, str(lead.website) if lead.website else None)

    @staticmethod
    def _card_url(url: str) -> str:
        return canonical_card_url(url)

    def browser_card_seen(self, url: str, scope_key: str = "legacy") -> bool:
        normalized = self._card_url(url)
        self._backfill_browser_canonical_urls()
        return bool(
            self.conn.execute(
                """
                SELECT 1 FROM browser_card_reviews WHERE canonical_url = ? AND scope_key = ?
                UNION ALL
                SELECT 1 FROM leads WHERE source LIKE 'browser:%' AND canonical_url = ?
                LIMIT 1
                """,
                (normalized, scope_key, normalized),
            ).fetchone()
        )

    def record_browser_reviews(self, urls: Iterable[str], scope_key: str) -> None:
        identities = list(dict.fromkeys(self._card_url(url) for url in urls))
        now = datetime.now().isoformat(timespec="microseconds")
        with self.conn:
            self.conn.executemany(
                "INSERT INTO browser_card_reviews (url, scope_key, reviewed_at, canonical_url) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(url, scope_key) DO UPDATE SET "
                "reviewed_at = excluded.reviewed_at, canonical_url = excluded.canonical_url",
                [(url, scope_key, now, url) for url in identities],
            )
            self.conn.executemany(
                "UPDATE browser_card_queue SET status = 'done' WHERE url = ? AND scope_key = ?",
                [(url, scope_key) for url in identities],
            )

    def enqueue_browser_cards(
        self, urls: Iterable[str], scope_key: str, source: str, query: str = ""
    ) -> int:
        identities = dict.fromkeys(self._card_url(url) for url in urls if url)
        self._backfill_browser_canonical_urls()
        now = datetime.now().isoformat(timespec="microseconds")
        with self.conn:
            cursor = self.conn.executemany(
                """
                INSERT OR IGNORE INTO browser_card_queue (url, scope_key, source, query, created_at)
                SELECT ?, ?, ?, ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM browser_card_reviews WHERE canonical_url = ? AND scope_key = ?
                ) AND NOT EXISTS (
                    SELECT 1 FROM leads WHERE source LIKE 'browser:%' AND canonical_url = ?
                )
                """,
                [(url, scope_key, source, query, now, url, scope_key, url) for url in identities if url],
            )
        return cursor.rowcount

    @staticmethod
    def _browser_retry_cutoff(retry_after_seconds: float) -> str:
        return (datetime.now() - timedelta(seconds=max(0, retry_after_seconds))).isoformat(
            timespec="microseconds"
        )

    def pending_browser_cards(
        self, scope_key: str, source: str, limit: int = 200, retry_after_seconds: float = 60
    ) -> list[str]:
        self._backfill_browser_canonical_urls()
        return [row["url"] for row in self.conn.execute(
            """
            SELECT q.url FROM browser_card_queue AS q
            WHERE q.scope_key = ? AND q.source = ? AND q.status = 'pending'
              AND (q.last_attempt_at IS NULL OR q.last_attempt_at <= ?)
              AND NOT EXISTS (
                  SELECT 1 FROM leads
                  WHERE source LIKE 'browser:%' AND canonical_url = q.url
              )
              AND NOT EXISTS (
                  SELECT 1 FROM browser_card_reviews
                  WHERE canonical_url = q.url AND scope_key = q.scope_key
              )
            ORDER BY q.created_at, q.rowid LIMIT ?
            """,
            (scope_key, source, self._browser_retry_cutoff(retry_after_seconds), max(0, int(limit))),
        )]

    def mark_browser_attempt(self, url: str, scope_key: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE browser_card_queue SET attempts = attempts + 1, last_attempt_at = ?
                WHERE url = ? AND scope_key = ? AND status = 'pending'
                """,
                (datetime.now().isoformat(timespec="microseconds"), self._card_url(url), scope_key),
            )

    def browser_card_retry_due(
        self, url: str, scope_key: str, retry_after_seconds: float = 60
    ) -> bool:
        row = self.conn.execute(
            """
            SELECT status, last_attempt_at FROM browser_card_queue WHERE url = ? AND scope_key = ?
            """,
            (self._card_url(url), scope_key),
        ).fetchone()
        return row is None or (
            row["status"] == "pending" and (
                row["last_attempt_at"] is None
                or row["last_attempt_at"] <= self._browser_retry_cutoff(retry_after_seconds)
            )
        )

    def save_browser_run(self, run_id: str, source: str, stats: dict) -> None:
        payload = json.dumps(stats, ensure_ascii=False, allow_nan=False)
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO browser_search_runs (run_id, source, stats_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET source = excluded.source,
                    stats_json = excluded.stats_json, updated_at = excluded.updated_at
                """,
                (run_id, source, payload, datetime.now().isoformat(timespec="microseconds")),
            )

    def browser_run_stats(self, limit: int = 20) -> list[dict]:
        return [
            {"run_id": row["run_id"], "source": row["source"],
             "stats": json.loads(row["stats_json"]), "updated_at": row["updated_at"]}
            for row in self.conn.execute(
                "SELECT * FROM browser_search_runs ORDER BY updated_at DESC, run_id LIMIT ?",
                (max(0, int(limit)),),
            )
        ]

    def save_browser_checkpoint(
        self, scope_key: str, source: str, query: str, url: str, scroll_top: float, outcome: str
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO browser_search_checkpoints
                    (scope_key, source, query, url, scroll_top, outcome, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key, source, query) DO UPDATE SET
                    url = excluded.url, scroll_top = excluded.scroll_top,
                    outcome = excluded.outcome, updated_at = excluded.updated_at
                """,
                (scope_key, source, query, url, float(scroll_top), outcome,
                 datetime.now().isoformat(timespec="microseconds")),
            )

    def browser_checkpoint(self, scope_key: str, source: str, query: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM browser_search_checkpoints WHERE scope_key = ? AND source = ? AND query = ?",
            (scope_key, source, query),
        ).fetchone()
        return dict(row) if row is not None else None

    def remember_browser_cards(self, urls: Iterable[str], source: str, city: str, niche: str | None) -> int:
        rows = [
            (self._card_url(url), source, city, niche, __import__("datetime").datetime.now().isoformat(timespec="seconds"))
            for url in urls if self._card_url(url)
        ]
        if not rows:
            return 0
        cursor = self.conn.executemany(
            "INSERT OR IGNORE INTO browser_seen_cards (url, source, city, niche, seen_at) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        self.conn.commit()
        return cursor.rowcount

    def browser_seen_stats(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM browser_seen_cards").fetchone()[0])

    def next_discovery_queries(
        self, source: str, city: str, catalog: Iterable[str], batch_size: int, advance: bool = True
    ) -> list[str]:
        """Return the next persistent slice so each run advances through the catalog."""
        queries = list(dict.fromkeys(item.strip() for item in catalog if item and item.strip()))
        if not queries:
            return ["услуги"]
        key = f"{source}:{normalize(city)}"
        row = self.conn.execute(
            "SELECT query_cursor FROM browser_search_state WHERE state_key = ?", (key,)
        ).fetchone()
        cursor = int(row["query_cursor"]) if row else 0
        amount = max(1, min(int(batch_size), len(queries)))
        selected = [queries[(cursor + index) % len(queries)] for index in range(amount)]
        if not advance:
            return selected
        next_cursor = (cursor + amount) % len(queries)
        self.conn.execute(
            """
            INSERT INTO browser_search_state (state_key, query_cursor, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(state_key) DO UPDATE SET
                query_cursor = excluded.query_cursor,
                updated_at = excluded.updated_at
            """,
            (key, next_cursor, datetime.now().isoformat(timespec="seconds")),
        )
        self.conn.commit()
        return selected

    def advance_discovery_query(
        self, source: str, city: str, catalog: Iterable[str], query: str
    ) -> bool:
        """Acknowledge only the current query; repeated/out-of-order acknowledgements are ignored."""
        queries = list(dict.fromkeys(item.strip() for item in catalog if item and item.strip()))
        if not queries:
            return False
        key = f"{source}:{normalize(city)}"
        with self.conn:
            # Acquire the write lock before reading so acknowledgements cannot race.
            self.conn.execute(
                "INSERT OR IGNORE INTO browser_search_state (state_key, query_cursor, updated_at) "
                "VALUES (?, 0, ?)", (key, datetime.now().isoformat(timespec="seconds")),
            )
            cursor = int(self.conn.execute(
                "SELECT query_cursor FROM browser_search_state WHERE state_key = ?", (key,)
            ).fetchone()[0])
            if queries[cursor % len(queries)] != query.strip():
                return False
            self.conn.execute(
                "UPDATE browser_search_state SET query_cursor = ?, updated_at = ? WHERE state_key = ?",
                ((cursor + 1) % len(queries), datetime.now().isoformat(timespec="seconds"), key),
            )
        return True

    def add_many(self, leads: Iterable[Lead]) -> tuple[int, int]:
        inserted = 0
        skipped = 0
        for lead in leads:
            if self.upsert(lead):
                inserted += 1
            else:
                skipped += 1
        return inserted, skipped

    def all(self) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM leads ORDER BY final_score DESC, score DESC, created_at DESC, id DESC"
            )
        )

    def browser_leads(
        self,
        limit: int = 200,
        relevant: bool | None = None,
        filters: dict[str, object] | None = None,
        offset: int = 0,
        count_only: bool = False,
        *,
        view: str | None = None,
    ) -> list[sqlite3.Row] | int:
        where = ["source LIKE 'browser:%'"]
        params: list[object] = []
        if relevant is not None:
            where.append("is_relevant = ?")
            params.append(int(relevant))
        if view is not None:
            where.append(self._browser_view(view))
        filters = filters or {}
        if filters.get('q'):
            self.conn.create_function('lead_casefold', 1, lambda value: str(value or '').casefold())
            where.append("instr(lead_casefold(company_name || ' ' || COALESCE(address,'') || ' ' || COALESCE(phone,'') || ' ' || COALESCE(email,'')), ?) > 0")
            params.append(str(filters['q']).casefold())
        if filters.get('city'):
            where.append('city = ?')
            params.append(str(filters['city']))
        channel = str(filters.get('channel') or '')
        if channel in {'phone', 'email'}:
            where.append(f"NULLIF(trim({channel}), '') IS NOT NULL")
        elif channel:
            from .contacts import contact_channel
            self.conn.create_function('lead_channel', 2, lambda value, desired: int(any(contact_channel(url.strip()) == desired for url in (value or '').split(', '))))
            where.append("lead_channel(COALESCE(social_links, '') || ', ' || COALESCE(external_profiles, ''), ?) = 1")
            params.append(channel)
        # Feed exactly the same evidence to the collector and SQLite. Existing
        # leads are rescored on read, with no migration or overwrite of user data.
        criteria = LeadFilters.parse(filters)
        inputs = ", ".join(Evidence._fields)
        if criteria != LeadFilters():
            self.conn.create_function("pax_matches", len(Evidence._fields),
                                      lambda *fields: int(criteria.matches(Evidence(*fields))),
                                      deterministic=True)
            where.append(f"pax_matches({inputs})")
        if count_only:
            return self.conn.execute(f"SELECT COUNT(*) FROM leads WHERE {' AND '.join(where)}", tuple(params)).fetchone()[0]
        order = {'name': 'company_name COLLATE NOCASE, id', 'newest': 'id DESC'}.get(str(filters.get('sort')))
        if not order:
            self.conn.create_function("pax_score", len(Evidence._fields),
                                      lambda *fields: assess(Evidence(*fields)).score,
                                      deterministic=True)
            order = f"pax_score({inputs}) DESC, id DESC"
        params.extend([limit, max(0, int(offset))])
        return list(
            self.conn.execute(
                f"""
                SELECT * FROM leads
                WHERE {' AND '.join(where)}
                ORDER BY {order}
                LIMIT ? OFFSET ?
                """,
                tuple(params),
            )
        )

    def set_relevant(self, lead_id: int, is_relevant: bool) -> bool:
        cursor = self.conn.execute(
            "UPDATE leads SET is_relevant = ? WHERE id = ? AND source LIKE 'browser:%'",
            (int(is_relevant), lead_id),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def set_manual_website_status(self, lead_id: int, status: str | None) -> bool:
        if status is not None and status not in ("present", "absent", "unverified"):
            raise ValueError("Неизвестная метка сайта")
        cursor = self.conn.execute(
            "UPDATE leads SET manual_website_status = ? WHERE id = ? AND is_relevant = 1 AND source LIKE 'browser:%'",
            (status, lead_id),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    @staticmethod
    def _browser_view(view: str) -> str:
        conditions = {
            "candidates": "is_relevant = 0 AND smart_category IS NULL",
            "potential": "is_relevant = 0 AND smart_category IS NOT NULL",
            "relevant": "is_relevant = 1",
        }
        if not isinstance(view, str) or view not in conditions:
            raise ValueError("Неизвестная вкладка")
        return conditions[view]

    def delete_browser_leads(
        self, lead_ids: Iterable[int], relevant: bool | None = None, *, view: str | None = None,
    ) -> int:
        ids = [int(item) for item in lead_ids]
        if not ids:
            return 0
        placeholders = ", ".join("?" for _ in ids)
        where = ["source LIKE 'browser:%'", f"id IN ({placeholders})"]
        params: list[object] = [*ids]
        if relevant is not None:
            where.append("is_relevant = ?")
            params.append(int(relevant))
        if view is not None:
            where.append(self._browser_view(view))
        cursor = self.conn.execute(f"DELETE FROM leads WHERE {' AND '.join(where)}", tuple(params))
        self.conn.commit()
        return cursor.rowcount

    def clear_browser_leads(self, relevant: bool, *, view: str | None = None) -> int:
        where = self._browser_view(view if view is not None else "relevant" if relevant else "candidates")
        cursor = self.conn.execute(f"DELETE FROM leads WHERE source LIKE 'browser:%' AND {where}")
        self.conn.commit()
        return cursor.rowcount

    def browser_stats(self) -> dict[str, int]:
        stats = dict.fromkeys((
            "total", "verified", "analyzed", "stale", "one_page", "no_mobile", "candidates_count", "potential_count",
            "relevant_count", "high_priority", "no_site", "site_unknown", "issues_count",
        ), 0)
        inputs = ", ".join(Evidence._fields)
        for row in self.conn.execute(f"SELECT {inputs}, is_relevant, smart_category FROM leads WHERE source LIKE 'browser:%'"):
            e = Evidence.from_row(row)
            result = assess(e)
            stats["total"] += 1
            bucket = "relevant_count" if row["is_relevant"] else "potential_count" if row["smart_category"] else "candidates_count"
            stats[bucket] += 1
            stats["high_priority"] += result.priority == "HIGH"
            stats["no_site"] += result.site_status == "absent"
            stats["site_unknown"] += result.site_status == "unknown"
            if result.site_status == "verified":
                stats["verified"] += 1
                stats["analyzed"] += e.website_score is not None
                stats["issues_count"] += bool(result.issues)
                stats["stale"] += bool(result.issues) and e.website_score is not None and e.website_score < 50
                stats["one_page"] += bool(e.is_one_page)
                stats["no_mobile"] += e.mobile_friendly == 0
        stats["seen_cards"] = self.browser_seen_stats()
        stats["unique_reviewed"] = len({self._card_url(row[0]) for row in self.conn.execute(
            "SELECT url FROM browser_card_reviews UNION SELECT source_url AS url FROM leads WHERE source LIKE 'browser:%' AND source_url IS NOT NULL"
        )})
        return stats

    def pending_enrichment(self, limit: int) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                """
                SELECT * FROM leads
                WHERE enrichment_status IN ('new', 'partial', 'failed')
                ORDER BY final_score DESC, score DESC, id ASC
                LIMIT ?
                """,
                (limit,),
            )
        )

    def relevant_for_outreach(self, limit: int) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                """
                SELECT * FROM leads
                WHERE is_relevant = 1 AND COALESCE(legal_status, 'unknown') != 'inactive'
                ORDER BY lead_score DESC, website_score ASC, id ASC
                LIMIT ?
                """,
                (limit,),
            )
        )

    def outreach_queue(self, limit: int = 20) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                """
                SELECT * FROM leads
                WHERE is_relevant = 1 AND outreach_status = 'ready'
                ORDER BY outreach_score DESC, lead_score DESC, id ASC
                LIMIT ?
                """,
                (limit,),
            )
        )

    def update_lead(self, lead_id: int, values: dict[str, object]) -> None:
        if not values:
            return
        allowed = {
            "source_url",
            "website",
            "email",
            "phone",
            "address",
            "category",
            "coordinates",
            "rating",
            "reviews_count",
            "branch_count",
            "schedule",
            "lead_source",
            "merged_from",
            "social_links",
            "external_profiles",
            "enrichment_sources",
            "enrichment_status",
            "enrichment_confidence",
            "search_queries_used",
            "rejected_candidates",
            "found_candidates",
            "business_size_score",
            "freshness_score",
            "freshness_status",
            "owner_access_score",
            "automation_fit_score",
            "final_score",
            "business_opportunity_score",
            "legal_status",
            "legal_status_source",
            "legal_status_checked_at",
            "legal_status_reason",
            "size_guess",
            "website_complexity_guess",
            "reasons",
            "is_good_fit",
            "is_relevant",
            "requested_city",
            "detected_city",
            "location_match",
            "website_status",
            "website_confidence",
            "website_score",
            "is_one_page",
            "page_count",
            "https_enabled",
            "mobile_friendly",
            "responsive",
            "load_time",
            "js_errors",
            "broken_links",
            "website_problems",
            "lead_score",
            "lead_priority",
            "lead_reasons",
            "website_analyzed_at",
            "outreach_score",
            "outreach_channel",
            "outreach_angle",
            "next_action",
            "outreach_message",
            "outreach_status",
            "outreach_prepared_at",
        }
        clean = {key: value for key, value in values.items() if key in allowed}
        if not clean:
            return
        if "source_url" in clean:
            url = clean["source_url"]
            clean["canonical_url"] = self._card_url(url) if url is not None else None
        assignments = ", ".join(f"{key} = :{key}" for key in clean)
        self.conn.execute(
            f"UPDATE leads SET {assignments} WHERE id = :id",
            {**clean, "id": lead_id},
        )
        self.conn.commit()

    def pending_2gis_contact_enrichment(self, limit: int) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                """
                SELECT * FROM leads
                WHERE COALESCE(lead_source, source) = '2gis'
                  AND (phone IS NULL OR phone = '')
                  AND (website IS NULL OR website = '')
                ORDER BY rating DESC NULLS LAST, reviews_count DESC NULLS LAST, id ASC
                LIMIT ?
                """,
                (limit,),
            )
        )

    def ruskuban_candidates(self, city: str | None = None) -> list[sqlite3.Row]:
        params: list[object] = []
        where = ["COALESCE(lead_source, source) = 'ruskuban'"]
        if city:
            where.append("(city LIKE ? OR address LIKE ?)")
            params.extend([f"%{city}%", f"%{city}%"])
        return list(
            self.conn.execute(
                f"""
                SELECT * FROM leads
                WHERE {' AND '.join(where)}
                ORDER BY score DESC, id ASC
                """,
                tuple(params),
            )
        )

    def find_match_candidates(self, company: str, source: str = "ruskuban", limit: int = 10) -> list[sqlite3.Row]:
        normalized = normalize_company_name(company)
        words = [word for word in normalized.split() if len(word) >= 3][:4]
        where = ["COALESCE(lead_source, source) = ?"]
        params: list[object] = [source]
        for word in words:
            where.append("company_name LIKE ?")
            params.append(f"%{word}%")
        rows = list(
            self.conn.execute(
                f"""
                SELECT * FROM leads
                WHERE {' AND '.join(where)}
                ORDER BY score DESC, id ASC
                LIMIT ?
                """,
                (*params, limit),
            )
        )
        if rows or not words:
            return rows
        return list(
            self.conn.execute(
                """
                SELECT * FROM leads
                WHERE COALESCE(lead_source, source) = ?
                ORDER BY score DESC, id ASC
                LIMIT ?
                """,
                (source, limit),
            )
        )

    def top_leads(self, limit: int = 20, source: str = "2gis", require_contacts: bool = False) -> list[sqlite3.Row]:
        where = ["legal_status != 'inactive'"]
        params: list[object] = []
        if source != "all":
            where.append("COALESCE(lead_source, source) = ?")
            params.append(source)
        if require_contacts:
            where.append("((phone IS NOT NULL AND phone != '') OR (website IS NOT NULL AND website != ''))")
        params.append(limit)
        where_sql = " AND ".join(where)
        return list(
            self.conn.execute(
                f"""
                SELECT *,
                    CASE
                        WHEN COALESCE(lead_source, source) = '2gis' THEN
                            ((CASE WHEN phone IS NOT NULL AND phone != '' THEN 30 ELSE -50 END) +
                             (CASE WHEN website IS NOT NULL AND website != '' THEN 30 ELSE 0 END) +
                             (CASE WHEN rating IS NOT NULL THEN 20 ELSE 0 END) +
                             (CASE WHEN reviews_count IS NOT NULL AND reviews_count > 0 THEN 20 ELSE 0 END) +
                             (CASE WHEN schedule IS NOT NULL AND schedule != '' THEN 20 ELSE 0 END) +
                             (CASE WHEN category IS NOT NULL AND category != '' THEN 15 ELSE 0 END) +
                             (CASE WHEN address LIKE '%Краснодар%' OR city LIKE '%Краснодар%' THEN 15 ELSE 0 END) +
                             (CASE WHEN branch_count IS NULL OR branch_count <= 3 THEN 15 ELSE 0 END) +
                             (CASE WHEN branch_count IS NOT NULL AND branch_count > 5 THEN -30 ELSE 0 END) +
                             (CASE WHEN lower(company_name || ' ' || COALESCE(category, '')) LIKE '%застройщик%'
                                     OR lower(company_name || ' ' || COALESCE(category, '')) LIKE '%офис продаж%'
                                     OR lower(company_name || ' ' || COALESCE(category, '')) LIKE '%жк%'
                                     OR lower(company_name || ' ' || COALESCE(category, '')) LIKE '%девелопер%'
                                   THEN -30 ELSE 0 END) +
                             (CASE WHEN lower(company_name) LIKE '%сеть%'
                                     OR lower(company_name) LIKE '%концерн%'
                                     OR lower(company_name) LIKE '%империя%'
                                     OR lower(company_name) LIKE '%группа компаний%'
                                   THEN -30 ELSE 0 END))
                        WHEN COALESCE(lead_source, source) = 'ruskuban' THEN
                            (score -
                             (CASE WHEN legal_status = 'unknown' THEN 50 ELSE 0 END) -
                             (CASE WHEN enrichment_confidence = 0 THEN 50 ELSE 0 END) -
                             (CASE WHEN (website IS NULL OR website = '')
                                     AND (email IS NULL OR email = '')
                                     AND (external_profiles IS NULL OR external_profiles = '')
                                   THEN 50 ELSE 0 END))
                        ELSE score
                    END AS ranked_score
                    ,
                    CASE
                        WHEN COALESCE(lead_source, source) = '2gis' THEN
                            trim(
                                (CASE WHEN phone IS NOT NULL AND phone != '' THEN '+30 есть телефон; ' ELSE '-50 нет телефона; ' END) ||
                                (CASE WHEN website IS NOT NULL AND website != '' THEN '+30 есть сайт; ' ELSE '' END) ||
                                (CASE WHEN rating IS NOT NULL THEN '+20 есть рейтинг; ' ELSE '' END) ||
                                (CASE WHEN reviews_count IS NOT NULL AND reviews_count > 0 THEN '+20 есть отзывы; ' ELSE '' END) ||
                                (CASE WHEN schedule IS NOT NULL AND schedule != '' THEN '+20 есть график работы; ' ELSE '' END) ||
                                (CASE WHEN category IS NOT NULL AND category != '' THEN '+15 есть рубрика; ' ELSE '' END) ||
                                (CASE WHEN address LIKE '%Краснодар%' OR city LIKE '%Краснодар%' THEN '+15 Краснодар; ' ELSE '' END) ||
                                (CASE WHEN branch_count IS NULL OR branch_count <= 3 THEN '+15 один/мало филиалов; ' ELSE '' END) ||
                                (CASE WHEN branch_count IS NOT NULL AND branch_count > 5 THEN '-30 много филиалов; ' ELSE '' END) ||
                                (CASE WHEN lower(company_name || ' ' || COALESCE(category, '')) LIKE '%застройщик%'
                                        OR lower(company_name || ' ' || COALESCE(category, '')) LIKE '%офис продаж%'
                                        OR lower(company_name || ' ' || COALESCE(category, '')) LIKE '%жк%'
                                        OR lower(company_name || ' ' || COALESCE(category, '')) LIKE '%девелопер%'
                                      THEN '-30 застройщик/девелопер; ' ELSE '' END) ||
                                (CASE WHEN lower(company_name) LIKE '%сеть%'
                                        OR lower(company_name) LIKE '%концерн%'
                                        OR lower(company_name) LIKE '%империя%'
                                        OR lower(company_name) LIKE '%группа компаний%'
                                      THEN '-30 крупная сеть/группа компаний; ' ELSE '' END)
                            )
                        WHEN COALESCE(lead_source, source) = 'ruskuban' THEN
                            trim(
                                COALESCE(reasons, '') || '; ' ||
                                (CASE WHEN legal_status = 'unknown' THEN '-50 legal_status unknown; ' ELSE '' END) ||
                                (CASE WHEN enrichment_confidence = 0 THEN '-50 enrichment_confidence=0; ' ELSE '' END) ||
                                (CASE WHEN (website IS NULL OR website = '')
                                        AND (email IS NULL OR email = '')
                                        AND (external_profiles IS NULL OR external_profiles = '')
                                      THEN '-50 нет сайта/email/external_profiles; ' ELSE '' END)
                            )
                        ELSE COALESCE(reasons, '')
                    END AS ranked_reasons
                FROM leads
                WHERE {where_sql}
                ORDER BY
                    CASE WHEN phone IS NOT NULL AND phone != '' THEN 1 ELSE 0 END DESC,
                    CASE WHEN website IS NOT NULL AND website != '' THEN 1 ELSE 0 END DESC,
                    CASE WHEN reviews_count IS NOT NULL AND reviews_count > 0 THEN 1 ELSE 0 END DESC,
                    ranked_score DESC, score DESC, id DESC
                LIMIT ?
                """,
                tuple(params),
            )
        )

    def leads_without_contacts(self, limit: int = 50) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                """
                SELECT * FROM leads
                WHERE COALESCE(lead_source, source) = '2gis'
                  AND legal_status != 'inactive'
                  AND (phone IS NULL OR phone = '')
                  AND (website IS NULL OR website = '')
                ORDER BY rating DESC NULLS LAST, reviews_count DESC NULLS LAST, id DESC
                LIMIT ?
                """,
                (limit,),
            )
        )

    def db_stats(self) -> dict[str, int]:
        row = self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN COALESCE(lead_source, source) = 'ruskuban' THEN 1 ELSE 0 END) AS ruskuban,
                SUM(CASE WHEN COALESCE(lead_source, source) = '2gis' THEN 1 ELSE 0 END) AS twogis,
                SUM(CASE WHEN phone IS NOT NULL AND phone != '' THEN 1 ELSE 0 END) AS with_phone,
                SUM(CASE WHEN website IS NOT NULL AND website != '' THEN 1 ELSE 0 END) AS with_website,
                SUM(CASE WHEN rating IS NOT NULL THEN 1 ELSE 0 END) AS with_rating,
                SUM(CASE WHEN reviews_count IS NOT NULL AND reviews_count > 0 THEN 1 ELSE 0 END) AS with_reviews
            FROM leads
            """
        ).fetchone()
        return {key: int(row[key] or 0) for key in row.keys()}

    def find_by_company(self, query: str, source: str | None = None) -> sqlite3.Row | None:
        value = query.strip()
        normalized = f"%{value}%"
        source_sql = "AND COALESCE(lead_source, source) = ?" if source else ""
        params: tuple[object, ...] = (
            (value, normalized, source, value) if source else (value, normalized, value)
        )
        return self.conn.execute(
            f"""
            SELECT * FROM leads
            WHERE (company_name = ? OR company_name LIKE ?)
            {source_sql}
            ORDER BY CASE WHEN company_name = ? THEN 0 ELSE 1 END,
                     final_score DESC, score DESC, id ASC
            LIMIT 1
            """,
            params,
        ).fetchone()

    def pending_legal_check(self, limit: int) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                """
                SELECT * FROM leads
                WHERE legal_status_checked_at IS NULL
                   OR legal_status = 'unknown'
                ORDER BY final_score DESC, score DESC, id ASC
                LIMIT ?
                """,
                (limit,),
            )
        )

    def export_csv(self, output: Path) -> int:
        output.parent.mkdir(parents=True, exist_ok=True)
        rows = self.all()
        with output.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.DictWriter(file, fieldnames=FIELDS)
            writer.writeheader()
            for row in rows:
                result = assess(Evidence.from_row(row)) if row["source"].startswith("browser:") else None
                record = {
                    "name": row["company_name"],
                    "phone": row["phone"],
                    "website": row["website"],
                    "email": row["email"],
                    "address": row["address"],
                    "city": row["city"],
                    "category": row["category"],
                    "rating": row["rating"],
                    "reviews_count": row["reviews_count"],
                    "branch_count": row["branch_count"],
                    "lead_source": row["lead_source"],
                    "source_url": row["source_url"],
                    "score": row["score"],
                    "is_relevant": row["is_relevant"],
                    "legal_status": row["legal_status"],
                    "enrichment_confidence": row["enrichment_confidence"],
                    "external_profiles": row["external_profiles"],
                    "social_links": row["social_links"],
                    "reasons": row["reasons"],
                    "requested_city": row["requested_city"],
                    "detected_city": row["detected_city"],
                    "location_match": row["location_match"],
                    "website_status": row["website_status"],
                    "website_confidence": row["website_confidence"],
                    "website_score": row["website_score"],
                    "is_one_page": row["is_one_page"],
                    "page_count": row["page_count"],
                    "https_enabled": row["https_enabled"],
                    "mobile_friendly": row["mobile_friendly"],
                    "load_time": row["load_time"],
                    "js_errors": row["js_errors"],
                    "broken_links": row["broken_links"],
                    "website_problems": row["website_problems"],
                    "lead_score": result.score if result else row["lead_score"],
                    "lead_priority": result.priority if result else row["lead_priority"],
                    "lead_reasons": result.reasons if result else row["lead_reasons"],
                    "outreach_score": row["outreach_score"],
                    "outreach_channel": row["outreach_channel"],
                    "outreach_angle": row["outreach_angle"],
                    "next_action": result.next_action if result else row["next_action"],
                    "outreach_message": row["outreach_message"],
                    "outreach_status": row["outreach_status"],
                }
                # Map fields are untrusted text, not spreadsheet instructions.
                for key, value in record.items():
                    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                        record[key] = "'" + value
                writer.writerow(record)
        return len(rows)

    def stats(self) -> dict[str, int | float]:
        rows = self.all()
        if not rows:
            return {"total": 0, "avg_score": 0, "with_phone": 0, "with_email": 0}
        return {
            "total": len(rows),
            "avg_score": round(sum(row["score"] for row in rows) / len(rows), 1),
            "with_phone": sum(1 for row in rows if row["phone"]),
            "with_email": sum(1 for row in rows if row["email"]),
        }

    def close(self) -> None:
        self.conn.close()
