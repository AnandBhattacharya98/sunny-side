"""A broad, public job scan that feeds the homepage's live numbers and map.

Without it the homepage only counts jobs Sunny Side found for the people who use it, which made
"Hiring across India" mostly mirror a handful of boards (Bengaluru product roles) and showed
"0 new this week" whenever nobody had refreshed. This scan searches LinkedIn's public job feed for
common role families in India's main cities and keeps only what the homepage needs: company,
title, place and when it was first seen. It is never added to anyone's board.

Each run covers a rotating slice of (role, city) pairs, so one run stays short and polite and the
whole grid is covered every few days. It runs from the daily cron (flag `market_scan`).
"""
import time
from datetime import datetime, timedelta

ROLES = [
    "software engineer", "data analyst", "product manager", "designer", "marketing",
    "sales", "customer support", "human resources", "accountant", "operations", "fresher",
]
CITIES = ["Bengaluru", "Hyderabad", "Mumbai", "Pune", "Gurugram", "Noida", "Delhi", "Chennai", "Kolkata", "Ahmedabad"]
PAIRS_PER_RUN = 30
PER_SEARCH = 25
PAUSE_SECONDS = 1.5
KEEP_DAYS = 45


def migrate(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS market_jobs (
            ref        TEXT PRIMARY KEY,
            company    TEXT,
            title      TEXT,
            location   TEXT,
            source     TEXT,
            scraped_at TEXT,
            seen_at    TEXT
        )
    """)
    conn.commit()


def pairs_for_run(run_index: int, size: int = PAIRS_PER_RUN) -> list[tuple[str, str]]:
    grid = [(r, c) for c in CITIES for r in ROLES]
    start = (run_index * size) % len(grid)
    return [grid[(start + i) % len(grid)] for i in range(min(size, len(grid)))]


def save(conn, results: list[dict], now: datetime | None = None) -> int:
    """Adds new listings (scraped_at = first seen) and refreshes seen_at on known ones. Returns new count."""
    now_s = (now or datetime.now()).isoformat()
    added = 0
    for j in results:
        ref = (j.get("ref") or j.get("url") or "").strip()
        if not ref or not j.get("title") or not j.get("company"):
            continue
        if conn.execute("SELECT 1 FROM market_jobs WHERE ref = ?", (ref,)).fetchone():
            conn.execute("UPDATE market_jobs SET seen_at = ? WHERE ref = ?", (now_s, ref))
            continue
        conn.execute("INSERT INTO market_jobs (ref, company, title, location, source, scraped_at, seen_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (ref, j["company"].strip(), j["title"].strip(), (j.get("location") or "").strip(),
                      j.get("source") or "linkedin", now_s, now_s))
        added += 1
    conn.commit()
    return added


def prune(conn, now: datetime | None = None) -> None:
    cutoff = ((now or datetime.now()) - timedelta(days=KEEP_DAYS)).isoformat()
    conn.execute("DELETE FROM market_jobs WHERE seen_at < ?", (cutoff,))
    conn.commit()


def run(conn_factory, search=None, now: datetime | None = None, pause: float = PAUSE_SECONDS) -> dict:
    """One scan. search(query, location, limit, days) defaults to scraper.search_linkedin."""
    if search is None:
        from scraper import search_linkedin

        def search(q, loc, limit, days):
            return search_linkedin(q, location=loc, limit=limit, days=days)
    now = now or datetime.now()
    run_index = int(now.timestamp() // 86400)  # one slice per day
    searched = added = failed = 0
    conn = conn_factory()
    try:
        migrate(conn)
        for role, city in pairs_for_run(run_index):
            try:
                found = search(role, f"{city}, India", PER_SEARCH, 7)
            except Exception as e:
                failed += 1
                print(f"[market scan] {role} in {city} failed: {e}")
                continue
            searched += 1
            added += save(conn, found, now=now)
            if pause:
                time.sleep(pause)
        prune(conn, now=now)
    finally:
        conn.close()
    print(f"[market scan] {searched} searches, {added} new listings, {failed} failed")
    return {"searched": searched, "added": added, "failed": failed}
