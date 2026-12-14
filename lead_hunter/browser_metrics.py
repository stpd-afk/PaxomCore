"""Small, additive counters shared by browser results and the local UI."""
from __future__ import annotations

import time


COUNTERS = (
    'cards_found', 'unique_organizations', 'duplicates_skipped', 'cards_attempted',
    'cards_processed', 'errors', 'timeouts', 'parse_errors', 'navigation_retries',
    'scrolls', 'pagination_steps', 'listing_waits', 'resources_blocked',
    'browser_launches', 'blocked_listing', 'blocked_card', 'http_401', 'http_403', 'http_429',
    'resume_attempted', 'blocked_resume',
)
DURATIONS = ('listing_seconds', 'card_seconds', 'website_seconds', 'browser_seconds')


def empty_stats() -> dict:
    return {key: 0 for key in (*COUNTERS, *DURATIONS)}


class BrowserMetrics:
    def count(self, key: str, amount: float = 1) -> None:
        self.stats[key] = self.stats.get(key, 0) + amount

    def merge_stats(self, other) -> None:
        for key in (*COUNTERS, *DURATIONS):
            self.count(key, other.stats.get(key, 0))

    def snapshot(self, source: str = '', new_leads: int = 0) -> dict:
        elapsed = max(0, time.perf_counter() - self._started)
        attempted = self.stats.get('cards_attempted', 0)
        return {
            **self.stats, 'source': source, 'new_leads': new_leads,
            'elapsed_seconds': round(elapsed, 3),
            'avg_card_seconds': round(self.stats.get('card_seconds', 0) / attempted, 3) if attempted else 0,
            'leads_per_minute': round(new_leads * 60 / elapsed, 3) if elapsed else 0,
        }
