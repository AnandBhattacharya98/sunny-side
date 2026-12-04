"""
db.py — Single source of truth for database setup and helpers.
All tables are created here; every module imports from here.
"""

import functools
import sqlite3
import time
import os

DB_PATH = os.getenv("DB_PATH", "jobs.db")
if not os.path.isabs(DB_PATH):
    base_dir = os.path.dirname(os.path.abspath(__file__))
    DB_PATH = os.path.join(base_dir, DB_PATH)

DATABASE_URL = os.getenv("DATABASE_URL")
IS_POSTGRES = bool(DATABASE_URL)

if IS_POSTGRES:
    import threading
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool

    class DictRowWrapper:
        def __init__(self, tuple_data, keys):
            self.tuple_data = tuple_data
            self._keys = keys
            self.dict_data = dict(zip(keys, tuple_data))

        def __getitem__(self, key):
            if isinstance(key, int):
                return self.tuple_data[key]
            return self.dict_data[key]

        def keys(self):
            return self._keys

        def get(self, key, default=None):
            return self.dict_data.get(key, default)

    class PgCursorWrapper:
        def __init__(self, cursor):
            self.cursor = cursor
            self._lastrowid = None

        def execute(self, query, params=None):
            # Normalize whitespace/newlines for robust pattern matching
            query = " ".join(query.split())

            if params is not None:
                query = query.replace('?', '%s')
            
            query = query.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
            query = query.replace("integer primary key autoincrement", "serial primary key")
            query = query.replace("REAL", "DOUBLE PRECISION")
            query = query.replace("real", "DOUBLE PRECISION")
            
            if "INSERT OR IGNORE INTO users" in query:
                query = query.replace("INSERT OR IGNORE INTO users", "INSERT INTO users") + " ON CONFLICT (id) DO NOTHING"
            elif "INSERT OR IGNORE INTO jobs" in query:
                query = query.replace("INSERT OR IGNORE INTO jobs", "INSERT INTO jobs") + " ON CONFLICT (job_id) DO NOTHING"
            elif "INSERT OR IGNORE INTO cover_letters" in query:
                query = query.replace("INSERT OR IGNORE INTO cover_letters", "INSERT INTO cover_letters") + " ON CONFLICT (job_id) DO NOTHING"
            elif "INSERT OR IGNORE INTO tailored_resumes" in query:
                query = query.replace("INSERT OR IGNORE INTO tailored_resumes", "INSERT INTO tailored_resumes") + " ON CONFLICT (job_id) DO NOTHING"
            elif "INSERT OR IGNORE" in query:
                query = query.replace("INSERT OR IGNORE", "INSERT")

            if "INSERT OR REPLACE INTO cover_letters" in query:
                query = query.replace("INSERT OR REPLACE INTO cover_letters", "INSERT INTO cover_letters") + " ON CONFLICT (job_id) DO UPDATE SET subject = EXCLUDED.subject, body = EXCLUDED.body, linkedin_note = EXCLUDED.linkedin_note, created_at = EXCLUDED.created_at, user_id = EXCLUDED.user_id"
            elif "INSERT OR REPLACE INTO application_notes" in query:
                query = query.replace("INSERT OR REPLACE INTO application_notes", "INSERT INTO application_notes") + " ON CONFLICT (job_id) DO UPDATE SET note = EXCLUDED.note, linkedin_note = EXCLUDED.linkedin_note, user_id = EXCLUDED.user_id"
            elif "INSERT OR REPLACE INTO tailored_resumes" in query:
                query = query.replace("INSERT OR REPLACE INTO tailored_resumes", "INSERT INTO tailored_resumes") + " ON CONFLICT (job_id) DO UPDATE SET resume_content = EXCLUDED.resume_content, created_at = EXCLUDED.created_at, user_id = EXCLUDED.user_id"
            elif "INSERT OR REPLACE INTO interview_prep" in query:
                query = query.replace("INSERT OR REPLACE INTO interview_prep", "INSERT INTO interview_prep") + " ON CONFLICT (job_id) DO UPDATE SET quick_questions = EXCLUDED.quick_questions, deep_questions = EXCLUDED.deep_questions, created_at = EXCLUDED.created_at, user_id = EXCLUDED.user_id"

            if "PRAGMA table_info" in query:
                import re
                match = re.search(r"table_info\((.*?)\)", query)
                if match:
                    table_name = match.group(1).replace("'", "").replace('"', '').strip()
                    query = f"SELECT 0, column_name FROM information_schema.columns WHERE table_name = '{table_name}'"
                    params = None

            is_insert_user = "INSERT INTO users" in query
            if is_insert_user and "RETURNING id" not in query:
                query += " RETURNING id"

            if params is not None:
                self.cursor.execute(query, params)
            else:
                self.cursor.execute(query)

            if is_insert_user:
                try:
                    row = self.cursor.fetchone()
                    if row:
                        self._lastrowid = row[0]
                except Exception:
                    pass

            return self

        def fetchone(self):
            try:
                row = self.cursor.fetchone()
                if row is not None:
                    keys = [desc[0] for desc in self.cursor.description]
                    return DictRowWrapper(tuple(row), keys)
            except Exception:
                pass
            return None

        def fetchall(self):
            try:
                rows = self.cursor.fetchall()
                if rows:
                    keys = [desc[0] for desc in self.cursor.description]
                    return [DictRowWrapper(tuple(r), keys) for r in rows]
            except Exception:
                pass
            return []

        @property
        def lastrowid(self):
            return self._lastrowid

        def __iter__(self):
            return iter(self.fetchall())

        def __getattr__(self, name):
            return getattr(self.cursor, name)

    class PgConnectionWrapper:
        def __init__(self, conn, pool=None):
            self.conn = conn
            self._pool = pool
            self._released = False

        def cursor(self):
            return PgCursorWrapper(self.conn.cursor(cursor_factory=psycopg2.extras.DictCursor))

        def execute(self, query, params=None):
            cur = self.cursor()
            cur.execute(query, params)
            return cur

        def executescript(self, script_str):
            cur = self.cursor()
            cur.execute(script_str)
            self.commit()

        def commit(self):
            self.conn.commit()

        def rollback(self):
            self.conn.rollback()

        def close(self):
            if self._released:
                return
            self._released = True
            if self._pool is None:
                self.conn.close()
                return
            # Hand the connection back clean, or drop it if it broke
            broken = bool(self.conn.closed)
            if not broken:
                try:
                    self.conn.rollback()
                except psycopg2.Error:
                    broken = True
            try:
                self._pool.putconn(self.conn, close=broken)
            except psycopg2.pool.PoolError:
                self.conn.close()

        def __del__(self):
            # A caller that forgets close() must not leak a pooled connection
            try:
                self.close()
            except Exception:
                pass

        def __getattr__(self, name):
            return getattr(self.conn, name)

    # One pool per process. Gunicorn forks workers, and a connection must never be
    # shared across processes, so a new pool is made whenever the pid changes.
    DB_POOL_MAX = int(os.getenv("DB_POOL_MAX", "8"))
    # psycopg2 only keeps this many idle connections open; extras are closed on return.
    # Matches gunicorn's 4 threads per worker.
    DB_POOL_IDLE = min(int(os.getenv("DB_POOL_IDLE", "4")), DB_POOL_MAX)
    _pool = None
    _pool_pid = None
    _pool_lock = threading.Lock()

    def _get_pool():
        global _pool, _pool_pid
        with _pool_lock:
            if _pool is None or _pool_pid != os.getpid():
                _pool = psycopg2.pool.ThreadedConnectionPool(DB_POOL_IDLE, DB_POOL_MAX, DATABASE_URL)
                _pool_pid = os.getpid()
            return _pool

    def _checkout():
        """A live pooled connection, or a direct one when the pool is full."""
        pool = _get_pool()
        for _ in range(2):
            try:
                raw = pool.getconn()
            except psycopg2.pool.PoolError:
                break
            try:
                if raw.closed:
                    raise psycopg2.InterfaceError("closed")
                # The server may have dropped an idle connection; check before handing it out
                with raw.cursor() as cur:
                    cur.execute("SELECT 1")
                raw.rollback()
                return PgConnectionWrapper(raw, pool)
            except psycopg2.Error:
                pool.putconn(raw, close=True)
        return PgConnectionWrapper(psycopg2.connect(DATABASE_URL))


def get_conn(db_path: str = DB_PATH):
    if IS_POSTGRES:
        return _checkout()
    else:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn


def migrate_db(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT UNIQUE,
            password_hash TEXT,
            resume_text   TEXT,
            imap_email    TEXT,
            imap_password TEXT,
            gemini_api_key TEXT,
            linkedin_profile TEXT,
            created_at    TEXT
        );
    """)
    conn.commit()
    
    _ensure_admin(conn)

    tables = ["jobs", "contacts", "cover_letters", "application_notes", "application_timeline", "received_emails", "tailored_resumes"]
    for t in tables:
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({t})").fetchall()]
        if columns and "user_id" not in columns:
            conn.execute(f"ALTER TABLE {t} ADD COLUMN user_id INTEGER DEFAULT 1;")
            conn.commit()
            
    # Migrate users table columns if needed
    user_cols = [row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()]
    for col in ["imap_email", "imap_password", "gemini_api_key", "linkedin_profile", "name", "designation", "resume_filename", "resume_profile_json", "last_scraped_at", "email", "auth_provider"]:
        if col not in user_cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT;")
            conn.commit()
    if "share_profile" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN share_profile INTEGER DEFAULT 0;")
        conn.commit()
        
    for col, ctype, default in [
        ("weight_thumbs_up", "REAL", "1.0"),
        ("weight_applied", "REAL", "1.0"),
        ("weight_thumbs_down", "REAL", "-1.0"),
        ("weight_rejected", "REAL", "-1.5")
    ]:
        if col not in user_cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ctype} DEFAULT {default};")
            conn.commit()
        
    # Migrate jobs table columns if needed
    jobs_cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    if "feedback" not in jobs_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN feedback INTEGER DEFAULT 0;")
        conn.commit()
        
    for col in ["matched_skills", "missing_skills"]:
        if col not in jobs_cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT;")
            conn.commit()

    # Alter jobs table for daily picks and interview stage tracking
    for col, ctype, default in [
        ("is_daily_pick", "INTEGER", "0"),
        ("picked_at", "TEXT", "NULL"),
        ("interview_round", "TEXT", "NULL"),
        ("interview_round_updated_at", "TEXT", "NULL"),
        ("followup_snoozed_until", "TEXT", "NULL"),
        ("closed_at", "TEXT", "NULL"),
        ("closed_checked_at", "TEXT", "NULL"),
        ("interview_at", "TEXT", "NULL")
    ]:
        if col not in jobs_cols:
            alter_q = f"ALTER TABLE jobs ADD COLUMN {col} {ctype}"
            if default != "NULL":
                alter_q += f" DEFAULT {default}"
            conn.execute(alter_q)
            conn.commit()

    # Alter users table for recommendations configurations
    for col, ctype, default in [
        ("daily_recs_enabled", "INTEGER", "1"),
        ("daily_recs_min_score", "REAL", "7.5"),
        ("daily_recs_time", "TEXT", "'07:30'"),
        ("last_digest_read_at", "TEXT", "NULL"),
        ("weekly_summary_sent_at", "TEXT", "NULL")
    ]:
        if col not in user_cols:
            alter_q = f"ALTER TABLE users ADD COLUMN {col} {ctype}"
            if default != "NULL":
                alter_q += f" DEFAULT {default}"
            conn.execute(alter_q)
            conn.commit()

    # Create interview_prep table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS interview_prep (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT UNIQUE,
            quick_questions TEXT,
            deep_questions TEXT,
            created_at TEXT,
            user_id INTEGER DEFAULT 1
        );
    """)
    conn.commit()

    # YouTube videos for each skill gap, shared across jobs and users (see learning_videos.py)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS skill_videos (
            skill_key TEXT PRIMARY KEY,
            videos TEXT,
            fetched_at TEXT
        );
    """)
    conn.commit()

    # Call log (calls.py): phone calls logged over the API, and practice recruiter-screen voice calls
    conn.execute("""
        CREATE TABLE IF NOT EXISTS calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            caller_name TEXT NOT NULL,
            phone_number TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'completed',
            duration_seconds INTEGER NOT NULL DEFAULT 0,
            summary TEXT,
            kind TEXT NOT NULL DEFAULT 'logged',
            transcript TEXT,
            created_at TEXT NOT NULL
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_user_created ON calls (user_id, created_at)")
    conn.commit()
    # Mock interviews (interview.py): the scored report, and which job a call was about
    call_cols = [row[1] for row in conn.execute("PRAGMA table_info(calls)").fetchall()]
    for col in ("report", "job_id"):
        if col not in call_cols:
            conn.execute(f"ALTER TABLE calls ADD COLUMN {col} TEXT;")
            conn.commit()
    # Phone practice (phone_practice.py): one-time codes a caller types to say who they are
    conn.execute("""
        CREATE TABLE IF NOT EXISTS phone_codes (
            code_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            role TEXT,
            company TEXT,
            expires_at TEXT NOT NULL
        );
    """)
    conn.commit()
    user_cols = [row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()]
    for col in ("calls_api_key_hash", "calls_api_key_hint"):
        if col not in user_cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT;")
            conn.commit()

    # Admin console: sign-in history and the switch that turns an account off
    for col, ctype in (("last_login_at", "TEXT"), ("login_count", "INTEGER DEFAULT 0"), ("disabled", "INTEGER DEFAULT 0")):
        if col not in user_cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ctype};")
            conn.commit()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS login_events (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER,
            username   TEXT,
            method     TEXT,
            success    INTEGER,
            ip         TEXT,
            user_agent TEXT,
            created_at TEXT
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_login_events_created ON login_events (created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_login_events_user ON login_events (user_id)")
    conn.commit()

    # Recruiter accounts and their job posts (recruiter.py)
    import recruiter
    recruiter.migrate(conn)

    # Learn: courses on the skills a resume is missing (learning.py)
    import learning
    learning.migrate(conn)

    # Feature flags switched from the Admin Console (flags.py)
    import flags
    flags.migrate(conn)

    # Public job scan behind the homepage's live numbers (market_scan.py)
    import market_scan
    market_scan.migrate(conn)

    _encrypt_legacy_secrets(conn)
    _run_once(conn, "2026-10-reset-landing-wall-optin", _reset_landing_wall_optin)
    _run_once(conn, "2026-10-drop-default-pm-title", _drop_default_pm_title)
    _run_once(conn, "2026-11-repair-livekit-mojibake", _repair_livekit_mojibake)

    if IS_POSTGRES:
        seq_tables = ["users", "jobs", "contacts", "cover_letters", "application_timeline", "received_emails", "tailored_resumes", "interview_prep", "calls", "login_events", "courses"]
        for t in seq_tables:
            try:
                conn.execute(f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), COALESCE(max(id), 1)) FROM {t}")
                conn.commit()
            except Exception as e:
                pass



def _ensure_admin(conn) -> None:
    """Seeds the admin account (id 1) and keeps its password off the old 'admin' default.
    ADMIN_PASSWORD, when set, is applied on every startup."""
    from auth import hash_password, verify_password
    from datetime import datetime
    import secrets

    admin_pw = os.getenv("ADMIN_PASSWORD", "").strip()
    row = conn.execute("SELECT password_hash FROM users WHERE id = 1").fetchone()
    if not row:
        generated = not admin_pw
        pw = admin_pw or secrets.token_urlsafe(12)
        conn.execute(
            "INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (1, ?, ?, ?)",
            ("admin", hash_password(pw), datetime.now().isoformat())
        )
        conn.commit()
        if generated:
            print(f"Created admin account. Username: admin  Password: {pw}  (set ADMIN_PASSWORD to choose your own)")
        return

    current_hash = row[0] or ""
    if admin_pw:
        if not verify_password(admin_pw, current_hash):
            conn.execute("UPDATE users SET password_hash = ? WHERE id = 1", (hash_password(admin_pw),))
            conn.commit()
    elif verify_password("admin", current_hash):
        pw = secrets.token_urlsafe(12)
        conn.execute("UPDATE users SET password_hash = ? WHERE id = 1", (hash_password(pw),))
        conn.commit()
        print(f"Admin still had the default password 'admin'; it has been replaced. New password: {pw}  "
              f"(set ADMIN_PASSWORD to choose your own)")


def _repair_livekit_mojibake(conn) -> None:
    """Text written by LiveKit's model before Nov 17 2026 was decoded as ISO-8859-1, so curly quotes and dashes
    were saved as "â€\x99" and the like. Repairs the saved courses and mock interview reports."""
    from livekit_llm import repair_json_text
    for table, key, cols in (("courses", "id", ("outline", "lessons", "final_quiz")), ("calls", "id", ("report",))):
        try:
            rows = conn.execute(f"SELECT {key}, {', '.join(cols)} FROM {table}").fetchall()
        except Exception:
            conn.rollback()
            continue
        for row in rows:
            changes = {c: repair_json_text(row[i + 1]) for i, c in enumerate(cols)
                       if row[i + 1] and repair_json_text(row[i + 1]) != row[i + 1]}
            if changes:
                conn.execute(f"UPDATE {table} SET {', '.join(c + ' = ?' for c in changes)} WHERE {key} = ?",
                             list(changes.values()) + [row[0]])
    conn.commit()


def _run_once(conn, key: str, fn) -> None:
    """Runs a one-time data fix and records it in app_meta so it never repeats."""
    conn.execute("CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    if conn.execute("SELECT 1 FROM app_meta WHERE key = ?", (key,)).fetchone():
        return
    fn(conn)
    from datetime import datetime
    try:
        conn.execute("INSERT INTO app_meta (key, value) VALUES (?, ?)", (key, datetime.now().isoformat()))
        conn.commit()
    except Exception:
        # Another worker recorded it at the same moment; the fix itself is idempotent
        conn.rollback()


def _reset_landing_wall_optin(conn) -> None:
    """Social sign-ins used to be added to the public landing page automatically, and the
    signup checkbox was pre-ticked. Hide everyone once; people can opt back in from settings."""
    conn.execute("UPDATE users SET share_profile = 0 WHERE share_profile = 1")
    conn.commit()


def _drop_default_pm_title(conn) -> None:
    """Signup used to fill in "Product Manager" when the job title was left blank, so people
    with other resumes only ever got PM jobs. Clear that default where the resume isn't about
    product work, so their search comes from the resume (roles.py), and drop the untouched
    PM suggestions; the next refresh or daily run brings jobs that fit."""
    rows = conn.execute(
        "SELECT id FROM users WHERE designation = ? AND COALESCE(resume_text, '') <> '' "
        "AND LOWER(resume_text) NOT LIKE ?", ("Product Manager", "%product%")).fetchall()
    for (uid,) in rows:
        conn.execute("UPDATE users SET designation = '' WHERE id = ?", (uid,))
        conn.execute("DELETE FROM jobs WHERE user_id = ? AND status = 'new' AND COALESCE(feedback, 0) = 0", (uid,))
    conn.commit()
    if rows:
        print(f"Cleared the default 'Product Manager' title for {len(rows)} user(s) whose resume is about other work")


def _encrypt_legacy_secrets(conn) -> None:
    """One-time upgrade: encrypt credentials that were stored in plain text."""
    from crypto_util import encrypt_secret, ENC_PREFIX
    rows = conn.execute("SELECT id, imap_password, gemini_api_key FROM users").fetchall()
    for r in rows:
        uid, imap_pw, gem_key = r[0], r[1], r[2]
        updates = {}
        if imap_pw and not imap_pw.startswith(ENC_PREFIX):
            updates["imap_password"] = encrypt_secret(imap_pw)
        if gem_key and not gem_key.startswith(ENC_PREFIX):
            updates["gemini_api_key"] = encrypt_secret(gem_key)
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(f"UPDATE users SET {sets} WHERE id = ?", (*updates.values(), uid))
            conn.commit()


def get_user_secrets(conn, user_id: int) -> dict:
    """Decrypted imap_email / imap_password / gemini_api_key for one user."""
    from crypto_util import decrypt_secret
    row = conn.execute("SELECT imap_email, imap_password, gemini_api_key FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        return {"imap_email": "", "imap_password": "", "gemini_api_key": ""}
    return {
        "imap_email": row[0] or "",
        "imap_password": decrypt_secret(row[1] or ""),
        "gemini_api_key": decrypt_secret(row[2] or ""),
    }


_migrated = set()
MIGRATION_LOCK_ID = 7106423  # any fixed number; names the Postgres advisory lock that startup migrations hold
MIGRATION_LOCK_TIMEOUT = int(os.getenv("MIGRATION_LOCK_TIMEOUT", "30"))


def init_db(db_path: str = DB_PATH):
    conn = get_conn(db_path)
    if db_path in _migrated:
        return conn
    started = time.monotonic()
    if IS_POSTGRES:
        # Workers start together on every deploy, and on an empty database both would try to create
        # the same tables (one then crashes and gunicorn stops). Let one create and migrate while the
        # other waits, and give up instead of hanging if a table stays locked (the deploy then fails
        # and the previous version keeps serving).
        conn.execute(f"SET lock_timeout = '{MIGRATION_LOCK_TIMEOUT}s'")
        conn.execute("SELECT pg_advisory_lock(%s)" % MIGRATION_LOCK_ID)
        conn.commit()
        try:
            _create_and_migrate(conn)
        finally:
            conn.rollback()
            conn.execute("SELECT pg_advisory_unlock(%s)" % MIGRATION_LOCK_ID)
            conn.execute("RESET lock_timeout")
            conn.commit()
    else:
        _create_and_migrate(conn)
    _migrated.add(db_path)
    print(f"Database ready in {time.monotonic() - started:.1f}s", flush=True)
    return conn


SCHEMA_KEY = "schema_fingerprint"


@functools.lru_cache(maxsize=None)
def _schema_fingerprint() -> str:
    """Changes whenever the table-creating or migration code changes. Worked out once per process."""
    import hashlib
    import inspect
    import recruiter
    import learning
    import flags
    import market_scan
    parts = [inspect.getsource(f) for f in (_create_tables, migrate_db, recruiter.migrate, learning.migrate, flags.migrate,
                                            market_scan.migrate)]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def _create_and_migrate(conn) -> None:
    """Creates and migrates the tables, unless this exact schema code already ran against this database.
    Then only the admin password is applied, so a restart costs a couple of queries instead of ~100
    (about 18 seconds against a remote Postgres)."""
    fingerprint = _schema_fingerprint()
    try:
        row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (SCHEMA_KEY,)).fetchone()
    except Exception:
        conn.rollback()  # no app_meta yet: a new database
        row = None
    if row and row[0] == fingerprint:
        _ensure_admin(conn)
        return
    _create_tables(conn)
    migrate_db(conn)
    conn.execute("DELETE FROM app_meta WHERE key = ?", (SCHEMA_KEY,))
    conn.execute("INSERT INTO app_meta (key, value) VALUES (?, ?)", (SCHEMA_KEY, fingerprint))
    conn.commit()


def _create_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id        TEXT UNIQUE,
            title         TEXT,
            company       TEXT,
            location      TEXT,
            url           TEXT,
            description   TEXT,
            source        TEXT,
            posted_at     TEXT,
            scraped_at    TEXT,
            ai_score      REAL,
            ai_summary    TEXT,
            key_reqs      TEXT,
            status        TEXT DEFAULT 'new'
        );

        CREATE TABLE IF NOT EXISTS contacts (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id        TEXT,
            name          TEXT,
            title         TEXT,
            linkedin_url  TEXT,
            email         TEXT,
            found_at      TEXT
        );

        CREATE TABLE IF NOT EXISTS cover_letters (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id        TEXT UNIQUE,
            subject       TEXT,
            body          TEXT,
            linkedin_note TEXT,
            created_at    TEXT
        );

        CREATE TABLE IF NOT EXISTS application_notes (
            job_id        TEXT PRIMARY KEY,
            note          TEXT,
            linkedin_note TEXT
        );

        CREATE TABLE IF NOT EXISTS application_timeline (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id        TEXT,
            event         TEXT,
            created_at    TEXT
        );

        CREATE TABLE IF NOT EXISTS received_emails (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id        TEXT,
            sender        TEXT,
            subject       TEXT,
            body          TEXT,
            received_at   TEXT
        );

        CREATE TABLE IF NOT EXISTS password_resets (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER,
            token_hash    TEXT UNIQUE,
            expires_at    TEXT,
            used_at       TEXT
        );

        CREATE TABLE IF NOT EXISTS user_company_boards (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER,
            company       TEXT,
            ats           TEXT,
            board         TEXT,
            created_at    TEXT
        );

        CREATE TABLE IF NOT EXISTS tailored_resumes (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id        TEXT UNIQUE,
            resume_content TEXT,
            created_at    TEXT
        );
    """)
    conn.commit()


def job_exists(conn: sqlite3.Connection, job_id: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)
    ).fetchone())


def delete_user_data(conn, user_id: int) -> None:
    """Removes a user and everything stored for them. Rows keyed by job are matched through the user's jobs too,
    since some older rows carry the default user_id."""
    job_ids = [r[0] for r in conn.execute("SELECT job_id FROM jobs WHERE user_id = ?", (user_id,)).fetchall()]
    for table in ("application_timeline", "cover_letters", "application_notes", "tailored_resumes", "interview_prep",
                  "contacts", "received_emails"):
        conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
        for i in range(0, len(job_ids), 500):
            chunk = job_ids[i:i + 500]
            conn.execute(f"DELETE FROM {table} WHERE job_id IN ({','.join('?' * len(chunk))})", chunk)
    conn.execute("DELETE FROM jobs WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM password_resets WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM user_company_boards WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM calls WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM phone_codes WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM login_events WHERE user_id = ?", (user_id,))
    import recruiter
    recruiter.delete_recruiter_data(conn, user_id)
    import learning
    learning.delete_user_courses(conn, user_id)
    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    conn.commit()


LOGIN_HISTORY_DAYS = 180


def record_login(conn, user_id, username, method, success, ip="", user_agent="") -> None:
    """Adds a row to the sign-in history the admin console shows. A successful sign-in also
    updates the account's last-login time and count."""
    from datetime import datetime, timedelta
    import random
    now = datetime.now().isoformat()
    conn.execute(
        "INSERT INTO login_events (user_id, username, method, success, ip, user_agent, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, (username or "")[:120], method, 1 if success else 0, (ip or "")[:64], (user_agent or "")[:300], now),
    )
    if success and user_id:
        conn.execute("UPDATE users SET last_login_at = ?, login_count = COALESCE(login_count, 0) + 1 WHERE id = ?",
                     (now, user_id))
    if random.random() < 0.02:
        cutoff = (datetime.now() - timedelta(days=LOGIN_HISTORY_DAYS)).isoformat()
        conn.execute("DELETE FROM login_events WHERE created_at < ?", (cutoff,))
    conn.commit()


def add_timeline(conn: sqlite3.Connection, job_id: str, event: str) -> None:
    from datetime import datetime
    row = conn.execute("SELECT user_id FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    uid = row[0] if row else 1
    conn.execute(
        "INSERT INTO application_timeline (job_id, event, created_at, user_id) VALUES (?, ?, ?, ?)",
        (job_id, event, datetime.now().isoformat(), uid),
    )
    conn.commit()
