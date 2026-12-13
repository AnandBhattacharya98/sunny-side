"""Playful pipeline board (feature switch "fun_board"): colourful columns, Sunny's journey strip,
friendly empty columns and small celebrations. Admin-only until it's switched on for everyone."""
import os

import pytest

import dashboard
import flags
from auth import hash_password
from db import get_conn, DB_PATH, init_db

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UID = 731


@pytest.fixture(autouse=True)
def conn():
    init_db(DB_PATH)
    c = get_conn(DB_PATH)
    c.execute("DELETE FROM feature_flags")
    c.execute("DELETE FROM users WHERE id = ?", (UID,))
    c.execute("INSERT INTO users (id, username, password_hash, name, resume_text) VALUES (?, ?, ?, 'Fun', 'resume')",
              (UID, "fun_user", hash_password("pw-fun-731")))
    c.execute("DELETE FROM jobs WHERE user_id = ?", (UID,))
    c.execute("INSERT INTO jobs (job_id, title, company, location, description, status, ai_score, user_id) VALUES "
              "('fb_hot', 'Product Lead', 'Acme', 'Pune', '', 'scored', 9.3, ?), "
              "('fb_app', 'Analyst', 'Beta', 'Pune', '', 'applied', 7, ?), "
              "('fb_int', 'PM', 'Gamma', 'Delhi', '', 'interviewing', 8, ?)", (UID, UID, UID))
    c.commit()
    flags.clear_cache()
    dashboard._disabled_cache.clear()
    yield c
    c.execute("DELETE FROM feature_flags")
    c.execute("DELETE FROM jobs WHERE user_id = ?", (UID,))
    c.commit()
    c.close()
    flags.clear_cache()


def board_html():
    c = dashboard.app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = UID
        s["username"] = "fun_user"
    return c.get("/").get_data(as_text=True)


def test_ships_admin_only():
    assert flags.FLAGS["fun_board"].default == "admin"
    html = board_html()
    assert "fb-journey" not in html and "fun-board.css" not in html and "fb-on" not in html


def test_switched_on_the_board_gets_sunny_and_colours(conn):
    flags.set_state(conn, "fun_board", "on")
    html = board_html()
    assert "/static/board/fun-board.css" in html and "/static/board/fun-board.js" in html
    assert 'class="board fb-on"' in html
    strip = html[html.index('class="fb-journey"'):html.index("</section>", html.index('class="fb-journey"'))]
    # Sunny's line follows the furthest stage: an interview beats an application
    assert 'data-mood="happy"' in strip and "1 interview in play" in strip
    # Each stop says how many jobs it holds and jumps to its column
    assert 'data-col="applied"' in strip and "Applied: 1 job. Show this column" in strip
    assert 'aria-hidden="true"' in strip.split('class="fb-sunny"')[1][:60]


def test_mood_for_an_empty_board(conn):
    conn.execute("DELETE FROM jobs WHERE user_id = ?", (UID,))
    conn.commit()
    flags.set_state(conn, "fun_board", "on")
    assert "Your board is empty" in board_html()


def test_files_respect_reduce_motion_and_never_block_a_move():
    css = open(os.path.join(ROOT, "static/board/fun-board.css"), encoding="utf-8").read()
    js = open(os.path.join(ROOT, "static/board/fun-board.js"), encoding="utf-8").read()
    reduce_block = css[css.index("@media (prefers-reduced-motion: reduce)"):]
    for sel in (".fb-journey", ".fb-sunny", ".fb-stop.has .fb-stop-btn", ".fb-on .col.fb-flash"):
        assert sel in reduce_block, sel
    assert "prefers-reduced-motion: reduce" in js and "disableForReducedMotion: true" in js
    assert "return out;" in js and "return move.apply(this, arguments);" in js
    # Same performance rules as the rest of the motion layer: nothing loops forever
    assert "infinite" not in css
    # The site opens in light unless you chose dark; never follow the device
    assert "prefers-color-scheme" not in css


def test_backdrop_on_every_signed_in_page(conn):
    flags.set_state(conn, "fun_board", "on")
    c = dashboard.app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = UID
        s["username"] = "fun_user"
    for path in ("/", "/find", "/progress", "/emails"):
        html = c.get(path).get_data(as_text=True)
        assert '<main class="main fb-bg">' in html, path
        assert "/static/board/fun-board.css" in html, path
    # The board's script only loads on the board
    assert "fun-board.js" not in c.get("/progress").get_data(as_text=True)


def test_board_has_no_followup_panel_and_a_calm_palette(conn):
    # AB (Dec 2026): the "Worth a follow-up" panel took too much room, and the board should look professional
    flags.set_state(conn, "fun_board", "on")
    html = board_html()
    assert "Worth a follow-up" not in html and "followup-strip" not in html and "loadFollowups" not in html
    css = open(os.path.join(ROOT, "static/board/fun-board.css"), encoding="utf-8").read()
    for loud in ("#FF6B3D", "#8B5CF6", "#3B82F6", "#22C55E", "--fb-e"):
        assert loud not in css, loud
