import os, re, json, sqlite3, hmac, secrets, threading, time, base64, logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from flask import Flask, render_template, request, jsonify, redirect, session, url_for, send_file, abort, g, Response, stream_with_context
from werkzeug.middleware.proxy_fix import ProxyFix
from db import get_conn, add_timeline, DB_PATH, init_db, get_user_secrets, delete_user_data, record_login
from ai_engine import generate_cover_letter, generate_linkedin_note, score_job, get_fallback_gemini_key
import voice_engine as ve
import livekit_tts
import quiz_coach
import followups
import jobmeta
import progress
import calls as call_log
import interview as mock_interview
import phone_practice as phone
from scraper import REMOTE_SOURCES as SEARCH_REMOTE_SOURCES
from notifier import send_email_digest, recipient_for_user, send_email, email_configured
from auth import signup_user, login_user, hash_password, MIN_PASSWORD_LENGTH
from crypto_util import get_app_secret, encrypt_secret
import legal
import recruiter as rec
import learning
import learning_videos
import flags
import home_stats

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

app = Flask(__name__, template_folder='.')
app.secret_key = get_app_secret()
app.register_blueprint(legal.bp)  # public Privacy, Terms, Cookies... pages and the footer's site details
# Behind Render's proxy, remote_addr is the proxy. Trust one hop of X-Forwarded-For so
# login throttling sees the visitor's IP. Set TRUST_PROXY=0 when serving directly.
if os.getenv("TRUST_PROXY", "1") != "0":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Secure cookies by default; set SESSION_COOKIE_SECURE=0 for plain-http local dev
    SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "1") != "0",
    MAX_CONTENT_LENGTH=int(os.getenv("MAX_UPLOAD_MB", "10")) * 1024 * 1024,
    CSRF_ENABLED=True,
)

# ── Brute-force protection ────────────────────────────────────────────────
# Failed sign-ins are counted per username and per IP; signups per IP.
LOGIN_FAILS_PER_USER = int(os.getenv("LOGIN_FAILS_PER_USER", "5"))
LOGIN_FAILS_PER_IP = int(os.getenv("LOGIN_FAILS_PER_IP", "20"))
LOGIN_WINDOW_SECONDS = 15 * 60
SIGNUPS_PER_IP_PER_HOUR = int(os.getenv("SIGNUPS_PER_IP_PER_HOUR", "5"))
TOO_MANY_ATTEMPTS = "Too many attempts. Please wait 15 minutes and try again."
login_throttle = ve.RateLimiter()


def _client_ip() -> str:
    return request.remote_addr or "unknown"


def _login_locked(username: str) -> bool:
    return (login_throttle.count(("user", username), "login_fail", LOGIN_WINDOW_SECONDS) >= LOGIN_FAILS_PER_USER
            or login_throttle.count(("ip", _client_ip()), "login_fail", LOGIN_WINDOW_SECONDS) >= LOGIN_FAILS_PER_IP)


def _record_login_failure(username: str) -> None:
    login_throttle.allow(("user", username), "login_fail", 10**6, LOGIN_WINDOW_SECONDS)
    login_throttle.allow(("ip", _client_ip()), "login_fail", 10**6, LOGIN_WINDOW_SECONDS)


# ── CSRF protection ───────────────────────────────────────────────────────
# Every state-changing request must echo the per-session token, either as a
# csrf_token form field or an X-CSRF-Token header (the page's fetch wrapper adds it).
# The voice agent calls these with Authorization: Bearer SUNNY_AGENT_SECRET, not a login cookie.
AGENT_ENDPOINTS = {"api_agent_phone_claim", "api_agent_call_end"}
CSRF_EXEMPT_ENDPOINTS = {"cron_daily_recommendations"} | AGENT_ENDPOINTS


def csrf_token() -> str:
    tok = session.get("csrf_token")
    if not tok:
        tok = secrets.token_urlsafe(32)
        session["csrf_token"] = tok
    return tok


def _server_dt(value):
    """Parse a stored timestamp. They are written with datetime.now(), so a naive value is server-local time."""
    if not value:
        return None
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt.astimezone() if dt.tzinfo is None else dt


def utc_iso(value):
    """A stored timestamp as UTC ISO ("...Z"), so the browser can show it in the viewer's own timezone."""
    dt = _server_dt(value)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else ""


app.jinja_env.filters["utc_iso"] = utc_iso


def _viewer_tz():
    """The viewer's IANA timezone, sent by the dashboard as X-Timezone. None if missing or unknown."""
    name = (request.headers.get("X-Timezone") or "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


# Endpoints curl and Postman may call with a personal API key (X-API-Key) instead of a login.
API_KEY_ENDPOINTS = {"api_calls_list", "api_calls_create"}


def _api_key_user():
    """The user a valid X-API-Key header belongs to, on API-key endpoints only. Cached per request."""
    if request.endpoint not in API_KEY_ENDPOINTS:
        return None
    if "api_key_user" not in g:
        key = (request.headers.get("X-API-Key") or "").strip()
        uid = None
        if key:
            conn = get_conn(DB_PATH)
            try:
                uid = call_log.user_for_api_key(conn, key)
            finally:
                conn.close()
        if uid and _account_disabled(uid):
            uid = None
        g.api_key_user = uid
    return g.api_key_user


@app.context_processor
def _inject_csrf():
    return {"csrf_token": csrf_token}


@app.before_request
def check_csrf():
    if not app.config.get("CSRF_ENABLED") or request.method in ("GET", "HEAD", "OPTIONS"):
        return
    if request.endpoint in CSRF_EXEMPT_ENDPOINTS:
        return
    if request.endpoint in API_KEY_ENDPOINTS and request.headers.get("X-API-Key"):
        return  # authenticated by the key (require_login rejects a bad one), not a cookie, so nothing to forge
    expected = session.get("csrf_token", "")
    sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    if expected and sent and hmac.compare_digest(expected, sent):
        return
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Your session expired. Reload the page and try again."}), 403
    return "Your session expired. Go back, reload the page and try again.", 403

# Which copy of the site this is: "production" (default) or "staging". Staging shows a banner and isn't indexed.
APP_ENV = (os.getenv("APP_ENV") or "production").strip().lower()

# The "Dev Mode" fake Google/LinkedIn sign-in lets anyone log in as any email.
# It only works when explicitly enabled for local testing.
ALLOW_DEV_LOGIN = os.getenv("ALLOW_DEV_LOGIN", "0") == "1"

# How long onboarding waits for the first job sync before returning (keep well under the gunicorn timeout)
ONBOARD_WAIT_SECONDS = int(os.getenv("ONBOARD_WAIT_SECONDS", "25"))

# Shown in the settings form instead of a stored secret; posting it back means "unchanged"
SECRET_PLACEHOLDER = "********"

# Initialize database on startup (crucial for Gunicorn/Render deployments)
init_db(DB_PATH)


def _rescore_saturated_once():
    from db import _run_once
    from ai_engine import rescore_saturated_scores
    conn = get_conn(DB_PATH)
    try:
        _run_once(conn, "2026-10-rescore-saturated-scores", lambda c: rescore_saturated_scores(DB_PATH))
    finally:
        conn.close()

# Runs once per database, off the request path so it never delays startup
if os.getenv("SKIP_STARTUP_RESCORE", "0") != "1":
    threading.Thread(target=_rescore_saturated_once, daemon=True).start()

# Set session cookies lifetime to be long so login stays active
from datetime import timedelta
app.permanent_session_lifetime = timedelta(days=30)

def get_user_id() -> int:
    return session.get("user_id")

def is_admin() -> bool:
    return session.get("user_id") == 1


ACCOUNT_DISABLED = "This account has been turned off. Contact the site admin if you think that's a mistake."
_disabled_cache = {}  # user_id -> (disabled, checked_at); short-lived so a switch-off lands within seconds
DISABLED_CACHE_SECONDS = 20


def _account_disabled(uid) -> bool:
    if not uid or uid == 1:
        return False
    hit = _disabled_cache.get(uid)
    if hit and time.time() - hit[1] < DISABLED_CACHE_SECONDS:
        return hit[0]
    conn = get_conn(DB_PATH)
    try:
        row = conn.execute("SELECT disabled FROM users WHERE id = ?", (uid,)).fetchone()
    finally:
        conn.close()
    # A deleted account counts as off too
    disabled = (not row) or bool(row[0])
    _disabled_cache[uid] = (disabled, time.time())
    return disabled


_recruiter_cache = {}  # user_id -> is a recruiter account; never changes once set, so no expiry


def _is_recruiter(uid) -> bool:
    if not uid or uid == 1:
        return False
    if uid not in _recruiter_cache:
        conn = get_conn(DB_PATH)
        try:
            _recruiter_cache[uid] = rec.is_recruiter(conn, uid)
        finally:
            conn.close()
    return _recruiter_cache[uid]


# What a signed-in recruiter may open. Everything else (the board, Sunny, settings) is for job seekers.
RECRUITER_ENDPOINTS = {"recruiter_home", "recruiter_new", "recruiter_edit", "recruiter_post", "recruiter_post_action",
                       "api_recruiter_parse", "public_posting", "hiring", "logout", "delete_own_account",
                       "static", "serve_logo", "serve_favicon", "serve_manifest", "serve_service_worker", "serve_offline",
                       "healthz", *legal.PUBLIC_ENDPOINTS}
RECRUITER_ONLY_ENDPOINTS = {"recruiter_home", "recruiter_new", "recruiter_edit", "recruiter_post",
                            "recruiter_post_action", "api_recruiter_parse"}


def _log_login(conn, user_id, username, method, success=True):
    """Best effort: a history write must never block someone from signing in."""
    try:
        record_login(conn, user_id, username, method, success, _client_ip(), request.headers.get("User-Agent", ""))
    except Exception as e:
        app.logger.warning("Could not record sign-in for %s: %r", username, e)

def get_user_settings(conn, user_id, mask_secrets=False):
    row = conn.execute("SELECT resume_text, imap_email, imap_password, gemini_api_key, linkedin_profile, name, designation, share_profile, resume_filename, weight_thumbs_up, weight_applied, weight_thumbs_down, weight_rejected FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        return {}
    settings = dict(row)
    if mask_secrets:
        for k in ("imap_password", "gemini_api_key"):
            settings[k] = SECRET_PLACEHOLDER if settings.get(k) else ""
    else:
        settings.update({k: v for k, v in get_user_secrets(conn, user_id).items() if k != "imap_email"})
    return settings

# Background jobs are de-duplicated per user so repeated clicks don't stack up LLM calls
_running_jobs = set()
_running_lock = threading.Lock()

def run_in_background(key, fn, *args):
    with _running_lock:
        if key in _running_jobs:
            return False
        _running_jobs.add(key)

    def runner():
        try:
            fn(*args)
        except Exception as e:
            print(f"Background job {key} failed: {e}")
        finally:
            with _running_lock:
                _running_jobs.discard(key)

    threading.Thread(target=runner, daemon=True).start()
    return True

def rescore_inbox_in_background(uid):
    def work():
        conn = get_conn(DB_PATH)
        conn.execute(
            "UPDATE jobs SET status = 'new' WHERE user_id = ? AND status IN ('new', 'scored', 'ready')",
            (uid,)
        )
        conn.commit()
        conn.close()
        from ai_engine import process_new_jobs
        process_new_jobs(DB_PATH, min_score=0, user_id=uid)
    return run_in_background(("rescore", uid), work)

def _check_oauth_state():
    expected = session.pop("oauth_state", None)
    got = request.args.get("state", "")
    return bool(expected) and hmac.compare_digest(expected, got)

@app.before_request
def require_login():
    allowed_endpoints = ["login", "signup", "static", "index", "auth_google", "auth_google_callback", "auth_linkedin", "auth_linkedin_callback", "auth_mock_callback", "serve_logo", "serve_favicon", "serve_hero_background", "serve_manifest", "serve_service_worker", "serve_offline", "cron_daily_recommendations", "forgot_password", "reset_password", "healthz", "hiring", "recruiter_signup", "public_posting", *legal.PUBLIC_ENDPOINTS]
    if request.endpoint in AGENT_ENDPOINTS:
        if not phone.agent_authorized(request.headers.get("Authorization")):
            return jsonify({"ok": False, "error": "Not authorized"}), 401
        return
    if request.endpoint in API_KEY_ENDPOINTS and request.headers.get("X-API-Key"):
        if _api_key_user() is None:
            return jsonify({"ok": False, "error": "That API key isn't valid. Make a new one on the Calls page."}), 401
        return
    if session.get("user_id") and request.endpoint not in ("static", "logout") and _account_disabled(session["user_id"]):
        session.clear()
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": ACCOUNT_DISABLED}), 401
        return render_template("dashboard.html", view_mode="login", error=ACCOUNT_DISABLED), 403
    if not session.get("user_id"):
        if request.endpoint and request.endpoint not in allowed_endpoints:
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Not signed in"}), 401
            return redirect(url_for("login"))
    uid = session.get("user_id")
    if uid and request.endpoint:
        if _is_recruiter(uid):
            if request.endpoint not in RECRUITER_ENDPOINTS:
                if request.path.startswith("/api/"):
                    return jsonify({"ok": False, "error": "Recruiter accounts can't use this."}), 403
                return redirect(url_for("recruiter_home"))
        elif request.endpoint in RECRUITER_ONLY_ENDPOINTS:
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "This is for recruiter accounts."}), 403
            return redirect(url_for("hiring"))
    # The login cookie is shared by every tab. A board page opened as one person must not
    # keep talking to Sunny after someone else signs in from another tab.
    page_user = request.headers.get("X-Sunny-User")
    if page_user and request.path.startswith("/api/voice/") and session.get("user_id") \
            and page_user != str(session.get("user_id")):
        return jsonify({"ok": False, "error": "Signed in as someone else", "account_changed": True}), 401

@app.before_request
def feature_gate():
    """Pages and APIs of a feature switched off in the Admin Console (flags.py) act as if they weren't there."""
    key = flags.flag_for_path(request.path)
    if not key or flags.enabled(key, is_admin()):
        return
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "This feature is switched off right now.", "feature_off": key}), 404
    return redirect("/")


def _feature_on(key: str) -> bool:
    from flask import has_request_context
    return flags.enabled(key, has_request_context() and is_admin())


@app.context_processor
def _inject_flags():
    return {"feature": _feature_on, "app_env": APP_ENV}


@app.after_request
def _staging_noindex(response):
    if APP_ENV != "production":
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        throttle_key = username.lower()
        if _login_locked(throttle_key):
            return render_template("dashboard.html", view_mode="login", error=TOO_MANY_ATTEMPTS), 429
        conn = get_conn(DB_PATH)
        try:
            user = login_user(conn, username, password)
            if not user:
                _record_login_failure(throttle_key)
                known = conn.execute("SELECT id, username FROM users WHERE username = ?", (throttle_key,)).fetchone()
                if known:  # only attempts on real accounts, so stray typing never lands in the log
                    _log_login(conn, known[0], known[1], "password", success=False)
            elif user.get("disabled") and user["id"] != 1:
                _log_login(conn, user["id"], user["username"], "password", success=False)
                return render_template("dashboard.html", view_mode="login", error=ACCOUNT_DISABLED), 403
            else:
                _log_login(conn, user["id"], user["username"], "password")
        finally:
            conn.close()
        if user:
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            return redirect(url_for("index"))
        return render_template("dashboard.html", view_mode="login", error="Invalid username or password")
    return render_template("dashboard.html", view_mode="login")

@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        if not login_throttle.allow(("ip", _client_ip()), "signup", SIGNUPS_PER_IP_PER_HOUR, 3600):
            return render_template("dashboard.html", view_mode="signup", error=TOO_MANY_ATTEMPTS), 429
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        name = request.form.get("name", "").strip() or username.capitalize()
        # Left blank, the roles to search for come from the resume (see roles.py)
        designation = request.form.get("designation", "").strip()
        share_profile = 1 if request.form.get("share_profile") else 0
        linkedin_profile = request.form.get("linkedin_profile", "").strip()
        imap_email = request.form.get("imap_email", "").strip()
        imap_password = request.form.get("imap_password", "").strip()
        gemini_api_key = request.form.get("gemini_api_key", "").strip()
        
        # Check for uploaded resume file
        resume_text = ""
        resume_filename = ""
        file = request.files.get("resume_file")
        if file and file.filename:
            resume_filename = file.filename
            filename = file.filename.lower()
            if filename.endswith(".txt"):
                try:
                    resume_text = file.read().decode("utf-8", errors="ignore")
                except Exception:
                    pass
            elif filename.endswith(".pdf"):
                import pypdf
                try:
                    reader = pypdf.PdfReader(file)
                    resume_text = "\n".join([page.extract_text() or "" for page in reader.pages])
                except Exception as e:
                    print(f"Error parsing PDF: {e}")
                    resume_text = ""
            elif filename.endswith(".docx"):
                import docx
                try:
                    doc = docx.Document(file)
                    resume_text = "\n".join([p.text for p in doc.paragraphs])
                except Exception as e:
                    print(f"Error parsing DOCX: {e}")
                    resume_text = ""
        
        if not resume_text:
            resume_text = request.form.get("resume_text", "").strip()

        from resume_parser import parse_resume
        profile_json = ""
        if resume_text:
            try:
                profile_json = json.dumps(parse_resume(resume_text, gemini_api_key))
            except Exception as e:
                print(f"Error parsing resume: {e}")

        conn = get_conn(DB_PATH)
        try:
            uid = signup_user(conn, username, password)
            conn.execute(
                """UPDATE users SET resume_text = ?, imap_email = ?, imap_password = ?, gemini_api_key = ?, linkedin_profile = ?,
                   name = ?, designation = ?, share_profile = ?, resume_filename = ?, resume_profile_json = ?
                   WHERE id = ?""",
                (resume_text, imap_email, encrypt_secret(imap_password), encrypt_secret(gemini_api_key), linkedin_profile, name, designation, share_profile, resume_filename, profile_json, uid)
            )
            conn.commit()
            
            # If resume is provided on signup, scrape live jobs matching user designation and score them
            # (in the background, so signup doesn't hang on the scrapers)
            if resume_text:
                run_in_background(("sync", uid), run_user_sync, uid)
            _log_login(conn, uid, username.strip().lower(), "signup")

            session.clear()
            session.permanent = True
            session["user_id"] = uid
            session["username"] = username
            session["is_new_user"] = True
            conn.close()
            return redirect(url_for("index"))
        except Exception as e:
            conn.close()
            return render_template("dashboard.html", view_mode="signup", error=str(e))
    return render_template("dashboard.html", view_mode="signup")

def handle_social_login(provider, email, name):
    email = (email or "").strip().lower()
    if provider not in ("google", "linkedin") or not email or "@" not in email:
        return "Social authentication error: invalid profile", 400
    conn = get_conn(DB_PATH)
    try:
        # Match on the verified email address, not just its local part, so
        # jane@gmail.com and jane@company.com never share an account.
        row = conn.execute("SELECT id, username FROM users WHERE email = ? AND auth_provider = ?", (email, provider)).fetchone()
        if not row:
            # Accounts created before emails were stored used "<local part>_<provider>" as the
            # username; let the first verified login claim such a legacy account.
            legacy_username = email.split("@")[0] + "_" + provider
            row = conn.execute("SELECT id, username FROM users WHERE username = ? AND email IS NULL", (legacy_username,)).fetchone()
            if row:
                conn.execute("UPDATE users SET email = ?, auth_provider = ? WHERE id = ?", (email, provider, row[0]))
                conn.commit()
        if row:
            uid, username = row[0], row[1]
            is_new = False
            if _account_disabled(uid):
                _log_login(conn, uid, username, provider, success=False)
                conn.close()
                return render_template("dashboard.html", view_mode="login", error=ACCOUNT_DISABLED), 403
        else:
            username = f"{email}_{provider}"
            password = secrets.token_urlsafe(24)
            uid = signup_user(conn, username, password, validate=False)
            # Profiles are only shown on the public landing page if the user opts in later
            conn.execute("UPDATE users SET name = ?, email = ?, auth_provider = ?, share_profile = 0 WHERE id = ?", (name, email, provider, uid))
            conn.commit()
            is_new = True
        _log_login(conn, uid, username, provider)

        session.clear()
        session.permanent = True
        session["user_id"] = uid
        session["username"] = username
        session["is_new_user"] = is_new
        conn.close()
        return redirect(url_for("index"))
    except Exception as e:
        conn.close()
        print(f"Social authentication error: {e}")
        return "Social authentication error. Please try again.", 500


# The Android and iOS apps (mobile/) add this to their user agent.
IN_APP_UA_MARK = "SunnySideApp"
GOOGLE_IN_APP_ERROR = ("Google sign-in doesn't work inside the app yet. Please log in with a username and password, "
                       "or sign in with Google on the website.")


@app.route("/auth/google")
def auth_google():
    from dotenv import load_dotenv
    base_dir = os.path.dirname(os.path.abspath(__file__))
    load_dotenv(dotenv_path=os.path.join(base_dir, ".env"), override=True)
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    if client_id and IN_APP_UA_MARK in request.headers.get("User-Agent", ""):
        # Google refuses sign-in inside an app's embedded browser ("disallowed_useragent").
        return render_template("dashboard.html", view_mode="login", error=GOOGLE_IN_APP_ERROR)
    if not client_id:
        if ALLOW_DEV_LOGIN:
            return render_template("dashboard.html", view_mode="mock_auth", provider="google")
        return render_template("dashboard.html", view_mode="login", error="Google sign-in isn't set up on this server yet. Please use a username and password.")
    state = secrets.token_urlsafe(24)
    session["oauth_state"] = state
    redirect_uri = url_for("auth_google_callback", _external=True)
    google_auth_url = (
        f"https://accounts.google.com/o/oauth2/v2/auth?"
        f"client_id={client_id}&"
        f"redirect_uri={redirect_uri}&"
        f"response_type=code&"
        f"scope=openid%20email%20profile&"
        f"state={state}"
    )
    return redirect(google_auth_url)


@app.route("/auth/google/callback")
def auth_google_callback():
    from dotenv import load_dotenv
    base_dir = os.path.dirname(os.path.abspath(__file__))
    load_dotenv(dotenv_path=os.path.join(base_dir, ".env"), override=True)
    code = request.args.get("code")
    if not code:
        return "Authorization code missing", 400
    if not _check_oauth_state():
        return "Sign-in session expired or invalid. Please try again.", 400
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    redirect_uri = url_for("auth_google_callback", _external=True)
    
    import requests
    token_resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code"
        },
        timeout=15,
    )
    token_data = token_resp.json()
    access_token = token_data.get("access_token")
    if not access_token:
        print(f"OAuth token exchange failed: {token_data}")
        return "Failed to sign in. Please try again.", 400
        
    user_resp = requests.get(
        "https://www.googleapis.com/oauth2/v2/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15,
    )
    user_info = user_resp.json()
    email = user_info.get("email")
    if not email or user_info.get("verified_email") is False:
        return "Failed to retrieve a verified email from Google profile", 400
    name = user_info.get("name") or email.split("@")[0]
        
    return handle_social_login("google", email, name)


@app.route("/auth/linkedin")
def auth_linkedin():
    from dotenv import load_dotenv
    base_dir = os.path.dirname(os.path.abspath(__file__))
    load_dotenv(dotenv_path=os.path.join(base_dir, ".env"), override=True)
    client_id = os.getenv("LINKEDIN_CLIENT_ID")
    if not client_id:
        if ALLOW_DEV_LOGIN:
            return render_template("dashboard.html", view_mode="mock_auth", provider="linkedin")
        return render_template("dashboard.html", view_mode="login", error="LinkedIn sign-in isn't set up on this server yet. Please use a username and password.")
    state = secrets.token_urlsafe(24)
    session["oauth_state"] = state
    redirect_uri = url_for("auth_linkedin_callback", _external=True)
    linkedin_auth_url = (
        f"https://www.linkedin.com/oauth/v2/authorization?"
        f"client_id={client_id}&"
        f"redirect_uri={redirect_uri}&"
        f"response_type=code&"
        f"scope=openid%20profile%20email&"
        f"state={state}"
    )
    return redirect(linkedin_auth_url)


@app.route("/auth/linkedin/callback")
def auth_linkedin_callback():
    from dotenv import load_dotenv
    base_dir = os.path.dirname(os.path.abspath(__file__))
    load_dotenv(dotenv_path=os.path.join(base_dir, ".env"), override=True)
    code = request.args.get("code")
    if not code:
        return "Authorization code missing", 400
    if not _check_oauth_state():
        return "Sign-in session expired or invalid. Please try again.", 400
    client_id = os.getenv("LINKEDIN_CLIENT_ID")
    client_secret = os.getenv("LINKEDIN_CLIENT_SECRET")
    redirect_uri = url_for("auth_linkedin_callback", _external=True)
    
    import requests
    token_resp = requests.post(
        "https://www.linkedin.com/oauth/v2/accessToken",
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code"
        },
        timeout=15,
    )
    token_data = token_resp.json()
    access_token = token_data.get("access_token")
    if not access_token:
        print(f"OAuth token exchange failed: {token_data}")
        return "Failed to sign in. Please try again.", 400
        
    user_resp = requests.get(
        "https://api.linkedin.com/v2/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15,
    )
    user_info = user_resp.json()
    email = user_info.get("email")
    if not email or user_info.get("email_verified") is False:
        return "Failed to retrieve a verified email from LinkedIn profile", 400
    name = user_info.get("name") or (user_info.get("given_name", "") + " " + user_info.get("family_name", "")).strip() or email.split("@")[0]
        
    return handle_social_login("linkedin", email, name)


@app.route("/auth/mock/callback", methods=["POST"])
def auth_mock_callback():
    if not ALLOW_DEV_LOGIN:
        abort(404)
    provider = request.form.get("provider")
    email = request.form.get("email")
    name = request.form.get("name")
    
    if not email or not name:
        return "Missing email or name", 400
        
    return handle_social_login(provider, email, name)


# ── Forgot password ───────────────────────────────────────────────────────
RESET_TOKEN_MINUTES = 60
FORGOT_SENT = "If that account exists and has an email address, a reset link is on its way. It works for 1 hour."


def _reset_token_hash(token: str) -> str:
    import hashlib
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _find_reset(conn, token: str):
    """The live reset row for a token, or None if it's unknown, used or expired."""
    row = conn.execute("SELECT id, user_id, expires_at, used_at FROM password_resets WHERE token_hash = ?",
                       (_reset_token_hash(token),)).fetchone()
    if not row or row[3] or row[2] < datetime.now().isoformat():
        return None
    return row


@app.route("/forgot", methods=["GET", "POST"])
def forgot_password():
    if request.method == "GET":
        return render_template("dashboard.html", view_mode="forgot")
    if not email_configured():
        return render_template("dashboard.html", view_mode="forgot",
                               error="Password reset by email isn't set up on this site yet. Ask the site admin to reset it for you.")
    ident = request.form.get("identifier", "").strip().lower()
    if not ident or not login_throttle.allow(("ip", _client_ip()), "forgot", 5, 3600) \
            or not login_throttle.allow(("ident", ident), "forgot", 3, 3600):
        # Same answer either way, so the form can't be used to probe for accounts
        return render_template("dashboard.html", view_mode="forgot", notice=FORGOT_SENT)
    conn = get_conn(DB_PATH)
    row = conn.execute("SELECT id FROM users WHERE username = ? OR LOWER(email) = ?", (ident, ident)).fetchone()
    to = recipient_for_user(row[0]) if row else ""
    if row and to:
        token = secrets.token_urlsafe(32)
        expires = (datetime.now() + timedelta(minutes=RESET_TOKEN_MINUTES)).isoformat()
        conn.execute("INSERT INTO password_resets (user_id, token_hash, expires_at) VALUES (?, ?, ?)",
                     (row[0], _reset_token_hash(token), expires))
        conn.commit()
        local = request.host.split(":")[0] in ("localhost", "127.0.0.1")
        link = url_for("reset_password", token=token, _external=True, _scheme="http" if local else "https")
        threading.Thread(target=send_email, daemon=True, args=(to, "Reset your Sunny Side password", f"""
<div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:520px;margin:0 auto;padding:24px;color:#1a1a18;">
  <h1 style="font-size:20px;font-weight:600;">Reset your password</h1>
  <p style="font-size:14px;line-height:1.6;">Someone asked to reset the password for your Sunny Side account. If it was you, choose a new one here. The link works for 1 hour.</p>
  <p><a href="{link}" style="display:inline-block;padding:10px 18px;background:#534AB7;color:#fff;border-radius:8px;text-decoration:none;font-size:14px;">Choose a new password</a></p>
  <p style="font-size:12px;color:#5f5e5a;">If you didn't ask for this, ignore this email. Your password stays the same.</p>
</div>""")).start()
    conn.close()
    return render_template("dashboard.html", view_mode="forgot", notice=FORGOT_SENT)


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset_password(token):
    conn = get_conn(DB_PATH)
    try:
        row = _find_reset(conn, token)
        if not row:
            return render_template("dashboard.html", view_mode="reset",
                                   error="This reset link has expired or was already used. Ask for a new one from the login page.")
        if request.method == "GET":
            return render_template("dashboard.html", view_mode="reset", reset_ok=True, reset_token=token)
        password = request.form.get("password", "")
        if len(password) < MIN_PASSWORD_LENGTH:
            return render_template("dashboard.html", view_mode="reset", reset_ok=True, reset_token=token,
                                   error=f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
        now = datetime.now().isoformat()
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), row[1]))
        # One use only; this also retires any other links sent to the same account
        conn.execute("UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL", (now, row[1]))
        conn.commit()
        login_throttle.reset_key(("user", conn.execute("SELECT username FROM users WHERE id = ?", (row[1],)).fetchone()[0]), "login_fail")
    finally:
        conn.close()
    session.clear()
    return render_template("dashboard.html", view_mode="reset", notice="Your password has been changed. You can log in with it now.")


@app.route("/logout")
def logout():
    session.clear()
    resp = redirect(url_for("index"))
    # Drop cached signed-in pages so Back can't show the board again after logging out
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Clear-Site-Data"] = '"cache"'
    return resp


@app.after_request
def _no_store_signed_in_pages(response):
    """A signed-in page holds one person's jobs: never keep it in the browser's cache or back/forward cache."""
    if session.get("user_id") and response.mimetype == "text/html" and "Cache-Control" not in response.headers:
        response.headers["Cache-Control"] = "no-store"
    return response

@app.route("/api/profile", methods=["POST"])
def update_profile():
    d = request.json
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    
    # Fetch old values to check for changes
    from roles import roles_for_user
    old = conn.execute("SELECT resume_text FROM users WHERE id = ?", (uid,)).fetchone()
    old_resume = old[0] if old else ""
    old_roles = roles_for_user(conn, uid)
    old_secrets = get_user_secrets(conn, uid)
    old_key = old_secrets["gemini_api_key"]
    
    new_resume = d.get("resume_text", "")
    new_key = d.get("gemini_api_key", "")
    if new_key == SECRET_PLACEHOLDER:
        new_key = old_key
    new_imap_password = d.get("imap_password", "")
    if new_imap_password == SECRET_PLACEHOLDER:
        new_imap_password = old_secrets["imap_password"]
    should_reparse = (new_resume != old_resume) or (new_key != old_key)
    
    profile_json = None
    if should_reparse:
        from resume_parser import parse_resume
        try:
            profile_json = json.dumps(parse_resume(new_resume, new_key))
        except Exception as e:
            print(f"Error parsing resume: {e}")
    else:
        profile_row = conn.execute("SELECT resume_profile_json FROM users WHERE id = ?", (uid,)).fetchone()
        profile_json = profile_row[0] if profile_row else None
        
    conn.execute(
        """UPDATE users SET resume_text = ?, imap_email = ?, imap_password = ?, gemini_api_key = ?, linkedin_profile = ?,
           name = ?, designation = ?, share_profile = ?, resume_filename = ?, resume_profile_json = ?,
           weight_thumbs_up = ?, weight_applied = ?, weight_thumbs_down = ?, weight_rejected = ?,
           daily_recs_enabled = ?, daily_recs_min_score = ?, daily_recs_time = ?
           WHERE id = ?""",
        (new_resume, d.get("imap_email", ""), encrypt_secret(new_imap_password), encrypt_secret(new_key), d.get("linkedin_profile", ""),
         d.get("name", ""), d.get("designation", ""), d.get("share_profile", 0), d.get("resume_filename", ""), profile_json,
         float(d.get("weight_thumbs_up", 1.0)), float(d.get("weight_applied", 1.0)), float(d.get("weight_thumbs_down", -1.0)), float(d.get("weight_rejected", -1.5)),
         int(d.get("daily_recs_enabled", 1)), float(d.get("daily_recs_min_score", 7.5)), d.get("daily_recs_time", "07:30"), uid)
    )
    conn.commit()
    
    # A new title or resume means a different search: clear the untouched suggestions from the old one
    if roles_for_user(conn, uid) != old_roles:
        conn.execute("DELETE FROM jobs WHERE user_id = ? AND status = 'new' AND COALESCE(feedback, 0) = 0", (uid,))
        conn.commit()
        
    conn.close()
    if should_reparse:
        rescore_inbox_in_background(uid)
    return jsonify({"ok": True})


@app.route("/api/jobs/feedback", methods=["POST"])
def update_job_feedback():
    uid = get_user_id()
    d = request.json or {}
    job_id = d.get("job_id")
    feedback = d.get("feedback") # 1, -1, or 0
    
    if not job_id or feedback is None:
        return jsonify({"ok": False, "error": "Missing parameters"}), 400
        
    conn = get_conn(DB_PATH)
    conn.execute(
        "UPDATE jobs SET feedback = ? WHERE job_id = ? AND user_id = ?",
        (feedback, job_id, uid)
    )
    conn.commit()
    conn.close()
    
    # Re-score the inbox with the new preference signal, in the background
    rescore_inbox_in_background(uid)
    return jsonify({"ok": True})

@app.route("/api/profile/upload", methods=["POST"])
def upload_profile_resume():
    uid = get_user_id()
    file = request.files.get("resume_file")
    if not file or not file.filename:
        return jsonify({"ok": False, "error": "No file uploaded"}), 400
        
    filename = file.filename.lower()
    resume_text = ""
    if filename.endswith(".txt"):
        resume_text = file.read().decode("utf-8", errors="ignore")
    elif filename.endswith(".pdf"):
        import pypdf
        try:
            reader = pypdf.PdfReader(file)
            resume_text = "\n".join([page.extract_text() or "" for page in reader.pages])
        except Exception as e:
            return jsonify({"ok": False, "error": f"Error parsing PDF: {str(e)}"}), 400
    elif filename.endswith(".docx"):
        import docx
        try:
            doc = docx.Document(file)
            resume_text = "\n".join([p.text for p in doc.paragraphs])
        except Exception as e:
            return jsonify({"ok": False, "error": f"Error parsing DOCX: {str(e)}"}), 400
    else:
        return jsonify({"ok": False, "error": "Unsupported file format. Please upload PDF, TXT, or DOCX."}), 400
        
    conn = get_conn(DB_PATH)
    api_key = get_user_secrets(conn, uid)["gemini_api_key"] or None
    
    from resume_parser import parse_resume
    profile_json = ""
    try:
        profile_json = json.dumps(parse_resume(resume_text, api_key))
    except Exception as e:
        print(f"Error parsing resume: {e}")
        
    conn.execute("UPDATE users SET resume_text = ?, resume_filename = ?, resume_profile_json = ? WHERE id = ?", (resume_text, file.filename, profile_json, uid))
    conn.commit()
    conn.close()
    
    # Re-score in the background to prevent gateway timeouts on large pipelines
    rescore_inbox_in_background(uid)
    return jsonify({"ok": True, "resume_text": resume_text, "resume_filename": file.filename})


@app.route("/api/onboard_skip", methods=["POST"])
def onboard_skip():
    session["skip_onboarding"] = True
    return jsonify({"ok": True})


@app.route("/api/onboard_resume", methods=["POST"])
def onboard_resume():
    uid = get_user_id()
    file = request.files.get("resume_file")
    
    resume_text = ""
    resume_filename = "Pasted_Resume.txt"
    if file and file.filename:
        resume_filename = file.filename
        filename = file.filename.lower()
        if filename.endswith(".txt"):
            resume_text = file.read().decode("utf-8", errors="ignore")
        elif filename.endswith(".pdf"):
            import pypdf
            try:
                reader = pypdf.PdfReader(file)
                resume_text = "\n".join([page.extract_text() or "" for page in reader.pages])
            except Exception as e:
                return jsonify({"ok": False, "error": f"Error parsing PDF: {str(e)}"}), 400
        elif filename.endswith(".docx"):
            import docx
            try:
                doc = docx.Document(file)
                resume_text = "\n".join([p.text for p in doc.paragraphs])
            except Exception as e:
                return jsonify({"ok": False, "error": f"Error parsing DOCX: {str(e)}"}), 400
        else:
            return jsonify({"ok": False, "error": "Unsupported file format. Please upload PDF, TXT, or DOCX."}), 400
    else:
        # Fallback to form field or JSON body
        resume_text = request.form.get("resume_text", "").strip()
        if not resume_text:
            try:
                d = request.json or {}
                resume_text = d.get("resume_text", "").strip()
            except Exception:
                pass

    if not resume_text:
        return jsonify({"ok": False, "error": "Resume text is empty"}), 400

    conn = get_conn(DB_PATH)
    api_key = get_user_secrets(conn, uid)["gemini_api_key"] or None
    
    from resume_parser import parse_resume
    profile_json = ""
    try:
        profile_json = json.dumps(parse_resume(resume_text, api_key))
    except Exception as e:
        print(f"Error parsing resume: {e}")

    conn.execute("UPDATE users SET resume_text = ?, resume_filename = ?, resume_profile_json = ? WHERE id = ?", (resume_text, resume_filename, profile_json, uid))
    conn.commit()

    conn.close()

    # Scraping + scoring can take minutes (and longer with AI scoring), which used to
    # outlast the server's request timeout and return an HTML error page. Run it in the
    # background and wait only briefly, so the user sees early results if there are any.
    import time
    run_in_background(("sync", uid), run_user_sync, uid)
    deadline = time.time() + ONBOARD_WAIT_SECONDS
    while time.time() < deadline:
        with _running_lock:
            if ("sync", uid) not in _running_jobs:
                break
        time.sleep(0.5)
    with _running_lock:
        still_syncing = ("sync", uid) in _running_jobs

    conn = get_conn(DB_PATH)
    suggestions = conn.execute(
        """SELECT title, company, location, ai_score, ai_summary 
           FROM jobs WHERE user_id = ? AND ai_score IS NOT NULL 
           ORDER BY ai_score DESC LIMIT 3""", (uid,)
    ).fetchall()
    
    conn.close()
    return jsonify({
        "ok": True,
        "suggestions": [dict(s) for s in suggestions],
        "still_syncing": still_syncing
    })


@app.route("/api/resume/parse", methods=["POST"])
def api_resume_parse():
    file = request.files.get("resume_file")
    resume_text = ""
    if file and file.filename:
        filename = file.filename.lower()
        if filename.endswith(".txt"):
            resume_text = file.read().decode("utf-8", errors="ignore")
        elif filename.endswith(".pdf"):
            import pypdf
            try:
                reader = pypdf.PdfReader(file)
                resume_text = "\n".join([page.extract_text() or "" for page in reader.pages])
            except Exception as e:
                return jsonify({"ok": False, "error": f"Error parsing PDF: {str(e)}"}), 400
        elif filename.endswith(".docx"):
            import docx
            try:
                doc = docx.Document(file)
                resume_text = "\n".join([p.text for p in doc.paragraphs])
            except Exception as e:
                return jsonify({"ok": False, "error": f"Error parsing DOCX: {str(e)}"}), 400
        else:
            return jsonify({"ok": False, "error": "Unsupported file format"}), 400
    else:
        try:
            d = request.json or {}
            resume_text = d.get("resume_text", "").strip()
        except Exception:
            resume_text = request.form.get("resume_text", "").strip()
            
    if not resume_text:
        return jsonify({"ok": False, "error": "No resume content provided"}), 400
        
    from resume_parser import parse_resume
    try:
        uid = get_user_id()
        conn = get_conn(DB_PATH)
        api_key = get_user_secrets(conn, uid)["gemini_api_key"] or None
        conn.close()
        
        profile = parse_resume(resume_text, api_key)
        return jsonify({"ok": True, "profile": profile})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── Helpers ────────────────────────────────────────────────────────────────

def _stats(conn):
    uid = get_user_id()
    total = conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id = ?", (uid,)).fetchone()[0]
    by_status = dict(conn.execute("SELECT status, COUNT(*) FROM jobs WHERE user_id = ? GROUP BY status", (uid,)).fetchall())
    avg = conn.execute("SELECT AVG(ai_score) FROM jobs WHERE user_id = ? AND ai_score IS NOT NULL", (uid,)).fetchone()[0]
    email_count = conn.execute("SELECT COUNT(*) FROM received_emails WHERE user_id = ?", (uid,)).fetchone()[0]
    
    last_scraped_row = conn.execute("SELECT last_scraped_at FROM users WHERE id = ?", (uid,)).fetchone()
    last_updated = last_scraped_row[0] if last_scraped_row and last_scraped_row[0] else None
    
    if not last_updated:
        last_updated_row = conn.execute("SELECT MAX(scraped_at) FROM jobs WHERE user_id = ?", (uid,)).fetchone()
        last_updated = last_updated_row[0] if last_updated_row and last_updated_row[0] else None
        
    if last_updated:
        try:
            dt = datetime.fromisoformat(last_updated.split('.')[0])
            last_updated_str = dt.strftime("%b %d, %I:%M %p")
        except Exception:
            last_updated_str = last_updated
    else:
        last_updated_str = "Never"
        
    return {"total": total, "by_status": by_status,
            "avg_score": round(avg, 1) if avg else 0,
            "last_updated": last_updated_str,
            "last_updated_iso": utc_iso(last_updated),
            "email_count": email_count}


def _batch_full_jobs(conn, raw_jobs, uid):
    if not raw_jobs:
        return []

    # 1. Cover letters
    cl_rows = conn.execute("SELECT * FROM cover_letters WHERE user_id = ?", (uid,)).fetchall()
    cls = {row["job_id"]: dict(row) for row in cl_rows}

    # 2. Contacts
    contact_rows = conn.execute("SELECT * FROM contacts WHERE user_id = ?", (uid,)).fetchall()
    contacts = {}
    for row in contact_rows:
        jid = row["job_id"]
        if jid not in contacts:
            contacts[jid] = []
        contacts[jid].append(dict(row))

    # 3. Notes
    notes_rows = conn.execute("SELECT * FROM application_notes WHERE user_id = ?", (uid,)).fetchall()
    notes = {row["job_id"]: dict(row) for row in notes_rows}

    # 4. Timeline
    timeline_rows = conn.execute("SELECT job_id, event, created_at FROM application_timeline WHERE user_id = ? ORDER BY created_at", (uid,)).fetchall()
    timelines = {}
    for row in timeline_rows:
        jid = row["job_id"]
        if jid not in timelines:
            timelines[jid] = []
        timelines[jid].append({"event": row["event"], "created_at": row["created_at"]})

    # 5. Emails
    email_rows = conn.execute("SELECT * FROM received_emails WHERE user_id = ? ORDER BY received_at DESC", (uid,)).fetchall()
    emails = {}
    for row in email_rows:
        jid = row["job_id"]
        if jid not in emails:
            emails[jid] = []
        emails[jid].append(dict(row))

    # Construct the full job objects
    full_jobs = []
    for row in raw_jobs:
        j = dict(row)
        jid = j["job_id"]
        
        j["key_reqs_list"] = json.loads(j.get("key_reqs") or "[]")
        j["matched_skills_list"] = json.loads(j.get("matched_skills") or "[]")
        j["missing_skills_list"] = json.loads(j.get("missing_skills") or "[]")
        
        j["cover_letter"] = cls.get(jid)
        j["contacts"] = contacts.get(jid, [])
        j["notes"] = notes.get(jid, {"note": "", "linkedin_note": ""})
        j["timeline"] = timelines.get(jid, [])
        j["emails"] = emails.get(jid, [])
        
        jobmeta.annotate(j)
        full_jobs.append(j)
        
    return full_jobs



# ── Pages ──────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    conn = get_conn(DB_PATH)
    uid = session.get("user_id")
    preview_home = bool(uid) and is_admin() and request.args.get("preview") == "home"
    if not uid or preview_home:
        # Fetch consenting seekers for landing page wall (excluding admin)
        users = conn.execute(
            "SELECT name, designation, linkedin_profile FROM users WHERE share_profile = 1 AND username != 'admin' ORDER BY id DESC"
        ).fetchall()
        conn.close()
        # The refreshed homepage: on for everyone, or an admin previewing it with /?preview=home
        fresh = preview_home or flags.enabled("home_refresh", False)
        live = home_stats.get(lambda: get_conn(DB_PATH)) if fresh else None
        return render_template("landing.html", seekers=[dict(u) for u in users], fresh=fresh, live=live,
                               map_places=home_stats.map_places() if fresh else [])
        
    # Get user settings to pass to frontend profile form (stored secrets are never sent back)
    settings = get_user_settings(conn, uid, mask_secrets=True)
    needs_onboarding = not settings.get("resume_text") and not session.get("skip_onboarding")
    if needs_onboarding:
        stats = _stats(conn)
        conn.close()
        return render_template("dashboard.html", settings=settings, view_mode="onboarding", stats=stats)
        
    # Fetch all active jobs (ignore archived)
    raw_jobs = conn.execute("SELECT * FROM jobs WHERE user_id = ? AND status != 'archived' "
        "ORDER BY COALESCE(ai_score,0) DESC, CASE WHEN source = 'recruiter' THEN 0 ELSE 1 END", (uid,)).fetchall()
    
    board = {
        "whatsapp": [],
        "new": [],
        "shortlisted": [],
        "interviewing": [],
        "applied": [],
        "offer": [],
        "rejected": []
    }
    
    active_jobs = _batch_full_jobs(conn, raw_jobs, uid)
    for j in active_jobs:
        status = j["status"]
        if status == "whatsapp":
            board["whatsapp"].append(j)
        elif status in ("new", "scored", "ready"):
            board["new"].append(j)
        elif status == "shortlisted":
            board["shortlisted"].append(j)
        elif status == "interviewing":
            board["interviewing"].append(j)
        elif status == "applied":
            board["applied"].append(j)
        elif status == "offer":
            board["offer"].append(j)
        elif status == "rejected":
            board["rejected"].append(j)
            
    stats = _stats(conn)
    companies = [r[0] for r in conn.execute(
        "SELECT DISTINCT company FROM jobs WHERE user_id = ? ORDER BY company", (uid,)).fetchall()]
    conn.close()
    
    is_new_user = session.get("is_new_user", False)
    if is_new_user:
        session.pop("is_new_user", None)
        
    cols = ["whatsapp", "new", "shortlisted", "interviewing", "applied", "offer", "rejected"]
    return render_template("dashboard.html", board=board, cols=cols, stats=stats,
                           companies=companies, settings=settings, view_mode="board", is_new_user=is_new_user)


@app.route("/job/<job_id>/modal")
def job_modal(job_id):
    """A job's details popup, rendered when the card is opened rather than for every card up front."""
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone()
        if not row:
            return "Not found", 404
        job = _batch_full_jobs(conn, [row], uid)[0]
        rpost = rapp = None
        apply_email = ""
        if job.get("source") == "recruiter":
            rpost, _ = rec.post_for_seeker_job(conn, uid, job_id)
            if rpost:
                rapp = rec.application_for(conn, uid, rpost["post_id"])
                u = conn.execute("SELECT email, imap_email, username FROM users WHERE id = ?", (uid,)).fetchone()
                apply_email = next((v for v in (u[0], u[1], u[2]) if v and "@" in v), "") if u else ""
    finally:
        conn.close()
    return render_template("job_modal.html", job=job, rpost=rpost, rapp=rapp, apply_email=apply_email)


@app.route("/api/job/<job_id>/videos", methods=["GET"])
def job_gap_videos(job_id):
    """YouTube videos for the skills this job asks for that the user's resume is missing."""
    import learning_videos
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        row = conn.execute("SELECT missing_skills FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Job not found"}), 404
        try:
            gaps = json.loads(row[0] or "[]")
        except ValueError:
            gaps = []
        groups = learning_videos.videos_for_gaps(conn, gaps if isinstance(gaps, list) else [])
    finally:
        conn.close()
    return jsonify({"ok": True, "gaps": groups})


@app.route("/emails")
def view_emails():
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    raw_emails = conn.execute(
        """SELECT r.*, j.company, j.title 
           FROM received_emails r 
           LEFT JOIN jobs j ON r.job_id = j.job_id 
           WHERE r.user_id = ?
           ORDER BY r.received_at DESC""", (uid,)
    ).fetchall()
    emails = [dict(e) for e in raw_emails]
    stats = _stats(conn)
    conn.close()
    
    return render_template("dashboard.html", view_mode="emails", emails=emails, stats=stats)


@app.route("/find")
def find_jobs():
    """Search the web for any role, separate from the resume-based board."""
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    settings = get_user_settings(conn, uid, mask_secrets=True)
    stats = _stats(conn)
    conn.close()
    return render_template("dashboard.html", view_mode="find", settings=settings, stats=stats,
                           find_q=(request.args.get("q") or "")[:80], find_loc=(request.args.get("location") or "")[:60],
                           find_remote=request.args.get("remote") in ("1", "true", "on"))


@app.route("/pipeline")
def pipeline():
    return redirect("/")


def _device_label(ua: str) -> str:
    """A short, readable name for a browser's user agent, such as "Chrome on Android"."""
    ua = ua or ""
    if IN_APP_UA_MARK in ua:
        return "Sunny-Side app" + (" (iOS)" if "iPhone" in ua or "iPad" in ua else " (Android)" if "Android" in ua else "")
    browser = next((name for mark, name in (("Edg/", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser", "Samsung Internet"),
                                           ("Firefox/", "Firefox"), ("CriOS", "Chrome"), ("Chrome/", "Chrome"),
                                           ("Safari/", "Safari")) if mark in ua), "")
    system = next((name for mark, name in (("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"),
                                          ("Windows", "Windows"), ("Mac OS X", "Mac"), ("CrOS", "ChromeOS"),
                                          ("Linux", "Linux")) if mark in ua), "")
    if browser and system:
        return f"{browser} on {system}"
    return browser or system or (ua[:40] if ua else "Unknown device")


LOGIN_METHOD_LABELS = {"password": "Password", "signup": "Sign-up", "google": "Google", "linkedin": "LinkedIn"}


@app.route("/users", methods=["GET", "POST"])
def admin_users():
    """The admin console: every account, its sign-in history, and switches to manage it."""
    if not is_admin():
        return redirect("/")
    from datetime import timedelta
    conn = get_conn(DB_PATH)
    error = notice = None
    try:
        if request.method == "POST":
            username = request.form.get("username", "").strip().lower()
            password = request.form.get("password", "").strip()
            if not username or not password:
                error = "Both fields are required."
            elif conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
                error = "Username already exists."
            else:
                from auth import validate_new_credentials
                try:
                    validate_new_credentials(username, password)
                    conn.execute("INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                                 (username, hash_password(password), datetime.now().isoformat()))
                    conn.commit()
                    notice = f"Created {username}. They can log in now."
                except ValueError as e:
                    error = str(e)

        now = datetime.now()
        day_ago = (now - timedelta(days=1)).isoformat()
        week_ago = (now - timedelta(days=7)).isoformat()
        job_counts = {r[0]: r[1] for r in conn.execute("SELECT user_id, COUNT(*) FROM jobs GROUP BY user_id").fetchall()}
        users = []
        for r in conn.execute("SELECT id, username, name, email, auth_provider, created_at, last_login_at, login_count, "
                              "disabled, account_type, company_name FROM users ORDER BY COALESCE(last_login_at, created_at, '') DESC").fetchall():
            u = dict(r)
            u["job_count"] = job_counts.get(u["id"], 0)
            u["login_count"] = u.get("login_count") or 0
            users.append(u)

        filter_uid = request.args.get("user", type=int)
        if filter_uid:
            rows = conn.execute("SELECT * FROM login_events WHERE user_id = ? ORDER BY created_at DESC LIMIT 200",
                                (filter_uid,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM login_events ORDER BY created_at DESC LIMIT 200").fetchall()
        logins = []
        for r in rows:
            e = dict(r)
            e["device"] = _device_label(e.get("user_agent"))
            e["method_label"] = LOGIN_METHOD_LABELS.get(e.get("method"), (e.get("method") or "").title())
            logins.append(e)

        def count(sql, *args):
            return conn.execute(sql, args).fetchone()[0]
        admin_stats = {
            "users": len(users),
            "new_week": sum(1 for u in users if (u.get("created_at") or "") >= week_ago),
            "active_week": sum(1 for u in users if (u.get("last_login_at") or "") >= week_ago),
            "logins_day": count("SELECT COUNT(*) FROM login_events WHERE success = 1 AND created_at >= ?", day_ago),
            "failed_day": count("SELECT COUNT(*) FROM login_events WHERE success = 0 AND created_at >= ?", day_ago),
            "disabled": sum(1 for u in users if u.get("disabled")),
        }
        filter_user = next((u for u in users if u["id"] == filter_uid), None)
        rec.expire_posts(conn)
        pending = rec.pending_posts(conn)
        live_posts = conn.execute("SELECT COUNT(*) FROM recruiter_posts WHERE status = 'live'").fetchone()[0]
        admin_stats["recruiters"] = sum(1 for u in users if u.get("account_type") == "recruiter")
        admin_stats["live_posts"] = live_posts
        stats = _stats(conn)
        feature_flags = flags.listing(conn)
    finally:
        conn.close()
    return render_template("dashboard.html", view_mode="users", users=users, stats=stats, error=error, notice=notice,
                           logins=logins, admin_stats=admin_stats, filter_user=filter_user, pending_posts=pending,
                           feature_flags=feature_flags, flag_labels=flags.STATE_LABELS)


@app.route("/api/admin/users/<int:user_id>/disable", methods=["POST"])
def admin_set_disabled(user_id):
    """Turns an account off (it's signed out within seconds and can't sign back in) or back on."""
    if not is_admin():
        return jsonify({"ok": False, "error": "unauthorized"}), 403
    if user_id == 1:
        return jsonify({"ok": False, "error": "The admin account can't be turned off."}), 400
    disabled = 1 if (request.get_json(silent=True) or {}).get("disabled") else 0
    conn = get_conn(DB_PATH)
    try:
        if not conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
            return jsonify({"ok": False, "error": "No such account."}), 404
        conn.execute("UPDATE users SET disabled = ? WHERE id = ?", (disabled, user_id))
        conn.commit()
    finally:
        conn.close()
    _disabled_cache.pop(user_id, None)
    return jsonify({"ok": True, "disabled": bool(disabled)})


@app.route("/api/admin/flags/<key>", methods=["POST"])
def admin_set_flag(key):
    """Switches a feature on for everyone, for the admin only, or off. Every worker picks it up within seconds."""
    if not is_admin():
        return jsonify({"ok": False, "error": "unauthorized"}), 403
    new_state = (request.get_json(silent=True) or {}).get("state")
    if key not in flags.FLAGS:
        return jsonify({"ok": False, "error": "No such feature."}), 404
    if new_state not in flags.STATES:
        return jsonify({"ok": False, "error": "Pick on, admin or off."}), 400
    conn = get_conn(DB_PATH)
    try:
        flags.set_state(conn, key, new_state)
    finally:
        conn.close()
    app.logger.info("Feature %s switched to %s", key, new_state)
    return jsonify({"ok": True, "key": key, "state": new_state})


@app.route("/api/admin/users/<int:user_id>/reset-password", methods=["POST"])
def admin_reset_password(user_id):
    """Sets a fresh temporary password and shows it to the admin once, to pass on to the user.
    Nobody can read existing passwords: only their salted hashes are stored."""
    if not is_admin():
        return jsonify({"ok": False, "error": "unauthorized"}), 403
    if user_id == 1:
        return jsonify({"ok": False, "error": "Change the admin password with the ADMIN_PASSWORD setting on the server."}), 400
    temp = secrets.token_urlsafe(9)
    conn = get_conn(DB_PATH)
    try:
        row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "No such account."}), 404
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(temp), user_id))
        conn.commit()
    finally:
        conn.close()
    login_throttle.reset_key(("user", row[0]), "login_fail")
    return jsonify({"ok": True, "username": row[0], "temporary_password": temp})


@app.route("/api/users/<int:user_id>/delete", methods=["POST"])
def delete_user(user_id):
    if not is_admin():
        return jsonify({"error": "unauthorized"}), 403
    if user_id == 1:
        return jsonify({"error": "cannot delete admin"}), 400
        
    conn = get_conn(DB_PATH)
    try:
        delete_user_data(conn, user_id)
    finally:
        conn.close()
    _disabled_cache.pop(user_id, None)
    _recruiter_cache.pop(user_id, None)
    return jsonify({"ok": True})


# ── Your data: export and account deletion ────────────────────────────────

EXPORT_JOB_FIELDS = ["title", "company", "location", "url", "status", "ai_score", "source", "posted_at", "scraped_at",
                     "interview_round", "interview_at", "closed_at"]


def _export_rows(conn, uid):
    jobs = [dict(r) for r in conn.execute(
        f"SELECT job_id, {', '.join(EXPORT_JOB_FIELDS)} FROM jobs WHERE user_id = ? ORDER BY scraped_at", (uid,)).fetchall()]
    notes = {r[0]: r[1] for r in conn.execute("SELECT job_id, note FROM application_notes WHERE user_id = ?", (uid,)).fetchall()}
    for j in jobs:
        j["note"] = notes.get(j["job_id"]) or ""
    return jobs


@app.route("/api/account/export")
def export_account():
    """Download your own data: jobs as CSV, or everything (minus secrets) as JSON."""
    import csv
    import io
    uid = get_user_id()
    fmt = request.args.get("format", "csv")
    stamp = datetime.now().strftime("%Y-%m-%d")
    conn = get_conn(DB_PATH)
    try:
        jobs = _export_rows(conn, uid)
        if fmt == "json":
            profile = conn.execute("SELECT username, name, designation, linkedin_profile, resume_text, created_at FROM users WHERE id = ?",
                                   (uid,)).fetchone()
            job_ids = {j["job_id"] for j in jobs}

            def for_jobs(sql):
                return [dict(r) for r in conn.execute(sql, (uid,)).fetchall() if r["job_id"] in job_ids]
            data = {
                "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "profile": dict(profile) if profile else {},
                "jobs": jobs,
                "cover_letters": for_jobs("SELECT job_id, subject, body, linkedin_note, created_at FROM cover_letters WHERE user_id = ?"),
                "timeline": for_jobs("SELECT job_id, event, created_at FROM application_timeline WHERE user_id = ?"),
                "contacts": for_jobs("SELECT job_id, name, title, linkedin_url, email FROM contacts WHERE user_id = ?"),
                "followed_companies": [dict(r) for r in conn.execute(
                    "SELECT company, ats, board FROM user_company_boards WHERE user_id = ?", (uid,)).fetchall()],
                "calls": [dict(r) for r in conn.execute(
                    "SELECT caller_name, phone_number, status, duration_seconds, summary, kind, transcript, created_at "
                    "FROM calls WHERE user_id = ? ORDER BY created_at", (uid,)).fetchall()],
                "courses": [dict(r) for r in conn.execute(
                    "SELECT skill, progress, created_at, completed_at FROM courses WHERE user_id = ? ORDER BY created_at",
                    (uid,)).fetchall()],
            }
            body, mimetype, ext = json.dumps(data, indent=2, default=str), "application/json", "json"
        else:
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=EXPORT_JOB_FIELDS + ["note"], extrasaction="ignore")
            writer.writeheader()
            for j in jobs:
                # Spreadsheet apps run cells starting with = + - @ as formulas.
                writer.writerow({k: ("'" + v if isinstance(v, str) and v[:1] in "=+-@" else v) for k, v in j.items()})
            body, mimetype, ext = buf.getvalue(), "text/csv", "csv"
    finally:
        conn.close()
    return app.response_class(body, mimetype=mimetype,
                              headers={"Content-Disposition": f'attachment; filename="sunny-side-{stamp}.{ext}"'})


@app.route("/api/account/delete", methods=["POST"])
def delete_own_account():
    uid = get_user_id()
    if uid == 1:
        return jsonify({"ok": False, "error": "The admin account can't be deleted."}), 400
    data = request.get_json(silent=True) or {}
    if str(data.get("confirm", "")).strip().upper() != "DELETE":
        return jsonify({"ok": False, "error": 'Type DELETE to confirm.'}), 400
    conn = get_conn(DB_PATH)
    try:
        delete_user_data(conn, uid)
    finally:
        conn.close()
    session.clear()
    return jsonify({"ok": True})


# ── Recruiters: post jobs straight to job seekers (recruiter.py) ──────────

RECRUITER_PARSES_PER_HOUR = int(os.getenv("RECRUITER_PARSES_PER_HOUR", "30"))


def _notify_async(to, subject, html):
    """Best effort email that never holds up the page."""
    if to and email_configured():
        threading.Thread(target=send_email, args=(to, subject, html), daemon=True).start()


def _site_url(path=""):
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/") or request.url_root.rstrip("/")
    return f"{base}{path}"


def _recruiter_ctx(conn, uid):
    row = conn.execute("SELECT name, username, email, company_name, recruiter_trusted FROM users WHERE id = ?", (uid,)).fetchone()
    return dict(row) if row else {}


def _own_post_or_404(conn, uid, post_id):
    post = rec.get_post(conn, post_id)
    if not post or post["recruiter_id"] != uid:
        abort(404)
    return post


@app.route("/hiring")
def hiring():
    """The recruiter front door: what posting here does, and the sign-up form."""
    if session.get("user_id") and _is_recruiter(session["user_id"]):
        return redirect(url_for("recruiter_home"))
    return render_template("recruiter.html", view="hiring", form={}, limits=_recruiter_limits())


def _recruiter_limits():
    return {"days": rec.POST_DAYS, "open": rec.MAX_OPEN_POSTS, "per_day": rec.MAX_NEW_PER_DAY,
            "min_score": rec.MATCH_MIN_SCORE}


@app.route("/hiring/signup", methods=["POST"])
def recruiter_signup():
    form = {k: request.form.get(k, "").strip() for k in ("name", "company", "email")}
    def fail(msg, code=200):
        return render_template("recruiter.html", view="hiring", form=form, error=msg, limits=_recruiter_limits()), code
    if not login_throttle.allow(("ip", _client_ip()), "signup", SIGNUPS_PER_IP_PER_HOUR, 3600):
        return fail(TOO_MANY_ATTEMPTS, 429)
    email = form["email"].lower()
    password = request.form.get("password", "")
    if not form["name"] or not form["company"]:
        return fail("Add your name and your company.")
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return fail("Add a valid work email. You'll log in with it.")
    conn = get_conn(DB_PATH)
    try:
        if conn.execute("SELECT 1 FROM users WHERE email = ? OR username = ?", (email, email)).fetchone():
            return fail("There's already an account with that email. Log in instead.")
        try:
            uid = signup_user(conn, email, password)
        except ValueError as e:
            msg = str(e)
            return fail("That email is too long to use as a login. Use one up to 64 characters." if msg.startswith("Username must") else msg)
        conn.execute("UPDATE users SET account_type = 'recruiter', name = ?, email = ?, company_name = ?, share_profile = 0, "
                     "daily_recs_enabled = 0 WHERE id = ?", (form["name"][:120], email, form["company"][:120], uid))
        conn.commit()
        _log_login(conn, uid, email, "signup")
    finally:
        conn.close()
    _recruiter_cache[uid] = True
    session.clear()
    session.permanent = True
    session["user_id"] = uid
    session["username"] = email
    return redirect(url_for("recruiter_new"))


@app.route("/recruiter")
def recruiter_home():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        me = _recruiter_ctx(conn, uid)
        posts = rec.recruiter_posts(conn, uid)
        limit_error = rec.posting_limits_error(conn, uid)
    finally:
        conn.close()
    return render_template("recruiter.html", view="home", me=me, posts=posts, limit_error=limit_error,
                           posted=request.args.get("posted", ""), limits=_recruiter_limits())


def _render_editor(me, form, error=None, post=None, code=200):
    return render_template("recruiter.html", view="edit", me=me, form=form, error=error, post=post,
                           employment_types=rec.EMPLOYMENT_TYPES, limits=_recruiter_limits()), code


@app.route("/recruiter/new", methods=["GET", "POST"])
def recruiter_new():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        me = _recruiter_ctx(conn, uid)
        if request.method == "GET":
            return _render_editor(me, {"company": me.get("company_name") or ""},
                                  error=rec.posting_limits_error(conn, uid) or None)
        fields, error = rec.validate_fields(request.form)
        error = error or rec.posting_limits_error(conn, uid)
        if error:
            return _render_editor(me, {**fields, "requirements": "\n".join(fields["requirements"])}, error=error, code=400)
        post = rec.create_post(conn, uid, fields)
    finally:
        conn.close()
    if post["status"] == "live":
        rec.match_post_in_background(post["post_id"])
    else:
        admin_to = recipient_for_user(1)
        _notify_async(admin_to, f"Recruiter post to approve: {post['title']} at {post['company']}",
                      f"<p>{me.get('name') or me.get('username')} ({me.get('email')}) posted <b>{post['title']}</b> at "
                      f"{post['company']}. It's their first post, so it waits for you.</p>"
                      f"<p><a href=\"{_site_url('/users#recruiter-posts')}\">Review it in the Admin Console</a></p>")
    return redirect(url_for("recruiter_home", posted=post["post_id"]))


@app.route("/recruiter/post/<post_id>/edit", methods=["GET", "POST"])
def recruiter_edit(post_id):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        me = _recruiter_ctx(conn, uid)
        post = _own_post_or_404(conn, uid, post_id)
        if request.method == "GET":
            return _render_editor(me, {**post, "requirements": "\n".join(post["requirements_list"])}, post=post)
        fields, error = rec.validate_fields(request.form)
        if error:
            return _render_editor(me, {**fields, "requirements": "\n".join(fields["requirements"])}, error=error,
                                  post=post, code=400)
        rec.update_post(conn, post, fields)
        if post["status"] == "rejected":
            # Fixed up after a rejection: back in the queue
            conn.execute("UPDATE recruiter_posts SET status = 'pending' WHERE post_id = ?", (post_id,))
            conn.commit()
    finally:
        conn.close()
    return redirect(url_for("recruiter_post", post_id=post_id, saved=1))


@app.route("/recruiter/post/<post_id>")
def recruiter_post(post_id):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        rec.expire_posts(conn)
        me = _recruiter_ctx(conn, uid)
        post = _own_post_or_404(conn, uid, post_id)
        people = rec.applicants(conn, post_id)
        post["match_count"] = conn.execute(
            "SELECT COUNT(*) FROM recruiter_matches WHERE post_id = ? AND job_id IS NOT NULL", (post_id,)).fetchone()[0]
        limit_error = rec.posting_limits_error(conn, uid) if post["status"] in ("closed", "expired") else ""
    finally:
        conn.close()
    return render_template("recruiter.html", view="post", me=me, post=post, applicants=people,
                           saved=request.args.get("saved"), limit_error=limit_error, limits=_recruiter_limits())


@app.route("/recruiter/post/<post_id>/<action>", methods=["POST"])
def recruiter_post_action(post_id, action):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    rematch = False
    try:
        post = _own_post_or_404(conn, uid, post_id)
        if action == "close" and post["status"] in rec.OPEN_STATUSES:
            rec.close_post(conn, post_id)
        elif action == "renew" and post["status"] in ("live", "closed", "expired"):
            if post["status"] != "live":
                error = rec.posting_limits_error(conn, uid)
                if error:
                    return redirect(url_for("recruiter_post", post_id=post_id))
            trusted = _recruiter_ctx(conn, uid).get("recruiter_trusted")
            if trusted:
                rec.publish_post(conn, post_id)
                rematch = True
            else:
                conn.execute("UPDATE recruiter_posts SET status = 'pending' WHERE post_id = ?", (post_id,))
                conn.commit()
        else:
            abort(400)
    finally:
        conn.close()
    if rematch:
        rec.match_post_in_background(post_id)
    return redirect(url_for("recruiter_post", post_id=post_id))


@app.route("/api/recruiter/parse", methods=["POST"])
def api_recruiter_parse():
    uid = get_user_id()
    text = ((request.get_json(silent=True) or {}).get("text") or "").strip()
    if len(text) < 40:
        return jsonify({"ok": False, "error": "Paste the whole job description first."}), 400
    if not login_throttle.allow(("user", uid), "jd_parse", RECRUITER_PARSES_PER_HOUR, 3600):
        return jsonify({"ok": False, "error": "That's a lot of job descriptions in an hour. Fill the form by hand, or try again later."}), 429
    conn = get_conn(DB_PATH)
    try:
        company = _recruiter_ctx(conn, uid).get("company_name") or ""
    finally:
        conn.close()
    return jsonify({"ok": True, "fields": rec.parse_posting(text, company_hint=company)})


@app.route("/jobs/r/<post_id>")
def public_posting(post_id):
    """A recruiter's post as its own page: open to anyone while it's live; the owner and admin always."""
    uid = session.get("user_id")
    conn = get_conn(DB_PATH)
    try:
        rec.expire_posts(conn)
        post = rec.get_post(conn, post_id)
        if not post or (post["status"] != "live" and uid not in (post["recruiter_id"], 1)):
            abort(404)
        on_board = None
        if uid and not _is_recruiter(uid):
            row = conn.execute("SELECT job_id FROM jobs WHERE job_id = ? AND user_id = ?",
                               (rec.seeker_job_id(post_id, uid), uid)).fetchone()
            on_board = row[0] if row else ""
    finally:
        conn.close()
    return render_template("recruiter.html", view="public", post=post, on_board=on_board, limits=_recruiter_limits())


@app.route("/api/job/<job_id>/recruiter-apply", methods=["POST"])
def api_recruiter_apply(job_id):
    uid = get_user_id()
    data = request.get_json(silent=True) or {}
    conn = get_conn(DB_PATH)
    try:
        ok, message, post = rec.apply(conn, uid, job_id, data.get("email", ""), data.get("note", ""))
        if ok:
            add_timeline(conn, job_id, "Sent resume to the recruiter")
            to = recipient_for_user(post["recruiter_id"])
            name = conn.execute("SELECT name, username FROM users WHERE id = ?", (uid,)).fetchone()
    finally:
        conn.close()
    if not ok:
        return jsonify({"ok": False, "error": message}), 400
    from html import escape
    _notify_async(to, f"New applicant for {post['title']}",
                  f"<p>{escape((name[0] or name[1]) if name else 'A job seeker')} sent their resume for "
                  f"<b>{escape(post['title'])}</b>.</p>"
                  f"<p><a href=\"{_site_url(url_for('recruiter_post', post_id=post['post_id']))}\">See their resume and match score</a></p>")
    return jsonify({"ok": True, "message": message})


@app.route("/api/admin/recruiter-posts/<post_id>/<action>", methods=["POST"])
def admin_recruiter_post(post_id, action):
    """Approve or turn down a recruiter's first post. Approving trusts the recruiter's later posts."""
    if not is_admin():
        return jsonify({"ok": False, "error": "unauthorized"}), 403
    conn = get_conn(DB_PATH)
    try:
        if action == "approve":
            post = rec.approve_post(conn, post_id)
        elif action == "reject":
            post = rec.reject_post(conn, post_id, (request.get_json(silent=True) or {}).get("note", ""))
        else:
            return jsonify({"ok": False, "error": "Unknown action"}), 400
    finally:
        conn.close()
    if not post:
        return jsonify({"ok": False, "error": "No such post."}), 404
    from html import escape
    to = recipient_for_user(post["recruiter_id"])
    if action == "approve":
        rec.match_post_in_background(post_id)
        _notify_async(to, f"Your job post is live: {post['title']}",
                      f"<p><b>{escape(post['title'])}</b> is now live on Sunny Side, and your next posts go live straight away.</p>"
                      f"<p><a href=\"{_site_url(url_for('recruiter_post', post_id=post_id))}\">See your post</a></p>")
    else:
        note = f"<p>Note from the reviewer: {escape(post.get('review_note') or '')}</p>" if post.get("review_note") else ""
        _notify_async(to, f"Your job post wasn't approved: {post['title']}",
                      f"<p><b>{escape(post['title'])}</b> wasn't approved.</p>{note}"
                      f"<p>You can edit it and it goes back for review.</p>")
    return jsonify({"ok": True, "status": post["status"]})


@app.errorhandler(500)
def _server_error(e):
    """Log what broke with who and where, and answer API calls with JSON the page can show."""
    original = getattr(e, "original_exception", None) or e
    app.logger.error("Unhandled error on %s %s (user %s): %r", request.method, request.path,
                     session.get("user_id"), original, exc_info=original if isinstance(original, BaseException) else None)
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Something went wrong on our side. Try again in a moment."}), 500
    return "Something went wrong on our side. Go back and try again.", 500


@app.route("/healthz")
def healthz():
    """For the host's health check: the app is up and the database answers."""
    try:
        conn = get_conn(DB_PATH)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
    except Exception as e:
        app.logger.error("Health check failed: %s", e)
        return jsonify({"ok": False}), 503
    # Render sets RENDER_GIT_COMMIT, so this also tells you which version is live
    return jsonify({"ok": True, "env": APP_ENV, "version": (os.getenv("RENDER_GIT_COMMIT") or "")[:7]})


# ── API ────────────────────────────────────────────────────────────────────

@app.route("/api/job/<job_id>/status", methods=["POST"])
def set_status(job_id):
    status = request.json.get("status")
    allowed = {"whatsapp", "new", "scored", "shortlisted", "ready", "applied", "interviewing", "offer", "rejected", "archived"}
    if status not in allowed:
        return jsonify({"error": "invalid"}), 400
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    conn.execute("UPDATE jobs SET status=? WHERE job_id=? AND user_id=?", (status, job_id, uid))
    add_timeline(conn, job_id, f"Status → {status}")
    conn.commit()
    conn.close()
    
    # Re-score the inbox with the new preference signal, in the background
    rescore_inbox_in_background(uid)
    return jsonify({"ok": True, "status": status})


@app.route("/api/job/<job_id>/cover-letter", methods=["PUT"])
def save_cover_letter(job_id):
    d = request.json
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    conn.execute("UPDATE cover_letters SET subject=?, body=? WHERE job_id=? AND user_id=?",
                 (d["subject"], d["body"], job_id, uid))
    conn.commit(); conn.close()
    return jsonify({"ok": True})


@app.route("/api/job/<job_id>/note", methods=["POST"])
def save_note(job_id):
    d = request.json
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    conn.execute(
        "INSERT OR REPLACE INTO application_notes (job_id, note, linkedin_note, user_id) VALUES (?,?,?,?)",
        (job_id, d.get("note",""), d.get("linkedin_note",""), uid)
    )
    conn.commit(); conn.close()
    return jsonify({"ok": True})


@app.route("/api/job/<job_id>/regenerate", methods=["POST"])
def regenerate(job_id):
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    job = conn.execute("SELECT * FROM jobs WHERE job_id=? AND user_id=?", (job_id, uid)).fetchone()
    if not job:
        conn.close(); return jsonify({"error": "not found"}), 404
    j = dict(job)
    contact = conn.execute(
        "SELECT name, title FROM contacts WHERE job_id=? AND user_id=? LIMIT 1", (job_id, uid)
    ).fetchone()
    cn = contact[0] if contact else "Hiring Team"
    ct = contact[1] if contact else "Recruiter"

    settings = get_user_settings(conn, uid)
    score_data = score_job(j["title"], j["company"], j.get("description",""), resume_text=settings.get("resume_text"), api_key=settings.get("gemini_api_key"), user_id=uid)
    letter     = generate_cover_letter(j["title"], j["company"], j.get("description",""), cn, ct, resume_text=settings.get("resume_text"), api_key=settings.get("gemini_api_key"), candidate_name=settings.get("name") or "")
    li_note    = generate_linkedin_note(cn, ct, j["company"], j["title"], api_key=settings.get("gemini_api_key"))

    conn.execute("UPDATE jobs SET ai_score=?, ai_summary=?, key_reqs=? WHERE job_id=? AND user_id=?",
                 (score_data["score"], score_data["fit_summary"],
                  json.dumps(score_data.get("key_requirements",[])), job_id, uid))
    conn.execute(
        "INSERT OR REPLACE INTO cover_letters (job_id, subject, body, linkedin_note, created_at, user_id) VALUES (?,?,?,?,?,?)",
        (job_id, letter["subject"], letter["body"], li_note, datetime.now().isoformat(), uid)
    )
    add_timeline(conn, job_id, "Regenerated cover letter")
    conn.commit(); conn.close()
    return jsonify({"ok": True, "score": score_data["score"],
                    "fit_summary": score_data["fit_summary"],
                    "cover_letter": letter, "linkedin_note": li_note,
                    "key_requirements": score_data.get("key_requirements",[])})


@app.route("/api/job/<job_id>/send-email", methods=["POST"])
def send_email(job_id):
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    j_row = conn.execute("SELECT * FROM jobs WHERE job_id=? AND user_id=?", (job_id, uid)).fetchone()
    if not j_row:
        conn.close(); return jsonify({"error": "not found"}), 404
    j  = dict(j_row)
    cl = conn.execute("SELECT * FROM cover_letters WHERE job_id=? AND user_id=?", (job_id, uid)).fetchone()
    c  = conn.execute("SELECT * FROM contacts WHERE job_id=? AND user_id=? LIMIT 1", (job_id, uid)).fetchone()
    conn.close()
    if not cl:
        return jsonify({"error": "no cover letter"}), 400
    item = {**j, "score": j.get("ai_score",0),
            "fit_summary": j.get("ai_summary",""),
            "key_requirements": json.loads(j.get("key_reqs") or "[]"),
            "cover_letter_subject": cl["subject"],
            "cover_letter_body": cl["body"],
            "contact_name": c["name"] if c else "Hiring Team",
            "contact_title": c["title"] if c else "",
            "linkedin_note": cl.get("linkedin_note","") if cl else ""}
    ok = send_email_digest([item], recipient=recipient_for_user(uid))
    if ok:
        conn2 = get_conn(DB_PATH)
        conn2.execute("UPDATE jobs SET status='applied' WHERE job_id=? AND user_id=?", (job_id, uid))
        add_timeline(conn2, job_id, "Email sent → applied")
        conn2.commit(); conn2.close()
    return jsonify({"ok": ok, "message": "Email sent!" if ok else "Couldn't send. Add your email address in settings, or email isn't configured on this server."})


@app.route("/api/bulk", methods=["POST"])
def bulk_action():
    d      = request.json
    action = d.get("action")
    ids    = d.get("job_ids", [])
    conn   = get_conn(DB_PATH)
    uid    = get_user_id()

    if action in ("shortlist", "archive", "applied"):
        status_map = {"shortlist": "shortlisted", "archive": "archived", "applied": "applied"}
        for jid in ids:
            conn.execute("UPDATE jobs SET status=? WHERE job_id=? AND user_id=?", (status_map[action], jid, uid))
            add_timeline(conn, jid, f"Bulk → {status_map[action]}")

    elif action == "send-digest":
        items = []
        for jid in ids:
            j  = conn.execute("SELECT * FROM jobs WHERE job_id=? AND user_id=?", (jid, uid)).fetchone()
            cl = conn.execute("SELECT * FROM cover_letters WHERE job_id=? AND user_id=?", (jid, uid)).fetchone()
            c  = conn.execute("SELECT * FROM contacts WHERE job_id=? AND user_id=? LIMIT 1", (jid, uid)).fetchone()
            if j and cl:
                jd = dict(j)
                items.append({
                    **jd, "score": jd.get("ai_score",0),
                    "fit_summary": jd.get("ai_summary",""),
                    "key_requirements": json.loads(jd.get("key_reqs") or "[]"),
                    "cover_letter_subject": cl["subject"],
                    "cover_letter_body": cl["body"],
                    "contact_name": c["name"] if c else "Hiring Team",
                    "contact_title": c["title"] if c else "",
                    "linkedin_note": cl.get("linkedin_note","") if cl else "",
                })
        send_email_digest(items, recipient=recipient_for_user(uid))

    conn.commit(); conn.close()
    return jsonify({"ok": True})


@app.route("/api/pipeline/move", methods=["POST"])
def pipeline_move():
    d = request.json
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    conn.execute("UPDATE jobs SET status=? WHERE job_id=? AND user_id=?", (d["status"], d["job_id"], uid))
    add_timeline(conn, d["job_id"], f"Pipeline → {d['status']}")
    conn.commit(); conn.close()
    return jsonify({"ok": True})


def run_daily_recommendations():
    if flags.enabled("market_scan", True):  # runs unless switched Off
        try:
            import market_scan
            market_scan.run(lambda: get_conn(DB_PATH))
            home_stats.clear_cache()
        except Exception as e:
            print(f"Market scan failed: {e}")

    conn = get_conn(DB_PATH)
    users = conn.execute("SELECT id, daily_recs_min_score FROM users WHERE daily_recs_enabled = 1 "
                         "AND COALESCE(account_type, 'seeker') = 'seeker'").fetchall()
    conn.close()

    for user in users:
        uid = user[0]
        min_score = user[1] if user[1] is not None else 7.5
        try:
            # 1. Clear old daily picks and remember which jobs already existed
            conn = get_conn(DB_PATH)
            conn.execute("UPDATE jobs SET is_daily_pick = 0 WHERE user_id = ?", (uid,))
            conn.commit()
            before = {r[0] for r in conn.execute("SELECT job_id FROM jobs WHERE user_id = ?", (uid,)).fetchall()}
            conn.close()

            # 2. Scrape, enrich, sync email, score
            run_user_sync(uid, min_score=0)

            # 3. Today's picks: jobs added in this run that clear the user's bar
            conn = get_conn(DB_PATH)
            rows = conn.execute(
                "SELECT job_id, title, company, location, url, ai_score, ai_summary FROM jobs WHERE user_id = ? AND ai_score >= ?",
                (uid, min_score)
            ).fetchall()
            picks = [dict(r) for r in rows if r[0] not in before]
            now = datetime.now().isoformat()
            for pick in picks:
                conn.execute("UPDATE jobs SET is_daily_pick = 1, picked_at = ? WHERE job_id = ? AND user_id = ?", (now, pick["job_id"], uid))
            conn.commit()
            conn.close()

            # 4. Email digest to this user only
            to = recipient_for_user(uid)
            if picks and to:
                send_email_digest([{**pick, "score": pick.get("ai_score") or 0, "fit_summary": pick.get("ai_summary") or ""} for pick in picks], recipient=to)

            # 5. Weekly recap on Mondays, never twice in one week
            if to:
                send_weekly_summary_if_due(uid, to)
        except Exception as e:
            print(f"Daily recommendations failed for user {uid}: {e}")


WEEKLY_SUMMARY_WEEKDAY = int(os.getenv("WEEKLY_SUMMARY_WEEKDAY", "0"))  # Monday


def send_weekly_summary_if_due(uid, to, now=None):
    now = now or datetime.now()
    if now.weekday() != WEEKLY_SUMMARY_WEEKDAY:
        return False
    conn = get_conn(DB_PATH)
    try:
        row = conn.execute("SELECT weekly_summary_sent_at, name FROM users WHERE id = ?", (uid,)).fetchone()
        last = followups._parse(row[0]) if row else None
        if last and now - last < timedelta(days=6):
            return False
        summary = followups.weekly_summary(conn, uid, now=now)
        board_url = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
        html = followups.weekly_email_html(summary, name=(row[1] if row else "") or "",
                                           board_url=f"{board_url}/" if board_url else "")
        if not send_email(to, "Your week in job hunting", html):
            return False
        conn.execute("UPDATE users SET weekly_summary_sent_at = ? WHERE id = ?", (now.isoformat(), uid))
        conn.commit()
        return True
    finally:
        conn.close()


@app.route("/api/followups", methods=["GET"])
def api_followups():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        return jsonify({"ok": True, "days": followups.FOLLOWUP_DAYS, "jobs": followups.stale_applications(conn, uid)})
    finally:
        conn.close()


def _followup_job(conn, uid, job_id):
    for job in followups.stale_applications(conn, uid, days=0):
        if job["job_id"] == job_id:
            return job
    return None


@app.route("/api/job/<job_id>/followup/draft", methods=["POST"])
def api_followup_draft(job_id):
    uid = get_user_id()
    if not ve.rate_limiter.allow(uid, "followup_draft", 10):
        return jsonify({"ok": False, "error": "Too many drafts at once. Try again in a minute."}), 429
    conn = get_conn(DB_PATH)
    try:
        job = _followup_job(conn, uid, job_id)
        if not job:
            return jsonify({"ok": False, "error": "Job not found"}), 404
        settings = get_user_settings(conn, uid)
    finally:
        conn.close()
    draft = followups.draft_followup(job, candidate_name=settings.get("name") or "",
                                     resume_text=settings.get("resume_text") or "",
                                     api_key=settings.get("gemini_api_key") or None)
    return jsonify({"ok": True, "job": job, **draft})


@app.route("/api/job/<job_id>/followup/done", methods=["POST"])
def api_followup_done(job_id):
    """Followed up (or chose to wait): hide the reminder for another FOLLOWUP_DAYS."""
    uid = get_user_id()
    sent = bool((request.get_json(silent=True) or {}).get("sent"))
    conn = get_conn(DB_PATH)
    try:
        if not conn.execute("SELECT 1 FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone():
            return jsonify({"ok": False, "error": "Job not found"}), 404
        followups.snooze(conn, uid, job_id)
        if sent:
            add_timeline(conn, job_id, "Followed up")
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/summary/weekly", methods=["GET"])
def api_weekly_summary():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        s = followups.weekly_summary(conn, uid)
    finally:
        conn.close()
    return jsonify({"ok": True, "text": followups.summary_sentence(s), **s})


@app.route("/api/cron/daily-recommendations", methods=["POST"])
def cron_daily_recommendations():
    expected_token = os.environ.get("CRON_SECRET", "")
    if not expected_token:
        return jsonify({"ok": False, "error": "CRON_SECRET is not configured"}), 503
    auth_header = request.headers.get("X-Cron-Token", "")
    if not hmac.compare_digest(auth_header, expected_token):
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    started = run_in_background(("daily-recs",), run_daily_recommendations)
    return jsonify({"ok": True, "started": started})


@app.route("/api/recommendations/today", methods=["GET"])
def get_daily_recommendations():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    picks = conn.execute(
        """SELECT job_id, title, company, location, url, ai_score, ai_summary, picked_at 
           FROM jobs 
           WHERE user_id = ? AND is_daily_pick = 1 
           ORDER BY ai_score DESC""", (uid,)
    ).fetchall()
    conn.close()
    return jsonify({
        "ok": True,
        "picks": [dict(p) for p in picks]
    })


@app.route("/api/job/<job_id>/interview-round", methods=["POST"])
def update_interview_round(job_id):
    uid = get_user_id()
    d = request.json or {}
    round_name = str(d.get("round", "")).strip()[:80]
    when = None
    if d.get("when"):
        when = progress._parse(str(d["when"])[:40])
        if not when:
            return jsonify({"ok": False, "error": "That date doesn't look right."}), 400
    
    conn = get_conn(DB_PATH)
    row = conn.execute("SELECT 1 FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone()
    if not row:
        conn.close()
        return jsonify({"ok": False, "error": "Job not found"}), 404
        
    from datetime import datetime
    
    at = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if when else None
    conn.execute(
        "UPDATE jobs SET interview_round = ?, interview_round_updated_at = ?, interview_at = ? WHERE job_id = ? AND user_id = ?",
        (round_name, datetime.now().isoformat(), at, job_id, uid)
    )
    conn.commit()
    
    add_timeline(conn, job_id, f"Interview round -> {round_name}" + (f" on {at}" if at else ""))
    
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/job/<job_id>/interview.ics")
def interview_calendar_file(job_id):
    """A calendar invite (with reminders a day and an hour before) for the job's next interview."""
    conn = get_conn(DB_PATH)
    try:
        row = conn.execute("SELECT job_id, title, company, url, interview_round, interview_at FROM jobs WHERE job_id = ? AND user_id = ?",
                           (job_id, get_user_id())).fetchone()
    finally:
        conn.close()
    at = progress._parse(row["interview_at"]) if row else None
    if not at:
        return "No interview time set for this job.", 404
    body = progress.interview_ics(dict(row), at)
    name = re.sub(r"[^A-Za-z0-9]+", "-", f"interview-{row['company'] or 'job'}").strip("-").lower()
    return app.response_class(body, mimetype="text/calendar",
                              headers={"Content-Disposition": f'attachment; filename="{name}.ics"'})


@app.route("/progress")
def progress_page():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        data = progress.compute_progress(conn, uid)
        interviews = progress.upcoming_interviews(conn, uid)
        stats = _stats(conn)
    finally:
        conn.close()
    return render_template("dashboard.html", view_mode="progress", progress=data, interviews=interviews, stats=stats)


# ── Learn: courses on the skills a resume is missing (learning.py) ───────

def _learn_context(conn, uid):
    settings = get_user_settings(conn, uid)
    return settings.get("resume_text") or "", settings.get("gemini_api_key") or get_fallback_gemini_key()


@app.route("/learn")
@app.route("/learn/<int:course_id>")
def learn_view(course_id=None):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        if course_id is not None and not learning.get_course(conn, uid, course_id):
            return redirect(url_for("learn_view"))
        settings = get_user_settings(conn, uid, mask_secrets=True)
        stats = _stats(conn)
    finally:
        conn.close()
    return render_template("dashboard.html", view_mode="learn", stats=stats, settings=settings,
                           course_id=course_id, start_skills=_learn_skills_arg(),
                           learn_from=request.args.get("from") if request.args.get("from") in ("career-switch",) else "")


def _learn_skills_arg() -> list[str]:
    """Skills named in the link (?skill=A&skill=B), cleaned, de-duplicated and capped, in the order given."""
    out, seen = [], set()
    for raw in request.args.getlist("skill"):
        s = learning.clean_skill(raw)
        k = learning.skill_key(s)
        if len(s) >= 2 and k not in seen:
            seen.add(k)
            out.append(s)
    return out[:learning.MAX_START_SKILLS]


@app.route("/api/learn/catalog", methods=["GET"])
def learn_catalog():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        resume, _ = _learn_context(conn, uid)
        courses = learning.list_courses(conn, uid)
        gaps = learning.skill_gaps(conn, uid, resume)
    finally:
        conn.close()
    by_skill = {learning.skill_key(c["skill"]): c["id"] for c in courses}
    for g in gaps:
        g["course_id"] = by_skill.get(learning.skill_key(g["skill"]))
    return jsonify({"ok": True, "courses": courses, "gaps": gaps, "has_resume": bool(resume.strip())})


@app.route("/api/learn/courses", methods=["POST"])
def learn_start():
    uid = get_user_id()
    skill = learning.clean_skill((request.get_json(silent=True) or {}).get("skill"))
    if len(skill) < 2:
        return jsonify({"ok": False, "error": "Type the skill you want to learn."}), 400
    conn = get_conn(DB_PATH)
    try:
        existing = learning.find_course(conn, uid, skill)
        if existing:
            return jsonify({"ok": True, "id": existing["id"], "created": False})
        if not ve.rate_limiter.allow(uid, "learn_start", 6):
            return jsonify({"ok": False, "error": "That's a lot of new courses at once. Give it a minute."}), 429
        resume, key = _learn_context(conn, uid)
        course, created = learning.start_course(conn, uid, skill, resume=resume, api_key=key)
    finally:
        conn.close()
    return jsonify({"ok": True, "id": course["id"], "created": created})


@app.route("/api/learn/courses/<int:course_id>", methods=["GET"])
def learn_course(course_id):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        course = learning.get_course(conn, uid, course_id)
    finally:
        conn.close()
    if not course:
        return jsonify({"ok": False, "error": "Course not found"}), 404
    view = learning.course_view(course)
    if course.get("completed_at"):
        view["certificate"] = learning.certificate_id(course)
    return jsonify({"ok": True, "course": view})


@app.route("/api/learn/courses/<int:course_id>/delete", methods=["POST"])
def learn_delete(course_id):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        learning.delete_course(conn, uid, course_id)
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/learn/courses/<int:course_id>/lessons/<int:index>", methods=["GET"])
def learn_lesson(course_id, index):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        course = learning.get_course(conn, uid, course_id)
        if not course:
            return jsonify({"ok": False, "error": "Course not found"}), 404
        if not 0 <= index < len(course["outline"].get("lessons") or []):
            return jsonify({"ok": False, "error": "Lesson not found"}), 404
        if str(index) not in course["lessons"] and not ve.rate_limiter.allow(uid, "learn_write", 12):
            return jsonify({"ok": False, "error": "Writing lessons too fast. Give it a minute."}), 429
        _, key = _learn_context(conn, uid)
        content = learning.lesson(conn, course, index, api_key=key)
    finally:
        conn.close()
    if not content:
        return jsonify({"ok": False, "error": "Lesson not found"}), 404
    meta = course["outline"]["lessons"][index]
    return jsonify({"ok": True, "index": index, "title": meta["title"], "minutes": meta.get("minutes", 15),
                    "summary": meta.get("summary", ""),
                    "sections": content["sections"], "key_points": content.get("key_points", []),
                    "example": content.get("example", ""), "practice": content.get("practice", ""),
                    "fallback": bool(content.get("fallback")),
                    "quiz": learning.public_quiz(content["quiz"]),
                    "progress": (course["progress"].get("lessons") or {}).get(str(index)),
                    "videos_link": learning_videos.search_link(f"{course['skill']} {meta['title']}")})


@app.route("/api/learn/courses/<int:course_id>/lessons/<int:index>/quiz", methods=["POST"])
def learn_lesson_quiz(course_id, index):
    uid = get_user_id()
    answers = (request.get_json(silent=True) or {}).get("answers")
    conn = get_conn(DB_PATH)
    try:
        course = learning.get_course(conn, uid, course_id)
        if not course:
            return jsonify({"ok": False, "error": "Course not found"}), 404
        try:
            result = learning.record_lesson_quiz(conn, course, index, answers)
        except KeyError:
            return jsonify({"ok": False, "error": "Open the lesson first."}), 400
    finally:
        conn.close()
    return jsonify({"ok": True, **result})


@app.route("/api/learn/courses/<int:course_id>/final", methods=["GET", "POST"])
def learn_final(course_id):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        course = learning.get_course(conn, uid, course_id)
        if not course:
            return jsonify({"ok": False, "error": "Course not found"}), 404
        if not learning.lessons_done(course):
            return jsonify({"ok": False, "error": "Pass every lesson's quiz to unlock the final test."}), 403
        if request.method == "GET":
            if not course["final_quiz"] and not ve.rate_limiter.allow(uid, "learn_write", 12):
                return jsonify({"ok": False, "error": "Writing lessons too fast. Give it a minute."}), 429
            _, key = _learn_context(conn, uid)
            quiz = learning.final_quiz(conn, course, api_key=key)
            return jsonify({"ok": True, "quiz": learning.public_quiz(quiz), "progress": course["progress"].get("final")})
        result = learning.record_final(conn, course, (request.get_json(silent=True) or {}).get("answers"))
        if result["passed"]:
            result["resume_line"] = course["outline"].get("resume_line", "")
            result["certificate"] = learning.certificate_id(course)
    finally:
        conn.close()
    return jsonify({"ok": True, **result})


@app.route("/api/learn/courses/<int:course_id>/videos", methods=["GET"])
def learn_videos(course_id):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        course = learning.get_course(conn, uid, course_id)
        if not course:
            return jsonify({"ok": False, "error": "Course not found"}), 404
        groups = learning_videos.videos_for_gaps(conn, [course["skill"]])
    finally:
        conn.close()
    g = groups[0] if groups else {"videos": [], "more": learning_videos.search_link(course["skill"])}
    return jsonify({"ok": True, "videos": g["videos"], "more": g["more"]})


@app.route("/api/job/<job_id>/interview-prep", methods=["GET"])
def get_job_interview_prep(job_id):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    
    prep = conn.execute(
        "SELECT quick_questions, deep_questions FROM interview_prep WHERE job_id = ? AND user_id = ?",
        (job_id, uid)
    ).fetchone()
    
    if prep:
        conn.close()
        return jsonify({
            "ok": True,
            "quick_questions": json.loads(prep[0] or "[]"),
            "deep_questions": json.loads(prep[1] or "[]")
        })
        
    job = conn.execute(
        "SELECT title, company, description FROM jobs WHERE job_id = ? AND user_id = ?",
        (job_id, uid)
    ).fetchone()
    
    if not job:
        conn.close()
        return jsonify({"ok": False, "error": "Job not found"}), 404
        
    row = conn.execute("SELECT resume_text FROM users WHERE id = ?", (uid,)).fetchone()
    resume_text = row[0] if row else None
    api_key = get_user_secrets(conn, uid)["gemini_api_key"] or None
    
    from ai_engine import generate_interview_prep
    from datetime import datetime
    
    try:
        prep_data = generate_interview_prep(job[0], job[1], job[2] or "", resume_text, api_key)
        quick_json = json.dumps(prep_data.get("quick_questions", []))
        deep_json = json.dumps(prep_data.get("deep_questions", []))
        
        conn.execute(
            """INSERT OR REPLACE INTO interview_prep (job_id, quick_questions, deep_questions, created_at, user_id)
               VALUES (?, ?, ?, ?, ?)""",
            (job_id, quick_json, deep_json, datetime.now().isoformat(), uid)
        )
        conn.commit()
        conn.close()
        
        return jsonify({
            "ok": True,
            "quick_questions": prep_data.get("quick_questions", []),
            "deep_questions": prep_data.get("deep_questions", [])
        })
    except Exception as e:
        conn.close()
        return jsonify({"ok": False, "error": f"Failed to generate prep questions: {e}"}), 500


@app.route("/api/job/<job_id>/interview-prep/feedback", methods=["POST"])
def interview_prep_feedback(job_id):
    """Grades one practice answer (spoken or typed) for a job the user owns."""
    uid = get_user_id()
    d = request.get_json(silent=True) or {}
    g.voice_lang = ve.reply_lang(d.get("lang"), str(d.get("answer") or ""))
    limited = _voice_rate_limited(uid, "quiz_feedback", 20)
    if limited:
        return limited
    question = str(d.get("question") or "").strip()
    if not question:
        return jsonify({"ok": False, "error": "No question provided"}), 400
    conn = get_conn(DB_PATH)
    try:
        job = conn.execute("SELECT title, company FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone()
        if not job:
            return jsonify({"ok": False, "error": "Job not found"}), 404
        api_key = _voice_api_key(conn, uid)
        row = conn.execute("SELECT resume_text FROM users WHERE id = ?", (uid,)).fetchone()
        resume = (row[0] if row else "") or ""
    finally:
        conn.close()
    result = quiz_coach.grade_answer(question, d.get("hints") or "", d.get("answer") or "",
                                     title=job[0] or "", company=job[1] or "", api_key=api_key, lang=g.voice_lang,
                                     resume=resume, avoid=d.get("avoid") if isinstance(d.get("avoid"), list) else None)
    return jsonify({"ok": True, "lang": g.voice_lang, **result})


@app.route("/api/job/<job_id>/interview-prep/regenerate", methods=["POST"])
def regenerate_job_interview_prep(job_id):
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    
    job = conn.execute(
        "SELECT title, company, description FROM jobs WHERE job_id = ? AND user_id = ?",
        (job_id, uid)
    ).fetchone()
    
    if not job:
        conn.close()
        return jsonify({"ok": False, "error": "Job not found"}), 404
        
    row = conn.execute("SELECT resume_text FROM users WHERE id = ?", (uid,)).fetchone()
    resume_text = row[0] if row else None
    api_key = get_user_secrets(conn, uid)["gemini_api_key"] or None
    
    from ai_engine import generate_interview_prep
    from datetime import datetime
    
    try:
        prep_data = generate_interview_prep(job[0], job[1], job[2] or "", resume_text, api_key)
        quick_json = json.dumps(prep_data.get("quick_questions", []))
        deep_json = json.dumps(prep_data.get("deep_questions", []))
        
        conn.execute(
            """INSERT OR REPLACE INTO interview_prep (job_id, quick_questions, deep_questions, created_at, user_id)
               VALUES (?, ?, ?, ?, ?)""",
            (job_id, quick_json, deep_json, datetime.now().isoformat(), uid)
        )
        conn.commit()
        conn.close()
        
        return jsonify({
            "ok": True,
            "quick_questions": prep_data.get("quick_questions", []),
            "deep_questions": prep_data.get("deep_questions", [])
        })
    except Exception as e:
        conn.close()
        return jsonify({"ok": False, "error": f"Failed to regenerate prep questions: {e}"}), 500


@app.route("/api/stats")
def api_stats():
    conn = get_conn(DB_PATH)
    s = _stats(conn)
    conn.close()
    return jsonify(s)


def run_user_sync(uid, min_score=None):
    """Scrape → contacts → email sync → score for one user. Every step is scoped to uid."""
    from scraper import run_all_scrapers
    from linkedin_finder import enrich_jobs_with_contacts
    from email_scraper import sync_job_statuses_from_email
    from ai_engine import process_new_jobs

    print(f"Background sync started for user {uid}")
    run_all_scrapers(DB_PATH, user_id=uid)
    enrich_jobs_with_contacts(DB_PATH, user_id=uid)
    try:
        sync_job_statuses_from_email(DB_PATH, user_id=uid)
    except Exception as e:
        print(f"Email sync failed for user {uid}: {e}")
    if min_score is None:
        min_score = float(os.getenv("MIN_SCORE", "0.0"))
    digest = process_new_jobs(DB_PATH, min_score=min_score, user_id=uid)
    try:
        rec.match_open_posts_for_user(uid)
    except Exception as e:
        print(f"Recruiter post matching failed for user {uid}: {e}")

    conn = get_conn(DB_PATH)
    conn.execute("UPDATE users SET last_scraped_at = ? WHERE id = ?", (datetime.now().isoformat(), uid))
    conn.commit()
    conn.close()
    print(f"Background sync completed for user {uid}")
    return digest


@app.route("/api/refresh", methods=["POST"])
def refresh_listings():
    from roles import roles_for_user
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        roles = roles_for_user(conn, uid)
    finally:
        conn.close()
    if not roles:
        return jsonify({"ok": False, "error": "Add your resume or a job title in Settings first, so I know which jobs to look for."})
    started = run_in_background(("sync", uid), run_user_sync, uid)
    return jsonify({"ok": True, "message": "Sync started in background" if started else "A sync is already running"})


# ── Web job search (the board's search bar) ───────────────────────────────

_LINKEDIN_JOB_URL = re.compile(r"^https://([a-z]{2,3}\.)?linkedin\.com/jobs/view/[\w%-]+/?$")


@app.route("/api/jobs/search", methods=["GET"])
def search_web_jobs_api():
    from scraper import search_web_jobs
    uid = get_user_id()
    query = (request.args.get("q") or "").strip()[:80]
    location = (request.args.get("location") or "").strip()[:60]
    if len(query) < 2:
        return jsonify({"ok": False, "error": "Type at least two letters to search."}), 400
    if not ve.rate_limiter.allow(uid, "web_search", 10):
        return jsonify({"ok": False, "error": "That's a lot of searches. Give it a minute and try again."}), 429

    remote_only = request.args.get("remote") in ("1", "true", "on")
    found = search_web_jobs(query, location, remote_only=remote_only, boards=_user_boards(uid))
    _remember_search_results(uid, found["results"])
    for r in found["results"]:
        r["snippet"] = _snippet_text(r.pop("description", "") or "")
    conn = get_conn(DB_PATH)
    rows = conn.execute("SELECT url, LOWER(title), LOWER(company) FROM jobs WHERE user_id = ?", (uid,)).fetchall()
    conn.close()
    on_board_urls = {r[0] for r in rows if r[0]}
    on_board_pairs = {(r[1], r[2]) for r in rows}
    for r in found["results"]:
        r["on_board"] = r["url"] in on_board_urls or (r["title"].lower(), r["company"].lower()) in on_board_pairs
    return jsonify({"ok": True, "query": query, "location": location, "remote": remote_only, **found})


def _user_boards(uid):
    from scraper import boards_for_user
    conn = get_conn(DB_PATH)
    try:
        return boards_for_user(conn, uid)
    finally:
        conn.close()


MAX_USER_COMPANIES = 25


@app.route("/api/companies", methods=["GET"])
def list_user_companies():
    from scraper import user_boards
    conn = get_conn(DB_PATH)
    try:
        boards = user_boards(conn, get_user_id())
    finally:
        conn.close()
    return jsonify({"ok": True, "companies": [{"id": b["id"], "company": b["company"], "ats": b["ats"], "board": b["board"]}
                                              for b in boards]})


@app.route("/api/companies", methods=["POST"])
def add_user_company():
    """Follow a company's Greenhouse or Lever careers page; its roles join refreshes and Find Jobs."""
    from scraper import parse_board_url, _fetch_board_postings, COMPANY_BOARDS
    uid = get_user_id()
    data = request.get_json(silent=True) or {}
    cfg = parse_board_url(str(data.get("url", ""))[:300])
    if not cfg:
        return jsonify({"ok": False, "error": "Paste a careers link from Greenhouse or Lever, like jobs.lever.co/acme."}), 400
    if not ve.rate_limiter.allow(uid, "add_company", 10):
        return jsonify({"ok": False, "error": "That's a lot of companies at once. Give it a minute."}), 429
    company = re.sub(r"\s+", " ", str(data.get("company", ""))).strip()[:60] or cfg["board"].replace("-", " ").title()
    if any(b["ats"] == cfg["ats"] and b["board"].lower() == cfg["board"].lower() for b in COMPANY_BOARDS):
        return jsonify({"ok": False, "error": f"{company} is already included for everyone."}), 400
    conn = get_conn(DB_PATH)
    try:
        rows = conn.execute("SELECT ats, board FROM user_company_boards WHERE user_id = ?", (uid,)).fetchall()
        if any(r[0].split(":")[0] == cfg["ats"] and r[1].lower() == cfg["board"].lower() for r in rows):
            return jsonify({"ok": False, "error": "You already follow that company."}), 400
        if len(rows) >= MAX_USER_COMPANIES:
            return jsonify({"ok": False, "error": f"You can follow up to {MAX_USER_COMPANIES} companies."}), 400
    finally:
        conn.close()
    try:
        postings = _fetch_board_postings({**cfg, "company": company})
    except Exception as e:
        print(f"[add company] {cfg}: {e}")
        return jsonify({"ok": False, "error": "Couldn't read that careers page. Check the link and try again."}), 400
    conn = get_conn(DB_PATH)
    try:
        ats = cfg["ats"] + (":eu" if cfg.get("region") == "eu" else "")
        conn.execute("INSERT INTO user_company_boards (user_id, company, ats, board, created_at) VALUES (?, ?, ?, ?, ?)",
                     (uid, company, ats, cfg["board"], datetime.now().isoformat()))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "company": company, "open_roles": len(postings)})


@app.route("/api/companies/<int:board_id>/delete", methods=["POST"])
def delete_user_company(board_id):
    conn = get_conn(DB_PATH)
    try:
        conn.execute("DELETE FROM user_company_boards WHERE id = ? AND user_id = ?", (board_id, get_user_id()))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


# Remote-board results are kept for a while so "Add to board" saves the full
# description the server fetched, not text sent back by the browser.
_SEARCH_RESULTS: dict[tuple[int, str], tuple[float, dict]] = {}
_SEARCH_RESULTS_TTL = 1800
_search_results_lock = threading.Lock()


def _remember_search_results(uid, results):
    now = time.monotonic()
    with _search_results_lock:
        for k in [k for k, (t, _) in _SEARCH_RESULTS.items() if now - t > _SEARCH_RESULTS_TTL]:
            del _SEARCH_RESULTS[k]
        for r in results:
            if r.get("source") in SEARCH_REMOTE_SOURCES:
                _SEARCH_RESULTS[(uid, r["ref"])] = (now, dict(r))


def _recall_search_result(uid, ref):
    with _search_results_lock:
        hit = _SEARCH_RESULTS.get((uid, ref))
    return hit[1] if hit else None


def _snippet_text(text, n=220):
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


def _url_on_host(url, hosts):
    from urllib.parse import urlparse
    try:
        u = urlparse(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in hosts)


def _score_added_job(uid, job_id):
    conn = get_conn(DB_PATH)
    try:
        job = conn.execute("SELECT title, company, description FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone()
        if not job:
            return
        settings = get_user_settings(conn, uid)
        data = score_job(job["title"], job["company"], job["description"] or "", resume_text=settings.get("resume_text"),
                         api_key=settings.get("gemini_api_key"), user_id=uid)
        conn.execute("UPDATE jobs SET ai_score = ?, ai_summary = ?, key_reqs = ?, status = 'scored' WHERE job_id = ? AND user_id = ?",
                     (data.get("score"), data.get("fit_summary") or data.get("summary", ""),
                      json.dumps(data.get("key_requirements", [])), job_id, uid))
        conn.commit()
    finally:
        conn.close()


@app.route("/api/jobs/search/add", methods=["POST"])
def add_web_search_result():
    from scraper import find_board_posting, linkedin_job_id, _fetch_description, _insert_job
    uid = get_user_id()
    data = request.get_json(silent=True) or {}
    source = data.get("source")

    if source == "direct":
        try:
            job = find_board_posting(str(data.get("ref", "")), boards=_user_boards(uid))
        except Exception as e:
            print(f"[web search add] {e}")
            job = None
        if not job:
            return jsonify({"ok": False, "error": "That opening isn't listed anymore."}), 404
    elif source == "linkedin":
        url = str(data.get("ref", "")).strip()
        if not _LINKEDIN_JOB_URL.match(url):
            return jsonify({"ok": False, "error": "That doesn't look like a LinkedIn job link."}), 400
        title = str(data.get("title", "")).strip()[:200]
        company = str(data.get("company", "")).strip()[:120]
        if not title or not company:
            return jsonify({"ok": False, "error": "Missing title or company."}), 400
        job = {
            "job_id": linkedin_job_id(url), "title": title, "company": company,
            "location": str(data.get("location", "")).strip()[:120] or "India",
            "url": url, "source": "linkedin", "description": _fetch_description(url),
            "posted_at": str(data.get("posted_at", ""))[:40],
        }
    elif source in SEARCH_REMOTE_SOURCES:
        from scraper import SOURCE_HOSTS
        ref = str(data.get("ref", ""))[:200]
        cached = _recall_search_result(uid, ref)
        if cached:
            r = cached
        else:
            # Another worker ran the search: fall back to what the browser sent, checked.
            r = {"title": str(data.get("title", "")).strip()[:200], "company": str(data.get("company", "")).strip()[:120],
                 "location": str(data.get("location", "")).strip()[:120] or "Remote",
                 "url": str(data.get("url", "")).strip()[:500], "posted_at": str(data.get("posted_at", ""))[:40],
                 "description": ""}
            if not r["title"] or not r["company"]:
                return jsonify({"ok": False, "error": "Missing title or company."}), 400
        if not _url_on_host(r["url"], SOURCE_HOSTS[source]):
            return jsonify({"ok": False, "error": "That link doesn't match where the job came from."}), 400
        job = {
            "job_id": f"{source}_{re.sub(r'[^a-z0-9]', '_', ref.partition(':')[2].lower())[:80]}",
            "title": r["title"], "company": r["company"], "location": r["location"], "url": r["url"],
            "source": source, "description": (r.get("description") or "")[:3000], "posted_at": r.get("posted_at", ""),
        }
    else:
        return jsonify({"ok": False, "error": "Unknown source."}), 400

    conn = get_conn(DB_PATH)
    try:
        from scraper import find_duplicate
        dup = conn.execute("SELECT job_id FROM jobs WHERE user_id = ? AND url = ?", (uid, job["url"])).fetchone()
        dup_id = dup[0] if dup else find_duplicate(conn, uid, job["title"], job["company"])
        if dup_id:
            return jsonify({"ok": True, "already": True, "job_id": dup_id})
        if not _insert_job(conn, job, user_id=uid):
            return jsonify({"ok": True, "already": True, "job_id": job["job_id"]})
        add_timeline(conn, job["job_id"], "Added from web search")
        conn.commit()
    finally:
        conn.close()
    run_in_background(("score", uid, job["job_id"]), _score_added_job, uid, job["job_id"])
    return jsonify({"ok": True, "job_id": job["job_id"]})


# ── Career Switch: paths away from the role the user already targets ─────

def _career_context(conn, uid):
    """The role the board is already built around, plus resume and key for suggestions."""
    from roles import roles_for_user
    settings = get_user_settings(conn, uid)
    current = (settings.get("designation") or "").strip() or next(iter(roles_for_user(conn, uid)), "")
    if not current:
        row = conn.execute("SELECT title, COUNT(*) AS n FROM jobs WHERE user_id = ? GROUP BY title ORDER BY n DESC LIMIT 1",
                           (uid,)).fetchone()
        current = row[0] if row else ""
    return current, settings.get("resume_text") or "", settings.get("gemini_api_key") or get_fallback_gemini_key()


@app.route("/map")
def map_view():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        pins, unplaced = home_stats.board_pins(conn, uid)
        nearby = home_stats.nearby_openings(conn, uid)
        stats = _stats(conn)
    finally:
        conn.close()
    return render_template("dashboard.html", view_mode="map", map_pins=pins, map_unplaced=unplaced, map_places=home_stats.map_places(),
                           map_nearby=nearby, stats=stats)


@app.route("/career-switch")
def career_switch_view():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    current, _, _ = _career_context(conn, uid)
    settings = get_user_settings(conn, uid, mask_secrets=True)
    stats = _stats(conn)
    conn.close()
    return render_template("dashboard.html", view_mode="career", stats=stats, settings=settings, current_role=current)


@app.route("/api/career-switch/paths", methods=["GET"])
def career_switch_paths():
    from career_switch import suggest_paths
    uid = get_user_id()
    refresh = request.args.get("refresh") == "1"
    if refresh and not ve.rate_limiter.allow(uid, "career_paths", 5):
        return jsonify({"ok": False, "error": "You've asked for fresh ideas a few times already. Give it a minute."}), 429
    conn = get_conn(DB_PATH)
    current, resume, key = _career_context(conn, uid)
    conn.close()
    found = suggest_paths(uid, current, resume, api_key=key, refresh=refresh)
    return jsonify({"ok": True, "current_role": current, **found})


_CS_DAYS = {"1": 1, "3": 3, "7": 7, "30": 30}


def _resume_profile(conn, uid, resume_text):
    """The parsed resume (skills, years), with years filled in locally when the parse lacks them."""
    row = conn.execute("SELECT resume_profile_json FROM users WHERE id = ?", (uid,)).fetchone()
    try:
        profile = json.loads(row[0]) if row and row[0] else {}
    except (TypeError, ValueError):
        profile = {}
    if not isinstance(profile, dict):
        profile = {}
    if resume_text and (not profile.get("skills") or not profile.get("years_experience")):
        from resume_parser import parse_resume_local
        local = parse_resume_local(resume_text)
        for k in ("skills", "tools", "domains", "years_experience"):
            profile[k] = profile.get(k) or local.get(k)
    return profile


def _posted_within(iso, days):
    if not iso:
        return False
    try:
        then = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return False
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds() <= days * 86400 + 3600


def _describe_result(r, resume_text, profile):
    """Filter facts for one search result: remote, pay, level, type and a quick match from its own text."""
    from job_compare import job_level, job_type, local_compare
    desc = r.get("description") or ""
    r["remote"] = bool(r.get("remote")) or jobmeta.is_remote(r.get("location"), r.get("title"), desc)
    r["salary"] = r.get("salary") or jobmeta.extract_salary(f"{r.get('title') or ''}\n{desc}")
    r["level"] = job_level(r.get("title") or "")
    r["type"] = job_type(r.get("title") or "", desc)
    r["match"] = None
    if resume_text and len(desc) > 200:
        r["match"] = local_compare(r["title"], r.get("company", ""), desc, resume_text, profile)["score"]
    return r


@app.route("/api/career-switch/jobs", methods=["GET"])
def career_switch_jobs():
    from career_switch import is_current_track
    from scraper import search_web_jobs
    uid = get_user_id()
    query = (request.args.get("q") or "").strip()[:80]
    location = (request.args.get("location") or "").strip()[:60]
    days = _CS_DAYS.get(request.args.get("days") or "", 0)
    mode = request.args.get("mode") if request.args.get("mode") in ("remote", "onsite") else ""
    if len(query) < 2:
        return jsonify({"ok": False, "error": "Pick a path or type a field to explore."}), 400
    if not ve.rate_limiter.allow(uid, "web_search", 10):
        return jsonify({"ok": False, "error": "That's a lot of searches. Give it a minute and try again."}), 429

    conn = get_conn(DB_PATH)
    try:
        current, resume, _ = _career_context(conn, uid)
        profile = _resume_profile(conn, uid, resume)
        rows = conn.execute("SELECT url, LOWER(title), LOWER(company) FROM jobs WHERE user_id = ?", (uid,)).fetchall()
    finally:
        conn.close()
    found = search_web_jobs(query, location, remote_only=mode == "remote", boards=_user_boards(uid), days=days or 30)
    _remember_search_results(uid, found["results"])
    for r in found["results"]:
        _describe_result(r, resume, profile)
        r["snippet"] = _snippet_text(r.pop("description", "") or "")
    on_board_urls = {r[0] for r in rows if r[0]}
    on_board_pairs = {(r[1], r[2]) for r in rows}
    results = []
    hidden = older = 0
    for r in found["results"]:
        if is_current_track(r["title"], current, query):
            hidden += 1
            continue
        if days and not _posted_within(r.get("posted_at"), days):
            older += 1
            continue
        if mode == "onsite" and r["remote"]:
            continue
        r["on_board"] = r["url"] in on_board_urls or (r["title"].lower(), r["company"].lower()) in on_board_pairs
        results.append(r)
    return jsonify({"ok": True, "query": query, "location": location, "current_role": current,
                    "days": days, "mode": mode, "results": results, "failed": found["failed"],
                    "hidden": hidden, "older": older})


def _posting_for_details(uid, data):
    """The posting a details request points at, re-read from its source rather than trusted from the browser."""
    from scraper import find_board_posting, fetch_linkedin_posting, SOURCE_HOSTS
    source = data.get("source")
    ref = str(data.get("ref") or "")[:300]
    if source == "direct":
        job = find_board_posting(ref, boards=_user_boards(uid))
        if not job:
            return None
        return {**job, "ref": ref, "criteria": {}}
    if source == "linkedin":
        url = ref.strip()
        if not _LINKEDIN_JOB_URL.match(url):
            return None
        got = fetch_linkedin_posting(url)
        return {"source": "linkedin", "ref": url, "url": url,
                "title": str(data.get("title") or "").strip()[:200], "company": str(data.get("company") or "").strip()[:120],
                "location": str(data.get("location") or "").strip()[:120], "posted_at": str(data.get("posted_at") or "")[:40],
                "description": got["description"], "criteria": got["criteria"]}
    if source in SEARCH_REMOTE_SOURCES:
        cached = _recall_search_result(uid, ref)
        if not cached or not _url_on_host(cached.get("url", ""), SOURCE_HOSTS[source]):
            return None
        return {**cached, "criteria": {}}
    return None


@app.route("/api/career-switch/details", methods=["POST"])
def career_switch_details():
    """A posting's full text plus how the user's resume compares, for the details panel."""
    import job_compare
    uid = get_user_id()
    data = request.get_json(silent=True) or {}
    if not ve.rate_limiter.allow(uid, "job_details", 30):
        return jsonify({"ok": False, "error": "You've opened a lot of postings. Give it a minute."}), 429
    try:
        job = _posting_for_details(uid, data)
    except Exception as e:
        print(f"[career details] {e}")
        job = None
    if not job or not job.get("title"):
        return jsonify({"ok": False, "error": "That posting couldn't be loaded. Search again to refresh it."}), 404

    conn = get_conn(DB_PATH)
    try:
        _, resume, key = _career_context(conn, uid)
        profile = _resume_profile(conn, uid, resume)
        on_board = conn.execute("SELECT job_id FROM jobs WHERE user_id = ? AND (url = ? OR (LOWER(title) = ? AND LOWER(company) = ?))",
                                (uid, job["url"], job["title"].lower(), (job.get("company") or "").lower())).fetchone()
    finally:
        conn.close()
    desc = job.get("description") or ""
    criteria = job.get("criteria") or {}
    details = {
        "source": job["source"], "ref": job["ref"], "url": job["url"], "title": job["title"],
        "company": job.get("company") or "", "location": job.get("location") or "", "posted_at": job.get("posted_at") or "",
        "description": desc,
        "salary": job.get("salary") or jobmeta.extract_salary(f"{job['title']}\n{desc}"),
        "remote": bool(job.get("remote")) or jobmeta.is_remote(job.get("location"), job["title"], desc),
        "level": job_compare.job_level(job["title"], criteria),
        "type": job_compare.job_type(job["title"], desc, criteria),
        "criteria": criteria,
        "on_board": bool(on_board),
    }
    compare = job_compare.compare(uid, f"{job['source']}:{job['ref']}", job["title"], details["company"], desc,
                                  resume, profile, api_key=key)
    return jsonify({"ok": True, "job": details, "compare": compare, "has_resume": bool(resume)})


# ── Call log (calls.py) ────────────────────────────────────────────────────

def _calls_user() -> int:
    """Whoever this request is for: the API key's owner, or the signed-in user."""
    return _api_key_user() or get_user_id()


@app.route("/calls")
def calls_view():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        items = call_log.list_calls(conn, uid)
        key_hint = call_log.api_key_hint(conn, uid)
        interview_jobs = _interview_jobs(conn, uid)
        settings = get_user_settings(conn, uid, mask_secrets=True)
        stats = _stats(conn)
    finally:
        conn.close()
    return render_template("dashboard.html", view_mode="calls", stats=stats, settings=settings, calls=items,
                           api_key_hint=key_hint, practice_ready=call_log.practice_configured(),
                           phone_number=phone.dial_in_number() if phone.dial_in_ready() else "",
                           call_me_ready=phone.call_me_ready(), interview_jobs=interview_jobs,
                           interview_job=request.args.get("interview", ""),
                           api_base=request.host_url.rstrip("/"))


@app.route("/api/calls", methods=["GET"])
def api_calls_list():
    conn = get_conn(DB_PATH)
    try:
        items = call_log.list_calls(conn, _calls_user())
    finally:
        conn.close()
    return jsonify({"ok": True, "calls": items})


@app.route("/api/calls", methods=["POST"])
def api_calls_create():
    uid = _calls_user()
    if not ve.rate_limiter.allow(uid, "calls_create", 30):
        return jsonify({"ok": False, "error": "Too many calls added in a minute. Wait a little and try again."}), 429
    try:
        call = call_log.validate(request.get_json(silent=True))
    except call_log.CallError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    conn = get_conn(DB_PATH)
    try:
        saved = call_log.add_call(conn, uid, call)
    finally:
        conn.close()
    return jsonify({"ok": True, "call": saved}), 201


@app.route("/api/calls/<int:call_id>", methods=["GET"])
def api_call_detail(call_id):
    conn = get_conn(DB_PATH)
    try:
        found = call_log.get_call(conn, get_user_id(), call_id)
    finally:
        conn.close()
    if not found:
        return jsonify({"ok": False, "error": "Call not found"}), 404
    return jsonify({"ok": True, "call": found})


@app.route("/api/calls/api-key", methods=["POST"])
def api_calls_new_key():
    uid = get_user_id()
    if not ve.rate_limiter.allow(uid, "calls_api_key", 5):
        return jsonify({"ok": False, "error": "Give it a minute before making another key."}), 429
    conn = get_conn(DB_PATH)
    try:
        key = call_log.new_api_key(conn, uid)
    finally:
        conn.close()
    return jsonify({"ok": True, "api_key": key, "hint": key[-4:]})


@app.route("/api/calls/api-key/revoke", methods=["POST"])
def api_calls_revoke_key():
    conn = get_conn(DB_PATH)
    try:
        call_log.revoke_api_key(conn, get_user_id())
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/calls/practice/start", methods=["POST"])
def api_practice_start():
    """A LiveKit room token that also sends the recruiter agent into the room."""
    uid = get_user_id()
    if not call_log.practice_configured():
        return jsonify({"ok": False, "error": "Practice calls aren't set up on this server yet."}), 503
    if not ve.rate_limiter.allow(uid, "practice_call", 6, window=600):
        return jsonify({"ok": False, "error": "That's a lot of practice calls. Take a ten-minute break."}), 429
    body = request.get_json(silent=True) or {}
    conn = get_conn(DB_PATH)
    try:
        settings = get_user_settings(conn, uid, mask_secrets=True)
    finally:
        conn.close()
    role = " ".join(str(body.get("role") or settings.get("designation") or "").split())[:80]
    company = " ".join(str(body.get("company") or "").split())[:80]
    name = (settings.get("name") or "").strip()[:60]
    room = f"practice-{uid}-{secrets.token_hex(6)}"
    url, key, secret = call_log.livekit_settings()
    token = call_log.room_token(
        key, secret, identity=f"user-{uid}", name=name or "Candidate", room=room,
        agent_metadata={"candidate_name": name, "role": role, "company": company,
                        "resume": (settings.get("resume_text") or "")[:1500]},
    )
    return jsonify({"ok": True, "url": url, "token": token, "room": room, "role": role})


@app.route("/api/calls/practice/end", methods=["POST"])
def api_practice_end():
    """Logs a finished practice call, then writes its summary in the background."""
    uid = get_user_id()
    body = request.get_json(silent=True) or {}
    room = str(body.get("room") or "")
    if not room.startswith(f"practice-{uid}-"):
        return jsonify({"ok": False, "error": "Unknown practice call"}), 400
    if not ve.rate_limiter.allow(uid, "practice_end", 10, window=600):
        return jsonify({"ok": False, "error": "Too many calls logged. Wait a few minutes."}), 429
    transcript = call_log.clean_transcript(body.get("transcript"))
    role = " ".join(str(body.get("role") or "").split())[:80]
    try:
        duration = max(0, min(int(body.get("duration_seconds") or 0), call_log.MAX_DURATION))
    except (TypeError, ValueError):
        duration = 0
    saved = _log_practice_call(uid, transcript, role, duration, kind="practice", phone_label="Browser call")
    return jsonify({"ok": True, "call": saved}), 201


def _log_practice_call(uid: int, transcript: list, role: str, duration: int, *, kind: str, phone_label: str) -> dict:
    """Saves a finished practice call, then writes its summary in the background."""
    answered = any(t["role"] == "user" for t in transcript)
    what = "Phone practice" if kind == "phone" else "Practice screen"
    conn = get_conn(DB_PATH)
    try:
        saved = call_log.add_call(conn, uid, {
            "caller_name": f"{what}{(' · ' + role) if role else ''}"[:call_log.MAX_NAME],
            "phone_number": phone_label[:call_log.MAX_PHONE],
            "status": "completed" if answered else "missed",
            "duration_seconds": duration,
            "summary": "Writing a summary…" if answered else call_log.fallback_summary(transcript, role),
        }, kind=kind, transcript=transcript)
        gemini_key = get_user_settings(conn, uid).get("gemini_api_key") or None
    finally:
        conn.close()

    if answered:
        def work():
            text = call_log.summarize_practice(transcript, role, gemini_key)
            c = get_conn(DB_PATH)
            try:
                call_log.set_summary(c, uid, saved["id"], text)
            finally:
                c.close()
        run_in_background(("practice_summary", uid, saved["id"]), work)
    return saved


# ── Mock interviews (interview.py): Maya interviews you for one job, then each answer is scored ──

_INTERVIEW_ORDER = {"interviewing": 0, "applied": 1, "shortlisted": 2, "offer": 3}


def _interview_jobs(conn, uid: int) -> list[dict]:
    rows = conn.execute("SELECT job_id, title, company, status FROM jobs WHERE user_id = ? "
                        "AND status NOT IN ('archived', 'rejected') ORDER BY scraped_at DESC LIMIT 200", (uid,)).fetchall()
    jobs = [{"job_id": str(r[0]), "title": shorten_title(r[1]), "company": clean_company(r[2]), "status": r[3]}
            for r in rows]
    jobs.sort(key=lambda j: _INTERVIEW_ORDER.get(j["status"], 9))
    return jobs[:80]


@app.route("/api/calls/interview/start", methods=["POST"])
def api_interview_start():
    """A LiveKit room token that sends Maya in to interview the user for one of their jobs."""
    uid = get_user_id()
    if not call_log.practice_configured():
        return jsonify({"ok": False, "error": "Mock interviews aren't set up on this server yet."}), 503
    if not ve.rate_limiter.allow(uid, "interview_start", 6, window=600):
        return jsonify({"ok": False, "error": "That's a lot of interviews. Take a ten-minute break."}), 429
    body = request.get_json(silent=True) or {}
    conn = get_conn(DB_PATH)
    try:
        row = conn.execute("SELECT job_id, title, company, description, key_reqs FROM jobs WHERE job_id = ? AND user_id = ?",
                           (str(body.get("job_id") or ""), uid)).fetchone()
        settings = get_user_settings(conn, uid, mask_secrets=True)
    finally:
        conn.close()
    if not row:
        return jsonify({"ok": False, "error": "Pick a job from your board."}), 404
    job = {"title": shorten_title(row[1]), "company": clean_company(row[2]), "description": row[3], "key_reqs": row[4]}
    length = body.get("length") if body.get("length") in mock_interview.LENGTHS else "short"
    scenario = body.get("scenario") if body.get("scenario") in mock_interview.SCENARIOS else "interview"
    identity = f"user-{uid}"
    meta = mock_interview.interview_brief(job, length=length, resume=settings.get("resume_text") or "",
                                          name=settings.get("name") or "", lang=ve.reply_lang(body.get("lang")),
                                          scenario=scenario, target=str(body.get("target") or ""))
    meta["identity"] = identity
    room = f"interview-{uid}-{secrets.token_hex(6)}"
    url, key, secret = call_log.livekit_settings()
    token = call_log.room_token(key, secret, identity=identity, name=meta["candidate_name"] or "Candidate",
                                room=room, agent_metadata=meta, ttl=3600)
    return jsonify({"ok": True, "url": url, "token": token, "room": room, "job_id": str(row[0]),
                    "role": job["title"], "company": job["company"], "questions": meta["questions"],
                    "scenario": scenario, "target": meta["target"]})


@app.route("/api/calls/interview/end", methods=["POST"])
def api_interview_end():
    """Logs a finished mock interview, then scores every answer in the background."""
    uid = get_user_id()
    body = request.get_json(silent=True) or {}
    room = str(body.get("room") or "")
    if not room.startswith(f"interview-{uid}-"):
        return jsonify({"ok": False, "error": "Unknown interview"}), 400
    if not ve.rate_limiter.allow(uid, "interview_end", 10, window=600):
        return jsonify({"ok": False, "error": "Too many interviews logged. Wait a few minutes."}), 429
    transcript = mock_interview.clean_timed_transcript(body.get("transcript"))
    scenario = body.get("scenario") if body.get("scenario") in mock_interview.SCENARIOS else "interview"
    target = " ".join(str(body.get("target") or "").split())[:mock_interview.MAX_TARGET]
    label = mock_interview.SCENARIOS[scenario]["label"]
    try:
        duration = max(0, min(int(body.get("duration_seconds") or 0), call_log.MAX_DURATION))
    except (TypeError, ValueError):
        duration = 0
    conn = get_conn(DB_PATH)
    try:
        row = conn.execute("SELECT job_id, title, company, description FROM jobs WHERE job_id = ? AND user_id = ?",
                           (str(body.get("job_id") or ""), uid)).fetchone()
        role = shorten_title(row[1]) if row else _clean_field(body, "role")
        company = clean_company(row[2]) if row else ""
        posting = (row[3] or "") if row else ""
        job_id = str(row[0]) if row else None
        answered = sum(1 for t in transcript if t["role"] == "user") >= 2
        title = f"{label} · {role}{' at ' + company if company else ''}" if role else label
        saved = call_log.add_call(conn, uid, {
            "caller_name": title[:call_log.MAX_NAME], "phone_number": "Browser call",
            "status": "completed" if answered else "missed", "duration_seconds": duration,
            "summary": "Scoring your answers…" if answered else "Too short to score. Try answering a few questions.",
        }, kind="interview" if scenario == "interview" else "rehearsal", transcript=transcript, job_id=job_id)
        gemini_key = get_user_settings(conn, uid).get("gemini_api_key") or None
    finally:
        conn.close()

    if answered:
        def work():
            report = mock_interview.score_interview(transcript, role, company, posting, gemini_key,
                                                    scenario=scenario, target=target)
            c = get_conn(DB_PATH)
            try:
                call_log.set_report(c, uid, saved["id"], report, mock_interview.summary_line(report, role, scenario))
                if job_id and not report.get("error"):
                    add_timeline(c, job_id, mock_interview.timeline_event(report, scenario))
            finally:
                c.close()
        run_in_background(("interview_score", uid, saved["id"]), work)
    return jsonify({"ok": True, "call": saved}), 201


# ── Phone practice (phone_practice.py): dial in with a code, or have the agent ring you ──

def _practice_details(uid: int, role: str, company: str) -> dict:
    """What the recruiter agent is told about the caller."""
    conn = get_conn(DB_PATH)
    try:
        settings = get_user_settings(conn, uid, mask_secrets=True)
    finally:
        conn.close()
    return {"candidate_name": (settings.get("name") or "").strip()[:60],
            "role": role or " ".join(str(settings.get("designation") or "").split())[:80],
            "company": company,
            "resume": (settings.get("resume_text") or "")[:1500]}


def _clean_field(body: dict, key: str, limit: int = 80) -> str:
    return " ".join(str(body.get(key) or "").split())[:limit]


@app.route("/api/calls/phone/code", methods=["POST"])
def api_phone_code():
    """A one-time code the user types or says after dialling the practice number."""
    uid = get_user_id()
    if not phone.dial_in_ready():
        return jsonify({"ok": False, "error": "Phone practice isn't set up on this server yet."}), 503
    if not ve.rate_limiter.allow(uid, "phone_code", 10, window=600):
        return jsonify({"ok": False, "error": "That's a lot of codes. Wait a few minutes."}), 429
    body = request.get_json(silent=True) or {}
    conn = get_conn(DB_PATH)
    try:
        code = phone.new_code(conn, uid, app.secret_key, role=_clean_field(body, "role"),
                              company=_clean_field(body, "company"))
    finally:
        conn.close()
    return jsonify({"ok": True, "code": code, "number": phone.dial_in_number(),
                    "expires_in": phone.CODE_TTL_MINUTES * 60})


@app.route("/api/calls/phone/dial", methods=["POST"])
def api_phone_dial():
    """Sends the recruiter agent into a new room with the user's number to ring."""
    uid = get_user_id()
    if not phone.call_me_ready():
        return jsonify({"ok": False, "error": "Call me isn't set up on this server yet."}), 503
    body = request.get_json(silent=True) or {}
    try:
        number = phone.normalize_phone(body.get("phone_number"))
    except phone.PhoneError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    # Each call costs real money, so keep it to a handful an hour
    if not ve.rate_limiter.allow(uid, "phone_dial", 3, window=3600):
        return jsonify({"ok": False, "error": "That's three calls this hour. Try again a bit later."}), 429
    role = _clean_field(body, "role")
    details = _practice_details(uid, role, _clean_field(body, "company"))
    room = f"{phone.ROOM_PREFIX_OUT}{uid}-{secrets.token_hex(6)}"
    ref = phone.make_call_ref(app.secret_key, user_id=uid, room=room, role=details["role"],
                              phone=phone.mask_phone(number))
    try:
        phone.dispatch_agent(room, {**details, "dial_to": number, "trunk_id": phone.outbound_trunk(),
                                    "call_ref": ref})
    except Exception as e:
        app.logger.warning("phone dial failed: %s", e)
        return jsonify({"ok": False, "error": "Couldn't start the call. Try again in a minute."}), 502
    return jsonify({"ok": True, "room": room})


@app.route("/api/agent/phone/claim", methods=["POST"])
def api_agent_phone_claim():
    """The agent trades the code a caller typed for who they are and what to practise."""
    body = request.get_json(silent=True) or {}
    room = _clean_field(body, "room", 120)
    if not room.startswith(phone.ROOM_PREFIX_IN):
        return jsonify({"ok": False, "error": "Unknown room"}), 400
    # Three guesses per call, and a cap overall, so codes can't be guessed by redialling
    if not (ve.rate_limiter.allow(room, "phone_claim", 3, window=3600)
            and ve.rate_limiter.allow("all", "phone_claim", 60)):
        return jsonify({"ok": False, "error": "Too many tries", "retry": False}), 429
    conn = get_conn(DB_PATH)
    try:
        claimed = phone.claim_code(conn, body.get("code"), app.secret_key)
    finally:
        conn.close()
    if not claimed:
        return jsonify({"ok": False, "error": "Wrong or expired code", "retry": True}), 404
    uid = claimed["user_id"]
    details = _practice_details(uid, claimed["role"], claimed["company"])
    caller = _clean_field(body, "caller", 30)
    ref = phone.make_call_ref(app.secret_key, user_id=uid, room=room, role=details["role"],
                              phone=phone.mask_phone(caller))
    return jsonify({"ok": True, "details": details, "call_ref": ref})


@app.route("/api/agent/calls/end", methods=["POST"])
def api_agent_call_end():
    """The agent logs a finished phone practice call with its transcript."""
    body = request.get_json(silent=True) or {}
    ref = phone.read_call_ref(app.secret_key, str(body.get("call_ref") or ""))
    if not ref or ref.get("r") != body.get("room"):
        return jsonify({"ok": False, "error": "Unknown call"}), 400
    uid = ref["u"]
    if not ve.rate_limiter.allow(ref["r"], "phone_end", 1, window=CALL_END_WINDOW):
        return jsonify({"ok": True, "duplicate": True})
    transcript = call_log.clean_transcript(body.get("transcript"))
    try:
        duration = max(0, min(int(body.get("duration_seconds") or 0), call_log.MAX_DURATION))
    except (TypeError, ValueError):
        duration = 0
    saved = _log_practice_call(uid, transcript, ref.get("role") or "", duration, kind="phone",
                               phone_label=ref.get("p") or "Phone call")
    return jsonify({"ok": True, "call": {"id": saved["id"]}}), 201


CALL_END_WINDOW = phone.CALL_REF_MAX_AGE


# ── Board Assistant (voice + chat) ─────────────────────────────────────────

@app.route("/api/voice/transcribe", methods=["POST"])
def voice_transcribe():
    uid = get_user_id()
    limited = _voice_rate_limited(uid, "transcribe", 20)
    if limited:
        return limited
    audio_file = request.files.get("file")
    if not audio_file:
        return jsonify({"ok": False, "error": "No audio received."}), 400
    audio_bytes = audio_file.read(ve.MAX_AUDIO_BYTES + 1)
    if not audio_bytes:
        return jsonify({"ok": False, "error": _t("I didn't catch any audio. Try again?", "मुझे कोई आवाज़ नहीं मिली। फिर से कोशिश करें?")}), 400
    if len(audio_bytes) > ve.MAX_AUDIO_BYTES:
        return jsonify({"ok": False, "error": _t("That recording was a bit long. Try a shorter question.", "रिकॉर्डिंग थोड़ी लंबी थी। छोटा सवाल पूछकर देखें।")}), 413
    mime_type = (audio_file.mimetype or "audio/webm").lower()
    g.voice_lang = ve.reply_lang(request.form.get("lang"))
    if mime_type not in ve.ALLOWED_AUDIO_TYPES:
        return jsonify({"ok": False, "error": "Unsupported audio format.", "provider_fallback": True}), 415

    conn = get_conn(DB_PATH)
    try:
        api_key = _voice_api_key(conn, uid)
    finally:
        conn.close()
    if not api_key and not (livekit_tts.is_configured() and mime_type in ("audio/wav", "audio/x-wav")):
        return jsonify({"ok": False, "error": "Voice transcription isn't set up.", "provider_fallback": True}), 400
    try:
        transcript, provider = ve.transcribe(audio_bytes, mime_type, api_key, lang=g.voice_lang)
    except ve.GeminiError as e:
        # The message never includes the API key; the key travels in a header
        app.logger.warning("Voice transcription failed for user %s: %s", uid, e)
        return jsonify({"ok": False, "error": _t("I couldn't transcribe that just now.", "अभी मैं इसे समझ नहीं पाई।"), "provider_fallback": True}), 502
    return jsonify({"ok": True, "transcript": transcript, "provider": provider})


@app.route("/api/voice/speak-stream", methods=["POST"])
def voice_speak_stream():
    """Sunny's LiveKit voice as raw 16-bit PCM, sent while it is being made, so the board can
    start playing after the first chunk instead of waiting for the whole clip."""
    uid = get_user_id()
    limited = _voice_rate_limited(uid, "synthesize", 30)
    if limited:
        return limited
    d = request.get_json(silent=True) or {}
    text = str(d.get("text") or "").strip()
    if not text:
        return jsonify({"ok": False, "error": "No text provided"}), 400
    try:
        rate, chunks = ve.speak_stream(text, lang=ve.reply_lang(d.get("lang"), text))
    except livekit_tts.LiveKitTTSError:
        return jsonify({"ok": False, "error": "Streaming voice is unavailable right now.", "provider_fallback": True}), 503
    headers = {"X-Sample-Rate": str(rate), "X-Voice-Provider": "livekit", "Cache-Control": "no-store",
               "X-Accel-Buffering": "no"}
    return Response(stream_with_context(chunks), mimetype="audio/L16", headers=headers)


@app.route("/api/voice/synthesize", methods=["POST"])
def voice_synthesize():
    uid = get_user_id()
    limited = _voice_rate_limited(uid, "synthesize", 30)
    if limited:
        return limited
    d = request.get_json(silent=True) or {}
    text = str(d.get("text") or "").strip()
    if not text:
        return jsonify({"ok": False, "error": "No text provided"}), 400

    conn = get_conn(DB_PATH)
    try:
        api_key = _voice_api_key(conn, uid)
    finally:
        conn.close()
    if not api_key and not livekit_tts.is_configured():
        return jsonify({"ok": False, "error": "Voice playback isn't set up.", "provider_fallback": True}), 400
    try:
        wav_bytes, provider = ve.speak(text, api_key, lang=ve.reply_lang(d.get("lang"), text))
    except ve.TTSQuotaError:
        return jsonify({"ok": False, "error": "Gemini's voice quota is used up for now.", "provider_fallback": True,
                        "reason": "quota"}), 429
    except ve.GeminiError as e:
        app.logger.warning("Voice synthesis failed for user %s: %s", uid, e)
        return jsonify({"ok": False, "error": "Voice playback is unavailable right now.", "provider_fallback": True,
                        "reason": "error"}), 502
    return jsonify({"ok": True, "provider": provider, "audio_base64": base64.b64encode(wav_bytes).decode("ascii")})


def shorten_title(title):
    if not title:
        return ""
    # Strip any suffix after dash, pipe, or parens
    for separator in (" - ", " — ", " | ", " ("):
        if separator in title:
            title = title.split(separator)[0]
    # Truncate if still too long
    if len(title) > 35:
        title = title[:32] + "..."
    return title.strip()

def clean_company(company):
    if not company:
        return ""
    if "demo_" in company:
        company = company.replace("demo_", "")
    for separator in ("_pm_", "_dev_", "_u"):
        if separator in company:
            company = company.split(separator)[0]
    if "_" in company:
        company = company.split("_")[0]
    
    special_cases = {
        "phonepe": "PhonePe",
        "razorpay": "Razorpay",
        "meesho": "Meesho",
        "groww": "Groww",
        "cred": "CRED",
        "swiggy": "Swiggy",
        "zepto": "Zepto",
        "itc": "ITC",
        "nike": "Nike"
    }
    company_lower = company.lower().strip()
    if company_lower in special_cases:
        return special_cases[company_lower]
    return company.capitalize()


@app.route("/api/voice/query", methods=["POST"])
def voice_query():
    uid = get_user_id()
    limited = _voice_rate_limited(uid, "query", 30)
    if limited:
        return limited
    d = request.get_json(silent=True) or {}
    transcript = ve.sanitize_transcript(d.get("transcript"))
    g.voice_lang = ve.reply_lang(d.get("lang"), transcript)
    if not transcript:
        return jsonify(_voice_reply(None, _t("I didn't hear anything that time. Tap the mic and try again?",
                                             "इस बार मुझे कुछ सुनाई नहीं दिया। माइक दबाकर फिर से बोलिए?"),
                                    suggestions=ve.follow_up_suggestions(None, lang=g.voice_lang)))
    history = ve.sanitize_history(d.get("chat_history"))

    conn = get_conn(DB_PATH)
    try:
        settings = get_user_settings(conn, uid)
        snapshot = _voice_jobs_snapshot(conn, uid)
        context_ids = ve.sanitize_job_ids(d.get("context_job_ids"), snapshot)
        # Languages without hand-written rules are read through an English translation
        understood = transcript
        if g.voice_lang not in ve.HAND_WRITTEN_LANGS:
            understood = ve.translate_texts([transcript], "en", _voice_api_key(conn, uid))[0] or transcript
        res = ve.classify_intent_and_slot(understood, snapshot, chat_history=history,
                                          api_key=settings.get("gemini_api_key"), context_job_ids=context_ids)
        res = _merge_voice_followup(res, session.pop("voice_awaiting", None), understood, snapshot)
        return jsonify(_answer_voice_intent(conn, uid, settings, res, snapshot))
    except Exception:
        app.logger.exception("Voice query failed for user %s", uid)
        return jsonify(_voice_reply(None, _t("Sorry, something went wrong on my side. Mind trying that again?",
                                             "माफ़ कीजिए, मेरी तरफ़ से कुछ गड़बड़ हो गई। फिर से कोशिश करें?"),
                                    ok=False)), 500
    finally:
        conn.close()


def _merge_voice_followup(res, awaiting, transcript, snapshot):
    """Finish a request the assistant asked a follow-up question about.
    "Move it to applied" → "Which job?" → "Swiggy" should still move the Swiggy job."""
    if not awaiting or time.time() - awaiting.get("at", 0) > ve.PENDING_ACTION_TTL:
        return res
    slots = res["slots"]
    if awaiting.get("needs") == "job" and slots.get("job_id") and res["intent"] in (None, "job_lookup"):
        merged = dict(awaiting.get("slots") or {})
        merged.update({k: v for k, v in slots.items() if v})
        return {"intent": awaiting["intent"], "slots": merged, "ambiguous": res.get("ambiguous", False)}
    if awaiting.get("needs") == "status":
        column = slots.get("status") or slots.get("column") or ve._column_in(transcript.lower())
        job_id = (awaiting.get("slots") or {}).get("job_id")
        known = {str(j["job_id"]) for j in snapshot}
        if column and job_id in known and res["intent"] in (None, "column_count", "move_job", "job_lookup"):
            return {"intent": "move_job", "slots": {**ve._empty_slots(), "job_id": job_id, "status": column},
                    "ambiguous": False}
    return res


def _answer_voice_intent(conn, uid, settings, res, snapshot):
    intent = res.get("intent")
    slots = res.get("slots") or {}
    job = _voice_job(conn, uid, slots.get("job_id")) if slots.get("job_id") else None

    if intent in ve.JOB_INTENTS and not job:
        session["voice_awaiting"] = {"intent": intent, "slots": slots, "needs": "job", "at": time.time()}
        names = [ve._spoken_company(clean_company(j['company'])) for j in snapshot[:3]]
        chips = [_t(f"The {c} job", f"{c} वाली") for c in names]
        return _voice_reply(intent, ve.which_job_reply(intent, g.voice_lang), suggestions=chips)

    if intent in ve.MUTATING_INTENTS:
        return _propose_voice_action(conn, uid, intent, slots, job)

    cards = [_voice_card(job)] if job else []
    lang = g.voice_lang
    follow = ve.follow_up_suggestions(intent, job, lang=lang)

    if intent == "help":
        return _voice_reply(intent, ve.HELP_TEXT[lang], suggestions=follow)
    if intent == "greeting":
        return _voice_reply(intent, ve.greeting_text(settings.get("name"), lang=lang), suggestions=follow)
    if intent == "thanks":
        return _voice_reply(intent, _t(ve.pick("Anytime!", "Happy to help!", "You got it. Good luck out there!"),
                                       ve.pick("कभी भी!", "मदद करके खुशी हुई!", "बिल्कुल। ऑल द बेस्ट!")),
                            suggestions=follow)

    if intent == "daily_digest":
        return _digest_reply(conn, uid, mark_read=True)

    if intent == "pipeline_stats":
        by_status = dict(conn.execute(
            "SELECT status, COUNT(*) FROM jobs WHERE user_id = ? AND status != 'archived' GROUP BY status", (uid,)
        ).fetchall())
        active = sum(by_status.values())
        avg = conn.execute(
            "SELECT AVG(ai_score) FROM jobs WHERE user_id = ? AND status != 'archived' AND ai_score IS NOT NULL", (uid,)
        ).fetchone()[0] or 0
        counts = {
            "shortlisted": by_status.get("shortlisted", 0), "applied": by_status.get("applied", 0),
            "interviewing": by_status.get("interviewing", 0), "offers": by_status.get("offer", 0),
        }
        if not active:
            text = _t("Your board is empty right now. Say \"refresh my listings\" and I'll go find some jobs for you.",
                      "आपका बोर्ड अभी खाली है। \"लिस्टिंग रिफ्रेश करो\" कहिए और मैं आपके लिए जॉब्स ढूंढ लाऊँगी।")
        else:
            text = _t(f"You've got {active} job{'s' if active != 1 else ''} on your board, with an average match of "
                      f"{avg:.1f} out of 10. {counts['applied']} applied and {counts['interviewing']} interviewing.",
                      f"आपके बोर्ड पर {active} जॉब्स हैं, औसत मैच 10 में से {avg:.1f}। "
                      f"{counts['applied']} में अप्लाई किया है और {counts['interviewing']} में इंटरव्यू चल रहा है।")
            if counts["offers"]:
                text += _t(f" And {counts['offers']} offer{'s' if counts['offers'] != 1 else ''}. Nice work!",
                           f" और {counts['offers']} ऑफ़र भी! बहुत बढ़िया!")
            elif counts["applied"] == 0:
                text += _t(" Want me to pull up your top matches so you can start applying?",
                           " क्या मैं आपके टॉप मैच दिखाऊँ ताकि आप अप्लाई करना शुरू कर सकें?")
        card = {"type": "stats", "total": active, "avg_score": round(avg, 1), **counts}
        return _voice_reply(intent, text, cards=[card], suggestions=follow)

    if intent == "column_count":
        column = slots.get("column")
        if not column:
            return _voice_reply(intent, _t("Which column? New, Shortlisted, Interviewing, Applied, Offer or Rejected?",
                                           "कौन सा कॉलम? New, Shortlisted, Interviewing, Applied, Offer या Rejected?"),
                                suggestions=[ve.chip("shortlisted", lang), ve.chip("applied_count", lang)])
        statuses = ("new", "scored", "ready") if column == "new" else (column,)
        marks = ",".join("?" * len(statuses))
        count = conn.execute(f"SELECT COUNT(*) FROM jobs WHERE user_id = ? AND status IN ({marks})",
                             (uid, *statuses)).fetchone()[0]
        label = ve.column_label(column)
        if count == 0:
            text = _t(f"Nothing in {label} yet.", f"{label} में अभी कुछ नहीं है।")
        else:
            text = _t(f"You have {count} job{'s' if count != 1 else ''} in {label}.", f"{label} में आपकी {count} जॉब्स हैं।")
        return _voice_reply(intent, text, suggestions=follow)

    if intent == "job_lookup":
        label = ve.column_label(job["status"])
        if job["score"] is not None:
            text = _t(f"Here's {job['title']} at {job['company']}. It scored {job['score']:.1f} out of 10, and it's in your {label} column.",
                      f"यह रही {job['company']} की {job['title']} जॉब। इसका स्कोर 10 में से {job['score']:.1f} है, और यह {label} कॉलम में है।")
        else:
            text = _t(f"Here's {job['title']} at {job['company']}. I haven't scored it yet, and it's in your {label} column.",
                      f"यह रही {job['company']} की {job['title']} जॉब। इसका स्कोर अभी नहीं बना है, और यह {label} कॉलम में है।")
        return _voice_reply(intent, text, cards=cards, suggestions=follow)

    if intent == "job_fit":
        if job["score"] is None:
            text = _t(f"I haven't scored {job['title']} at {job['company']} yet. Try refreshing and I'll take a look.",
                      f"{job['company']} की जॉब का स्कोर अभी नहीं बना है। रिफ्रेश करके देखिए।")
        else:
            text = _t(f"{job['title']} at {job['company']} scored {job['score']:.1f} out of 10.",
                      f"{job['company']} की {job['title']} जॉब का स्कोर 10 में से {job['score']:.1f} है।")
            if job.get("summary"):
                text += " " + job["summary"].strip()
        return _voice_reply(intent, text, cards=cards, suggestions=follow)

    if intent == "job_status":
        status = job["status"]
        if status == "applied":
            text = _t(f"Yes, you've applied to {job['company']}. Fingers crossed!",
                      f"हाँ, आपने {job['company']} में अप्लाई कर दिया है। ऑल द बेस्ट!")
        elif status in ("interviewing", "offer"):
            text = _t(f"{job['company']} is in your {ve.column_label(status)} column. Exciting!",
                      f"{job['company']} आपके {ve.column_label(status)} कॉलम में है। वाह!")
        else:
            text = _t(f"Not yet. {job['title']} at {job['company']} is in your {ve.column_label(status)} column.",
                      f"अभी नहीं। {job['company']} की {job['title']} जॉब {ve.column_label(status)} कॉलम में है।")
        return _voice_reply(intent, text, cards=cards, suggestions=follow)

    if intent == "quiz_mode":
        reply = _voice_reply(intent, _t(f"Let's practice for {job['title']} at {job['company']}. Opening the quiz now.",
                                        f"चलिए {job['company']} की {job['title']} जॉब के लिए अभ्यास करते हैं। क्विज़ खोल रही हूँ।"))
        reply["action"] = {"type": "open_quiz", "job_id": job["job_id"]}
        return reply

    if intent == "email_lookup":
        company = clean_company(job["raw_company"]) if job else (slots.get("company") or "").strip()
        if company:
            rows = conn.execute(
                "SELECT sender, subject, body FROM received_emails WHERE user_id = ? AND (sender LIKE ? OR subject LIKE ? OR body LIKE ?) "
                "ORDER BY received_at DESC LIMIT 3",
                (uid, f"%{company}%", f"%{company}%", f"%{company}%")
            ).fetchall()
            text = (_t(f"Here's the latest from {company}: \"{rows[0][1]}\".", f"{company} का सबसे नया ईमेल: \"{rows[0][1]}\"।") if rows
                    else _t(f"Nothing from {company} yet. I'll keep an eye out.", f"{company} से अभी कुछ नहीं आया। मैं नज़र रखूँगी।"))
        else:
            rows = conn.execute(
                "SELECT sender, subject, body FROM received_emails WHERE user_id = ? ORDER BY received_at DESC LIMIT 3", (uid,)
            ).fetchall()
            text = _t("Here are your latest emails.", "ये रहे आपके सबसे नए ईमेल।") if rows else _t("No synced emails yet. Connect your inbox in Settings and I'll watch for replies.", "अभी कोई ईमेल सिंक नहीं हुआ। Settings में अपना इनबॉक्स जोड़िए, मैं जवाबों पर नज़र रखूँगी।")
        email_cards = [{"type": "email", "sender": r[0], "subject": r[1], "body": (r[2] or "")[:2000]} for r in rows]
        return _voice_reply(intent, text, cards=cards + email_cards, suggestions=follow)

    if intent == "email_count":
        count = conn.execute("SELECT COUNT(*) FROM received_emails WHERE user_id = ?", (uid,)).fetchone()[0]
        text = (_t(f"You have {count} synced email{'s' if count != 1 else ''}.", f"आपके {count} ईमेल सिंक हुए हैं।") if count
                else _t("No synced emails yet. Connect your inbox in Settings and I'll watch for replies.", "अभी कोई ईमेल सिंक नहीं हुआ। Settings में अपना इनबॉक्स जोड़िए, मैं जवाबों पर नज़र रखूँगी।"))
        return _voice_reply(intent, text, suggestions=follow)

    if intent == "last_sync":
        row = conn.execute("SELECT last_scraped_at FROM users WHERE id = ?", (uid,)).fetchone()
        when = _spoken_time(row[0], lang, _viewer_tz()) if row and row[0] else None
        text = (_t(f"I last refreshed your board {when}.", f"आपका बोर्ड आखिरी बार {when} रिफ्रेश हुआ था।") if when
                else _t("Your board hasn't been refreshed yet. Want me to do it now?", "आपका बोर्ड अभी तक रिफ्रेश नहीं हुआ है। अभी कर दूँ?"))
        return _voice_reply(intent, text, suggestions=follow)

    if intent == "follow_ups":
        stale = followups.stale_applications(conn, uid)
        if not stale:
            return _voice_reply(intent, _t(f"Nothing has gone quiet. Every application has had activity in the last {followups.FOLLOWUP_DAYS} days.",
                                           f"कुछ भी अटका नहीं है। पिछले {followups.FOLLOWUP_DAYS} दिनों में हर एप्लीकेशन पर कुछ न कुछ हुआ है।"),
                                suggestions=[ve.chip("pipeline", lang), ve.chip("week", lang)])
        jobs = [j for j in (_voice_job(conn, uid, x["job_id"]) for x in stale[:3]) if j]
        quiet = {x["job_id"]: x["days_quiet"] for x in stale}
        if lang == "hi":
            spoken = ", ".join(f"{j['company']} ({quiet[j['job_id']]} दिन)" for j in jobs)
            text = f"{len(stale)} एप्लीकेशन पर कोई जवाब नहीं आया: {spoken}। बोर्ड पर 'फॉलो-अप' पट्टी से ईमेल का ड्राफ्ट बना सकते हैं।"
        else:
            spoken = ", ".join(f"{j['company']} ({quiet[j['job_id']]} days)" for j in jobs)
            text = (f"{len(stale)} application{'s have' if len(stale) != 1 else ' has'} gone quiet: {spoken}. "
                    "Tap Draft email in the follow-up strip on your board and I'll write the nudge for you.")
        return _voice_reply(intent, text, cards=[_voice_card(j) for j in jobs],
                            suggestions=[ve.chip("week", lang), ve.chip("pipeline", lang)])

    if intent == "weekly_summary":
        summary = followups.weekly_summary(conn, uid)
        if lang == "hi":
            text = (f"इस हफ्ते: {summary['new_jobs']} नई जॉब्स, {summary['applied']} में अप्लाई, "
                    f"{summary['interviews']} इंटरव्यू अपडेट और {summary['replies']} जवाब।")
            if summary["follow_ups"]:
                text += f" {len(summary['follow_ups'])} एप्लीकेशन फॉलो-अप का इंतज़ार कर रही हैं।"
        else:
            text = followups.summary_sentence(summary)
        card = {"type": "week", "new_jobs": summary["new_jobs"], "applied": summary["applied"],
                "interviews": summary["interviews"], "replies": summary["replies"]}
        chips = [ve.chip("followups", lang)] if summary["follow_ups"] else []
        return _voice_reply(intent, text, cards=[card], suggestions=chips + [ve.chip("top", lang)])

    if intent == "top_matches":
        rows = conn.execute(
            "SELECT job_id, title, company, ai_score, status, location, ai_summary FROM jobs WHERE user_id = ? AND status != 'archived' "
            "AND ai_score IS NOT NULL ORDER BY ai_score DESC LIMIT 3", (uid,)
        ).fetchall()
        if not rows:
            return _voice_reply(intent, _t("I haven't scored any jobs for you yet. Say \"refresh my listings\" and I'll get started.",
                                           "मैंने अभी तक आपकी कोई जॉब स्कोर नहीं की है। \"लिस्टिंग रिफ्रेश करो\" कहिए, मैं शुरू करती हूँ।"),
                                suggestions=[ve.chip("refresh", lang)])
        jobs = [_voice_job_from_row(r) for r in rows]
        if lang == "hi":
            spoken = ", ".join(f"{j['company']} की {j['title']} ({j['score']:.1f})" for j in jobs)
            text = f"आपके टॉप {len(jobs)} मैच: {spoken}।"
        else:
            spoken = ", ".join(f"{j['title']} at {j['company']} ({j['score']:.1f})" for j in jobs)
            text = f"Your top {'match is' if len(jobs) == 1 else str(len(jobs)) + ' matches are'}: {spoken}."
        return _voice_reply(intent, text, cards=[_voice_card(j) for j in jobs], suggestions=follow)

    if intent == "cover_letter_status":
        has_letter = conn.execute("SELECT 1 FROM cover_letters WHERE job_id = ? AND user_id = ?",
                                  (job["job_id"], uid)).fetchone()
        if has_letter:
            text = _t(f"Yes, there's a cover letter ready for {job['company']}.", f"हाँ, {job['company']} के लिए कवर लेटर तैयार है।")
            follow = [ve.chip("send", lang), ve.chip("rewrite", lang)]
        else:
            text = _t(f"Not yet. Want me to write one for {job['company']}?", f"अभी नहीं। क्या मैं {job['company']} के लिए एक लिख दूँ?")
            follow = [ve.chip("write_letter", lang)]
        return _voice_reply(intent, text, cards=cards, suggestions=follow)

    if intent in ("thumbs_up", "thumbs_down"):
        liked = intent == "thumbs_up"
        conn.execute("UPDATE jobs SET feedback = ? WHERE job_id = ? AND user_id = ?", (1 if liked else -1, job["job_id"], uid))
        conn.commit()
        rescore_inbox_in_background(uid)
        if liked:
            text = _t(f"Nice! I've marked {job['company']} as a favourite and I'll look for more jobs like it.",
                      f"बढ़िया! मैंने {job['company']} को पसंदीदा में डाल दिया है, ऐसी और जॉब्स ढूंढूँगी।")
        else:
            text = _t(f"Got it, you're not into {job['company']}. I'll show you fewer jobs like that.",
                      f"ठीक है, {job['company']} आपको पसंद नहीं। ऐसी जॉब्स कम दिखाऊँगी।")
        return _voice_reply(intent, text, cards=cards, suggestions=follow, board_changed=True)

    return _voice_reply(None, ve.pick(*ve.UNKNOWN_REPLIES[lang]), suggestions=ve.follow_up_suggestions(None, lang=lang))


def _propose_voice_action(conn, uid, intent, slots, job):
    """Changes always need a yes first. The pending action lives in the signed session with a
    one-time token, so a stale Confirm button can't fire a different action."""
    cards = [_voice_card(job)] if job else []
    if intent == "move_job":
        status = slots.get("status")
        if not status:
            session["voice_awaiting"] = {"intent": intent, "slots": slots, "needs": "status", "at": time.time()}
            return _voice_reply(intent, _t(f"Sure! Which column should {job['company']} go to?",
                                           f"ज़रूर! {job['company']} को किस कॉलम में डालूँ?"), cards=cards,
                                suggestions=["Shortlisted", "Applied", "Interviewing", "Rejected"])
        if job["status"] == status or (status == "new" and job["status"] in ("scored", "ready")):
            return _voice_reply(intent, _t(f"{job['company']} is already in {ve.column_label(status)}.",
                                           f"{job['company']} पहले से {ve.column_label(status)} में है।"), cards=cards)
        text = _t(f"Move {job['title']} at {job['company']} to {ve.column_label(status)}?",
                  f"{job['company']} की {job['title']} जॉब को {ve.column_label(status)} में डाल दूँ?")
    elif intent == "trigger_refresh":
        text = _t("Want me to refresh your listings and look for new jobs?", "क्या मैं आपकी लिस्टिंग रिफ्रेश करके नई जॉब्स ढूंढूँ?")
    elif intent == "regenerate_cover_letter":
        text = _t(f"Write a fresh cover letter for {job['title']} at {job['company']}?",
                  f"{job['company']} की {job['title']} जॉब के लिए नया कवर लेटर लिख दूँ?")
    elif intent == "send_email":
        has_letter = conn.execute("SELECT 1 FROM cover_letters WHERE job_id = ? AND user_id = ?",
                                  (job["job_id"], uid)).fetchone()
        if not has_letter:
            return _voice_reply(intent, _t(f"There's no cover letter for {job['company']} yet. Want me to write one first?",
                                           f"{job['company']} के लिए अभी कवर लेटर नहीं है। पहले एक लिख दूँ?"),
                                cards=cards, suggestions=[ve.chip("write_letter", g.voice_lang)])
        text = _t(f"Send the application email for {job['title']} at {job['company']}?",
                  f"{job['company']} की {job['title']} जॉब का एप्लीकेशन ईमेल भेज दूँ?")
    else:  # archive_job
        text = _t(f"Archive {job['title']} at {job['company']}? It'll disappear from your board.",
                  f"{job['company']} की {job['title']} जॉब आर्काइव कर दूँ? यह आपके बोर्ड से हट जाएगी।")

    token = secrets.token_urlsafe(12)
    session["voice_pending_action"] = {"intent": intent, "slots": slots, "token": token, "at": time.time()}
    reply = _voice_reply(intent, text, cards=cards)
    reply["requires_confirmation"] = True
    reply["action"] = {"intent": intent, "token": token}
    return reply


@app.route("/api/voice/confirm", methods=["POST"])
def voice_confirm():
    uid = get_user_id()
    limited = _voice_rate_limited(uid, "confirm", 15)
    if limited:
        return limited
    d = request.get_json(silent=True) or {}
    g.voice_lang = ve.reply_lang(d.get("lang"))
    pending = session.get("voice_pending_action")
    if not pending or d.get("token") != pending.get("token"):
        return jsonify({"ok": False, "error": _t("That request has expired. Just ask me again.", "वह अनुरोध पुराना हो गया। बस फिर से पूछिए।")}), 409
    session.pop("voice_pending_action", None)
    if time.time() - pending.get("at", 0) > ve.PENDING_ACTION_TTL:
        return jsonify({"ok": False, "error": _t("That request has expired. Just ask me again.", "वह अनुरोध पुराना हो गया। बस फिर से पूछिए।")}), 409

    intent = pending.get("intent")
    job_id = (pending.get("slots") or {}).get("job_id")
    conn = get_conn(DB_PATH)
    try:
        job = _voice_job(conn, uid, job_id) if job_id else None
        if intent in ve.JOB_INTENTS and not job:
            return jsonify({"ok": False, "error": _t("I couldn't find that job on your board anymore.", "वह जॉब अब आपके बोर्ड पर नहीं मिली।")}), 404

        if intent == "move_job":
            status = ve.normalize_column((pending.get("slots") or {}).get("status"))
            if not status:
                return jsonify({"ok": False, "error": _t("I lost track of which column you wanted. Ask me again?", "मैं भूल गई कि कौन सा कॉलम चाहिए था। फिर से बताइए?")}), 400
            conn.execute("UPDATE jobs SET status = ? WHERE job_id = ? AND user_id = ?", (status, job_id, uid))
            add_timeline(conn, job_id, f"Pipeline → {status} (Voice)")
            conn.commit()
            rescore_inbox_in_background(uid)
            text = _t(ve.pick("Done!", "All set!", "You got it!") + f" {job['company']} is now in {ve.column_label(status)}.",
                      ve.pick("हो गया!", "बिल्कुल!", "कर दिया!") + f" {job['company']} अब {ve.column_label(status)} में है।")
            return jsonify({"ok": True, "reply_text": text, "reply_cards": [_voice_card({**job, "status": status})],
                            "board_changed": True})

        if intent == "trigger_refresh":
            started = run_in_background(("sync", uid), run_user_sync, uid)
            text = (_t("On it! I'm looking for new jobs in the background. Your board will update when I'm done.",
                       "शुरू कर दिया! मैं पीछे से नई जॉब्स ढूंढ रही हूँ। काम होते ही आपका बोर्ड अपडेट हो जाएगा।")
                    if started else _t("I'm already refreshing your board. Hang tight!", "बोर्ड पहले से रिफ्रेश हो रहा है। थोड़ा रुकिए!"))
            return jsonify({"ok": True, "reply_text": text, "reply_cards": []})

        if intent == "regenerate_cover_letter":
            j = dict(conn.execute("SELECT * FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone())
            contact = conn.execute("SELECT name, title FROM contacts WHERE job_id = ? AND user_id = ? LIMIT 1", (job_id, uid)).fetchone()
            cn = contact[0] if contact else "Hiring Team"
            ct = contact[1] if contact else "Recruiter"
            settings = get_user_settings(conn, uid)
            api_key = settings.get("gemini_api_key")
            score_data = score_job(j["title"], j["company"], j.get("description") or "", resume_text=settings.get("resume_text"),
                                   api_key=api_key, user_id=uid)
            letter = generate_cover_letter(j["title"], j["company"], j.get("description") or "", cn, ct,
                                           resume_text=settings.get("resume_text"), api_key=api_key,
                                           candidate_name=settings.get("name") or "")
            li_note = generate_linkedin_note(cn, ct, j["company"], j["title"], api_key=api_key)
            conn.execute("UPDATE jobs SET ai_score = ?, ai_summary = ?, key_reqs = ? WHERE job_id = ? AND user_id = ?",
                         (score_data["score"], score_data["fit_summary"], json.dumps(score_data.get("key_requirements", [])), job_id, uid))
            conn.execute("INSERT OR REPLACE INTO cover_letters (job_id, subject, body, linkedin_note, created_at, user_id) VALUES (?,?,?,?,?,?)",
                         (job_id, letter["subject"], letter["body"], li_note, datetime.now().isoformat(), uid))
            add_timeline(conn, job_id, "Regenerated cover letter (Voice)")
            conn.commit()
            text = _t(f"Your new cover letter for {job['company']} is ready. Open the job to read it.",
                      f"{job['company']} के लिए आपका नया कवर लेटर तैयार है। पढ़ने के लिए जॉब खोलिए।")
            return jsonify({"ok": True, "reply_text": text, "board_changed": True,
                            "reply_cards": [_voice_card({**job, "score": score_data["score"]})]})

        if intent == "send_email":
            j = dict(conn.execute("SELECT * FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone())
            cl = conn.execute("SELECT * FROM cover_letters WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone()
            if not cl:
                return jsonify({"ok": False, "error": _t("There's no cover letter to send yet.", "भेजने के लिए अभी कोई कवर लेटर नहीं है।")}), 400
            cl = dict(cl)
            c = conn.execute("SELECT * FROM contacts WHERE job_id = ? AND user_id = ? LIMIT 1", (job_id, uid)).fetchone()
            c = dict(c) if c else {}
            item = {
                **j, "score": j.get("ai_score") or 0,
                "fit_summary": j.get("ai_summary") or "",
                "key_requirements": json.loads(j.get("key_reqs") or "[]"),
                "cover_letter_subject": cl["subject"],
                "cover_letter_body": cl["body"],
                "contact_name": c.get("name") or "Hiring Team",
                "contact_title": c.get("title") or "",
                "linkedin_note": cl.get("linkedin_note") or "",
            }
            if not send_email_digest([item], recipient=recipient_for_user(uid)):
                return jsonify({"ok": False, "error": _t("I couldn't send that email. Check your email settings and try again.", "ईमेल नहीं भेज पाई। अपनी ईमेल सेटिंग्स देखकर फिर से कोशिश करें।")}), 502
            conn.execute("UPDATE jobs SET status = 'applied' WHERE job_id = ? AND user_id = ?", (job_id, uid))
            add_timeline(conn, job_id, "Email sent → applied (Voice)")
            conn.commit()
            text = _t(f"Sent! I moved {job['company']} to Applied. Good luck!", f"भेज दिया! {job['company']} को Applied में डाल दिया। ऑल द बेस्ट!")
            return jsonify({"ok": True, "reply_text": text, "board_changed": True,
                            "reply_cards": [_voice_card({**job, "status": "applied"})]})

        if intent == "archive_job":
            conn.execute("UPDATE jobs SET status = 'archived' WHERE job_id = ? AND user_id = ?", (job_id, uid))
            add_timeline(conn, job_id, "Pipeline → archived (Voice)")
            conn.commit()
            text = _t(f"Archived {job['title']} at {job['company']}. One less thing to think about.",
                      f"{job['company']} की {job['title']} जॉब आर्काइव कर दी।")
            return jsonify({"ok": True, "reply_text": text, "reply_cards": [], "board_changed": True})

        return jsonify({"ok": False, "error": _t("I'm not sure what to do with that request.", "मुझे समझ नहीं आया कि इसका क्या करूँ।")}), 400
    except Exception:
        app.logger.exception("Voice action %s failed for user %s", intent, uid)
        return jsonify({"ok": False, "error": _t("Something went wrong while doing that. Please try again.", "यह करते समय कुछ गड़बड़ हो गई। कृपया फिर से कोशिश करें।")}), 500
    finally:
        conn.close()


@app.route("/api/voice/cancel", methods=["POST"])
def voice_cancel():
    session.pop("voice_pending_action", None)
    session.pop("voice_awaiting", None)
    g.voice_lang = ve.reply_lang((request.get_json(silent=True) or {}).get("lang"))
    return jsonify({"ok": True, "reply_text": _t(ve.pick("No problem, cancelled.", "Okay, I'll leave it as it is."),
                                                 ve.pick("ठीक है, रद्द कर दिया।", "ठीक है, जैसा है वैसा ही रहने देती हूँ।"))})


@app.route("/api/voice/welcome", methods=["GET"])
def voice_welcome():
    """Everything the assistant panel needs when it opens: a greeting, starter chips from the
    user's own board, the unread digest count, and whether server-side speech is available."""
    uid = get_user_id()
    lang = g.voice_lang = ve.reply_lang(request.args.get("lang"))
    conn = get_conn(DB_PATH)
    try:
        settings = get_user_settings(conn, uid)
        snapshot = _voice_jobs_snapshot(conn, uid)
        digest_count = len(_digest_rows(conn, uid))
        followup_count = len(followups.stale_applications(conn, uid))
        has_key = bool(settings.get("gemini_api_key") or get_fallback_gemini_key())
        soon = progress.upcoming_interviews(conn, uid, within_days=2)
    finally:
        conn.close()
    reminder = _interview_reminder(soon, lang, _viewer_tz())
    return jsonify({
        "ok": True,
        "greeting": ve.greeting_text(settings.get("name"), lang=lang),
        "suggestions": ve.default_suggestions(snapshot, digest_count, lang=lang, followup_count=followup_count),
        "followup_count": followup_count,
        "interview_reminder": reminder,
        "lang": lang,
        "digest_count": digest_count,
        "has_jobs": bool(snapshot),
        "server_voice": has_key or livekit_tts.is_configured(),
        "server_tts": has_key or livekit_tts.is_configured(),
        # LiveKit hears 16-bit PCM, so the board converts recordings to WAV before sending them
        "stt_wav": livekit_tts.is_configured(),
        "tts_stream": livekit_tts.is_configured(),
        # Real-time Sunny: a LiveKit room with the voice agent (voice_agent/), instead of request by request
        "live_voice": call_log.practice_configured() and os.getenv("SUNNY_LIVE", "1") != "0",
    })


@app.route("/api/voice/digest", methods=["GET"])
def voice_digest():
    uid = get_user_id()
    conn = get_conn(DB_PATH)
    try:
        g.voice_lang = ve.reply_lang(request.args.get("lang"))
        return jsonify(_digest_reply(conn, uid, mark_read=request.args.get("peek") != "true"))
    finally:
        conn.close()


# ── Board Assistant helpers ────────────────────────────────────────────────

def _voice_rate_limited(uid, bucket, limit):
    if ve.rate_limiter.allow(uid, bucket, limit):
        return None
    return jsonify({"ok": False, "rate_limited": True,
                    "error": _t("You're going a little fast for me. Give me a few seconds and try again.",
                                "आप थोड़ा तेज़ चल रहे हैं। कुछ सेकंड रुककर फिर से कोशिश करें।")}), 429


def _voice_api_key(conn, uid):
    return get_user_settings(conn, uid).get("gemini_api_key") or get_fallback_gemini_key()


def _voice_reply(intent, text, cards=None, suggestions=None, ok=True, **extra):
    cards = cards or []
    return {
        "ok": ok,
        "intent": intent,
        "reply_text": text,
        "requires_confirmation": False,
        "reply_cards": cards,
        "suggestions": suggestions or [],
        "context_job_ids": [c["job_id"] for c in cards if c.get("type") == "job"],
        "lang": getattr(g, "voice_lang", "en"),
        **extra,
    }


LIVE_MODES = ("sunny", "quiz")


def _clip(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


@app.route("/api/voice/live/start", methods=["POST"])
def voice_live_start():
    """A LiveKit room token that sends the voice agent in as Sunny (chat) or as the Quiz Mode coach.

    The browser stays in charge of the board: the agent asks it, over LiveKit RPC, to run board
    commands and grade quiz answers through the same endpoints the typed chat uses."""
    uid = get_user_id()
    if not call_log.practice_configured() or os.getenv("SUNNY_LIVE", "1") == "0":
        return jsonify({"ok": False, "error": "Live voice isn't set up on this server."}), 503
    if not ve.rate_limiter.allow(uid, "voice_live", 20, window=600):
        return jsonify({"ok": False, "error": "That's a lot of live sessions. Give it a few minutes."}), 429
    body = request.get_json(silent=True) or {}
    mode = body.get("mode") if body.get("mode") in LIVE_MODES else "sunny"
    lang = ve.reply_lang(body.get("lang"))
    identity = f"user-{uid}"
    conn = get_conn(DB_PATH)
    try:
        settings = get_user_settings(conn, uid, mask_secrets=True)
        meta = {"mode": mode, "lang": lang, "identity": identity,
                "candidate_name": _clip(settings.get("name"), 60)}
        if mode == "sunny":
            meta["resumed"] = bool(body.get("resumed"))
            meta["board"] = [{"title": _clip(shorten_title(j["title"]), 80), "company": _clip(clean_company(j["company"]), 60),
                              "column": ve.column_label(j["status"]),
                              "score": round(j["score"], 1) if isinstance(j["score"], (int, float)) else None}
                             for j in _voice_jobs_snapshot(conn, uid)[:40]]
        else:
            job = _voice_job(conn, uid, str(body.get("job_id") or ""))
            if not job:
                return jsonify({"ok": False, "error": "Job not found"}), 404
            questions = []
            for item in (body.get("questions") or [])[:15]:
                if isinstance(item, dict) and _clip(item.get("q"), 400):
                    questions.append({"q": _clip(item.get("q"), 400), "hints": _clip(item.get("hints"), 600)})
            if not questions:
                return jsonify({"ok": False, "error": "No questions to practise"}), 400
            try:
                start = max(0, min(int(body.get("start") or 0), len(questions) - 1))
            except (TypeError, ValueError):
                start = 0
            meta.update({"job_id": job["job_id"], "title": job["title"], "company": job["company"],
                         "questions": questions, "start": start,
                         "resume": (settings.get("resume_text") or "")[:1200]})
    finally:
        conn.close()
    room = f"{mode}-{uid}-{secrets.token_hex(6)}"
    url, key, secret = call_log.livekit_settings()
    token = call_log.room_token(key, secret, identity=identity, name=meta["candidate_name"] or "You", room=room,
                                agent_metadata=meta, ttl=3600)
    return jsonify({"ok": True, "url": url, "token": token, "room": room, "mode": mode})


def _voice_jobs_snapshot(conn, uid):
    rows = conn.execute(
        "SELECT job_id, title, company, status, ai_score FROM jobs WHERE user_id = ? AND status != 'archived' ORDER BY scraped_at DESC LIMIT 50",
        (uid,)
    ).fetchall()
    return [{"job_id": str(r[0]), "title": r[1] or "", "company": r[2] or "", "status": r[3], "score": r[4]} for r in rows]


def _voice_job_from_row(r):
    return {"job_id": str(r[0]), "title": shorten_title(r[1]), "company": clean_company(r[2]), "raw_company": r[2] or "",
            "score": r[3], "status": r[4], "location": r[5] or "", "summary": r[6] or ""}


def _voice_job(conn, uid, job_id):
    row = conn.execute(
        "SELECT job_id, title, company, ai_score, status, location, ai_summary FROM jobs WHERE job_id = ? AND user_id = ?",
        (job_id, uid)
    ).fetchone()
    return _voice_job_from_row(row) if row else None


def _voice_card(job):
    return {"type": "job", "job_id": job["job_id"], "title": job["title"], "company": job["company"],
            "score": job["score"], "status": job["status"], "location": job["location"]}


def _interview_reminder(interviews, lang="en", tz=None):
    """Sunny's nudge about an interview later today or tomorrow, in the viewer's timezone."""
    now = datetime.now(tz or timezone.utc)
    for iv in interviews:
        at = iv["when"].astimezone(tz) if tz else iv["when"]
        days = (at.date() - now.date()).days
        if days not in (0, 1) or at < now:
            continue
        clock = at.strftime("%I:%M %p").lstrip("0")
        if lang == "hi":
            day = "आज" if days == 0 else "कल"
            return f"{day} {clock} बजे {iv['company']} के साथ आपका {iv['round']} है। Quiz Mode में अभ्यास करें?"
        day = "today" if days == 0 else "tomorrow"
        return f"Your {iv['round']} with {iv['company']} is {day} at {clock}. Want to practise in Quiz Mode?"
    return None


def _spoken_time(value, lang="en", tz=None):
    """Say when a stored timestamp happened, in the viewer's timezone (tz) or the server's if unknown."""
    dt = _server_dt(value)
    if dt is None:
        return None
    dt = dt.astimezone(tz)
    days = (datetime.now(dt.tzinfo).date() - dt.date()).days
    clock = dt.strftime("%I:%M %p").lstrip("0")
    if lang == "hi":
        day = "आज" if days == 0 else "कल" if days == 1 else dt.strftime("%d %b")
        return f"{day} {clock} बजे"
    if days == 0:
        return f"today at {clock}"
    if days == 1:
        return f"yesterday at {clock}"
    return f"on {dt.strftime('%b %d')} at {clock}"


# Replies are written in English and Hindi. For any other language Sunny supports, the JSON
# a voice or quiz route returns is translated on its way out, in one Gemini call.
_TRANSLATED_FIELDS = ("reply_text", "error", "greeting", "verdict", "better_answer", "interview_reminder",
                      "spoken", "resume_example")
_TRANSLATED_LISTS = ("suggestions", "strengths", "improve")


@app.before_request
def _voice_timer_start():
    if request.path.startswith("/api/voice/"):
        g.voice_started = time.perf_counter()


@app.after_request
def _voice_server_timing(response):
    """Server-Timing on voice routes, so slow steps show up in the browser's network panel."""
    started = getattr(g, "voice_started", None)
    if started is not None:
        parts = [f"{name};dur={ms:.0f}" for name, ms in (getattr(g, "timings", None) or {}).items()]
        parts.append(f"total;dur={(time.perf_counter() - started) * 1000:.0f}")
        response.headers["Server-Timing"] = ", ".join(parts)
    return response


@app.after_request
def _translate_voice_reply(response):
    lang = getattr(g, "voice_lang", "en")
    if lang in ve.HAND_WRITTEN_LANGS or not response.is_json:
        return response
    if not (request.path.startswith("/api/voice/") or request.path.endswith("/interview-prep/feedback")):
        return response
    data = response.get_json(silent=True)
    if not isinstance(data, dict) or data.get("source") == "ai":  # Gemini already wrote feedback in that language
        return response
    slots = []
    for key in _TRANSLATED_FIELDS:
        if isinstance(data.get(key), str) and data[key].strip():
            slots.append((key, None))
    for key in _TRANSLATED_LISTS:
        if isinstance(data.get(key), list):
            slots.extend((key, i) for i, v in enumerate(data[key]) if isinstance(v, str) and v.strip())
    if not slots:
        return response
    uid = session.get("user_id")
    conn = get_conn(DB_PATH)
    try:
        api_key = _voice_api_key(conn, uid) if uid else None
    finally:
        conn.close()
    texts = [data[k] if i is None else data[k][i] for k, i in slots]
    translated = ve.translate_texts(texts, lang, api_key)
    for (k, i), text in zip(slots, translated):
        if i is None:
            data[k] = text
        else:
            data[k][i] = text
    data["translated"] = translated != texts
    response.set_data(json.dumps(data, ensure_ascii=False))
    return response


@app.route("/api/voice/translate", methods=["POST"])
def voice_translate():
    """Translates Sunny's on-screen wording (and quiz questions) for languages without hand-written text."""
    uid = get_user_id()
    limited = _voice_rate_limited(uid, "translate", 20)
    if limited:
        return limited
    d = request.get_json(silent=True) or {}
    lang = d.get("lang")
    texts = d.get("texts")
    if lang not in ve.LANGS or not isinstance(texts, list):
        return jsonify({"ok": False, "error": "Unsupported language"}), 400
    conn = get_conn(DB_PATH)
    try:
        api_key = _voice_api_key(conn, uid)
    finally:
        conn.close()
    out = ve.translate_texts(texts, lang, api_key)
    # Not g.voice_lang: this route's own output must not be translated again on the way out
    return jsonify({"ok": True, "lang": lang, "texts": out, "translated": bool(api_key)})


def _t(en, hi):
    """Pick the assistant's wording for this request's language (set from the client and the transcript)."""
    return hi if getattr(g, "voice_lang", "en") == "hi" else en


def _digest_rows(conn, uid):
    row = conn.execute("SELECT last_digest_read_at FROM users WHERE id = ?", (uid,)).fetchone()
    since = row[0] if row and row[0] else (datetime.now() - timedelta(days=1)).isoformat()
    return conn.execute(
        "SELECT job_id, title, company, ai_score, status, location, ai_summary FROM jobs WHERE user_id = ? AND scraped_at > ? "
        "AND status != 'archived' ORDER BY ai_score DESC LIMIT 5",
        (uid, since)
    ).fetchall()


def _digest_reply(conn, uid, mark_read):
    jobs = [_voice_job_from_row(r) for r in _digest_rows(conn, uid)]
    if mark_read:
        conn.execute("UPDATE users SET last_digest_read_at = ? WHERE id = ?", (datetime.now().isoformat(), uid))
        conn.commit()
    lang = getattr(g, "voice_lang", "en")
    if not jobs:
        text = _t("You're all caught up! No new recommendations since you last checked.",
                  "सब देख लिया! पिछली बार के बाद कोई नई सिफारिश नहीं है।")
        follow = [ve.chip("top", lang), ve.chip("refresh", lang)]
    else:
        top = jobs[0]
        if lang == "hi":
            score = f", स्कोर {top['score']:.1f}" if top["score"] is not None else ""
            text = f"खुशखबरी! आपके लिए {len(jobs)} नई सिफारिशें हैं। सबसे अच्छी है {top['company']} की {top['title']}{score}।"
            if len(jobs) > 1:
                text += " और नई: " + ", ".join(f"{j['company']} की {j['title']}" for j in jobs[1:]) + "।"
        else:
            score = f" with a score of {top['score']:.1f}" if top["score"] is not None else ""
            text = (f"Good news! You have {len(jobs)} new recommendation{'s' if len(jobs) != 1 else ''}. "
                    f"The best one is {top['title']} at {top['company']}{score}.")
            if len(jobs) > 1:
                text += " Also new: " + ", ".join(f"{j['title']} at {j['company']}" for j in jobs[1:]) + "."
        follow = [ve.chip("first", lang), ve.chip("first_why", lang)]
    reply = _voice_reply("daily_digest", text, cards=[_voice_card(j) for j in jobs], suggestions=follow)
    reply.update({"count": len(jobs), "jobs": [{k: j[k] for k in ("job_id", "title", "company", "score")} for j in jobs]})
    return reply


def scrape_job_url(url: str) -> dict:
    """Fetches a job URL and extracts company, title, description, and location."""
    import requests
    from bs4 import BeautifulSoup
    import re
    import json
    from scraper import HEADERS, _fetch_description
    from ai_engine import GEMINI_API_KEY, _call_gemini
    
    domain = url.split("://")[-1].split("/")[0].replace("www.", "")
    company = domain.split(".")[0].capitalize()
    title = "Untitled role"
    desc = "Forwarded via WhatsApp."
    loc = "India"
    
    try:
        resp = requests.get(url, headers=HEADERS, timeout=10)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            fetched_desc = _fetch_description(url)
            if fetched_desc:
                desc = fetched_desc
            else:
                desc = soup.get_text(separator="\n", strip=True)[:2500]
                
            if GEMINI_API_KEY:
                page_text = soup.get_text(separator="\n", strip=True)[:4000]
                prompt = f"""
Analyze the following text content fetched from a job posting webpage ({url}).
Extract the:
- Company name (e.g. "Adobe", "Razorpay")
- Job Title (e.g. "Senior Product Manager", "Product Manager - Payments")
- Job Location (e.g. "Bengaluru", "Remote", "India")
- Brief job description (max 1000 characters)

Page Text:
{page_text}

Respond ONLY with a JSON object containing keys: "company", "title", "location", "description". No markdown wrapping or extra comments.
"""
                try:
                    res = _call_gemini(prompt)
                    clean_res = res.replace("```json", "").replace("```", "").strip()
                    parsed_data = json.loads(clean_res)
                    if parsed_data.get("company"):
                        company = parsed_data["company"].strip()
                    if parsed_data.get("title"):
                        title = parsed_data["title"].strip()
                    if parsed_data.get("location"):
                        loc = parsed_data["location"].strip()
                    if parsed_data.get("description"):
                        desc = parsed_data["description"].strip()
                except Exception as e:
                    print(f"[scrape_job_url] Gemini extraction failed: {e}")
            
            if not GEMINI_API_KEY or company == domain.split(".")[0].capitalize():
                # Fallback meta extraction
                og_title = soup.find("meta", property="og:title")
                title_text = og_title["content"] if og_title and og_title.get("content") else (soup.title.string if soup.title else "")
                if title_text:
                    title_text = title_text.strip()
                    if " hiring " in title_text:
                        parts = title_text.split(" hiring ")
                        company = parts[0].strip()
                        title = parts[1].split(" in ")[0].split("|")[0].split("-")[0].strip()
                    elif " at " in title_text:
                        parts = title_text.split(" at ")
                        title = parts[0].strip()
                        company = parts[1].split("|")[0].split("-")[0].strip()
                    elif " - " in title_text:
                        parts = title_text.split(" - ")
                        company = parts[0].strip()
                        title = parts[1].split("|")[0].strip()
                    else:
                        title = title_text.split("|")[0].split("-")[0].strip()
    except Exception as e:
        print(f"[scrape_job_url] Error: {e}")
        
    return {
        "company": company,
        "title": title,
        "url": url,
        "location": loc,
        "description": desc
    }


@app.route("/api/whatsapp/import", methods=["POST"])
def import_whatsapp():
    text = request.json.get("text", "")
    if not text:
        return jsonify({"ok": False, "error": "Empty text"}), 400
        
    prompt = f"""
Given the following raw chat message(s) shared on WhatsApp, extract all job listings mentioned.
For each job listing, extract:
- Company name (clean, standard name, e.g. "Swiggy" instead of "Swiggy link")
- Job title (clean, standard title, e.g. "Product Manager", "Software Engineer")
- Job URL / link (if present, else empty string)
- Brief description / context from the message (if present, else empty string)

Raw chat text:
{text}

Respond ONLY with a JSON array of objects with the keys: "company", "title", "url", "description". Do not include markdown wraps or any explanation.
"""
    import json
    parsed = []
    try:
        from ai_engine import GEMINI_API_KEY, _call_gemini
        if GEMINI_API_KEY:
            raw_response = _call_gemini(prompt)
            clean_response = raw_response.replace("```json", "").replace("```", "").strip()
            parsed = json.loads(clean_response)
    except Exception as e:
        print(f"[WhatsApp Import] Gemini failed, falling back to regex: {e}")
        
    # Enrich by scraping URLs if present
    enriched_parsed = []
    for item in parsed:
        url = item.get("url", "").strip()
        if url:
            print(f"[WhatsApp Import] Enrichment scraping URL: {url}")
            scraped = scrape_job_url(url)
            item["company"] = scraped["company"]
            item["title"] = scraped["title"]
            item["description"] = scraped["description"]
            item["location"] = scraped.get("location", "Remote")
        enriched_parsed.append(item)
    parsed = enriched_parsed

    # Regex fallback if Gemini failed or is not active
    if not parsed:
        import re
        urls = re.findall(r'https?://[^\s<>"]+|www\.[^\s<>"]+', text)
        for url in urls:
            print(f"[WhatsApp Import] Scraping fallback URL: {url}")
            scraped = scrape_job_url(url)
            parsed.append(scraped)
            
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    import uuid
    import random
    from ai_engine import score_job
    
    added_count = 0
    for item in parsed:
        company = item.get("company", "Unknown Company").strip()
        title = item.get("title", "Untitled role").strip()
        url = item.get("url", "").strip()
        desc = item.get("description", "Imported from WhatsApp.").strip()
        loc = item.get("location", "Remote").strip()
        
        if url:
            existing = conn.execute(
                "SELECT title, company, status FROM jobs WHERE url = ? AND user_id = ?", (url, uid)
            ).fetchone()
        if not existing:
            existing = conn.execute(
                "SELECT title, company, status FROM jobs WHERE LOWER(company) = ? AND LOWER(title) = ? AND user_id = ?",
                (company.lower(), title.lower(), uid)
            ).fetchone()
            
        if existing:
            status_map = {
                "whatsapp": "From WhatsApp",
                "new": "Inbox / New", "scored": "Inbox / New", "ready": "Inbox / New",
                "shortlisted": "Shortlisted / Active", "interviewing": "Shortlisted / Active",
                "applied": "Applied", "offer": "Offer", "rejected": "Rejected", "archived": "Archived"
            }
            lane = status_map.get(existing["status"], "Unknown")
            conn.close()
            return jsonify({
                "ok": False,
                "error": f"Duplicate found: '{existing['title']}' at {existing['company']} is already in the '{lane}' lane!"
            }), 409

        job_id = f"wa_{company.lower().replace(' ', '_')}_{str(uuid.uuid4())[:8]}"
        
        # Calculate real score if description and title are present
        try:
            settings = get_user_settings(conn, uid)
            score_data = score_job(title, company, desc, resume_text=settings.get("resume_text"), api_key=settings.get("gemini_api_key"), user_id=uid)
            auto_score = score_data.get("score", 7.0)
            ai_summary = score_data.get("summary", "Imported from WhatsApp.")
            key_reqs = json.dumps(score_data.get("key_requirements", []))
        except Exception as e:
            print(f"[WhatsApp Import] Scoring failed: {e}")
            auto_score = round(random.uniform(7.5, 9.5), 1)
            ai_summary = desc
            key_reqs = "[]"
            
        conn.execute(
            """INSERT INTO jobs (job_id, company, title, status, url, location, description, scraped_at, ai_score, ai_summary, key_reqs, user_id)
               VALUES (?, ?, ?, 'whatsapp', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (job_id, company, title, url, loc, desc, datetime.now().isoformat(), auto_score, ai_summary, key_reqs, uid)
        )
        add_timeline(conn, job_id, "Imported from WhatsApp forward")
        added_count += 1
            
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "count": added_count})


@app.route("/api/job/<job_id>/resume", methods=["GET"])
def get_resume(job_id):
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    row = conn.execute("SELECT resume_content FROM tailored_resumes WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone()
    
    if row:
        resume = row["resume_content"]
    else:
        # Fetch job details to generate
        job = conn.execute("SELECT title, company, description FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone()
        if not job:
            conn.close()
            return jsonify({"ok": False, "error": "Job not found"}), 404
            
        from ai_engine import generate_tailored_resume
        settings = get_user_settings(conn, uid)
        resume = generate_tailored_resume(job["description"] or "", job["title"] or "", job["company"] or "", resume_text=settings.get("resume_text"), api_key=settings.get("gemini_api_key"))
        
        # Save to DB cache
        conn.execute(
            "INSERT OR REPLACE INTO tailored_resumes (job_id, resume_content, created_at, user_id) VALUES (?, ?, ?, ?)",
            (job_id, resume, datetime.now().isoformat(), uid)
        )
        conn.commit()
        
    conn.close()
    return jsonify({"ok": True, "resume": resume})


@app.route("/resume/<job_id>/print")
def print_resume(job_id):
    conn = get_conn(DB_PATH)
    uid = get_user_id()
    row = conn.execute("SELECT resume_content FROM tailored_resumes WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone()
    
    if not row:
        job = conn.execute("SELECT title, company, description FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, uid)).fetchone()
        if not job:
            conn.close()
            return "Job not found", 404
        from ai_engine import generate_tailored_resume
        settings = get_user_settings(conn, uid)
        resume = generate_tailored_resume(job["description"] or "", job["title"] or "", job["company"] or "", resume_text=settings.get("resume_text"), api_key=settings.get("gemini_api_key"))
        conn.execute(
            "INSERT OR REPLACE INTO tailored_resumes (job_id, resume_content, created_at, user_id) VALUES (?, ?, ?, ?)",
            (job_id, resume, datetime.now().isoformat(), uid)
        )
        conn.commit()
    else:
        resume = row["resume_content"]
    conn.close()
    
    # Preprocess markdown to ensure valid list blocks and header spacing
    lines = resume.splitlines()
    new_lines = []
    for i, line in enumerate(lines):
        clean = line.strip()
        if clean.startswith(("-", "*")):
            if i > 0 and lines[i-1].strip() and not lines[i-1].strip().startswith(("-", "*")):
                new_lines.append("")
        elif clean.startswith("**") and "float: right" in line:
            if i > 0 and lines[i-1].strip():
                new_lines.append("")
        new_lines.append(line)
    processed_resume = "\n".join(new_lines)
    
    import markdown
    html_content = markdown.markdown(processed_resume)
    
    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Tailored Resume - {job_id}</title>
  <style>
    @page {{
      size: letter;
      margin: 0.6in 0.6in 0.5in 0.6in;
    }}
    body {{
      font-family: 'Helvetica Neue', Helvetica, Arial, sans-serif;
      color: #000;
      line-height: 1.45;
      max-width: 800px;
      margin: 0 auto;
      background: #fff;
      font-size: 11px;
    }}
    h1 {{
      font-size: 22px;
      text-align: center;
      margin-top: 0;
      margin-bottom: 2px;
      font-weight: bold;
      color: #000;
      text-transform: none;
      letter-spacing: -0.2px;
    }}
    /* Style the contact information paragraph under the name */
    .resume-body > p:first-of-type {{
      text-align: center;
      font-size: 10px;
      margin-top: 0;
      margin-bottom: 20px;
      color: #333;
      word-spacing: 1px;
    }}
    h2 {{
      border-bottom: 1px solid #111;
      padding-bottom: 2px;
      margin-top: 20px;
      margin-bottom: 10px;
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.8px;
      font-weight: bold;
      color: #000;
    }}
    p {{
      margin-top: 12px;
      margin-bottom: 4px;
      font-size: 11px;
    }}
    /* Tighten gap between title paragraph and company/context paragraph */
    .resume-body p + p {{
      margin-top: 2px;
      margin-bottom: 4px;
    }}
    ul {{
      padding-left: 18px;
      margin-top: 4px;
      margin-bottom: 12px;
    }}
    li {{
      margin-top: 2px;
      margin-bottom: 3px;
      font-size: 11px;
      line-height: 1.4;
    }}
    .print-btn-container {{
      text-align: center;
      margin-bottom: 20px;
      margin-top: 10px;
    }}
    .btn {{
      padding: 8px 16px;
      background: #5c3bcf;
      color: white;
      border: none;
      border-radius: 4px;
      cursor: pointer;
      font-size: 12px;
      font-family: sans-serif;
      font-weight: 500;
      box-shadow: 0 1px 3px rgba(0,0,0,0.15);
    }}
    @media print {{
      body {{
        padding: 0;
        margin: 0;
      }}
      .print-btn-container {{
        display: none !important;
      }}
    }}
  </style>
</head>
<body>
  <div class="print-btn-container">
    <button onclick="window.print()" class="btn">🖨️ Save / Download as PDF</button>
  </div>
  <div class="resume-body">
    {html_content}
  </div>
</body>
</html>"""


@app.route("/logo.svg")
def serve_logo():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(base_dir, "logo.svg"), mimetype="image/svg+xml")


@app.route("/favicon.ico")
def serve_favicon():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(base_dir, "logo.svg"), mimetype="image/svg+xml")


# Installable web app: the manifest and service worker live at the root so the worker's
# scope covers the whole site. The phone apps in mobile/ load this same site.
@app.route("/manifest.webmanifest")
def serve_manifest():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(base_dir, "static", "manifest.webmanifest"), mimetype="application/manifest+json")


@app.route("/sw.js")
def serve_service_worker():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    resp = send_file(os.path.join(base_dir, "static", "sw.js"), mimetype="text/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/offline")
def serve_offline():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(base_dir, "static", "offline.html"), mimetype="text/html")


@app.route("/hero_background.png")
def serve_hero_background():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(base_dir, "hero_background.png"), mimetype="image/png")


@app.route("/api/debug/db")
def debug_db():
    if not is_admin():
        return "Unauthorized", 401
    from db import IS_POSTGRES, DATABASE_URL
    import re
    conn = get_conn(DB_PATH)
    try:
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        job_count = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        jobs_sample = conn.execute("SELECT job_id, title, status, user_id FROM jobs LIMIT 5").fetchall()
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})
    finally:
        conn.close()
        
    db_masked = ""
    if IS_POSTGRES:
        db_masked = re.sub(r":([^@]+)@", ":***@", DATABASE_URL)
        
    return jsonify({
        "ok": True,
        "is_postgres": IS_POSTGRES,
        "database_url_masked": db_masked,
        "db_path": DB_PATH,
        "user_count": user_count,
        "job_count": job_count,
        "jobs_sample": [dict(r) for r in jobs_sample]
    })


def run_dashboard(port=5050):
    init_db(DB_PATH)
    print(f"\nDashboard → http://localhost:{port}")
    print("Press Ctrl+C to stop.\n")
    app.run(debug=False, port=port, use_reloader=False)


if __name__ == "__main__":
    run_dashboard()
