"""Landing page fixes from the Dec 2026 headline research: the broad public job scan behind the live
numbers, the read-only inbox promise (and the code that keeps it true), the FAQ, link previews,
and the scheduled jobs that keep the site awake and the numbers fresh."""
import os
import re
from datetime import datetime, timedelta

import pytest

import dashboard
import email_scraper
import flags
import home_stats
import market_scan
from db import get_conn, DB_PATH, init_db

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def conn():
    init_db(DB_PATH)
    c = get_conn(DB_PATH)
    c.execute("DELETE FROM market_jobs")
    c.execute("DELETE FROM feature_flags")
    c.commit()
    flags.clear_cache()
    home_stats.clear_cache()
    yield c
    c.execute("DELETE FROM market_jobs")
    c.execute("DELETE FROM feature_flags")
    c.commit()
    c.close()
    flags.clear_cache()
    home_stats.clear_cache()


def job(n, title="Data Analyst", company="Acme", location="Pune, Maharashtra, India"):
    return {"source": "linkedin", "ref": f"https://www.linkedin.com/jobs/view/{n}", "url": "x",
            "title": title, "company": company, "location": location}


def test_pairs_rotate_over_the_whole_grid():
    grid = len(market_scan.ROLES) * len(market_scan.CITIES)
    seen = set()
    for day in range(0, grid // market_scan.PAIRS_PER_RUN + 2):
        seen.update(market_scan.pairs_for_run(day))
    assert len(seen) == grid


def test_save_keeps_first_seen_and_refreshes_seen_at(conn):
    t1 = datetime.now() - timedelta(days=10)
    assert market_scan.save(conn, [job(1), job(2), {"title": "", "company": "x", "ref": "r"}], now=t1) == 2
    assert market_scan.save(conn, [job(1)]) == 0
    scraped, seen = conn.execute("SELECT scraped_at, seen_at FROM market_jobs WHERE ref LIKE ?", ("%/1",)).fetchone()
    assert scraped < seen


def test_run_uses_search_and_survives_failures(conn):
    calls = []

    def search(q, loc, limit, days):
        calls.append((q, loc))
        if len(calls) == 2:
            raise RuntimeError("blocked")
        return [job(len(calls), title=q.title(), location=loc)]

    out = market_scan.run(lambda: get_conn(DB_PATH), search=search, pause=0)
    assert out["failed"] == 1 and out["searched"] == len(calls) - 1 and out["added"] == len(calls) - 1
    assert all(loc.endswith(", India") for _, loc in calls)


def test_homepage_counts_include_the_scan(conn):
    market_scan.save(conn, [job(10, company="Infosys"), job(11, "Sales Executive", "Infosys", "Chennai, India")])
    d = home_stats.compute(conn)
    assert d["new_this_week"] >= 2
    assert "Chennai" in [c["name"] for c in d["cities"]]
    assert any(p["company"] == "Infosys" for p in d["pins"])


def test_scan_listings_never_show_links(conn):
    conn.execute("INSERT INTO feature_flags (key, state) VALUES ('home_refresh', 'on')")
    conn.commit()
    flags.clear_cache()
    market_scan.save(conn, [job(20 + i, company=f"Co{i}") for i in range(12)])
    page = dashboard.app.test_client().get("/").get_data(as_text=True)
    assert "Co3" in page
    assert "linkedin.com/jobs/view" not in page


def test_zero_new_this_week_is_hidden(conn, monkeypatch):
    conn.execute("INSERT INTO feature_flags (key, state) VALUES ('home_refresh', 'on')")
    conn.commit()
    flags.clear_cache()
    real = home_stats.get

    def zero(factory):
        d = dict(real(factory))
        d.update(show=True, roles=max(d["roles"], 12), new_this_week=0)
        return d
    monkeypatch.setattr(home_stats, "get", zero)
    page = dashboard.app.test_client().get("/").get_data(as_text=True)
    assert "open roles found" in page
    assert "new this week" not in page


def test_landing_explains_inbox_access_and_has_faq():
    page = dashboard.app.test_client().get("/").get_data(as_text=True)
    assert 'id="faq"' in page and 'href="#faq"' in page
    assert "Read-only inbox access" in page
    assert "Does Sunny Side read all my email?" in page
    assert "Gmail only for now" in page


def test_link_preview_tags():
    page = dashboard.app.test_client().get("/").get_data(as_text=True)
    img = re.search(r'<meta property="og:image" content="([^"]+)"', page).group(1)
    assert img.endswith("/static/site/og-image.png") and img.startswith("http")
    assert 'name="twitter:card" content="summary_large_image"' in page
    assert dashboard.app.test_client().get("/static/site/og-image.png").status_code == 200


def test_inbox_sync_is_read_only():
    src = open(os.path.join(ROOT, "email_scraper.py")).read()
    assert "RFC822" not in src  # fetching RFC822 marks a mail as read
    assert "BODY.PEEK[]" in src
    for call in re.findall(r"mail\.select\(([^)]*)\)", src):
        assert "readonly=True" in call, call


def test_inbox_sync_never_marks_mail_read(conn, monkeypatch):
    """Drive the sync against a fake IMAP server and check every call it makes."""
    log = []

    class FakeIMAP:
        def __init__(self, server):
            pass

        def login(self, u, p):
            log.append(("login",))

        def select(self, box, readonly=False):
            log.append(("select", box, readonly))
            return ("NO", None) if "All Mail" in box else ("OK", None)

        def search(self, *a):
            return ("OK", [b"1"])

        def fetch(self, i, what):
            log.append(("fetch", what))
            return ("OK", [(b"1", b"Subject: hi\r\nFrom: a@b.com\r\n\r\nhello")])

        def store(self, *a):
            log.append(("store",))

        def logout(self):
            pass

    monkeypatch.setattr(email_scraper.imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(email_scraper, "get_user_secrets", lambda c, uid: {"imap_email": "a@b.com", "imap_password": "pw"})
    conn.execute("DELETE FROM jobs WHERE user_id = 987654")
    conn.execute("INSERT INTO jobs (job_id, title, company, status, user_id) VALUES ('ro_1', 'PM', 'Acme', 'applied', 987654)")
    conn.commit()
    try:
        email_scraper.sync_job_statuses_from_email(DB_PATH, user_id=987654)
    finally:
        conn.execute("DELETE FROM jobs WHERE user_id = 987654")
        conn.commit()
    assert all(e[2] for e in log if e[0] == "select")
    assert ("fetch", "(BODY.PEEK[])") in log
    assert ("store",) not in log


def test_cookie_banner_has_a_short_phone_version():
    js = open(os.path.join(ROOT, "static/site/consent.js")).read()
    css = open(os.path.join(ROOT, "static/site/site.css")).read()
    assert "ss-cc-short" in js and "ss-cc-long" in js
    assert ".ss-cc-long { display: none; }" in css


def test_scheduled_workflow_keeps_site_awake_and_runs_daily():
    wf = open(os.path.join(ROOT, ".github/workflows/scheduled.yml")).read()
    assert "/healthz" in wf and "/api/cron/daily-recommendations" in wf
    assert "secrets.CRON_SECRET" in wf and "X-Cron-Token" in wf


def test_daily_run_does_the_scan_unless_switched_off(conn, monkeypatch):
    ran = []
    monkeypatch.setattr(market_scan, "run", lambda *a, **k: ran.append(1) or {})
    monkeypatch.setattr(dashboard, "run_user_sync", lambda *a, **k: None)
    monkeypatch.setattr(dashboard, "send_email_digest", lambda *a, **k: None)
    monkeypatch.setattr(dashboard, "send_weekly_summary_if_due", lambda *a, **k: None)
    dashboard.run_daily_recommendations()
    assert ran == [1]
    conn.execute("INSERT INTO feature_flags (key, state) VALUES ('market_scan', 'off')")
    conn.commit()
    flags.clear_cache()
    dashboard.run_daily_recommendations()
    assert ran == [1]
