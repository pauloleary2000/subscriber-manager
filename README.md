# Subscriber Manager

Flask web app for managing IPTV subscriber records (MySQL/MariaDB), syncing line
extensions with the XUI One reseller panel, cleaning up long-expired XUI lines
(warn → disable / delete), sending Gmail-based renewals / announcements, optional
Telegram support-chat monitoring, and validating the public webplayer with a
Test Service popup.

This repository is the **local Podman** source of truth. OpenShift deployment
lives in the sibling repo `../subscriber-manager-ocp` (sync with its
`./sync-from-podman.sh`).

## Screenshots

Admin UI captures. Subscriber names/emails in list views are blurred or omitted.

| Login | Dashboard nav |
|---|---|
| ![Login](docs/images/01-login.png) | ![Dashboard nav](docs/images/02-dashboard-nav.png) |

| XUI menu | XUI Sync (auto login) |
|---|---|
| ![XUI dropdown](docs/images/03-xui-dropdown.png) | ![XUI Sync modal](docs/images/04-xui-sync-modal.png) |

| Test Service | Expired XUI |
|---|---|
| ![Test Service](docs/images/05-test-service-modal.png) | ![Expired XUI](docs/images/06-expired-xui-modal.png) |

| Subscribers menu | Email menu |
|---|---|
| ![Subscribers dropdown](docs/images/07-subscribers-dropdown.png) | ![Email dropdown](docs/images/08-email-dropdown.png) |

| Service menu | System menu |
|---|---|
| ![Service dropdown](docs/images/09-service-dropdown.png) | ![System dropdown](docs/images/10-system-dropdown.png) |

| Announcement Email | Restore DB |
|---|---|
| ![Announcement](docs/images/11-announcement-modal.png) | ![Restore DB](docs/images/12-restore-db-modal.png) |

| Activity Log | Bulk Extend |
|---|---|
| ![Activity Log](docs/images/13-activity-log-modal.png) | ![Bulk Extend](docs/images/14-bulk-extend-modal.png) |

| UserID Map | Notify Expiring |
|---|---|
| ![UserID Map](docs/images/15-userid-map-modal.png) | ![Notify Expiring](docs/images/16-notify-expiring-modal.png) |

## Features

- **Grouped dropdown nav** — admin menus: XUI / Subscribers / Email / Service / System; staff: Subscribers / Service
- **Subscriber CRUD** — add, edit, search, filter (all / active / expiring / expired)
- **Quick extend** — +1M / +3M / +1Y (local DB, optionally synced to XUI)
- **Bulk extend** — expired & expiring-this-month accounts, shared User ID aware
- **XUI Sync** — automatic reseller login to fetch/refresh `PHPSESSID`, credits, lines expiring in 7 days, Find Next Slot (manual cookie paste still available); compact status lights for XUI / Expiry / Webplayer plus a warning banner when lines expire within 3 or 7 days (admin)
- **Bulk Password Reset** — set one shared password on all or selected non-trial XUI lines (admin; type `RESET` to confirm)
- **Expired XUI** — scan lines expired ~3+ months, Gmail deletion warnings (saved or one-time email), then disable or permanently delete lines in XUI (admin)
- **UserID Map** — allocation overview of shared accounts / connections
- **Notify Expiring** — per-subscriber and BCC renewal email helpers (Gmail); a **Reminded** chip shows for 30 days after a payment-reminder compose is opened
- **Announcement Email** — draft/send to active or all subscribers (admin)
- **Welcome / onboarding email** — credentials + setup + optional PayPal links
- **Test Service** — 16:9 popup that signs into the webplayer and opens Live Sports
- **Telegram drawer** — live Hive support message monitor (Telethon; **disabled by default**, set `TELEGRAM_ENABLED=true` to turn on)
- **Revenue & Credits** — monthly revenue vs. XUI credit spend summary, active monthly run-rate estimate, hybrid auto-logging on extensions, manual ledger entries, and configurable plan/credit rates (admin)
- **Activity Log** — audited dashboard actions (1-year retention)
- **DB Backup** — download a `.sql` dump of the subscribers table
- **Restore DB** — upload a previous `.sql` backup and restore the subscribers table (admin; `fetch` POST)
- **System status** — compact XUI / Expiry / Webplayer lights + revenue pill (admin)

## Roles

| Capability | Staff | Admin |
|---|---|---|
| View / search / filter subscribers | ✓ | ✓ |
| Add / edit subscribers | ✓ | ✓ |
| Find Next Slot | ✓ | ✓ |
| UserID Map | ✓ | ✓ |
| Notify Expiring / Welcome / Email / reminder chip | ✓ | ✓ |
| Test Service | ✓ | ✓ |
| Telegram messages (read; if `TELEGRAM_ENABLED`) | ✓ | ✓ |
| XUI Sync (auto login / cookie) / credits / extend / bulk extend | | ✓ |
| Expired XUI scan / warn / disable / delete | | ✓ |
| Bulk XUI password reset | | ✓ |
| Announcement Email | | ✓ |
| Delete subscriber | | ✓ |
| Activity Log / Backup DB / Restore DB / About / system status | | ✓ |
| Revenue & Credits summary / ledger / rates | | ✓ |
| Onboarding defaults / Telegram Setup (if enabled) | | ✓ |

Staff credentials: `STAFF_USER` + `STAFF_PASSWORD_HASH` (or `STAFF_PASSWORD`).  
Admin credentials: `ADMIN_USER` + `ADMIN_PASSWORD_HASH` (or `ADMIN_PASSWORD`).

Generate a hash:

```bash
podman exec subscriber-web python -c "from werkzeug.security import generate_password_hash; print(generate_password_hash('your-password'))"
```

## Stack

- Python 3.11 / Flask
- MySQL 8.4 (Podman) — OpenShift variant uses MariaDB 10.11
- `xui_client.py` — HTTP client for the XUI One reseller panel
- Telethon — Telegram user-session monitor
- Tailwind via CDN (templates)

## Project layout

```
app.py                  # Flask routes, auth, XUI/Telegram/Test Service
xui_client.py           # XUI panel client (login, session, credits, extend, slots, disable/delete, password)
templates/
  login.html
  index.html            # Thin shell — includes partials below
  test_service.html     # Webplayer auto-login bridge
  partials/             # Dashboard chunks for smaller LLM/editor context
    header_nav.html
    subscribers_table.html
    modals/             # One file per modal (+ *_js.html where large)
tests/                  # pytest regression suite (mocked DB/XUI)
scripts/run-tests.sh    # pip install + pytest helper
docs/images/            # README screenshots
deploy.sh               # Podman pod + MySQL + web rebuild
Dockerfile
init.sql                # Fresh-DB bootstrap (subscribers/app_settings/event_logs/…)
requirements.txt
requirements-dev.txt    # pytest + runtime deps
.env                    # Secrets (gitignored)
```

## Environment

Copy or edit `.env` (never commit it). Common keys:

| Variable | Purpose |
|---|---|
| `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` | App DB connection |
| `MYSQL_*` | MySQL container bootstrap (used by `deploy.sh`) |
| `TABLE_NAME` | Subscribers table name (default `subscribers`) |
| `ADMIN_USER`, `ADMIN_PASSWORD_HASH` | Admin login |
| `STAFF_USER`, `STAFF_PASSWORD_HASH` | Limited staff login |
| `XUI_URL` | Reseller panel base URL (set in `.env`; no default in docs) |
| `XUI_MEMBER_ID` | Reseller member id used by some XUI calls |
| `XUI_PHPSESSID` | Optional bootstrap cookie (normally overwritten after Sign in) |
| `XUI_ENABLED` | Default sync-on flag before first save in the UI |
| `XUI_USERNAME`, `XUI_PASSWORD` | Reseller panel login for automatic PHPSESSID fetch / refresh |
| `WEBPLAYER_URL` | Public webplayer base URL (set in `.env`) |
| `TEST_SERVICE_USER`, `TEST_SERVICE_PASSWORD` | Default Test Service credentials |
| `TEST_SERVICE_LANDING_URL` | Post-login page (Live Sports category by default) |
| `STALE_XUI_MONTHS` | Months past XUI expiry before Expired XUI lists a line (default `3`) |
| `STALE_DELETE_NOTICE_DAYS` | Days after warn email until suggested delete date (default `14`) |
| `TELEGRAM_ENABLED` | Enable Telegram drawer/API (`true`/`false`, default `false`) |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_CHAT_ID` | Telegram monitor (only used when enabled; prefer UI / DB settings; never commit) |

## Local Podman deploy

```bash
./deploy.sh
# App: http://localhost:5050
```

Rebuild / restart only the web container after code changes:

```bash
podman build -t subscriber-manager .
podman rm -f subscriber-web
podman run -d \
  --name subscriber-web \
  --pod subscriber-pod \
  --env-file .env \
  -v "$(pwd)/.env:/app/.env:Z" \
  subscriber-manager
```

## Docker deploy

For environments where Docker is preferred over Podman, use the docker-deploy.sh script:

```bash
./docker-deploy.sh
# App: http://localhost:5050
```

## Test Service

1. Click **Test Service** in the dashboard (staff or admin).
2. Confirm or override username; leave password blank to use `TEST_SERVICE_PASSWORD`.
3. **Open Webplayer** launches a 16:9 popup, signs in with a **top-level** POST to
   `login.php` (iframe login breaks under third-party cookie blocking), then the
   opener navigates the popup to `TEST_SERVICE_LANDING_URL` (default Live Sports).

## XUI Sync

**Automatic (preferred)**

1. Put your reseller credentials in `.env`:
   ```bash
   XUI_URL=https://your-xui-panel.example/path
   XUI_USERNAME=your_reseller_user
   XUI_PASSWORD=your_reseller_password
   ```
2. Rebuild/restart `subscriber-web` so the container picks up `.env` changes.
3. Open **XUI → XUI Sync / Session** → **Sign in & Save Session**.
   - Type username/password in the modal (or leave blank to reuse saved values).
   - Keep **Remember username/password in `.env`** checked to write `XUI_USERNAME` /
     `XUI_PASSWORD` into `.env` and app settings for automatic refresh next time.
   - On OpenShift/CRC (no writable `.env`), credentials are still stored in app settings.
4. The app POSTs to the panel login form (including the `login` submit field),
   stores the new `PHPSESSID`, and verifies the dashboard.
5. Later, if the saved cookie expires and env credentials are set, XUI API calls
   (`credits`, Expired XUI, extend, Find Next Slot, system status, etc.) refresh
   the session automatically and write the new cookie into settings.

You do **not** need to log out of Chrome first. A browser session and the app
session can both be active.

**Manual fallback**

1. Log into the XUI panel in Chrome and copy the `PHPSESSID` cookie.
2. **XUI → XUI Sync / Session** → Advanced → paste → **Save & Verify Cookie**.

With sync enabled, +1M / +3M / +1Y and bulk extend can deduct reseller credits
after live expiration checks (including the rolling 14-day renewal window).

The admin status strip uses compact **indicator lights** with short labels
(**XUI OK**, **Expiry OK**, **Webplayer OK** — or Warn/Down). Timing and detail
stay in the hover tooltip. **Expiry** is green when nothing is due within 7 days;
amber/rose shows `3d/7d` counts and also raises a dismissible warning banner with
**Open Expiring (7d)**. Click **Expiry** to open that modal.

## Bulk XUI Password Reset

Admin-only global credential reset for panel lines (does **not** spend credits):

1. **XUI → Bulk Password Reset** (requires an active XUI session).
2. Enter / confirm the new shared password.
3. Choose **Selected lines** (checkbox list) or **All non-trial lines**.
4. Type **RESET**, confirm the browser prompt, then run.

Trials and disabled/banned lines are skipped for “all”. Failures are reported per username in the result dialog and Activity Log.

## Notify Expiring / Reminded chip

Opening a payment-reminder compose (Notify Expiring single/bulk, or row **Email**
when the subject contains “renewal”/“reminder”) records the subscriber in
`app_settings.renewal_reminders`. An amber **Reminded** chip appears on the
subscriber table and Notify Expiring modal for **30 days**, while the account is
still expiring/expired. Extending the account (or otherwise making it active /
up to date) clears the flag.

## Expired XUI

Admin cleanup for XUI lines that have been expired for a long time. Requires an
active XUI session (Sign in under **XUI Sync** first).

**Scan**

1. Open **XUI → Expired XUI**.
2. Choose a threshold (`STALE_XUI_MONTHS`, default 3) and click **Scan XUI**.
3. Review each line, linked local subscribers, and any prior warning notice.
   Every row is selectable (including accounts with no local email).

**Warn (optional)**

4. **Email** opens Gmail when a local subscriber has a valid email.
5. **Enter email** (or bulk **Email Selected Users** when an address is missing)
   prompts for a **one-time email** used only for that warning — it is not saved
   to the subscriber record.
6. After compose opens, the account is marked notified and the suggested delete
   date (`STALE_DELETE_NOTICE_DAYS`, default 14) is stored in settings.

**Disable / delete**

7. Per-row or bulk **Disable Selected** / **Delete Selected**:
   - **Disable** — soft block via `api?action=line&sub=disable&user_id=…`. The
     line stays in XUI but cannot log in.
   - **Delete** — permanent remove via `api?action=line&sub=delete&user_id=…`.
     Cannot be undone. Successful deletes also clear that username from the
     local notice map.
8. Browser confirmations are required; results (success/fail per username) are
   shown after the run and written to the Activity Log.

Local subscriber rows are **not** deleted when an XUI line is disabled or removed.

## Backup / Restore

- **System → Backup DB** downloads a `.sql` dump of the subscribers table.
- **System → Restore DB** uploads a previous dump and replaces the table (admin only; destructive).
  The browser submits restore via `fetch()` **POST** so OpenShift/CRC edge
  `http→https` redirects cannot turn the upload into a GET (which previously
  produced **405 Method Not Allowed**). Always use the **https://** app URL on a
  TLS Route. If the UI jumps back to the login screen after Submit, sign in again
  over https and retry (a mid-upload auth redirect is followed by the restore
  `fetch` and looks like a logout).

## Revenue & Credits

Admin-only financial tracking accessible from **System → Revenue & Credits** or the live summary pill in the status strip:

- **Monthly Summary** — side-by-side Revenue vs. Credit Spend bars, credits used, net profit, margin %, all-time totals, and an **Est. Monthly Run-Rate** calculated from active non-trial subscribers and unique active XUI lines. Click any month row to filter its transactions.
- **Transactions & Add Entry** — inspect auto-logged and manual entries, record one-off payments or credit purchases/spends (with subscriber auto-fill and plan rate calculation), or delete entries.
- **Rates & Settings** — configure currency (`CAD`/`USD`/`EUR`/`GBP`), cost per XUI credit, default `+1M` / `+3M` / `+1Y` prices for single vs. multi-connection accounts, and the **auto-log revenue** toggle.
- **Hybrid auto-logging**:
  - Quick extend (`+1M` / `+3M` / `+1Y`) logs revenue using default rates when auto-log is enabled.
  - **Bulk Extend** logs one `credit_spend` entry per extended XUI line (when XUI sync is on) and one `revenue` entry per selected paying subscriber (including shared accounts; uncheck **Log revenue** in the modal for free/comp extensions).
  - **Expiring (7d)** XUI extensions log `credit_spend` per extended line.

## Fresh database schema

`init.sql` is tracked in git (other `*.sql` dumps stay gitignored). On first
MySQL volume init, `deploy.sh` mounts it into `/docker-entrypoint-initdb.d/` and
creates empty:

- `subscribers`
- `app_settings`
- `event_logs`
- `telegram_messages`
- `finance_ledger` (also auto-created on first use if upgrading an existing DB)

Import a Backup DB dump (or copy from another environment) after deploy if you
need existing subscriber rows / saved XUI session settings.

## OpenShift / CRC

Production-style deploy uses **OpenShift GitOps (Argo CD)** plus an in-cluster
Git-source BuildConfig. Manifests live in the sibling repo
`../subscriber-manager-ocp`.

```bash
cd ../subscriber-manager-ocp
./sync-from-podman.sh ../subscriber-manager
git add -A && git commit && git push   # triggers BuildConfig → ImageStream roll
# Bootstrap / secrets / registry: see that repo's README
```

`sync-from-podman.sh` copies `app.py`, `xui_client.py`, `requirements.txt`,
`init.sql`, and `templates/`, ensures unauthenticated `/healthz` (and the login
exemption), and refreshes the MariaDB ConfigMap `init.sql`.

- **Full OpenShift (GitOps):** Argo Application syncs `manifests/`; BuildConfig
  builds from the OCP GitHub `main` branch into the internal ImageStream
  (registry must be Managed; SNO + LVMS needs a RWO PVC).
- **CRC MicroShift** (no BuildConfig APIs): build/load the image locally into the
  CRC VM and apply manifests without `buildconfig.yaml` — see the OCP README.

The first sno-lab-1 GitOps bring-up needed several cluster/repo fixes (Argo RBAC,
enable internal registry with RWO PVC, ImageStream digest ignoreDifferences,
DNS). Those are documented under **“First deploy on sno-lab-1 — what failed, what
fixed it”** in the OCP README.

## Regression tests

Flask route/API regression suite (mocked DB + mocked XUI — no live MySQL/XUI required):

```bash
./scripts/run-tests.sh
# or: pip install -r requirements-dev.txt && pytest
```

Known gap: `tests/test_finance.py::test_staff_blocked_from_finance_endpoints_and_ui`
asserts the finance pill markup is absent for staff; staff finance **API** calls
are correctly 403, but the pill JS id still appears in the shared dashboard HTML.

Coverage in `tests/`:

- Auth / staff vs admin gates (backup, Expired XUI scan/disable/delete, system status)
- Dropdown nav visibility by role
- Test Service bridge (top-level login, no iframe auth)
- Expired XUI scan + mark-notified + disable/delete (fake `XUIClient`)
- Renewal reminder mark-sent + 30-day Reminded chip
- XUI expiring 3d/7d banner counts (fake `XUIClient`)
- Bulk XUI password reset (admin gate + selected/all scopes)
- XUI automated login / PHPSESSID refresh (HTTP mocked)
- Revenue & Credits ledger, monthly summary, rates, and extension auto-logging
- Date/email helpers

UI popups that need a real browser (Gmail compose, live webplayer cookie login) stay manual.

## Development notes

- Dashboard UI is split under `templates/partials/` so local models/editors can load smaller files; `index.html` only includes them.
- Login sessions last up to 7 days when “remember me” is checked.
- Activity log retains roughly one year of events.
- Telegram is **off by default** (`TELEGRAM_ENABLED=false`). When enabled, it needs a one-time Telethon session under `tg_session/` (gitignored) and API id/hash via admin UI or env — no secrets are hardcoded in the repo.
- UI is a single-page dashboard (`templates/index.html`) with grouped dropdown nav and
  role-gated controls enforced in the template and on the server (`ADMIN_ONLY_ENDPOINTS`).
- Unauthenticated `GET /livez` is process liveness (no DB). `GET /healthz` probes the DB
  for readiness. OpenShift uses `/livez` for liveness and `/healthz` for readiness.
- Set a stable `SECRET_KEY` in `.env` / the OCP Secret (required for correct sessions under
  gunicorn). `SESSION_COOKIE_SECURE=true` on TLS frontends (set in the OCP Deployment).
- Changing `.env` requires recreating `subscriber-web` with `--env-file .env` (see rebuild commands above).
- Empty `XUI_USERNAME` / `XUI_PASSWORD` still allows one-shot Sign in from the XUI Sync
  modal; automatic cookie refresh needs those env values (or a valid saved `PHPSESSID`).
- Prefer `./scripts/run-tests.sh` (or `pytest`) after auth, XUI, Test Service, or nav changes.
