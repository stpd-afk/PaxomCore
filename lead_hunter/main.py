from __future__ import annotations

import argparse
import compileall
import csv
import io
import json
import logging
import re
import sys
import tempfile
import unittest
from pathlib import Path

from .agents import EnrichmentAgent, LeadSearchAgent, LegalStatusAgent, OutreachPlannerAgent, RuskubanSourceAgent
from .browser_source import MapsBrowserAgent
from .config import category_catalog, discovery_category_groups, load_config, project_path
from .db import LeadStore
from .models import SearchParams
from .telegram_bot import send_telegram_report


class QualityGate:
    """Small deterministic gate used before declaring Lead Hunter changes ready."""

    REQUIRED_COLUMNS = {
        "company_name", "website", "address", "phone", "email", "source_url",
        "website_status", "website_score", "lead_score", "lead_priority", "location_match",
        "outreach_score", "outreach_channel", "next_action", "outreach_message", "outreach_status",
    }

    def __init__(self, config, store: LeadStore):
        self.config = config
        self.store = store

    def run(self) -> tuple[bool, list[str]]:
        checks: list[tuple[str, bool, str]] = []
        checks.append(("Python compilation", compileall.compile_dir("lead_hunter", quiet=1), "compileall"))
        columns = {row["name"] for row in self.store.conn.execute("PRAGMA table_info(leads)")}
        missing = sorted(self.REQUIRED_COLUMNS - columns)
        checks.append(("SQLite schema", not missing, ", ".join(missing) if missing else "required columns present"))
        tables = {row[0] for row in self.store.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        checks.append(("Search continuation memory", {"browser_seen_cards", "browser_search_state", "browser_card_reviews"}.issubset(tables), "discovery, reviewed cards and catalog cursor"))
        from .lead_rules import is_requested_location
        local_match = is_requested_location(
            self.config.country, "Северская", None, "ст. Северская, ул. Ленина", self.config.locations
        )[0]
        wrong_match = is_requested_location(
            self.config.country, "Северская", None, "г. Москва, ул. Ленина", self.config.locations
        )[0]
        checks.append(("Exact locality guard", local_match and not wrong_match, "locality aliases reject Moscow"))
        checks.append(("Discovery catalog", len(category_catalog()) >= 500, f"{len(category_catalog())} query variants"))
        checks.append(("Distinct crawl categories", len(discovery_category_groups()) < len(category_catalog()), f"{len(discovery_category_groups())} base directions"))
        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                output = Path(temp_dir) / "leads.csv"
                self.store.export_csv(output)
                with output.open(encoding="utf-8-sig", newline="") as file:
                    headers = set(next(csv.reader(file), []))
            required_csv = {"name", "website", "address", "phone", "email", "source_url", "website_score", "lead_score"}
            missing_csv = sorted(required_csv - headers)
            checks.append(("CSV export", not missing_csv, ", ".join(missing_csv) if missing_csv else "current fields exported"))
        except Exception as exc:
            checks.append(("CSV export", False, str(exc)))
        browser_path = Path(str(self.config.browser.get("yandex_executable_path", "")))
        checks.append(("Browser runtime", browser_path.is_file(), str(browser_path)))
        plan = OutreachPlannerAgent().plan(
            {"company_name": "Тест", "phone": "+78610000000", "is_one_page": True, "website_score": 35}
        )
        checks.append(("Outreach planner", plan.get("outreach_status") == "ready" and bool(plan.get("outreach_message")), "channel and first message"))
        from .models import Lead
        from .web import PAGE_V2, _qualified_no_site_candidate
        strong_no_site = Lead(
            company_name="Тестовый сервис", city="Северская", source="browser:2gis",
            phone="+78610000000", address="ст. Северская, ул. Ленина, 10", category="ремонт",
        )
        weak_no_site = Lead(company_name="Без контакта", city="Северская", source="browser:2gis")
        no_site_ok = _qualified_no_site_candidate(strong_no_site, 70)[0]
        no_site_noise = _qualified_no_site_candidate(weak_no_site, 70)[0]
        checks.append(("No-site qualification", no_site_ok and not no_site_noise, "phone, address and service required"))
        assets = [project_path('lead_hunter/static') / name for name in ('index.html', 'app.css', 'app.js')]
        checks.append(('Workspace assets', all(path.is_file() and path.stat().st_size > 0 for path in assets), 'HTML/CSS/JS deployment files'))
        suite = unittest.defaultTestLoader.discover(str(project_path("tests")))
        test_output = io.StringIO()
        previous_logging_level = logging.root.manager.disable
        try:
            logging.disable(logging.CRITICAL)
            regression = unittest.TextTestRunner(stream=test_output).run(suite)
        finally:
            logging.disable(previous_logging_level)
        checks.append((
            "Search regression tests",
            regression.wasSuccessful() and regression.testsRun > 0,
            f"{regression.testsRun} tests" if regression.wasSuccessful() else test_output.getvalue(),
        ))
        lines = [f"{'PASS' if ok else 'FAIL'} | {name}: {detail}" for name, ok, detail in checks]
        return all(ok for _, ok, _ in checks), lines


def setup_logging() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lead-hunter")
    subparsers = parser.add_subparsers(dest="command", required=True)

    search = subparsers.add_parser("search", help="Find leads by niche and city")
    search.add_argument("--niche", required=True)
    search.add_argument("--city", required=True)

    search_ruskuban = subparsers.add_parser("search_ruskuban", help="Find leads on Ruskuban.ru")
    search_ruskuban.add_argument("--niche", required=True)
    search_ruskuban.add_argument("--city", required=True)

    search_2gis = subparsers.add_parser("search_2gis", help="Find leads in the visible 2GIS browser")
    search_2gis.add_argument("--niche", required=True)
    search_2gis.add_argument("--city", required=True)
    search_2gis.add_argument("--limit", type=int, default=20)
    search_2gis.add_argument("--headless", action="store_true", help="Hide local Chromium window")
    search_2gis.add_argument("--no-export", action="store_true", help="Do not update leads.csv after command")

    search_maps = subparsers.add_parser("search_maps", help="Find leads through a local Chromium browser")
    search_maps.add_argument("--source", choices=["2gis", "yandex"], default="2gis")
    search_maps.add_argument("--niche", required=True)
    search_maps.add_argument("--city", required=True)
    search_maps.add_argument("--limit", type=int, default=20)
    search_maps.add_argument("--headless", action="store_true", help="Hide local Chromium window")
    search_maps.add_argument("--no-export", action="store_true", help="Do not update leads.csv after command")

    debug_2gis = subparsers.add_parser("debug_2gis", help="Debug browser collection from 2GIS")
    debug_2gis.add_argument("--niche", required=True)
    debug_2gis.add_argument("--city", required=True)
    debug_2gis.add_argument("--limit", type=int, default=10)
    debug_2gis.add_argument("--headless", action="store_true")

    debug_source = subparsers.add_parser("debug_source", help="Debug a concrete source")
    debug_source.add_argument("--source", required=True, choices=["ruskuban"])
    debug_source.add_argument("--niche", required=True)
    debug_source.add_argument("--city", required=True)

    export = subparsers.add_parser("export", help="Export leads to CSV")
    export.add_argument("--output", required=True)

    enrich = subparsers.add_parser("enrich", help="Enrich leads with website contacts and quality scores")
    enrich.add_argument("--limit", type=int, default=50)
    enrich.add_argument("--no-export", action="store_true", help="Do not update leads.csv after command")

    enrich_2gis = subparsers.add_parser("enrich_2gis_contacts", help="Merge/search contacts for 2GIS leads")
    enrich_2gis.add_argument("--limit", type=int, default=50)
    enrich_2gis.add_argument("--no-export", action="store_true", help="Do not update leads.csv after command")

    debug_enrichment = subparsers.add_parser("debug_enrichment", help="Explain enrichment decisions for one company")
    debug_enrichment.add_argument("--company", required=True)

    verify_legal = subparsers.add_parser("verify_legal", help="Check legal status for leads")
    verify_legal.add_argument("--limit", type=int, default=50)
    verify_legal.add_argument("--no-export", action="store_true", help="Do not update leads.csv after command")

    debug_legal = subparsers.add_parser("debug_legal", help="Explain legal status decision for one company")
    debug_legal.add_argument("--company", required=True)

    debug_match = subparsers.add_parser("debug_match", help="Debug fuzzy match between 2GIS and Ruskuban")
    debug_match.add_argument("--company", required=True)

    top_leads = subparsers.add_parser("top_leads", help="Show top 20 automation sales prospects")
    top_leads.add_argument("--source", choices=["2gis", "ruskuban", "all"], default="2gis")

    subparsers.add_parser("top_2gis", help="Show top 20 2GIS leads")
    subparsers.add_parser("leads_without_contacts", help="Show 2GIS leads without phone and website")
    subparsers.add_parser("debug_db_stats", help="Show source and field coverage stats")
    prepare_outreach = subparsers.add_parser("prepare_outreach", help="Prepare contact channel and first message for selected leads")
    prepare_outreach.add_argument("--limit", type=int, default=50)
    prepare_outreach.add_argument("--no-export", action="store_true")
    outreach_queue = subparsers.add_parser("outreach_queue", help="Show selected leads ready for first contact")
    outreach_queue.add_argument("--limit", type=int, default=20)
    subparsers.add_parser("quality_check", help="Run the release quality gate")

    subparsers.add_parser("report", help="Print and optionally send Telegram report")
    return parser


def auto_export(store: LeadStore, disabled: bool = False) -> None:
    if disabled:
        return
    store.export_csv(Path("leads.csv"))
    print("CSV updated: leads.csv")


def render_report(store: LeadStore) -> str:
    stats = store.stats()
    top = store.all()[:5]
    lines = [
        "Lead Hunter report",
        f"Total leads: {stats['total']}",
        f"Average score: {stats['avg_score']}",
        f"With phone: {stats['with_phone']}",
        f"With email: {stats['with_email']}",
    ]
    if top:
        lines.append("")
        lines.append("Top leads:")
        for row in top:
            lines.append(
                f"- {row['company_name']} | score={row['score']} | {row['website'] or row['source']}"
            )
    return "\n".join(lines)


def main() -> None:
    setup_logging()
    args = build_parser().parse_args()
    config = load_config()
    store = LeadStore(project_path(config.database_path))

    try:
        if args.command == "quality_check":
            passed, lines = QualityGate(config, store).run()
            print("QUALITY GATE: GREEN" if passed else "QUALITY GATE: RED")
            for line in lines:
                print(line)
            if not passed:
                raise SystemExit(1)

        elif args.command == "search":
            params = SearchParams(niche=args.niche, city=args.city)
            leads = LeadSearchAgent(config).search(params)
            inserted, skipped = store.add_many(leads)
            print(f"Found: {len(leads)}. Inserted: {inserted}. Duplicates: {skipped}.")

        elif args.command == "search_ruskuban":
            params = SearchParams(niche=args.niche, city=args.city)
            result = RuskubanSourceAgent(config).search(params)
            inserted, skipped = store.add_many(result.leads)
            print(
                "Ruskuban search complete. "
                f"Pages processed: {result.pages_processed}. "
                f"Companies found: {result.companies_found}. "
                f"Inserted: {inserted}. Duplicates: {skipped}. "
                f"Parse errors: {result.errors}."
            )

        elif args.command in {"search_2gis", "search_maps"}:
            params = SearchParams(niche=args.niche, city=args.city)
            source = "2gis" if args.command == "search_2gis" else args.source

            def accept_browser_lead(lead) -> bool:
                has_contact = bool(lead.phone or lead.email or lead.social_links)
                usable = lead.website_status == "WEBSITE_VERIFIED" or (
                    lead.website_status == "NO_WEBSITE" and has_contact
                )
                return bool(lead.location_match and usable and not store.is_duplicate(lead))

            result = MapsBrowserAgent(config).search(
                params,
                source=source,
                limit=min(max(args.limit, 1), 50),
                visible=not args.headless,
                on_progress=lambda message: print(f"[{source}] {message}"),
                accept_lead=accept_browser_lead,
                is_card_seen=store.browser_card_seen,
                remember_cards=lambda urls: store.remember_browser_cards(urls, f"browser:{source}", args.city, args.niche),
            )
            inserted, skipped = store.add_many(result.leads)
            print(
                f"{source} browser search complete. "
                f"Cards discovered: {result.discovered}. "
                f"Cards opened: {result.cards_opened}. "
                f"Companies found: {len(result.leads)}. "
                f"Inserted: {inserted}. Duplicates: {skipped}."
            )
            for message in result.messages:
                print(f"Note: {message}")
            auto_export(store, args.no_export)

        elif args.command == "debug_2gis":
            params = SearchParams(niche=args.niche, city=args.city)
            result = MapsBrowserAgent(config).search(
                params,
                source="2gis",
                limit=min(max(args.limit, 1), 50),
                visible=not args.headless,
                on_progress=lambda message: print(f"[2gis] {message}"),
            )
            print("2GIS browser debug")
            print(f"Query: {args.city} {args.niche}")
            print(f"Cards discovered: {result.discovered}")
            print(f"Cards opened: {result.cards_opened}")
            print(f"Usable companies: {len(result.leads)}")
            print(f"Blocked: {'yes' if result.blocked else 'no'}")
            print("")
            print("First companies:")
            for lead in result.leads[:10]:
                print(
                    f"- {lead.company_name} | phone={lead.phone or '-'} | "
                    f"site={lead.website or '-'} | email={lead.email or '-'} | score={lead.score}"
                )
            print("")
            print("Notes:")
            for message in result.messages or ["- none"]:
                print(f"- {message}")

        elif args.command == "debug_source":
            params = SearchParams(niche=args.niche, city=args.city)
            result = RuskubanSourceAgent(config).search(params)
            inserted, skipped = store.add_many(result.leads)
            print(f"Source: {args.source}")
            print(f"Pages processed: {result.pages_processed}")
            print(f"Companies found: {result.companies_found}")
            print(f"Saved: {inserted}")
            print(f"Duplicates: {skipped}")
            print(f"Parse errors: {result.errors}")
            print("")
            print("First 5 companies:")
            for lead in result.leads[:5]:
                print(f"- {lead.company_name}")
                print(f"  phone: {lead.phone or '-'}")
                print(f"  site: {lead.website or '-'}")
                print(f"  email: {lead.email or '-'}")
                print(f"  score: {lead.score}")
                print(f"  size_guess: {lead.size_guess}")
                print(f"  reasons: {lead.reasons or '-'}")

        elif args.command == "export":
            count = store.export_csv(Path(args.output))
            print(f"Exported {count} leads to {args.output}")

        elif args.command == "enrich":
            agent = EnrichmentAgent(config)
            rows = store.pending_enrichment(args.limit)
            processed = 0
            updated = 0
            failed = 0
            for row in rows:
                processed += 1
                values = agent.enrich(dict(row))
                if values.get("enrichment_status") == "failed":
                    failed += 1
                else:
                    updated += 1
                store.update_lead(row["id"], values)
            print(f"Enrichment complete. Processed: {processed}. Updated: {updated}. Failed: {failed}.")
            auto_export(store, args.no_export)

        elif args.command == "enrich_2gis_contacts":
            agent = EnrichmentAgent(config)
            rows = store.pending_2gis_contact_enrichment(args.limit)
            ruskuban_rows = [dict(row) for row in store.ruskuban_candidates("Краснодар")]
            processed = 0
            updated = 0
            merged = 0
            with_contacts = 0
            for row in rows:
                processed += 1
                values = agent.enrich_2gis_contacts(dict(row), ruskuban_rows)
                if values:
                    updated += 1
                    if values.get("merged_from") == "2gis+ruskuban":
                        merged += 1
                    if values.get("phone") or values.get("website") or row["phone"] or row["website"]:
                        with_contacts += 1
                    store.update_lead(row["id"], values)
            print(
                "2GIS contact enrichment complete. "
                f"Processed: {processed}. Updated: {updated}. "
                f"Merged with Ruskuban: {merged}. With contacts: {with_contacts}."
            )
            auto_export(store, args.no_export)

        elif args.command == "verify_legal":
            agent = LegalStatusAgent(config)
            rows = store.pending_legal_check(args.limit)
            checked = 0
            inactive = 0
            active = 0
            unknown = 0
            for row in rows:
                values = agent.verify(dict(row))
                store.update_lead(row["id"], values)
                checked += 1
                if values["legal_status"] == "inactive":
                    inactive += 1
                elif values["legal_status"] == "active":
                    active += 1
                else:
                    unknown += 1
            print(
                f"Legal verification complete. Checked: {checked}. "
                f"Active: {active}. Inactive: {inactive}. Unknown: {unknown}."
            )
            auto_export(store, args.no_export)

        elif args.command == "debug_legal":
            row = store.find_by_company(args.company)
            if not row:
                print(f"Company not found in database: {args.company}")
            else:
                trace = LegalStatusAgent(config).debug(dict(row))
                print(f"Company: {trace['company']}")
                print("")
                print("Queries used:")
                for query in trace["queries"] or ["- none"]:
                    print(f"- {query}")
                print("")
                print("Pages/results found:")
                for result in trace["results"] or ["- none"]:
                    print(f"- {result}")
                print("")
                print("Pages opened:")
                for page in trace["pages"] or [{"url": "-"}]:
                    if isinstance(page, dict):
                        suffix = f" | {page.get('kind')}" if page.get("kind") else ""
                        error = f" | error={page.get('error')}" if page.get("error") else ""
                        print(f"- {page.get('url')}{suffix}{error}")
                    else:
                        print(f"- {page}")
                print("")
                print(f"Detected status: {trace['status']}")
                print(f"Source: {trace['source'] or '-'}")
                print(f"Reason: {trace['reason']}")

        elif args.command == "debug_match":
            row = store.find_by_company(args.company, source="2gis")
            if not row:
                print(f"2GIS company not found in database: {args.company}")
            else:
                candidates = [dict(item) for item in store.find_match_candidates(args.company, source="ruskuban")]
                trace = EnrichmentAgent(config).debug_match(dict(row), candidates)
                lead = trace["lead"]
                print("2GIS lead:")
                print(f"- {lead.get('company_name')} | {lead.get('address') or '-'} | {lead.get('category') or '-'}")
                print("")
                print("Ruskuban candidates:")
                if not trace["candidates"]:
                    print("- none")
                for item in trace["candidates"]:
                    print(
                        f"- {item['company_name']} | similarity={item['similarity']} | "
                        f"decision={item['decision']} | fields={', '.join(item['mergeable_fields']) or '-'}"
                    )
                    print(f"  reason: {item['reason']}")
                    print(f"  phone={item.get('phone') or '-'} site={item.get('website') or '-'} email={item.get('email') or '-'}")

        elif args.command == "debug_enrichment":
            row = store.find_by_company(args.company)
            if not row:
                print(f"Company not found in database: {args.company}")
            else:
                trace = EnrichmentAgent(config).debug_company(dict(row), args.company)
                debug_path = Path("enrichment_debug.json")
                debug_path.write_text(
                    json.dumps(trace, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8",
                )
                print(f"Company: {trace['company']}")
                print("")
                print("1. Search queries used:")
                for query in trace["queries"] or ["- no search query: website already exists in database"]:
                    print(f"- {query}")
                print("")
                print("2. Pages opened:")
                for page in trace["opened_pages"] or ["- none"]:
                    print(f"- {page}")
                print("")
                print("3. Search results found:")
                for site in trace["search_results"] or [{"url": "-", "title": "none"}]:
                    print(f"- {site.get('url')} | {site.get('title') or ''} | query={site.get('query') or ''}")
                print("")
                print("4. Website candidates and decisions:")
                candidates = [*trace["found_candidates"], *trace["rejected_candidates"]]
                for item in candidates or [{"url": "-", "decision": "none", "reason": "no candidates"}]:
                    print(
                        f"- {item.get('url')}: {item.get('decision') or '-'}; "
                        f"{item.get('reason') or '-'}"
                    )
                print("")
                print("5. Emails and social/external profiles:")
                print("emails:")
                for item in trace["found_emails"] or ["- none"]:
                    print(f"- {item}")
                print("social links:")
                for item in trace["found_social_links"] or ["- none"]:
                    print(f"- {item}")
                print("external profiles:")
                for item in trace["external_profiles"] or ["- none"]:
                    print(f"- {item}")
                print("email diagnostics:")
                for item in trace["email_debug"] or ["- email search was not run because no site was available"]:
                    print(f"- {item}")
                print("")
                print("6. Final agent decision:")
                print(trace["decision"])
                quality = trace["quality"]
                print(
                    "quality: "
                    f"final_score={quality['final_score']}, "
                    f"size={quality['size_guess']}, "
                    f"freshness={quality['freshness_status']}, "
                    f"automation_fit_score={quality['automation_fit_score']}, "
                    f"confidence={trace['enrichment_confidence']}"
                )
                print(f"debug json: {debug_path}")

        elif args.command in {"top_leads", "top_2gis"}:
            source = "2gis" if args.command == "top_2gis" else args.source
            rows = store.top_leads(20, source=source, require_contacts=(source == "2gis"))
            if not rows:
                print("No leads found.")
            for index, row in enumerate(rows, start=1):
                print(f"{index}. {row['company_name']}")
                print(f"   phone: {row['phone'] or '-'}")
                print(f"   site: {row['website'] or '-'}")
                print(f"   email: {row['email'] or '-'}")
                print(f"   address: {row['address'] or '-'}")
                print(f"   category: {row['category'] or '-'}")
                print(f"   rating: {row['rating'] if row['rating'] is not None else '-'}")
                print(f"   reviews_count: {row['reviews_count'] if row['reviews_count'] is not None else '-'}")
                print(f"   branch_count: {row['branch_count'] if row['branch_count'] is not None else '-'}")
                print(f"   lead_source: {row['lead_source'] or row['source']}")
                print(f"   score: {row['ranked_score'] if 'ranked_score' in row.keys() else row['score']}")
                print(f"   reasons: {row['ranked_reasons'] if 'ranked_reasons' in row.keys() else row['reasons'] or '-'}")

        elif args.command == "leads_without_contacts":
            rows = store.leads_without_contacts()
            if not rows:
                print("No 2GIS leads without contacts.")
            for index, row in enumerate(rows, start=1):
                print(f"{index}. {row['company_name']}")
                print(f"   address: {row['address'] or '-'}")
                print(f"   category: {row['category'] or '-'}")
                print(f"   rating: {row['rating'] if row['rating'] is not None else '-'}")
                print(f"   reviews_count: {row['reviews_count'] if row['reviews_count'] is not None else '-'}")
                print(f"   branch_count: {row['branch_count'] if row['branch_count'] is not None else '-'}")

        elif args.command == "debug_db_stats":
            stats = store.db_stats()
            print(f"Total leads: {stats['total']}")
            print(f"Ruskuban leads: {stats['ruskuban']}")
            print(f"2GIS leads: {stats['twogis']}")
            print(f"With phone: {stats['with_phone']}")
            print(f"With website: {stats['with_website']}")
            print(f"With rating: {stats['with_rating']}")
            print(f"With reviews: {stats['with_reviews']}")
            print("")
            print("Top 10 source=2gis:")
            rows = store.top_leads(10, source="2gis")
            if not rows:
                print("- none")
            for index, row in enumerate(rows, start=1):
                print(
                    f"{index}. {row['company_name']} | phone={row['phone'] or '-'} | "
                    f"site={row['website'] or '-'} | rating={row['rating'] if row['rating'] is not None else '-'} | "
                    f"reviews={row['reviews_count'] if row['reviews_count'] is not None else '-'} | "
                    f"score={row['ranked_score']}"
                )

        elif args.command == "prepare_outreach":
            rows = store.relevant_for_outreach(args.limit)
            planner = OutreachPlannerAgent()
            for row in rows:
                store.update_lead(row["id"], planner.plan(dict(row)))
            print(f"Outreach plans prepared: {len(rows)}")
            auto_export(store, args.no_export)

        elif args.command == "outreach_queue":
            rows = store.outreach_queue(args.limit)
            if not rows:
                print("No selected leads are ready for outreach. Mark leads as 'К связи' and run prepare_outreach.")
            for index, row in enumerate(rows, start=1):
                print(f"{index}. {row['company_name']} | score={row['outreach_score']} | {row['outreach_channel']}")
                print(f"   angle: {row['outreach_angle']}")
                print(f"   next: {row['next_action']}")
                print(f"   message: {row['outreach_message']}")

        elif args.command == "report":
            report = render_report(store)
            print(report)
            if send_telegram_report(report):
                print("Telegram report sent.")
            else:
                print("Telegram report skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set.")
    finally:
        store.close()


if __name__ == "__main__":
    main()
