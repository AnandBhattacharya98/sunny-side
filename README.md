# Job Hunter Board

An AI-augmented job application tracker and companion. It automatically scrapes newly posted job openings in India, analyzes fit against your resume, scores candidates, logs timeline actions, synchronizes related Gmail updates, and features an interactive Board Assistant (voice/chat companion) and Quiz Mode partner.

---

## Setup & Installation

1. **Clone & Install Dependencies**:
   ```bash
   pip3 install -r requirements.txt
   ```

2. **Database Configuration**:
   By default, the application runs on a local SQLite database (`jobs.db`). To scale to a production setup, specify a PostgreSQL connection string in the `DATABASE_URL` environment variable.

3. **API Keys**:
   Copy `.env.example` to `.env` in the root directory and add your keys/credentials:
   ```bash
   cp .env.example .env
   ```

---

## Environment Variables

| Variable | Required? | Description |
|:---|:---|:---|
| `FLASK_SECRET_KEY` | **Yes (production)** | Signs login sessions and encrypts saved credentials. If unset, a key is generated into `.secret_key`; losing that file logs everyone out and makes saved Gmail passwords/Gemini keys unreadable |
| `ADMIN_PASSWORD` | **Yes (production)** | Password for the `admin` account, applied at every startup. If unset, a random one is generated and printed to the logs (the old default `admin` password is replaced automatically) |
| `CRON_SECRET` | For daily emails and fresh homepage numbers | Token your scheduler sends as `X-Cron-Token` to `POST /api/cron/daily-recommendations`. The endpoint is disabled until this is set. The "Scheduled jobs" GitHub workflow calls it every morning (7 AM India time) once the same value is saved as the repository secret `CRON_SECRET`; it also pings `/healthz` every 10 minutes so the free Render plan doesn't fall asleep |
| `DATA_ENCRYPTION_KEY` | Optional | Fernet key used to encrypt users' saved Gmail app passwords and Gemini keys (defaults to one derived from `FLASK_SECRET_KEY`) |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Optional | Enables "Sign in with Google" |
| `LINKEDIN_CLIENT_ID` / `LINKEDIN_CLIENT_SECRET` | Optional | Enables "Sign in with LinkedIn" |
| `ALLOW_DEV_LOGIN` | Dev only | `1` enables the fake social sign-in page for local testing. Anyone can log in as anyone with it, so never set it on a public server |
| `SESSION_COOKIE_SECURE` | Optional | Defaults to `1` (cookies only over HTTPS). Set `0` for plain-http testing on a non-localhost address |
| `ANTHROPIC_API_KEY` | Optional | Enables Claude-powered scoring and cover letter generation (high quality) |
| `GEMINI_API_KEY` | Optional | Server-wide Gemini key for scoring, STT, TTS, and quiz feedback. Users can add their own key in settings; a user's personal key is never used for anyone else |
| `YOUTUBE_API_KEY` | Optional | YouTube Data API v3 key for the tutorial videos shown under each job's skill gaps. Results are saved per skill. Without it, each gap links to a YouTube search |
| `GEMINI_MODEL` | Optional | Gemini model for scoring, cover letters, interview prep and resume parsing (default `gemini-2.5-flash`) |
| `GEMINI_VOICE_MODEL` | Optional | Gemini model the assistant uses to understand requests and transcribe speech (default `gemini-2.5-flash`) |
| `GEMINI_TTS_MODEL` / `GEMINI_TTS_VOICE` | Optional | Gemini text-to-speech model and voice for the assistant (defaults `gemini-2.5-flash-preview-tts` / `Puck`) |
| `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` | Optional | A LiveKit Cloud project's API key and secret. Turns on [LiveKit Inference TTS](https://docs.livekit.io/agents/models/tts/) for Sunny's voice and STT for its mic, tried before Gemini (and the browser voice after that). No provider key is needed; usage is billed to the LiveKit project |
| `LIVEKIT_TTS_MODEL` / `LIVEKIT_TTS_VOICE` | Optional | LiveKit Inference model and voice id (defaults `cartesia/sonic-3` / `9626c31c-bec5-4cca-baa8-f8ba9e84c8bc`, which speaks all 11 of Sunny's languages). `provider/model:voice` in `LIVEKIT_TTS_MODEL` works too |
| `LIVEKIT_URL` | Optional | The LiveKit project's `wss://...livekit.cloud` URL. With the key and secret above, turns on practice recruiter calls on the Calls page; the agent in `voice_agent/` must be running |
| `LIVEKIT_AGENT_NAME` | Optional | The agent practice calls dispatch (default `sunny-screener`, matching `voice_agent/agent.py`) |
| `SUNNY_LIVE` | Optional | With the LiveKit settings above, Sunny's mic and Quiz Mode run live through the agent in `voice_agent/` (streaming speech both ways, turn detection, talking over her). Set `0` to keep the older request-by-request voice. If the agent doesn't join within a few seconds, the board falls back to the older voice by itself |
| `SUNNY_AGENT_SECRET` | Optional | A long random string, set to the same value on the voice agent. The agent uses it to log phone practice calls. Needed for both phone options below |
| `LIVEKIT_SIP_NUMBER` | Optional | The LiveKit phone number users dial for phone practice, as shown on the Calls page (e.g. `+1 415 555 0100`). See `voice_agent/README.md` for the dispatch rule |
| `LIVEKIT_SIP_OUTBOUND_TRUNK_ID` | Optional | A LiveKit outbound SIP trunk (`ST_...`). Turns on **Call me**, where the recruiter rings the user's phone |
| `PHONE_PRACTICE_COUNTRIES` | Optional | Country codes Call me may ring, comma separated (default `+91,+1,+44`) |
| `LIVEKIT_STT_MODEL` | Optional | With the LiveKit keys set, Sunny's mic and Quiz Mode answers are transcribed by [LiveKit Inference STT](https://docs.livekit.io/agents/models/stt/) first, then Gemini. Defaults to `deepgram/nova-3` for English, Hindi, Spanish, French and German and `cartesia/ink-whisper` for the other languages; set this to use one model for all |
| `LIVEKIT_LLM_MODEL` | Optional | With the LiveKit keys set and no Gemini key, Quiz Mode feedback is written by a [LiveKit Inference LLM](https://docs.livekit.io/agents/models/llm/) instead of the simple built-in checks. Defaults to `openai/gpt-4.1-mini` |
| `FOLLOWUP_DAYS` | Optional | Days without activity before an applied or interviewing job shows in "Worth a follow-up" (default 7) |
| `WEEKLY_SUMMARY_WEEKDAY` | Optional | Day the weekly recap email goes out with the daily cron, 0 = Monday (default 0). Only users with daily recommendations on get it |
| `PUBLIC_BASE_URL` | Optional | The site's address, e.g. `https://sunnyside.example.com`, used for the "Open your board" link in the weekly email |
| `DATABASE_URL` | Optional | Set to a PostgreSQL connection string to use Postgres instead of SQLite |
| `DB_POOL_MAX` / `DB_POOL_IDLE` | Optional | Postgres connections per worker: the most it opens (default 8) and how many it keeps open between requests (default 4) |
| `SENDER_EMAIL` | Optional | Address used to send digests and password-reset links (without it plus one of the two keys below, "Forgot password?" tells users to ask the admin). Each user's digest goes to their own sign-in email (or the Gmail they connected); `RECIPIENT_EMAIL` is only used for the admin account |
| `BREVO_API_KEY` | Optional | Brevo API key; sends mail over HTTPS, so it works on Render's free plan (which blocks SMTP). `SENDER_EMAIL` must be a verified sender in Brevo. Used instead of `SENDER_PASSWORD` when both are set |
| `SENDER_PASSWORD` | Optional | Gmail App Password matching the sender email, sent over SMTP (needs a host that allows outbound SMTP) |
| `SENDER_NAME` | Optional | Display name on sent mail with Brevo (default "Sunny Side") |
| `PROXYCURL_API_KEY` | Optional | Enables live LinkedIn contact lookup for companies |
| `TELEGRAM_BOT_TOKEN` | Optional | Configures a Telegram bot for mobile push notifications |
| `DB_PATH` | Optional | Path to SQLite database file (default: `jobs.db`) |
| `MIN_SCORE` | Optional | Threshold score to include a scraped job in recommendation runs (default: `6.0`) |
| `DASHBOARD_PORT` | Optional | Local port to run the Flask dashboard server (default: `5050`) |
| `SITE_OWNER_NAME` | Recommended | Who created and runs the site, shown as "Created by" in the footer and named in the legal pages (default `AB`) |
| `SITE_CONTACT_EMAIL` | Recommended | Address for privacy, deletion, accessibility and grievance requests on the legal pages. Until it's set, the Contact page says an address is being set up |
| `SITE_OWNER_URL` | Optional | Link for the owner's name in the footer, e.g. a portfolio or LinkedIn page |
| `SITE_JURISDICTION` | Optional | Country whose laws and courts the Terms name (default `India`) |
| `LOG_LEVEL` | Optional | How much the server logs: `DEBUG`, `INFO` (default), `WARNING` or `ERROR` |

---

## Commands

| Command | What it does |
|:---|:---|
| `python main.py --dashboard` | Opens the local review dashboard at http://localhost:5050 |
| `python main.py --run-now` | Runs the full pipeline (scrape → contacts → score → notify) for the admin account |
| `python main.py --run-now --all-users` | Loops over every registered user and runs their individual recommendation pipelines |
| `python main.py --schedule` | Runs the pipeline daily at `07:30` (or custom `--time`) for the admin account |
| `python main.py --schedule --all-users` | Runs the daily scheduled recommendation loop for all registered users |
| `python main.py --score-only` | Re-evaluates and scores existing database listings without running new web scrapers |
| `python main.py --demo` | Opens the dashboard locally (bundled demo jobs were removed; sign up and click Refresh) |

---

## Core Features

### 1. Sunny, the Board Assistant (Voice & Chat)
- **Talk or type**: A floating mic button on the board opens a right-docked panel. Ask things like "what's new today?", "why did the Swiggy job score that?" or "move it to applied".
- **Nudges you to start**: A one-time hint bubble on the board, starter suggestions built from your own jobs, and a gentle "tap the mic" prompt when the panel sits idle. Every answer comes with follow-up chips.
- **Hands-free**: Recording stops on its own when you finish talking. When you asked by voice, Sunny listens for your "yes" or "no" after asking you to confirm a change.
- **Safe changes**: Moves, archives, cover-letter rewrites, emails and refreshes always need a confirmation. A one-time token backs each confirmation, and it expires after two minutes. Job ids from the AI are checked against your own board.
- **Speech providers**: Uses Gemini for speech-to-text and text-to-speech when a key is available, with your browser's Web Speech API as the fallback. API keys go in request headers and never appear in errors.
- **Survives reloads**: The chat (kept per tab) and open panel come back after a board change reloads the page. Pronouns like "it" or "the first one" refer to the cards Sunny just showed.
- **Speaks 11 languages**: English, Hindi, Tamil, Telugu, Bengali, Marathi, Kannada, Spanish, French, German and Arabic. Pick one from the language menu in Sunny's header or in Quiz Mode (it switches both), or just type or say something in that language. Sunny listens and speaks in that language, and Arabic switches the panel to right-to-left. Hindi is hand-written and understands Hinglish and company names in Devanagari (स्विगी → Swiggy). The other languages are translated with Gemini, so they need a Gemini key; without one Sunny still listens and speaks in your language but its text stays in English. Translations are cached on the server and in the browser, and your choice is remembered in this browser.
- **Interview practice**: In a job's Quiz Mode tab, tap **Start practice** (or ask Sunny "quiz me on the Swiggy job"). Sunny reads each prep question aloud, you answer by talking or typing, and you get a 1-5 score with what worked, what to sharpen and a stronger answer. A summary at the end lets you redo the skipped or tricky ones. With **Hands-free** on, the mic opens after each question, a pause (or saying "done") sends your answer, and you can say "next", "repeat", "try again" or "stop".
- **Reacts to your board**: Sunny peeks when you open a card, cheers when you move one forward, droops at a rejection and waves when you close a card.
- **Limits**: Per-user rate limits, plus size caps on transcripts, chat history and audio uploads.
- **Rich cards**: Pipeline stats, job cards and expandable emails inline.

### 2. Kanban Application Pipeline
- Tracks listings across columns: `Self-Import`, `Inbox`, `Shortlist`, `Interviewing`, `Applied`, `Offer`, `Rejected`.
- Moving a listing to `Interviewing` prompts a stage-picker dialog to track recruiter screens, case studies, or coding rounds.

### 3. Quiz Mode
- A tab inside each job card reskins the modal to an accent-purple theme for active interview prep.
- Provides interactive flashcards (quick-fire outline prompts) and accordion lists (deeper model answer guidelines).
- Allows typing or speaking behavioral answers to receive critiques and rephrased model answers.

### 4. Calls: practice recruiter screens and a call log
- **Practice recruiter screen**: a real-time voice call in the browser with Maya, an AI recruiter (a LiveKit agent in [`voice_agent/`](voice_agent/README.md)). She asks about your background, why the role, an achievement, notice period and pay. You can talk over her like a real call, and captions show as you go. When you hang up, the call is saved with a transcript and a Gemini summary with one tip.
- **Call log**: `GET /api/calls` and `POST /api/calls` (fields `caller_name`, `phone_number`, `status`, `duration_seconds`, `summary`). Make a personal API key on the Calls page and send it as `X-API-Key` to add calls from curl or Postman; they appear on the page within 5 seconds. Only a hash of the key is stored.

---

## Shipping changes safely

Changes go to a staging site first, then to the live site, with CI smoke tests, a `/healthz` health check,
feature switches in the Admin Console and one-click rollback. See [docs/RELEASING.md](docs/RELEASING.md).

| Variable | Description |
|:---|:---|
| `APP_ENV` | `staging` on the staging site: shows a "staging site" ribbon and keeps it out of search engines. Defaults to `production` |
| `FLAG_<NAME>` | Default for a feature switch (`on`, `admin` or `off`), e.g. `FLAG_LEARN=off`, until it's changed in the Admin Console |
| `MIGRATION_LOCK_TIMEOUT` | Seconds a startup migration waits for a locked table before giving up (default 30), so a deploy fails fast instead of hanging |

## Phone apps

`mobile/` holds the Android and iOS apps. They open this website in a native shell, so a deploy
reaches app users without a store update. The site is also installable from the browser (manifest
and service worker in `static/`). See [mobile/README.md](mobile/README.md) for building and publishing.

## Legal pages and cookie consent

Public pages at `/privacy`, `/terms`, `/cookies`, `/acceptable-use`, `/disclaimer`, `/your-data`, `/accessibility`, `/contact` and the `/legal` index live in `legal/` and are served by `legal.py`. They describe what the app actually collects and which providers it uses, so update them when you add a provider, a cookie or a new kind of personal data, and bump `LAST_UPDATED` (and `CONSENT_VERSION` when the cookie choices change, which asks everyone again). They're written as plain-language templates, not legal advice.

`static/site/consent.js` shows the cookie banner. The only optional category is "Preferences" (theme, tour, Sunny's settings, practice phone number in localStorage). Until a visitor allows it, those keys are kept in sessionStorage for the tab only. New localStorage keys must be added to `PREF_EXACT` there (or start with `va_`) and to the Cookie Policy; `tests/test_legal.py` checks this.

## Running for many users

- Set `FLASK_SECRET_KEY`, `ADMIN_PASSWORD` and `CRON_SECRET` before going live (see `.env.example`).
- Each user's jobs, contacts, emails, cover letters and digests are kept to their own account. Inbox sync only reads the Gmail a user connected themselves; the server's `IMAP_*`/`SENDER_*` inbox is only synced for the admin account.
- Saved Gmail app passwords and Gemini keys are encrypted in the database and never sent back to the browser.
- Refreshing, re-scoring and the daily run happen in the background, so the page stays responsive.
- Profiles appear on the landing page only when a user opts in.
- Users can download their data (jobs as CSV, or everything as JSON) and delete their own account from Profile Settings.
- Point the host's health check at `/healthz`. It needs no login and answers 200 when the app and database are up, 503 otherwise. It also reports `env` and the live commit as `version`.
