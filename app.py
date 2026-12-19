from flask import Response
"""
IPTV Subscriber Manager — Flask Web Application.

Manages local customer billing records in MariaDB/MySQL, generates Gmail renewal
and announcement links for 613koditv@gmail.com, and synchronizes credit-checked
line extensions with the XUI One reseller panel.
"""

import hmac
from werkzeug.security import check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
import json
import os
from pathlib import Path
import re
import calendar
from datetime import datetime, date, timedelta, timezone
from flask import jsonify, Flask, render_template, request, redirect, url_for, flash, session
import mysql.connector
from dotenv import load_dotenv
from xui_client import XUIClient, XUIClientError

load_dotenv()

app = Flask(__name__)
# Stable key required for multi-process gunicorn; Secret/env must set SECRET_KEY in prod.
_secret_key = (os.getenv("SECRET_KEY") or "").strip()
app.secret_key = _secret_key if _secret_key else os.urandom(24)
# Trust OpenShift router / Cloudflare Tunnel forwarded headers (one hop).
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

TABLE = os.getenv("TABLE_NAME", "subscribers")

REMINDER_SUBJECT = "Subscription Renewal Reminder - Ottawa IPTV"
REMINDER_BODY = """Hello,
If you would like to continue your current subscription could you please send your payment along per your usual method.

Additionally, you now have the option of setting up a pre-authorized payment. You can use the link below to setup a monthly recurring payment for your account.

https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-2MM46206S1144363TMUE273Q

If you choose to setup pre-authorized payments, your account will be credited with a free month.

If you have any questions please let me know.

Cheers
Ottawa IPTV"""


def _env_bool(name, default=False):
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_env_bool("SESSION_COOKIE_SECURE", False),
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD_HASH = os.getenv("ADMIN_PASSWORD_HASH", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
STAFF_USER = os.getenv("STAFF_USER", "").strip()
STAFF_PASSWORD_HASH = os.getenv("STAFF_PASSWORD_HASH", "")
STAFF_PASSWORD = os.getenv("STAFF_PASSWORD", "")

ROLE_ADMIN = "admin"
ROLE_STAFF = "staff"

# Role model:
#   Staff  — customer records & outreach: view/search, add/edit, Find Next Slot,
#            UserID Map, Notify Expiring, Welcome/Email, Telegram messages (read).
#   Admin  — everything staff can do, plus XUI credits/sync/extend, announcements,
#            delete, backup, activity log, system status, onboarding defaults,
#            and Telegram credential settings.
ADMIN_ONLY_ENDPOINTS = {
    "update_xui_session",
    "extend_subscriber",
    "bulk_extend_subscribers",
    "save_onboarding_settings",
    "delete_subscriber",
    "xui_credits",
    "xui_expiring_week",
    "xui_stale_accounts",
    "xui_stale_mark_notified",
    "xui_stale_line_action",
    "xui_extend_week",
    "xui_bulk_password",
    "xui_bulk_password_lines",
    "backup_database",
    "restore_database",
    "get_events",
    "clear_events",
    "system_status",
    "telegram_settings",
    "finance_summary",
    "finance_add_entry",
    "finance_delete_entry",
    "finance_save_settings",
    "app_about",
}


def _password_matches(password, password_hash, plain_password):
    if password_hash:
        return check_password_hash(password_hash, password or "")
    if plain_password:
        return hmac.compare_digest(password or "", plain_password)
    return False


def verify_login_credentials(username, password):
    """Return role string on success, or None on failure."""
    user = (username or "").strip()
    if ADMIN_USER and hmac.compare_digest(user, ADMIN_USER):
        if _password_matches(password, ADMIN_PASSWORD_HASH, ADMIN_PASSWORD):
            return ROLE_ADMIN
        return None
    if STAFF_USER and hmac.compare_digest(user, STAFF_USER):
        if _password_matches(password, STAFF_PASSWORD_HASH, STAFF_PASSWORD):
            return ROLE_STAFF
        return None
    return None


def is_authenticated():
    return (
        session.get("authenticated") is True
        and session.get("role") in (ROLE_ADMIN, ROLE_STAFF)
        and bool(session.get("user"))
    )


def is_admin():
    return is_authenticated() and session.get("role") == ROLE_ADMIN



def telegram_feature_enabled():
    """Telegram drawer/API — off by default until explicitly re-enabled."""
    return os.getenv("TELEGRAM_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


def admin_auth_configured():
    return bool(ADMIN_PASSWORD_HASH or ADMIN_PASSWORD)


@app.context_processor
def inject_auth_context():
    return {
        "is_admin": is_admin(),
        "is_staff": is_authenticated() and session.get("role") == ROLE_STAFF,
        "current_user": session.get("user", ""),
        "user_role": session.get("role", ""),
        "telegram_enabled": telegram_feature_enabled(),
    }


def forbid_staff_response():
    wants_json = (
        request.path.startswith("/xui/")
        or request.path.startswith("/telegram/")
        or request.path.startswith("/finance")
        or request.path.startswith("/events")
        or request.path.startswith("/system-status")
        or request.path.startswith("/backup-db")
        or request.path.startswith("/restore-db")
        or request.path.startswith("/about")
        or request.accept_mimetypes.best == "application/json"
    )
    if wants_json:
        return jsonify({"error": "Forbidden — admin access required."}), 403
    flash("You do not have permission for that action.", "warning")
    return redirect(url_for("index"))


@app.before_request
def require_login():
    if request.endpoint in ("login", "static", "healthz", "livez"):
        return None
    if not admin_auth_configured():
        if request.endpoint != "login":
            flash("ADMIN_PASSWORD_HASH is not configured in environment.", "warning")
            return redirect(url_for("login"))
    if not is_authenticated():
        next_target = request.full_path if request.query_string else request.path
        return redirect(url_for("login", next=next_target))
    if request.endpoint in ADMIN_ONLY_ENDPOINTS and not is_admin():
        return forbid_staff_response()


@app.route("/login", methods=["GET", "POST"])
def login():
    if is_authenticated():
        return redirect(url_for("index"))
    next_url = request.args.get("next") or request.form.get("next") or url_for("index")
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = url_for("index")

    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        role = verify_login_credentials(username, password)
        if role:
            session.clear()
            session["authenticated"] = True
            session["user"] = username.strip()
            session["role"] = role
            log_event(
                "System / Auth",
                "Login",
                f"User '{session.get('user', '')}' signed in (role: {role})",
                actor=session.get("user", ""),
            )
            session.permanent = request.form.get("remember_me") == "on"
            return redirect(next_url)
        flash("Invalid username or password.", "error")

    return render_template("login.html", next_url=next_url)


@app.route("/logout", methods=["POST", "GET"])
def logout():
    session.clear()
    flash("You have been signed out.", "success")
    return redirect(url_for("login"))


@app.route("/test-service", methods=["GET", "POST"])
def test_service():
    """
    Open a small popup that auto-POSTs credentials to the webplayer login form,
    then navigates to a configured live category/channel landing URL.
    Available to both admin and staff.

    Optional POST/form fields:
      - username: override TEST_SERVICE_USER
      - password: override TEST_SERVICE_PASSWORD (blank keeps env default)
      - landing: optional landing URL override (same host only)
    """
    player_base = os.getenv("WEBPLAYER_URL", "https://iptvottawa.ca/webplayer").rstrip("/")
    default_user = os.getenv("TEST_SERVICE_USER", "").strip()
    default_password = os.getenv("TEST_SERVICE_PASSWORD", "")
    payload = request.form if request.method == "POST" else request.args

    username = (payload.get("username") or default_user).strip()
    password = payload.get("password")
    if password is None or str(password) == "":
        password = default_password
    else:
        password = str(password)

    default_landing = f"{player_base}/live?sort=number&category=88&filter=all"
    landing_url = (
        payload.get("landing")
        or request.args.get("landing")
        or os.getenv("TEST_SERVICE_LANDING_URL")
        or default_landing
    ).strip()

    if not default_user or not default_password:
        return (
            "<!DOCTYPE html><html><body style='font-family:sans-serif;padding:2rem'>"
            "<h3>Test Service not configured</h3>"
            "<p>Set <code>TEST_SERVICE_USER</code> and <code>TEST_SERVICE_PASSWORD</code> in the environment.</p>"
            "</body></html>"
        ), 500
    if not username or not password:
        return (
            "<!DOCTYPE html><html><body style='font-family:sans-serif;padding:2rem'>"
            "<h3>Missing credentials</h3>"
            "<p>Provide a username and password, or configure the Test Service defaults.</p>"
            "</body></html>"
        ), 400

    # Only allow landing URLs on the configured webplayer host
    try:
        from urllib.parse import urlparse
        player_host = urlparse(player_base).netloc or player_base
        landing_host = urlparse(landing_url).netloc
        if landing_host and landing_host != urlparse(player_base).netloc:
            landing_url = default_landing
    except Exception:
        player_host = player_base
        landing_url = default_landing

    login_url = f"{player_base}/login.php"

    log_event(
        "System / Health",
        "Opened Test Service",
        f"Webplayer login test as '{username}' → {landing_url}",
    )
    return render_template(
        "test_service.html",
        login_url=login_url,
        username=username,
        password=password,
        player_host=player_host,
        landing_url=landing_url,
    )


def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST"),
        port=int(os.getenv("DB_PORT", 3306)),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME")
    )

def ensure_settings_table(conn):
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            setting_key VARCHAR(64) PRIMARY KEY,
            setting_value TEXT
        )
    """)
    conn.commit()
    cursor.close()

def get_setting(conn, key, default=""):
    ensure_settings_table(conn)
    cursor = conn.cursor()
    cursor.execute("SELECT setting_value FROM app_settings WHERE setting_key=%s", (key,))
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row and row[0] is not None else default

def set_setting(conn, key, value):
    ensure_settings_table(conn)
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO app_settings (setting_key, setting_value)
        VALUES (%s, %s)
        ON DUPLICATE KEY UPDATE setting_value=VALUES(setting_value)
    """, (key, value))
    conn.commit()
    cursor.close()

DEFAULT_SETUP_INSTRUCTIONS = """Setup Instructions:
- Firestick / Android TV:
  * TiviMate 5.3.x - Downloader Code: 7499486
  * Sparkle - Downloader Code: 6610178
  * Hive Smarters - https://aftv.news/174608 (Downloader Code: 174608)
- Apple TV / iOS: Download UHF or Smarters Player Lite from the App Store and log in with Xtream Codes API.
- Windows / Mac: Use IPTV Smarters or VLC with your Xtream Codes login details."""

DEFAULT_PAYPAL_LINKS = {
    "monthly_1": "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-2MM46206S1144363TMUE273Q",
    "monthly_multi": "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-2MM46206S1144363TMUE273Q",
    "annual_1": "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-8MR10545P02386918MVGPVTI",
    "annual_multi": "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-80B51581U2591334NMVGPWNI",
}

def get_onboarding_config(conn):
    return {
        "portal_url": get_setting(conn, "onboarding_portal_url", ""),
        "default_password": get_setting(conn, "onboarding_default_password", ""),
        "setup_instructions": get_setting(conn, "onboarding_setup_instructions", DEFAULT_SETUP_INSTRUCTIONS),
        "paypal_monthly_1": get_setting(conn, "paypal_monthly_1", DEFAULT_PAYPAL_LINKS["monthly_1"]),
        "paypal_monthly_multi": get_setting(conn, "paypal_monthly_multi", DEFAULT_PAYPAL_LINKS["monthly_multi"]),
        "paypal_annual_1": get_setting(conn, "paypal_annual_1", DEFAULT_PAYPAL_LINKS["annual_1"]),
        "paypal_annual_multi": get_setting(conn, "paypal_annual_multi", DEFAULT_PAYPAL_LINKS["annual_multi"]),
    }


def load_onboarding_config_safe():
    conn = None
    try:
        conn = get_db_connection()
        return get_onboarding_config(conn)
    except Exception:
        return {
            "portal_url": "",
            "default_password": "Canada123",
            "setup_instructions": DEFAULT_SETUP_INSTRUCTIONS,
            "paypal_monthly_1": DEFAULT_PAYPAL_LINKS["monthly_1"],
            "paypal_monthly_multi": DEFAULT_PAYPAL_LINKS["monthly_multi"],
            "paypal_annual_1": DEFAULT_PAYPAL_LINKS["annual_1"],
            "paypal_annual_multi": DEFAULT_PAYPAL_LINKS["annual_multi"],
        }
    finally:
        if conn:
            conn.close()


def ensure_event_logs_table(conn):
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS event_logs (
            id INT AUTO_INCREMENT PRIMARY KEY,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            category VARCHAR(32) NOT NULL,
            action VARCHAR(64) NOT NULL,
            actor VARCHAR(64) DEFAULT '',
            ip_addr VARCHAR(64) DEFAULT '',
            details TEXT
        )
    """)
    conn.commit()
    cursor.close()

def log_event(category, action, details="", conn=None, actor=None):
    own_conn = False
    try:
        if conn is None:
            conn = get_db_connection()
            own_conn = True
        ensure_event_logs_table(conn)
        who = actor if actor is not None else session.get("user", "system")
        ip_addr = ""
        try:
            ip_addr = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr or "")[:64]
        except RuntimeError:
            pass
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO event_logs (category, action, actor, ip_addr, details) VALUES (%s, %s, %s, %s, %s)",
            (category[:32], action[:64], str(who)[:64], ip_addr, str(details or ""))
        )
        # Retain events for 1 year (365 days)
        cursor.execute("DELETE FROM event_logs WHERE created_at < NOW() - INTERVAL 365 DAY")
        conn.commit()
        cursor.close()
    except Exception:
        pass
    finally:
        if own_conn and conn:
            try:
                conn.close()
            except Exception:
                pass


FINANCE_DEFAULTS = {
    "currency": "CAD",
    "credit_cost": 2.00,
    "price_1m_1": 15.00,
    "price_1m_multi": 20.00,
    "price_3m_1": 40.00,
    "price_3m_multi": 55.00,
    "price_12m_1": 120.00,
    "price_12m_multi": 160.00,
    "auto_log_revenue": True,
}


def _parse_money(val, default=0.0):
    try:
        parsed = float(str(val).strip())
        if parsed < 0:
            return round(float(default), 2)
        return round(parsed, 2)
    except (TypeError, ValueError):
        return round(float(default), 2)


def ensure_finance_ledger_table(conn):
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS finance_ledger (
            id INT NOT NULL AUTO_INCREMENT,
            entry_date DATE NOT NULL,
            entry_type VARCHAR(24) NOT NULL,
            subscriber_id INT DEFAULT NULL,
            userid VARCHAR(64) DEFAULT '',
            customer_name VARCHAR(120) DEFAULT '',
            months INT NOT NULL DEFAULT 1,
            connections INT NOT NULL DEFAULT 1,
            credits_used DECIMAL(10,2) NOT NULL DEFAULT 0.00,
            amount DECIMAL(10,2) NOT NULL DEFAULT 0.00,
            method VARCHAR(32) DEFAULT '',
            source VARCHAR(32) DEFAULT 'manual',
            notes VARCHAR(255) DEFAULT '',
            actor VARCHAR(64) DEFAULT '',
            created_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (id),
            KEY idx_finance_entry_date (entry_date),
            KEY idx_finance_type_date (entry_type, entry_date)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    conn.commit()
    cursor.close()


def get_finance_config(conn):
    currency = (get_setting(conn, "finance_currency", FINANCE_DEFAULTS["currency"]) or "CAD").strip().upper()[:8]
    auto_raw = (get_setting(conn, "finance_auto_log_revenue", "true" if FINANCE_DEFAULTS["auto_log_revenue"] else "false") or "true").strip().lower()
    return {
        "currency": currency if currency in ("CAD", "USD", "EUR", "GBP") else "CAD",
        "credit_cost": _parse_money(get_setting(conn, "finance_credit_cost", ""), FINANCE_DEFAULTS["credit_cost"]),
        "price_1m_1": _parse_money(get_setting(conn, "finance_price_1m_1", ""), FINANCE_DEFAULTS["price_1m_1"]),
        "price_1m_multi": _parse_money(get_setting(conn, "finance_price_1m_multi", ""), FINANCE_DEFAULTS["price_1m_multi"]),
        "price_3m_1": _parse_money(get_setting(conn, "finance_price_3m_1", ""), FINANCE_DEFAULTS["price_3m_1"]),
        "price_3m_multi": _parse_money(get_setting(conn, "finance_price_3m_multi", ""), FINANCE_DEFAULTS["price_3m_multi"]),
        "price_12m_1": _parse_money(get_setting(conn, "finance_price_12m_1", ""), FINANCE_DEFAULTS["price_12m_1"]),
        "price_12m_multi": _parse_money(get_setting(conn, "finance_price_12m_multi", ""), FINANCE_DEFAULTS["price_12m_multi"]),
        "auto_log_revenue": auto_raw in ("1", "true", "yes", "on"),
    }


def default_price_for_plan(cfg, months, connections=1):
    try:
        m = int(months or 1)
    except (TypeError, ValueError):
        m = 1
    try:
        conns = int(connections or 1)
    except (TypeError, ValueError):
        conns = 1
    is_multi = conns >= 2
    if m == 1:
        return round(float(cfg["price_1m_multi"] if is_multi else cfg["price_1m_1"]), 2)
    if m == 3:
        return round(float(cfg["price_3m_multi"] if is_multi else cfg["price_3m_1"]), 2)
    if m == 12:
        return round(float(cfg["price_12m_multi"] if is_multi else cfg["price_12m_1"]), 2)
    base_1m = float(cfg["price_1m_multi"] if is_multi else cfg["price_1m_1"])
    return round(base_1m * max(m, 1), 2)


def record_finance_entry(
    conn,
    entry_type,
    amount,
    credits_used=0.0,
    entry_date=None,
    subscriber_id=None,
    userid="",
    customer_name="",
    months=1,
    connections=1,
    method="",
    source="manual",
    notes="",
    actor=None,
):
    ensure_finance_ledger_table(conn)
    if entry_date is None:
        entry_date_str = date.today().isoformat()
    elif isinstance(entry_date, (date, datetime)):
        entry_date_str = entry_date.strftime("%Y-%m-%d")
    else:
        entry_date_str = str(entry_date).strip()[:10] or date.today().isoformat()

    who = actor if actor is not None else session.get("user", "system")
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO finance_ledger
            (entry_date, entry_type, subscriber_id, userid, customer_name, months, connections, credits_used, amount, method, source, notes, actor)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            entry_date_str,
            str(entry_type)[:24],
            subscriber_id,
            str(userid or "")[:64],
            str(customer_name or "")[:120],
            int(months or 1),
            int(connections or 1),
            round(float(credits_used or 0.0), 2),
            round(float(amount or 0.0), 2),
            str(method or "")[:32],
            str(source or "manual")[:32],
            str(notes or "")[:255],
            str(who or "")[:64],
        ),
    )
    conn.commit()
    cursor.close()


def _shift_year_month(year, month, delta_months):
    idx = year * 12 + (month - 1) + delta_months
    return idx // 12, (idx % 12) + 1


def build_finance_summary(conn, months_back=6, filter_month="", filter_type="all"):
    ensure_finance_ledger_table(conn)
    cfg = get_finance_config(conn)

    cursor = conn.cursor(dictionary=True)
    cursor.execute(
        """
        SELECT id, entry_date, entry_type, subscriber_id, userid, customer_name,
               months, connections, credits_used, amount, method, source, notes, actor
        FROM finance_ledger
        ORDER BY entry_date DESC, id DESC
        """
    )
    rows = cursor.fetchall() or []

    # Build active subscriber estimated monthly run-rate
    cursor.execute(f"SELECT id, userid, expirydate, connections, notes FROM {TABLE}")
    sub_rows = cursor.fetchall() or []
    cursor.close()

    est_monthly_revenue = 0.0
    active_non_trial_count = 0
    active_userids = set()
    blank_userid_active = 0
    for s in sub_rows:
        if is_trial_subscriber(s):
            continue
        status, _ = parse_expiry_info(s.get("expirydate", ""))
        if status not in ("active", "expiring_month"):
            continue
        active_non_trial_count += 1
        conns = int(s.get("connections") or 1)
        est_monthly_revenue += default_price_for_plan(cfg, 1, conns)
        uid_k = (s.get("userid") or "").strip().lower()
        if uid_k:
            active_userids.add(uid_k)
        else:
            blank_userid_active += 1

    est_monthly_credits = len(active_userids) + blank_userid_active
    est_monthly_credit_cost = round(est_monthly_credits * cfg["credit_cost"], 2)
    est_monthly_revenue = round(est_monthly_revenue, 2)
    est_monthly_net = round(est_monthly_revenue - est_monthly_credit_cost, 2)

    today = date.today()
    month_buckets = {}
    for offset in range(max(months_back, 1)):
        y, m = _shift_year_month(today.year, today.month, -offset)
        ym = f"{y:04d}-{m:02d}"
        month_buckets[ym] = {
            "month": ym,
            "label": date(y, m, 1).strftime("%b %Y"),
            "revenue": 0.0,
            "credit_cost": 0.0,
            "credits_used": 0.0,
            "net": 0.0,
            "margin_pct": 0.0,
            "revenue_count": 0,
            "spend_count": 0,
        }

    all_time = {
        "revenue": 0.0,
        "credit_cost": 0.0,
        "credits_used": 0.0,
        "net": 0.0,
        "revenue_count": 0,
        "spend_count": 0,
    }

    normalized_entries = []
    for r in rows:
        raw_d = r.get("entry_date")
        if isinstance(raw_d, (date, datetime)):
            d_str = raw_d.strftime("%Y-%m-%d")
        else:
            d_str = str(raw_d or "")[:10]
        ym = d_str[:7] if len(d_str) >= 7 else today.strftime("%Y-%m")
        if ym not in month_buckets and re.match(r"^\d{4}-\d{2}$", ym):
            y_i, m_i = int(ym[:4]), int(ym[5:7])
            month_buckets[ym] = {
                "month": ym,
                "label": date(y_i, m_i, 1).strftime("%b %Y"),
                "revenue": 0.0,
                "credit_cost": 0.0,
                "credits_used": 0.0,
                "net": 0.0,
                "margin_pct": 0.0,
                "revenue_count": 0,
                "spend_count": 0,
            }

        etype = r.get("entry_type") or ""
        amt = round(float(r.get("amount") or 0.0), 2)
        cr = round(float(r.get("credits_used") or 0.0), 2)

        if etype == "revenue":
            if ym in month_buckets:
                month_buckets[ym]["revenue"] += amt
                month_buckets[ym]["revenue_count"] += 1
            all_time["revenue"] += amt
            all_time["revenue_count"] += 1
        elif etype == "credit_spend":
            if ym in month_buckets:
                month_buckets[ym]["credit_cost"] += amt
                month_buckets[ym]["credits_used"] += cr
                month_buckets[ym]["spend_count"] += 1
            all_time["credit_cost"] += amt
            all_time["credits_used"] += cr
            all_time["spend_count"] += 1

        if filter_month and ym != filter_month:
            continue
        if filter_type in ("revenue", "credit_spend") and etype != filter_type:
            continue

        normalized_entries.append({
            "id": r.get("id"),
            "entry_date": d_str,
            "month": ym,
            "entry_type": etype,
            "subscriber_id": r.get("subscriber_id"),
            "userid": r.get("userid") or "",
            "customer_name": r.get("customer_name") or "",
            "months": int(r.get("months") or 1),
            "connections": int(r.get("connections") or 1),
            "credits_used": cr,
            "amount": amt,
            "method": r.get("method") or "",
            "source": r.get("source") or "manual",
            "notes": r.get("notes") or "",
            "actor": r.get("actor") or "",
        })

    monthly_list = []
    for ym in sorted(month_buckets.keys(), reverse=True):
        b = month_buckets[ym]
        rev = round(b["revenue"], 2)
        cost = round(b["credit_cost"], 2)
        net = round(rev - cost, 2)
        margin = round((net / rev) * 100.0, 1) if rev > 0 else 0.0
        b["revenue"] = rev
        b["credit_cost"] = cost
        b["credits_used"] = round(b["credits_used"], 2)
        b["net"] = net
        b["margin_pct"] = margin
        monthly_list.append(b)

    all_time["revenue"] = round(all_time["revenue"], 2)
    all_time["credit_cost"] = round(all_time["credit_cost"], 2)
    all_time["credits_used"] = round(all_time["credits_used"], 2)
    all_time["net"] = round(all_time["revenue"] - all_time["credit_cost"], 2)
    all_time["margin_pct"] = round((all_time["net"] / all_time["revenue"]) * 100.0, 1) if all_time["revenue"] > 0 else 0.0

    current_ym = today.strftime("%Y-%m")
    current_month = next((m for m in monthly_list if m["month"] == current_ym), monthly_list[0])

    return {
        "config": cfg,
        "current_month": current_month,
        "all_time": all_time,
        "monthly": monthly_list[:12],
        "recent_entries": normalized_entries[:100],
        "estimated_run_rate": {
            "active_subscribers": active_non_trial_count,
            "active_xui_lines": est_monthly_credits,
            "monthly_revenue": est_monthly_revenue,
            "monthly_credit_cost": est_monthly_credit_cost,
            "monthly_net": est_monthly_net,
        },
    }

def get_end_of_month(today):
    last_day = calendar.monthrange(today.year, today.month)[1]
    return date(today.year, today.month, last_day)

def parse_date_string(expiry_str):
    if not expiry_str:
        return None
    cleaned = " ".join(expiry_str.strip().split())
    if cleaned.lower() in ("na", "n/a", "-----", "0000-00-00", ""):
        return None
    for fmt in ("%b %d %Y", "%B %d %Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None

def add_months(source_date, months):
    month_idx = source_date.month - 1 + months
    year = source_date.year + month_idx // 12
    month = month_idx % 12 + 1
    day = min(source_date.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)

def format_db_date(dt):
    return f"{dt.strftime('%b').lower()} {dt.day} {dt.year}"

def parse_expiry_info(expiry_str):
    dt = parse_date_string(expiry_str)
    if not dt:
        return "other", None
    today = date.today()
    eom = get_end_of_month(today)
    next_month_first = eom + timedelta(days=1)
    if dt < today:
        return "expired", dt
    elif dt <= next_month_first:
        return "expiring_month", dt
    else:
        return "active", dt

def is_trial_subscriber(sub):
    haystack = " ".join([
        str(sub.get("userid") or ""),
        str(sub.get("notes") or ""),
        str(sub.get("firstname") or ""),
        str(sub.get("lastname") or ""),
    ]).lower()
    return "trial" in haystack

def is_valid_email(val):
    return bool(val and "@" in val and "." in val.split("@")[-1])

@app.route("/")
def index():
    search = request.args.get("search", "").strip()
    active_filter = request.args.get("filter", "all").strip()

    conn = get_db_connection()
    xui_phpsessid = get_setting(conn, "xui_phpsessid", os.getenv("XUI_PHPSESSID", ""))
    xui_enabled = get_setting(conn, "xui_enabled", os.getenv("XUI_ENABLED", "true")) == "true"
    xui_require_expired = get_setting(conn, "xui_require_expired", "false") == "true"
    xui_credits = get_setting(conn, "xui_cached_credits", "")
    xui_username, xui_password_saved = get_xui_credentials(conn)
    xui_password_configured = bool(xui_password_saved)

    cursor = conn.cursor(dictionary=True)
    if search:
        query = f"""
            SELECT * FROM {TABLE} 
            WHERE firstname LIKE %s OR lastname LIKE %s OR email LIKE %s OR userid LIKE %s OR notes LIKE %s 
            ORDER BY id DESC
        """
        wildcard = f"%{search}%"
        cursor.execute(query, (wildcard, wildcard, wildcard, wildcard, wildcard))
    else:
        cursor.execute(f"SELECT * FROM {TABLE} ORDER BY id DESC")
        
    all_subscribers = cursor.fetchall()
    cursor.close()

    finance_pill = None
    finance_config = None
    if is_admin():
        try:
            summary = build_finance_summary(conn, months_back=1)
            finance_pill = summary["current_month"]
            finance_config = summary["config"]
        except Exception:
            finance_pill = {
                "month": date.today().strftime("%Y-%m"),
                "label": date.today().strftime("%b %Y"),
                "revenue": 0.0,
                "credit_cost": 0.0,
                "credits_used": 0.0,
                "net": 0.0,
            }
            finance_config = dict(FINANCE_DEFAULTS)

    reminder_map_raw = _load_renewal_reminder_map(conn)
    reminder_map = _prune_renewal_reminder_map(reminder_map_raw)
    if len(reminder_map) != len(reminder_map_raw):
        _save_renewal_reminder_map(conn, reminder_map)

    counts = {
        "all": len(all_subscribers),
        "active": 0,
        "expiring_month": 0,
        "expired": 0,
        "other": 0,
    }

    filtered_subscribers = []
    expiring_month_list = []

    for sub in all_subscribers:
        status, parsed_dt = parse_expiry_info(sub.get("expirydate", ""))
        sub["expiry_status"] = status
        sub["parsed_date"] = parsed_dt
        sub["has_valid_email"] = is_valid_email(sub.get("email", ""))

        if status in ("active", "expiring_month"):
            counts["active"] += 1
        if status == "expiring_month":
            counts["expiring_month"] += 1
            expiring_month_list.append(sub)
        elif status == "expired":
            counts["expired"] += 1
        elif status == "other":
            counts["other"] += 1

        if active_filter == "all":
            filtered_subscribers.append(sub)
        elif active_filter == "active" and status in ("active", "expiring_month"):
            filtered_subscribers.append(sub)
        elif active_filter == status:
            filtered_subscribers.append(sub)

    # Active/up-to-date accounts should not keep a Reminder flag
    up_to_date_ids = [
        s["id"] for s in all_subscribers
        if s.get("expiry_status") == "active" and str(s["id"]) in reminder_map
    ]
    if up_to_date_ids:
        _clear_renewal_reminders(conn, up_to_date_ids)
        for sid in up_to_date_ids:
            reminder_map.pop(str(sid), None)

    _apply_renewal_reminder_flags(all_subscribers, reminder_map)
    conn.close()

    valid_bcc_emails = [s["email"].strip() for s in expiring_month_list if s["has_valid_email"]]

    uid_members = {}
    for s in all_subscribers:
        if is_trial_subscriber(s):
            continue
        uid_k = (s.get("userid") or "").strip().lower()
        if uid_k:
            uid_members.setdefault(uid_k, []).append(s)

    groups_map = {}
    for s in all_subscribers:
        if s.get("expiry_status") not in ("expiring_month", "expired") or is_trial_subscriber(s):
            continue
        uid_raw = (s.get("userid") or "").strip()
        uid_k = uid_raw.lower()
        group_key = uid_k if uid_k else f"__single_{s['id']}"

        if group_key not in groups_map:
            members = uid_members.get(uid_k, [s]) if uid_k else [s]
            members_sorted = sorted(
                members,
                key=lambda m: (
                    (m.get("lastname") or "").strip().lower() or "~",
                    (m.get("firstname") or "").strip().lower() or "~",
                    m["id"],
                ),
            )
            primary = members_sorted[0]
            groups_map[group_key] = {
                "group_key": group_key,
                "userid": uid_raw,
                "is_shared": len(members_sorted) > 1,
                "shared_count": len(members_sorted),
                "members": members_sorted,
                "primary": primary,
                "sort_key": (
                    (primary.get("lastname") or "").strip().lower() or "~",
                    (primary.get("firstname") or "").strip().lower() or "~",
                    primary["id"],
                ),
            }

    bulk_extend_candidates = sorted(groups_map.values(), key=lambda g: g["sort_key"])
    bulk_extend_total_people = sum(len(g["members"]) for g in bulk_extend_candidates)


    all_bcc_emails = sorted({
        (s.get("email") or "").strip()
        for s in all_subscribers
        if (s.get("email") or "").strip() and "@" in (s.get("email") or "")
    })
    active_bcc_emails = sorted({
        (s.get("email") or "").strip()
        for s in all_subscribers
        if s.get("expiry_status") in ("active", "expiring_month")
        and (s.get("email") or "").strip()
        and "@" in (s.get("email") or "")
    })
    return render_template(
        "index.html",
        all_bcc_emails=all_bcc_emails,
        active_bcc_emails=active_bcc_emails,
        subscribers=filtered_subscribers,
        onboarding_config=load_onboarding_config_safe(),
        test_service_user=os.getenv("TEST_SERVICE_USER", "").strip(),
        all_subscribers=all_subscribers,
        search=search,
        active_filter=active_filter,
        counts=counts,
        expiring_month_list=expiring_month_list,
        expiring_reminder_ids=[s["id"] for s in expiring_month_list if s.get("has_valid_email")],
        bulk_extend_candidates=bulk_extend_candidates,
        bulk_extend_total_people=bulk_extend_total_people,
        valid_bcc_emails=", ".join(valid_bcc_emails),
        reminder_subject=REMINDER_SUBJECT,
        reminder_body=REMINDER_BODY,
        current_month_label=date.today().strftime("%B %Y"),
        xui_phpsessid=xui_phpsessid,
        xui_enabled=xui_enabled,
        xui_require_expired=xui_require_expired,
        xui_credits=xui_credits,
        xui_username=xui_username,
        xui_password_configured=xui_password_configured,
        finance_pill=finance_pill,
        finance_config=finance_config,
    )


ENV_FILE_PATH = Path(os.getenv("ENV_FILE_PATH") or (Path(__file__).resolve().parent / ".env"))


def upsert_env_file(updates, env_path=None):
    """Update KEY=VALUE pairs in the local .env file. Returns True on success."""
    path = Path(env_path) if env_path else ENV_FILE_PATH
    if not updates:
        return False
    try:
        existing = path.read_text() if path.exists() else ""
    except OSError:
        return False

    def _render(key, value):
        text = "" if value is None else str(value)
        if any(ch in text for ch in [" ", "\t", "#", '"', "'", "\n"]):
            escaped = text.replace("\\", "\\\\").replace('"', '\\"')
            return f'{key}="{escaped}"'
        return f"{key}={text}"

    lines = existing.splitlines()
    seen = set()
    out = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            out.append(line)
            continue
        key, _, _ = line.partition("=")
        key = key.strip()
        if key in updates:
            out.append(_render(key, updates[key]))
            seen.add(key)
        else:
            out.append(line)
    for key, value in updates.items():
        if key not in seen:
            out.append(_render(key, value))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(out) + ("\n" if out else ""))
        return True
    except OSError:
        return False


def get_xui_credentials(conn=None):
    """XUI reseller username/password from env, falling back to app_settings."""
    username = (os.getenv("XUI_USERNAME") or "").strip()
    password = os.getenv("XUI_PASSWORD") or ""
    if conn is not None:
        if not username:
            username = (get_setting(conn, "xui_username", "") or "").strip()
        if not password:
            password = get_setting(conn, "xui_password", "") or ""
    return username, password


def save_xui_credentials(conn, username, password):
    """
    Persist XUI credentials for future automatic logins.
    Writes app_settings + process env, and updates .env when writable (local Podman).
    """
    username = (username or "").strip()
    password = "" if password is None else str(password)
    if not username or not password:
        return False

    set_setting(conn, "xui_username", username)
    set_setting(conn, "xui_password", password)
    os.environ["XUI_USERNAME"] = username
    os.environ["XUI_PASSWORD"] = password
    return upsert_env_file({"XUI_USERNAME": username, "XUI_PASSWORD": password})


def get_verified_xui_client(conn, phpsessid=None, allow_login_refresh=True):
    """
    Return an authenticated XUIClient.

    If the saved PHPSESSID is missing/expired and XUI_USERNAME + XUI_PASSWORD
    (or a one-shot override) are available, log in automatically, persist the
    new cookie, and return a fresh client.
    """
    if phpsessid is None:
        phpsessid = get_setting(conn, "xui_phpsessid", os.getenv("XUI_PHPSESSID", ""))

    last_error = None
    if phpsessid:
        try:
            client = XUIClient(phpsessid)
            client.verify_session()
            return client
        except XUIClientError as e:
            last_error = e
            if not allow_login_refresh:
                raise

    username, password = get_xui_credentials(conn)
    if not username or not password:
        if last_error:
            raise last_error
        raise XUIClientError(
            "No valid XUI session. Sign in under XUI Sync (optionally save "
            "credentials) or set XUI_USERNAME / XUI_PASSWORD in .env."
        )

    new_sid = XUIClient.login(username, password)
    set_setting(conn, "xui_phpsessid", new_sid)
    client = XUIClient(new_sid)
    client.verify_session()
    try:
        credits = client.get_credits()
        set_setting(conn, "xui_cached_credits", str(credits))
    except Exception:
        pass
    log_event(
        "Renewal / XUI",
        "Refreshed XUI Session",
        f"Automatic login as '{username}' obtained a fresh PHPSESSID",
        conn=conn,
    )
    return client


@app.route("/xui-session", methods=["POST"])
def update_xui_session():
    enabled = "true" if request.form.get("xui_enabled") == "on" else "false"
    require_expired = "true" if request.form.get("xui_require_expired") == "on" else "false"
    action_type = request.form.get("action_type", "save")

    conn = get_db_connection()
    try:
        set_setting(conn, "xui_enabled", enabled)
        set_setting(conn, "xui_require_expired", require_expired)

        if action_type == "login":
            saved_user, saved_pass = get_xui_credentials(conn)
            username = (request.form.get("xui_username") or saved_user or "").strip()
            password = request.form.get("xui_password")
            if password is None or str(password) == "":
                password = saved_pass or ""
            else:
                password = str(password)
            remember = request.form.get("remember_xui_credentials") == "on"
            try:
                phpsessid = XUIClient.login(username, password)
                set_setting(conn, "xui_phpsessid", phpsessid)
                client = XUIClient(phpsessid)
                client.verify_session()
                try:
                    credits = client.get_credits()
                    set_setting(conn, "xui_cached_credits", str(credits))
                except Exception:
                    credits = None
                cred_note = ""
                if remember and username and password:
                    wrote_env = save_xui_credentials(conn, username, password)
                    cred_note = (
                        " Credentials saved to .env for next time."
                        if wrote_env
                        else " Credentials saved for automatic refresh."
                    )
                flash(
                    "Signed into XUI and saved a fresh PHPSESSID"
                    + (f" · {credits} credits" if credits is not None else "")
                    + "."
                    + cred_note,
                    "success",
                )
                log_event(
                    "Renewal / XUI",
                    "Logged into XUI",
                    f"Obtained PHPSESSID via panel login as '{username}'"
                    + (" (credentials remembered)" if remember else ""),
                    conn=conn,
                )
            except Exception as e:
                flash(f"XUI login failed: {e}", "warning")
            return redirect(url_for("index"))

        phpsessid = request.form.get("phpsessid", "").strip()
        # Allow user to paste either raw cookie value or full 'PHPSESSID=xyz' string
        if "PHPSESSID=" in phpsessid:
            phpsessid = phpsessid.split("PHPSESSID=", 1)[1].split(";", 1)[0].strip()

        # Empty cookie + env credentials → fetch automatically
        saved_user, saved_pass = get_xui_credentials(conn)
        if not phpsessid and saved_user and saved_pass:
            try:
                phpsessid = XUIClient.login(saved_user, saved_pass)
            except Exception as e:
                flash(f"Could not auto-login to XUI: {e}", "warning")
                return redirect(url_for("index"))

        set_setting(conn, "xui_phpsessid", phpsessid)

        if action_type == "test" or enabled == "true":
            try:
                client = get_verified_xui_client(conn, phpsessid=phpsessid, allow_login_refresh=True)
                flash("XUI session saved and verified — connected to iptvottawa.ca!", "success")
            except Exception as e:
                flash(f"XUI Session Saved, but verification failed: {e}", "warning")
        else:
            flash("XUI sync disabled (local DB mode only).", "success")

        log_event("Renewal / XUI", "Updated XUI Session", "Updated XUI PHPSESSID / sync configuration", conn=conn)
        return redirect(url_for("index"))
    finally:
        conn.close()

@app.route("/extend/<int:sub_id>", methods=["POST"])
def extend_subscriber(sub_id):
    """Extend a single subscriber's local DB expiry date only (does not touch XUI or shared rows)."""
    months = int(request.form.get("months", 1))
    current_filter = request.form.get("filter", "all")
    current_search = request.form.get("search", "")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute(f"SELECT firstname, lastname, userid, expirydate, connections FROM {TABLE} WHERE id=%s", (sub_id,))
    sub = cursor.fetchone()

    if sub:
        existing_dt = parse_date_string(sub.get("expirydate", ""))
        base_date = existing_dt if existing_dt else date.today()
        new_dt = add_months(base_date, months)
        new_expiry_str = format_db_date(new_dt)

        cursor.execute(f"UPDATE {TABLE} SET expirydate=%s WHERE id=%s", (new_expiry_str, sub_id))
        label = "1 year" if months == 12 else f"{months} month{'s' if months > 1 else ''}"
        log_event(
            "Renewal / XUI",
            "Extended Subscriber (Local)",
            f"#{sub_id} {sub['firstname']} {sub['lastname']} (userid: {sub.get('userid') or 'none'}) +{label} ({format_db_date(base_date)} -> {new_expiry_str})",
            conn=conn,
        )
        conn.commit()

        cfg = get_finance_config(conn)
        rec_flag = (request.form.get("record_payment") or "").strip().lower()
        should_log_rev = (
            rec_flag in ("1", "true", "yes", "on")
            if rec_flag
            else cfg["auto_log_revenue"]
        )
        if should_log_rev:
            conns = int(sub.get("connections") or 1)
            pay_amt = _parse_money(
                request.form.get("payment_amount"),
                default_price_for_plan(cfg, months, conns),
            )
            pay_method = (request.form.get("payment_method") or "Quick Extend").strip()[:32]
            if pay_amt > 0:
                record_finance_entry(
                    conn,
                    entry_type="revenue",
                    amount=pay_amt,
                    subscriber_id=sub_id,
                    userid=(sub.get("userid") or "").strip(),
                    customer_name=f"{sub.get('firstname', '')} {sub.get('lastname', '')}".strip(),
                    months=months,
                    connections=conns,
                    method=pay_method,
                    source="quick_extend",
                    notes=f"+{label} ({new_expiry_str})",
                )

        _clear_renewal_reminders(conn, [sub_id])

        flash(
            f"Extended {sub['firstname']} {sub['lastname']} (#{sub_id}) locally by {label} "
            f"({format_db_date(base_date)} -> {new_expiry_str})",
            "success",
        )

    cursor.close()
    conn.close()
    return redirect(url_for("index", filter=current_filter, search=current_search))


@app.route("/bulk-extend", methods=["POST"])
def bulk_extend_subscribers():
    sub_ids = request.form.getlist("sub_ids")
    months = int(request.form.get("months", 1))
    current_filter = request.form.get("filter", "all")
    current_search = request.form.get("search", "")

    if not sub_ids:
        flash("No subscribers selected for bulk extension.", "warning")
        return redirect(url_for("index", filter=current_filter, search=current_search))

    conn = get_db_connection()
    xui_enabled = get_setting(conn, "xui_enabled", os.getenv("XUI_ENABLED", "true")) == "true"

    client = None
    if xui_enabled:
        try:
            client = get_verified_xui_client(conn)
        except Exception as e:
            conn.close()
            flash(f"Bulk Extend Aborted — XUI session check failed: {e}", "warning")
            return redirect(url_for("index", filter=current_filter, search=current_search))

    cursor = conn.cursor(dictionary=True)
    cfg = get_finance_config(conn)
    if request.form.get("record_payment_present") == "1":
        should_log_rev = (request.form.get("record_payment") or "").strip().lower() in ("1", "true", "yes", "on")
    else:
        should_log_rev = cfg["auto_log_revenue"]

    succeeded = []
    failed = []
    processed_userids = set()
    succeeded_userids = set()
    selected_paid_subs = []
    seen_sub_ids = set()
    clear_reminder_ids = []
    label = "1 year" if months == 12 else f"{months} month{'s' if months > 1 else ''}"

    for raw_id in sub_ids:
        try:
            sub_id = int(raw_id)
        except ValueError:
            continue
        if sub_id in seen_sub_ids:
            continue
        seen_sub_ids.add(sub_id)

        cursor.execute(f"SELECT id, firstname, lastname, userid, expirydate, connections, notes FROM {TABLE} WHERE id=%s", (sub_id,))
        sub = cursor.fetchone()
        if not sub:
            continue

        if is_trial_subscriber(sub):
            failed.append(f"{sub['userid'] or sub_id} (skipped trial account)")
            continue

        uid_clean = (sub.get("userid") or "").strip()
        uid_key = uid_clean.lower()

        # Hard guard: never extend the same userid more than once per batch
        if uid_key and uid_key in processed_userids:
            selected_paid_subs.append((sub, uid_key, sub_id))
            continue
        if uid_key:
            processed_userids.add(uid_key)

        existing_dt = parse_date_string(sub.get("expirydate", ""))
        base_date = existing_dt if existing_dt else date.today()
        new_dt = add_months(base_date, months)
        new_expiry_str = format_db_date(new_dt)

        if xui_enabled and client:
            try:
                client.extend_line(uid_clean, months, new_dt)
            except Exception as e:
                failed.append(f"{uid_clean or sub['firstname']} ({e})")
                continue

        if uid_clean:
            cursor.execute(
                f"UPDATE {TABLE} SET expirydate=%s WHERE LOWER(TRIM(userid))=LOWER(%s)",
                (new_expiry_str, uid_clean),
            )
            updated_rows = cursor.rowcount
            succeeded_userids.add(uid_key)
            # Clear reminder flags for every local row sharing this userid
            cursor.execute(
                f"SELECT id FROM {TABLE} WHERE LOWER(TRIM(userid))=LOWER(%s)",
                (uid_clean,),
            )
            clear_reminder_ids.extend(int(r["id"]) for r in cursor.fetchall())
        else:
            cursor.execute(f"UPDATE {TABLE} SET expirydate=%s WHERE id=%s", (new_expiry_str, sub_id))
            updated_rows = 1
            clear_reminder_ids.append(sub_id)
        conn.commit()

        if xui_enabled and client:
            credit_amt = round(months * cfg["credit_cost"], 2)
            record_finance_entry(
                conn,
                entry_type="credit_spend",
                amount=credit_amt,
                credits_used=months,
                subscriber_id=sub_id,
                userid=uid_clean,
                customer_name=f"{sub.get('firstname', '')} {sub.get('lastname', '')}".strip(),
                months=months,
                connections=int(sub.get("connections") or 1),
                method="XUI Sync",
                source="bulk_extend",
                notes=f"Bulk extend +{label} ({new_expiry_str})",
            )

        selected_paid_subs.append((sub, uid_key, sub_id, True, new_expiry_str))
        suffix = f" ({updated_rows} shared rows)" if updated_rows > 1 else ""
        succeeded.append(f"{uid_clean or sub['firstname']} -> {new_expiry_str}{suffix}")

    if should_log_rev:
        for item in selected_paid_subs:
            if len(item) == 3:
                sub, uid_key, sub_id = item
                if uid_key not in succeeded_userids:
                    continue
                exp_note = ""
            else:
                sub, uid_key, sub_id, _, exp_note = item
            conns = int(sub.get("connections") or 1)
            pay_amt = default_price_for_plan(cfg, months, conns)
            if pay_amt > 0:
                record_finance_entry(
                    conn,
                    entry_type="revenue",
                    amount=pay_amt,
                    subscriber_id=sub_id,
                    userid=(sub.get("userid") or "").strip(),
                    customer_name=f"{sub.get('firstname', '')} {sub.get('lastname', '')}".strip(),
                    months=months,
                    connections=conns,
                    method="Bulk Extend",
                    source="bulk_extend",
                    notes=f"Bulk extend +{label}" + (f" ({exp_note})" if exp_note else ""),
                )

    if succeeded:
        log_event(
            "Renewal / XUI",
            "Bulk Extended Subscribers",
            f"Extended {len(succeeded)} account(s) by {label}{' (XUI synced)' if xui_enabled else ' (local only)'}: {', '.join(succeeded[:10])}{'...' if len(succeeded) > 10 else ''}",
            conn=conn,
        )
        _clear_renewal_reminders(conn, clear_reminder_ids)

    cursor.close()
    conn.close()

    if succeeded:
        flash(f"Bulk extended {len(succeeded)} account(s) by {label}: {', '.join(succeeded[:8])}{'...' if len(succeeded) > 8 else ''}", "success")
    if failed:
        flash(f"Skipped/Failed ({len(failed)}): {'; '.join(failed)}", "warning")

    return redirect(url_for("index", filter=current_filter, search=current_search))

@app.route("/onboarding-settings", methods=["POST"])
def save_onboarding_settings():
    conn = get_db_connection()
    try:
        set_setting(conn, "onboarding_portal_url", request.form.get("onboarding_portal_url", "").strip())
        set_setting(conn, "onboarding_default_password", request.form.get("onboarding_default_password", "").strip())
        set_setting(conn, "onboarding_setup_instructions", request.form.get("onboarding_setup_instructions", "").strip())
        set_setting(conn, "paypal_monthly_1", request.form.get("paypal_monthly_1", "").strip())
        set_setting(conn, "paypal_monthly_multi", request.form.get("paypal_monthly_multi", "").strip())
        set_setting(conn, "paypal_annual_1", request.form.get("paypal_annual_1", "").strip())
        set_setting(conn, "paypal_annual_multi", request.form.get("paypal_annual_multi", "").strip())
    finally:
        conn.close()
    log_event("System / Auth", "Updated Onboarding Settings", "Saved welcome email portal URL, password, or PayPal defaults")
    flash("Saved onboarding welcome email defaults.", "success")
    return redirect(url_for("index"))

@app.route("/add", methods=["POST"])
def add_subscriber():
    firstname = (request.form.get("firstname") or request.form.get("first_name") or "").strip()
    lastname = (request.form.get("lastname") or request.form.get("last_name") or "").strip()
    email = (request.form.get("email") or "").strip()
    userid = (request.form.get("userid") or request.form.get("user_id") or "").strip()
    expirydate = (request.form.get("expirydate") or request.form.get("expiry_date") or "").strip()
    connections = int(request.form.get("connections") or 1)
    notes = (request.form.get("notes") or "").strip()

    conn = get_db_connection()
    cursor = conn.cursor()
    query = f"""
        INSERT INTO {TABLE} (firstname, lastname, email, userid, expirydate, connections, notes) 
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    """
    cursor.execute(query, (firstname, lastname, email, userid, expirydate, connections, notes))
    conn.commit()
    cursor.close()
    conn.close()
    
    log_event("Subscriber", "Added Subscriber", f"{firstname} {lastname} (userid: {userid or 'none'}, conns: {connections}, exp: {expirydate or 'na'})", conn=conn)
    flash(f"Added subscriber {firstname} {lastname}.", "success")
    return redirect(url_for("index"))

@app.route("/update/<int:sub_id>", methods=["POST"])
def update_subscriber(sub_id):
    firstname = (request.form.get("firstname") or request.form.get("first_name") or "").strip()
    lastname = (request.form.get("lastname") or request.form.get("last_name") or "").strip()
    email = (request.form.get("email") or "").strip()
    userid = (request.form.get("userid") or request.form.get("user_id") or "").strip()
    expirydate = (request.form.get("expirydate") or request.form.get("expiry_date") or "").strip()
    connections = int(request.form.get("connections") or 1)
    notes = (request.form.get("notes") or "").strip()

    conn = get_db_connection()
    cursor = conn.cursor()
    query = f"""
        UPDATE {TABLE} 
        SET firstname=%s, lastname=%s, email=%s, userid=%s, expirydate=%s, connections=%s, notes=%s 
        WHERE id=%s
    """
    cursor.execute(query, (firstname, lastname, email, userid, expirydate, connections, notes, sub_id))
    conn.commit()
    cursor.close()
    conn.close()
    
    log_event("Subscriber", "Updated Subscriber", f"#{sub_id} {firstname} {lastname} (userid: {userid or 'none'}, conns: {connections}, exp: {expirydate or 'na'})", conn=conn)
    flash(f"Updated subscriber #{sub_id} ({firstname} {lastname}).", "success")
    return redirect(url_for("index"))

@app.route("/delete/<int:sub_id>", methods=["POST"])
def delete_subscriber(sub_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(f"SELECT firstname, lastname, userid FROM {TABLE} WHERE id=%s", (sub_id,))
    _del_row = cursor.fetchone()
    _del_label = f"#{sub_id} {_del_row[0]} {_del_row[1]} (userid: {_del_row[2] or 'none'})" if _del_row else f"#{sub_id}"
    cursor.execute(f"DELETE FROM {TABLE} WHERE id=%s", (sub_id,))
    log_event("Subscriber", "Deleted Subscriber", _del_label, conn=conn)
    conn.commit()
    cursor.close()
    conn.close()
    
    flash(f"Deleted subscriber #{sub_id}.", "warning")
    return redirect(url_for("index"))


@app.route("/xui/credits", methods=["GET"])
def xui_credits():
    """Return live available XUI reseller credits and cache in app_settings."""
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401
    conn = get_db_connection()
    try:
        xui_enabled = get_setting(conn, "xui_enabled", os.getenv("XUI_ENABLED", "true")) == "true"
        if not xui_enabled:
            return jsonify({"enabled": False, "credits": None})
        client = get_verified_xui_client(conn)
        credits = client.get_credits()
        set_setting(conn, "xui_cached_credits", str(credits))
        return jsonify({"enabled": True, "credits": credits})
    except Exception as e:
        cached = get_setting(conn, "xui_cached_credits", "")
        return jsonify({"enabled": True, "credits": cached if cached != "" else None, "warning": str(e)})
    finally:
        conn.close()


def _count_xui_expiring_buckets(lines):
    """
    Count XUI lines expiring within 3 and 7 days from get_lines_expiring_within results.
    count_7d includes the 3-day set. Uses days_left (negative = already expired).
    """
    count_3d = 0
    count_7d = 0
    for item in lines or []:
        try:
            days_left = float(item.get("days_left"))
        except (TypeError, ValueError):
            continue
        if days_left <= 7:
            count_7d += 1
        if days_left <= 3:
            count_3d += 1
    return count_3d, count_7d


@app.route("/xui/expiring-week", methods=["GET"])
def xui_expiring_week():
    """Return JSON payload of live XUI credits and lines expiring within 7 days."""
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401
    conn = get_db_connection()
    try:
        xui_enabled = get_setting(conn, "xui_enabled", os.getenv("XUI_ENABLED", "true")) == "true"
        if not xui_enabled:
            return jsonify({"error": "XUI sync is currently disabled."}), 400

        client = get_verified_xui_client(conn)
        credits = client.get_credits()
        set_setting(conn, "xui_cached_credits", str(credits))
        lines = client.get_lines_expiring_within(days=7, include_recently_expired_days=3)

        # Enrich with local subscriber info if userid matches
        cursor = conn.cursor(dictionary=True)
        cursor.execute(f"SELECT id, firstname, lastname, email, userid, expirydate FROM {TABLE} WHERE userid IS NOT NULL AND userid != ''")
        local_map = {}
        for row in cursor.fetchall():
            uid_key = (row.get("userid") or "").strip().lower()
            if uid_key and uid_key not in local_map:
                local_map[uid_key] = row

        for item in lines:
            match = local_map.get(item["username"].lower())
            if match:
                item["local_id"] = match["id"]
                item["local_name"] = f"{match.get('firstname', '')} {match.get('lastname', '')}".strip()
                item["local_email"] = match.get("email") or ""
                item["local_expiry"] = match.get("expirydate") or ""
            else:
                item["local_id"] = None
                item["local_name"] = ""
                item["local_email"] = ""
                item["local_expiry"] = ""

        count_3d, count_7d = _count_xui_expiring_buckets(lines)
        return jsonify({
            "credits": credits,
            "lines": lines,
            "count_3d": count_3d,
            "count_7d": count_7d,
        })
    except XUIClientError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Unexpected XUI error: {e}"}), 500
    finally:
        conn.close()


def _load_stale_notice_map(conn):
    raw = get_setting(conn, "stale_xui_notices", "{}")
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_stale_notice_map(conn, notice_map):
    set_setting(conn, "stale_xui_notices", json.dumps(notice_map))


REMINDER_RECENT_DAYS = 30
REMINDER_PRUNE_DAYS = 90


def _load_renewal_reminder_map(conn):
    raw = get_setting(conn, "renewal_reminders", "{}")
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_renewal_reminder_map(conn, reminder_map):
    set_setting(conn, "renewal_reminders", json.dumps(reminder_map))


def _parse_reminder_at(value):
    raw = (value or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[:19] if fmt != "%Y-%m-%d" else raw[:10], fmt)
        except ValueError:
            continue
    return None


def _prune_renewal_reminder_map(reminder_map, now=None):
    now = now or datetime.now()
    cutoff = now - timedelta(days=REMINDER_PRUNE_DAYS)
    pruned = {}
    for key, entry in (reminder_map or {}).items():
        if not isinstance(entry, dict):
            continue
        reminded_at = _parse_reminder_at(entry.get("reminded_at"))
        if reminded_at is None or reminded_at >= cutoff:
            pruned[str(key)] = entry
    return pruned


def _apply_renewal_reminder_flags(subscribers, reminder_map, now=None):
    """Attach reminder_sent_at / reminded_recently onto subscriber dicts.

    Chip only shows within 30 days AND while the account still needs attention
    (expiring this month or already expired). Active/up-to-date rows hide it.
    """
    now = now or datetime.now()
    recent_cutoff = now - timedelta(days=REMINDER_RECENT_DAYS)
    for sub in subscribers:
        entry = reminder_map.get(str(sub.get("id"))) or reminder_map.get(sub.get("id"))
        reminded_at = None
        if isinstance(entry, dict):
            reminded_at = _parse_reminder_at(entry.get("reminded_at"))
        sub["reminder_sent_at"] = reminded_at.strftime("%Y-%m-%d %H:%M:%S") if reminded_at else ""
        still_due = sub.get("expiry_status") in ("expiring_month", "expired")
        sub["reminded_recently"] = bool(
            reminded_at and reminded_at >= recent_cutoff and still_due
        )
    return subscribers


def _clear_renewal_reminders(conn, subscriber_ids):
    """Remove reminder flags for subscriber IDs (e.g. after a successful extend)."""
    ids = []
    seen = set()
    for raw in subscriber_ids or []:
        try:
            sid = int(raw)
        except (TypeError, ValueError):
            continue
        if sid <= 0 or sid in seen:
            continue
        seen.add(sid)
        ids.append(sid)
    if not ids:
        return 0

    reminder_map = _load_renewal_reminder_map(conn)
    removed = 0
    for sid in ids:
        key = str(sid)
        if key in reminder_map:
            reminder_map.pop(key, None)
            removed += 1
    if removed:
        _save_renewal_reminder_map(conn, reminder_map)
    return removed


@app.route("/xui/stale-accounts", methods=["GET"])
def xui_stale_accounts():
    """
    Find XUI lines expired for at least N months (default 3), map attached local
    subscribers by userid, and return deletion-warning metadata.
    """
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    try:
        months = int(request.args.get("months") or os.getenv("STALE_XUI_MONTHS", "3"))
    except ValueError:
        months = 3
    months = max(1, min(months, 36))
    stale_days = months * 30

    try:
        notice_days = int(os.getenv("STALE_DELETE_NOTICE_DAYS", "14"))
    except ValueError:
        notice_days = 14
    notice_days = max(1, min(notice_days, 90))

    conn = get_db_connection()
    try:
        xui_enabled = get_setting(conn, "xui_enabled", os.getenv("XUI_ENABLED", "true")) == "true"
        if not xui_enabled:
            return jsonify({"error": "XUI sync is currently disabled."}), 400

        client = get_verified_xui_client(conn)
        lines = client.get_lines_expired_longer_than(days=stale_days, include_disabled=True)
        notice_map = _load_stale_notice_map(conn)

        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            f"SELECT id, firstname, lastname, email, userid, expirydate, connections "
            f"FROM {TABLE} WHERE userid IS NOT NULL AND userid != ''"
        )
        local_by_uid = {}
        for row in cursor.fetchall():
            uid_key = (row.get("userid") or "").strip().lower()
            if not uid_key:
                continue
            local_by_uid.setdefault(uid_key, []).append(row)
        cursor.close()

        today = date.today()
        accounts = []
        for item in lines:
            uname = (item.get("username") or "").strip()
            locals_for_uid = local_by_uid.get(uname.lower(), [])
            local_subscribers = []
            for sub in locals_for_uid:
                email = (sub.get("email") or "").strip()
                local_subscribers.append({
                    "id": sub["id"],
                    "firstname": sub.get("firstname") or "",
                    "lastname": sub.get("lastname") or "",
                    "email": email,
                    "has_valid_email": bool(email and "@" in email and "." in email.split("@")[-1]),
                    "expirydate": sub.get("expirydate") or "",
                    "connections": sub.get("connections") or 1,
                })

            prior = notice_map.get(uname.lower(), {}) if isinstance(notice_map.get(uname.lower(), {}), dict) else {}
            notified_at = prior.get("notified_at") or ""
            delete_after = prior.get("delete_after") or ""
            accounts.append({
                **item,
                "local_subscribers": local_subscribers,
                "local_count": len(local_subscribers),
                "email_count": sum(1 for s in local_subscribers if s["has_valid_email"]),
                "notified_at": notified_at,
                "delete_after": delete_after,
                "notice_pending": bool(notified_at),
            })

        # Cache latest scan summary (account names + counts) without spamming Activity Log
        set_setting(
            conn,
            "stale_xui_last_scan",
            json.dumps({
                "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "months": months,
                "count": len(accounts),
                "usernames": [a["username"] for a in accounts],
            }),
        )

        return jsonify({
            "months": months,
            "stale_days": stale_days,
            "notice_days": notice_days,
            "delete_warning_date": (today + timedelta(days=notice_days)).isoformat(),
            "count": len(accounts),
            "accounts": accounts,
            "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
    except XUIClientError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Unexpected XUI error: {e}"}), 500
    finally:
        conn.close()


@app.route("/xui/stale-accounts/notify", methods=["POST"])
def xui_stale_mark_notified():
    """Record that deletion-warning notices were opened/sent for stale XUI accounts."""
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    payload = request.get_json(silent=True) or {}
    usernames = payload.get("usernames") or []
    if isinstance(usernames, str):
        usernames = [usernames]
    usernames = [str(u).strip() for u in usernames if str(u).strip()]
    if not usernames:
        return jsonify({"error": "No usernames provided."}), 400

    try:
        notice_days = int(payload.get("notice_days") or os.getenv("STALE_DELETE_NOTICE_DAYS", "14"))
    except ValueError:
        notice_days = 14
    notice_days = max(1, min(notice_days, 90))
    delete_after = (date.today() + timedelta(days=notice_days)).isoformat()
    notified_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = get_db_connection()
    try:
        notice_map = _load_stale_notice_map(conn)
        for uname in usernames:
            notice_map[uname.lower()] = {
                "username": uname,
                "notified_at": notified_at,
                "delete_after": delete_after,
            }
        _save_stale_notice_map(conn, notice_map)
        log_event(
            "Renewal / XUI",
            "Sent Stale Account Deletion Warnings",
            f"Marked {len(usernames)} stale XUI account(s) notified · delete after {delete_after}: "
            + ", ".join(usernames[:12])
            + ("..." if len(usernames) > 12 else ""),
            conn=conn,
        )
        return jsonify({
            "ok": True,
            "notified_at": notified_at,
            "delete_after": delete_after,
            "count": len(usernames),
        })
    finally:
        conn.close()



@app.route("/subscribers/mark-reminded", methods=["POST"])
def mark_subscribers_reminded():
    """
    Record that renewal payment reminder compose was opened for subscriber IDs.
    Body JSON: { "ids": [1, 2, ...] }
    """
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get("ids") or []
    if isinstance(raw_ids, (str, int)):
        raw_ids = [raw_ids]
    ids = []
    seen = set()
    for raw in raw_ids:
        try:
            sid = int(raw)
        except (TypeError, ValueError):
            continue
        if sid <= 0 or sid in seen:
            continue
        seen.add(sid)
        ids.append(sid)
    if not ids:
        return jsonify({"error": "No subscriber ids provided."}), 400

    reminded_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        format_ids = ",".join(["%s"] * len(ids))
        cursor.execute(
            f"SELECT id, userid, email FROM {TABLE} WHERE id IN ({format_ids})",
            tuple(ids),
        )
        rows = {int(r["id"]): r for r in cursor.fetchall()}
        cursor.close()

        reminder_map = _prune_renewal_reminder_map(_load_renewal_reminder_map(conn))
        marked = []
        for sid in ids:
            row = rows.get(sid)
            if not row:
                continue
            reminder_map[str(sid)] = {
                "reminded_at": reminded_at,
                "userid": (row.get("userid") or "").strip(),
                "email": (row.get("email") or "").strip(),
            }
            marked.append(sid)

        if not marked:
            return jsonify({"error": "No matching subscribers found."}), 404

        _save_renewal_reminder_map(conn, reminder_map)
        log_event(
            "Email",
            "Marked Renewal Reminder Sent",
            f"Reminded {len(marked)} subscriber(s) at {reminded_at}: "
            + ", ".join(str(i) for i in marked[:12])
            + ("..." if len(marked) > 12 else ""),
            conn=conn,
        )
        return jsonify({
            "ok": True,
            "reminded_at": reminded_at,
            "ids": marked,
            "count": len(marked),
        })
    finally:
        conn.close()


@app.route("/xui/bulk-password/lines", methods=["GET"])
def xui_bulk_password_lines():
    """List non-trial XUI lines for the bulk password UI (admin)."""
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401
    conn = get_db_connection()
    try:
        xui_enabled = get_setting(conn, "xui_enabled", os.getenv("XUI_ENABLED", "true")) == "true"
        if not xui_enabled:
            return jsonify({"error": "XUI sync is currently disabled."}), 400
        client = get_verified_xui_client(conn)
        lines = client.get_all_lines(include_trials=False)
        # Exclude disabled/banned by default for selection list clarity
        active = [ln for ln in lines if not ln.get("is_disabled")]
        return jsonify({
            "ok": True,
            "count": len(active),
            "lines": [
                {
                    "line_id": ln.get("line_id"),
                    "username": ln.get("username"),
                    "max_connections": ln.get("max_connections"),
                    "exp_date": ln.get("exp_date"),
                }
                for ln in active
            ],
        })
    except XUIClientError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Unexpected XUI error: {e}"}), 500
    finally:
        conn.close()


@app.route("/xui/bulk-password", methods=["POST"])
def xui_bulk_password():
    """
    Set the same password on many XUI lines (global reset).
    Body JSON:
      {
        "password": "...",
        "confirm_password": "...",
        "scope": "all" | "selected",
        "usernames": ["uid1", ...]   # required when scope=selected
        "confirm_text": "RESET"      # must match exactly
      }
    """
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    payload = request.get_json(silent=True) or {}
    password = payload.get("password")
    confirm_password = payload.get("confirm_password")
    scope = (payload.get("scope") or "selected").strip().lower()
    confirm_text = (payload.get("confirm_text") or "").strip()

    if confirm_text != "RESET":
        return jsonify({"error": "Type RESET to confirm this bulk password change."}), 400
    if password is None or str(password) == "":
        return jsonify({"error": "password is required."}), 400
    password = str(password)
    if password != str(confirm_password or ""):
        return jsonify({"error": "password and confirm_password do not match."}), 400
    if len(password) < 4:
        return jsonify({"error": "password must be at least 4 characters."}), 400
    if scope not in ("all", "selected"):
        return jsonify({"error": "scope must be 'all' or 'selected'."}), 400

    conn = get_db_connection()
    try:
        xui_enabled = get_setting(conn, "xui_enabled", os.getenv("XUI_ENABLED", "true")) == "true"
        if not xui_enabled:
            return jsonify({"error": "XUI sync is currently disabled."}), 400

        client = get_verified_xui_client(conn)
        targets = []
        if scope == "all":
            for ln in client.get_all_lines(include_trials=False):
                if ln.get("is_disabled"):
                    continue
                uname = (ln.get("username") or "").strip()
                if uname:
                    targets.append({"username": uname, "line_id": ln.get("line_id")})
        else:
            raw = payload.get("usernames") or []
            if isinstance(raw, str):
                raw = [raw]
            seen = set()
            for u in raw:
                uname = str(u).strip()
                key = uname.lower()
                if not uname or key in seen:
                    continue
                seen.add(key)
                targets.append({"username": uname, "line_id": None})

        if not targets:
            return jsonify({"error": "No XUI lines selected."}), 400

        succeeded = []
        failed = []
        for item in targets:
            uname = item["username"]
            try:
                client.set_line_password(
                    password=password,
                    username=uname,
                    line_id=item.get("line_id"),
                )
                succeeded.append(uname)
            except Exception as e:
                failed.append({"username": uname, "error": str(e)})

        log_event(
            "Renewal / XUI",
            "Bulk XUI Password Reset",
            f"scope={scope} · set password on {len(succeeded)} line(s)"
            + (f", {len(failed)} failed" if failed else "")
            + ": "
            + ", ".join(succeeded[:12])
            + ("..." if len(succeeded) > 12 else ""),
            conn=conn,
        )
        return jsonify({
            "ok": True,
            "scope": scope,
            "succeeded": succeeded,
            "failed": failed,
            "success_count": len(succeeded),
            "fail_count": len(failed),
        })
    except XUIClientError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Unexpected XUI error: {e}"}), 500
    finally:
        conn.close()


@app.route("/xui/stale-accounts/action", methods=["POST"])
def xui_stale_line_action():
    """
    Disable or permanently delete selected stale XUI lines.
    Body JSON: { "action": "disable"|"delete", "usernames": ["uid1", ...] }
    """
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    payload = request.get_json(silent=True) or {}
    action = (payload.get("action") or "").strip().lower()
    if action not in ("disable", "delete"):
        return jsonify({"error": "action must be 'disable' or 'delete'."}), 400

    usernames = payload.get("usernames") or []
    if isinstance(usernames, str):
        usernames = [usernames]
    usernames = [str(u).strip() for u in usernames if str(u).strip()]
    # Deduplicate preserve order
    seen = set()
    unique = []
    for u in usernames:
        key = u.lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(u)
    if not unique:
        return jsonify({"error": "No usernames provided."}), 400

    conn = get_db_connection()
    try:
        xui_enabled = get_setting(conn, "xui_enabled", os.getenv("XUI_ENABLED", "true")) == "true"
        if not xui_enabled:
            return jsonify({"error": "XUI sync is currently disabled."}), 400

        client = get_verified_xui_client(conn)
        succeeded = []
        failed = []
        for uname in unique:
            try:
                if action == "disable":
                    client.disable_line(username=uname)
                else:
                    client.delete_line(username=uname)
                succeeded.append(uname)
            except Exception as e:
                failed.append({"username": uname, "error": str(e)})

        # Clean notice map for deleted lines; keep for disabled
        if action == "delete" and succeeded:
            notice_map = _load_stale_notice_map(conn)
            for uname in succeeded:
                notice_map.pop(uname.lower(), None)
            _save_stale_notice_map(conn, notice_map)

        label = "Disabled" if action == "disable" else "Deleted"
        log_event(
            "Renewal / XUI",
            f"{label} Stale XUI Line(s)",
            f"{label} {len(succeeded)} line(s)"
            + (f", {len(failed)} failed" if failed else "")
            + ": "
            + ", ".join(succeeded[:12])
            + ("..." if len(succeeded) > 12 else ""),
            conn=conn,
        )
        return jsonify({
            "ok": True,
            "action": action,
            "succeeded": succeeded,
            "failed": failed,
            "success_count": len(succeeded),
            "fail_count": len(failed),
        })
    except XUIClientError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Unexpected XUI error: {e}"}), 500
    finally:
        conn.close()


@app.route("/xui/extend-week", methods=["POST"])
def xui_extend_week():
    """Extend selected XUI lines after verifying available reseller credits (XUI-only)."""
    if "user" not in session:
        return redirect(url_for("login"))

    usernames = [u.strip() for u in request.form.getlist("usernames") if u.strip()]
    # Deduplicate preserving order
    seen = set()
    unique_users = []
    for u in usernames:
        if u.lower() not in seen:
            seen.add(u.lower())
            unique_users.append(u)

    try:
        months = int(request.form.get("months", 1))
    except ValueError:
        months = 1
    if months not in (1, 3, 12):
        months = 1

    if not unique_users:
        flash("No XUI accounts selected to extend.", "warning")
        return redirect(url_for("index"))

    conn = get_db_connection()
    try:
        xui_enabled = get_setting(conn, "xui_enabled", os.getenv("XUI_ENABLED", "true")) == "true"
        if not xui_enabled:
            flash("XUI sync is disabled.", "warning")
            return redirect(url_for("index"))

        client = get_verified_xui_client(conn)
        available_credits = client.get_credits()
        required_credits = len(unique_users) * months

        if available_credits < required_credits:
            flash(
                f"Insufficient XUI credits: need {required_credits} credit(s) for {len(unique_users)} account(s) x {months}M, "
                f"but only {available_credits} credit(s) available.",
                "warning",
            )
            return redirect(url_for("index"))

        succeeded = []
        succeeded_users = []
        skipped = []
        failed = []

        for uname in unique_users:
            try:
                line_id, new_xui_exp, pkg_id, pkg_name = client.extend_line(uname, months, datetime.now())
                succeeded.append(f"{uname} (-> {new_xui_exp.split()[0]})")
                succeeded_users.append((uname, new_xui_exp.split()[0]))
            except Exception as e:
                msg = str(e)
                if "already active" in msg.lower():
                    skipped.append(uname)
                else:
                    failed.append(f"{uname}: {msg}")

        remaining = available_credits - (len(succeeded) * months)
        if succeeded_users:
            cfg = get_finance_config(conn)
            credit_amt = round(months * cfg["credit_cost"], 2)
            for uname, exp_short in succeeded_users:
                record_finance_entry(
                    conn,
                    entry_type="credit_spend",
                    amount=credit_amt,
                    credits_used=months,
                    userid=uname,
                    months=months,
                    connections=1,
                    method="XUI Sync",
                    source="xui_extend_week",
                    notes=f"Expiring 7d XUI extend +{months}M (-> {exp_short})",
                )
        if succeeded:
            log_event(
                "Renewal / XUI",
                "Extended XUI Line(s)",
                f"Extended {len(succeeded)} XUI account(s) by +{months}M (est. {remaining} credits left): {', '.join(succeeded)}",
                conn=conn,
            )
        conn.commit()
        if succeeded:
            flash(
                f"Extended {len(succeeded)} XUI account(s) (+{months}M, est. {remaining} credits left): {', '.join(succeeded)}",
                "success",
            )
        if skipped:
            flash(f"Skipped already-active XUI account(s): {', '.join(skipped)}", "warning")
        if failed:
            flash(f"Failed XUI extension(s): {'; '.join(failed)}", "warning")
    except XUIClientError as e:
        flash(f"XUI Error: {e}", "warning")
    finally:
        conn.close()

    return redirect(url_for("index"))



@app.route("/xui/next-available-slot", methods=["GET"])
def xui_next_available_slot():
    """
    Find all XUI accounts matching the 4 slot-allocation rules:
      1. At most 3 shared local accounts (current_accounts + 1 <= 3)
      2. Maximum of 5 active/allocated connections on the XUI account
      3. Not a trial (or disabled/banned) XUI account
      4. Has room for the requested number of connections
    """
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    try:
        needed_conn = max(1, int(request.args.get("connections", 1)))
    except ValueError:
        needed_conn = 1

    try:
        exclude_sub_id = int(request.args.get("exclude_id", 0))
    except ValueError:
        exclude_sub_id = 0

    if needed_conn > 5:
        return jsonify({"error": "Requested connections exceed the maximum of 5 per XUI account."}), 400

    conn = get_db_connection()
    try:
        xui_enabled = get_setting(conn, "xui_enabled", os.getenv("XUI_ENABLED", "true")) == "true"
        if not xui_enabled:
            return jsonify({"error": "XUI sync is disabled — enable XUI Sync to check live XUI accounts."}), 400

        client = get_verified_xui_client(conn)
        xui_lines = client.get_all_lines(include_trials=False)

        # Aggregate current local subscriber counts & connections per userid
        cursor = conn.cursor(dictionary=True)
        cursor.execute(f"SELECT id, userid, connections, expirydate, notes FROM {TABLE}")
        usage_map = {}
        for row in cursor.fetchall():
            if exclude_sub_id and row.get("id") == exclude_sub_id:
                continue
            uid = (row.get("userid") or "").strip().lower()
            if not uid:
                continue
            exp_val = (row.get("expirydate") or "").strip().lower()
            notes_val = (row.get("notes") or "").strip().lower()
            # Ignore clearly cancelled entries so dead slots do not block active capacity
            if exp_val in ("-----", "0000-00-00") or notes_val.startswith("cancelled"):
                continue
            try:
                c_val = max(1, int(row.get("connections") or 1))
            except (TypeError, ValueError):
                c_val = 1
            entry = usage_map.setdefault(uid, {"accounts": 0, "connections": 0})
            entry["accounts"] += 1
            entry["connections"] += c_val

        def natural_sort_key(uname):
            parts = re.split(r"(\d+)", uname.lower())
            return [int(p) if p.isdigit() else p for p in parts]

        candidates = []
        for line in xui_lines:
            uname = (line.get("username") or "").strip()
            if not uname:
                continue
            # Rule 3: Not a trial or disabled account
            if line.get("is_trial") or line.get("is_disabled"):
                continue

            # Rule 2: Max 5 connections cap on the XUI account
            xui_max = min(5, int(line.get("max_connections") or 5))
            xui_active = int(line.get("active_connections") or 0)
            if xui_active + needed_conn > 5:
                continue

            local = usage_map.get(uname.lower(), {"accounts": 0, "connections": 0})
            used_accounts = local["accounts"]
            used_conns = local["connections"]

            # Rule 1: At most 3 shared accounts after adding this subscriber
            if used_accounts + 1 > 3:
                continue

            # Rule 4: Must have room for the new number of connections (capped at 5 / xui_max)
            effective_cap = min(5, xui_max)
            if used_conns + needed_conn > effective_cap:
                continue

            candidates.append({
                "userid": uname,
                "used_accounts": used_accounts,
                "max_accounts": 3,
                "used_connections": used_conns,
                "max_connections": effective_cap,
                "xui_active_connections": xui_active,
                "exp_date": line.get("exp_date", ""),
            })

        candidates.sort(key=lambda c: natural_sort_key(c["userid"]))

        if not candidates:
            return jsonify({
                "error": f"No eligible non-trial XUI account found with <3 accounts and room for +{needed_conn} connection(s)."
            }), 404

        return jsonify({
            "slot": candidates[0],
            "candidates": candidates,
        })
    except XUIClientError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Error finding available slot: {e}"}), 500
    finally:
        conn.close()



@app.route("/backup-db", methods=["GET"])
def backup_database():
    log_event("System / Auth", "Exported Database Backup", "Downloaded full SQL database backup")
    """Generate and download a timestamped SQL dump of the subscribers table."""
    if "user" not in session:
        return redirect(url_for("login"))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(f"SHOW CREATE TABLE `{TABLE}`")
        create_row = cursor.fetchone()
        create_sql = list(create_row.values())[1] if create_row else ""

        cursor.execute(f"SELECT * FROM `{TABLE}` ORDER BY id ASC")
        rows = cursor.fetchall()

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        file_ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")

        def sql_escape(val):
            if val is None:
                return "NULL"
            if isinstance(val, (int, float)):
                return str(val)
            s = str(val)
            s = (
                s.replace("\\", "\\\\")
                .replace("'", "\\'")
                .replace("\n", "\\n")
                .replace("\r", "\\r")
                .replace("\x00", "\\0")
            )
            return f"'{s}'"

        lines = [
            "-- IPTV Subscriber Manager SQL Backup",
            f"-- Generated: {now_str}",
            f"-- Table: {TABLE} ({len(rows)} rows)",
            "",
            'SET SQL_MODE = "NO_AUTO_VALUE_ON_ZERO";',
            "START TRANSACTION;",
            'SET time_zone = "+00:00";',
            "",
            f"DROP TABLE IF EXISTS `{TABLE}`;",
            f"{create_sql};",
            "",
        ]

        if rows:
            cols = list(rows[0].keys())
            col_list = ", ".join(f"`{c}`" for c in cols)
            lines.append(f"INSERT INTO `{TABLE}` ({col_list}) VALUES")
            value_tuples = []
            for r in rows:
                vals = ", ".join(sql_escape(r[c]) for c in cols)
                value_tuples.append(f"  ({vals})")
            lines.append(",\n".join(value_tuples) + ";")
            lines.append("")

        lines.append("COMMIT;")
        dump_content = "\n".join(lines) + "\n"

        raw_name = (request.args.get("filename") or "").strip()
        if raw_name:
            # Strip directory traversal & invalid filename characters
            clean_name = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(raw_name)).strip("._")
            if not clean_name:
                clean_name = f"subscribers_backup_{file_ts}.sql"
            elif not clean_name.lower().endswith(".sql"):
                clean_name += ".sql"
        else:
            clean_name = f"subscribers_backup_{file_ts}.sql"

        return Response(
            dump_content,
            mimetype="application/sql",
            headers={
                "Content-Disposition": f'attachment; filename="{clean_name}"'
            },
        )
    finally:
        cursor.close()
        conn.close()


@app.route("/restore-db", methods=["GET", "POST"])
def restore_database():
    # GET usually means an HTTP→HTTPS route redirect turned a form POST into a GET
    # (OpenShift insecureEdgeTerminationPolicy=Redirect). Send the user back to the UI.
    if request.method == "GET":
        flash("Restore must be submitted from the Restore DB dialog (POST). If you used http://, switch to https:// and try again.", "warning")
        return redirect(url_for("index"))

    """
    Restore the subscribers table from an uploaded .sql backup produced by /backup-db.
    Destructive: replaces the current subscribers table. Admin only.
    """
    if "user" not in session:
        return redirect(url_for("login"))

    confirm = (request.form.get("confirm") or "").strip().lower()
    if confirm not in ("yes", "on", "true", "1"):
        flash("Restore cancelled — confirmation required.", "warning")
        return redirect(url_for("index"))

    upload = request.files.get("backup_file")
    if not upload or not upload.filename:
        flash("No backup file selected.", "warning")
        return redirect(url_for("index"))

    filename = os.path.basename(upload.filename).strip()
    if not filename.lower().endswith(".sql"):
        flash("Backup file must be a .sql file.", "warning")
        return redirect(url_for("index"))

    raw = upload.read()
    max_bytes = int(os.getenv("RESTORE_MAX_BYTES", str(20 * 1024 * 1024)))
    if len(raw) > max_bytes:
        flash(f"Backup file too large (max {max_bytes // (1024 * 1024)} MB).", "warning")
        return redirect(url_for("index"))

    try:
        sql_text = raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            sql_text = raw.decode("latin-1")
        except Exception:
            flash("Could not read backup file as text.", "warning")
            return redirect(url_for("index"))

    sql_text = sql_text.strip()
    if not sql_text:
        flash("Backup file is empty.", "warning")
        return redirect(url_for("index"))

    # Basic safety: must target our subscribers table and look like our dump format
    table_token = f"`{TABLE}`"
    if table_token not in sql_text and f" {TABLE} " not in sql_text:
        flash(f"Backup does not appear to reference table `{TABLE}`.", "warning")
        return redirect(url_for("index"))
    if "DROP TABLE" not in sql_text.upper() or "CREATE TABLE" not in sql_text.upper():
        flash("Backup must include DROP TABLE / CREATE TABLE statements (exported by Backup DB).", "warning")
        return redirect(url_for("index"))

    # Block dangerous multi-DB / privilege statements
    banned = (
        "DROP DATABASE",
        "CREATE DATABASE",
        "ALTER USER",
        "CREATE USER",
        "GRANT ",
        "REVOKE ",
        "LOAD_FILE",
        "INTO OUTFILE",
        "INTO DUMPFILE",
    )
    upper_sql = sql_text.upper()
    for token in banned:
        if token in upper_sql:
            flash(f"Backup rejected — contains disallowed statement ({token.strip()}).", "warning")
            return redirect(url_for("index"))

    conn = get_db_connection()
    cursor = None
    try:
        # Count rows before for the log
        cursor = conn.cursor()
        try:
            cursor.execute(f"SELECT COUNT(*) FROM `{TABLE}`")
            before_count = cursor.fetchone()[0]
        except Exception:
            before_count = None

        # Execute dump (may contain multiple statements)
        results = cursor.execute(sql_text, multi=True)
        if results is not None:
            for result in results:
                if result.with_rows:
                    result.fetchall()
        conn.commit()

        try:
            cursor.execute(f"SELECT COUNT(*) FROM `{TABLE}`")
            after_count = cursor.fetchone()[0]
        except Exception:
            after_count = None

        if before_count is not None and after_count is not None:
            detail = f"Restored `{TABLE}` from '{filename}' ({before_count} → {after_count} rows)"
        elif after_count is not None:
            detail = f"Restored `{TABLE}` from '{filename}' ({after_count} rows)"
        else:
            detail = f"Restored `{TABLE}` from '{filename}'"
        log_event("System / Auth", "Restored Database Backup", detail, conn=conn)
        flash(detail + ".", "success")
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        flash(f"Restore failed: {e}", "warning")
    finally:
        if cursor is not None:
            cursor.close()
        conn.close()

    return redirect(url_for("index"))


@app.route("/events", methods=["GET"])
def get_events():
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401
    conn = get_db_connection()
    try:
        ensure_event_logs_table(conn)
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, DATE_FORMAT(created_at, '%Y-%m-%d %H:%i:%s') AS created_at,
                   category, action, actor, ip_addr, details
            FROM event_logs
            ORDER BY id DESC
            LIMIT 250
        """)
        rows = cursor.fetchall()
        cursor.close()
        return jsonify({"events": rows})
    finally:
        conn.close()


@app.route("/events/log", methods=["POST"])
def client_log_event():
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401
    payload = request.get_json(silent=True) or {}
    category = str(payload.get("category") or "Email")[:32]
    action = str(payload.get("action") or "Client Action")[:64]
    details = str(payload.get("details") or "")[:500]
    log_event(category, action, details)
    return jsonify({"ok": True})


@app.route("/events/clear", methods=["POST"])
def clear_events():
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401
    conn = get_db_connection()
    try:
        ensure_event_logs_table(conn)
        cursor = conn.cursor()
        cursor.execute("TRUNCATE TABLE event_logs")
        conn.commit()
        cursor.close()
        log_event("System / Auth", "Cleared Activity Log", "Event log history cleared by user", conn=conn)
        return jsonify({"ok": True})
    finally:
        conn.close()


@app.route("/system-status", methods=["GET"])
def system_status():
    """
    Check live availability and latency of:
      1. XUI Admin Panel (HTTP reachability + active PHPSESSID login check)
      2. Web Browser Player at iptvottawa.ca/webplayer
    """
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    import time
    from concurrent.futures import ThreadPoolExecutor
    import requests as http_req

    def check_xui():
        t0 = time.monotonic()
        base_url = os.getenv("XUI_URL", XUIClient.DEFAULT_BASE_URL).rstrip("/")
        try:
            # 1. Check if the XUI panel host/login page responds over HTTP
            probe = http_req.get(f"{base_url}/login", timeout=8, allow_redirects=True)
            latency_ms = int((time.monotonic() - t0) * 1000)
            if probe.status_code >= 500:
                return {
                    "state": "down",
                    "label": f"Offline (HTTP {probe.status_code})",
                    "detail": f"{base_url} returned HTTP {probe.status_code}",
                    "latency_ms": latency_ms,
                    "url": base_url,
                }
        except Exception as e:
            latency_ms = int((time.monotonic() - t0) * 1000)
            return {
                "state": "down",
                "label": "Offline / Unreachable",
                "detail": str(e),
                "latency_ms": latency_ms,
                "url": base_url,
            }

        # 2. Panel is online — verify session (auto-login if env credentials exist)
        conn_xui = get_db_connection()
        try:
            get_verified_xui_client(conn_xui)
            latency_ms = int((time.monotonic() - t0) * 1000)
            return {
                "state": "ok",
                "label": f"Online & Logged In ({latency_ms}ms)",
                "detail": f"Authenticated session active at {base_url}",
                "latency_ms": latency_ms,
                "url": base_url,
            }
        except Exception as e:
            latency_ms = int((time.monotonic() - t0) * 1000)
            return {
                "state": "warn",
                "label": "Online · Session Expired",
                "detail": f"Panel is online, but login check failed: {e}",
                "latency_ms": latency_ms,
                "url": base_url,
            }
        finally:
            conn_xui.close()

    def check_webplayer():
        player_url = os.getenv("WEBPLAYER_URL", "https://iptvottawa.ca/webplayer").strip()
        t0 = time.monotonic()
        try:
            resp = http_req.get(
                player_url,
                timeout=10,
                allow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 (IPTV-Subscriber-Manager-HealthCheck)"},
            )
            latency_ms = int((time.monotonic() - t0) * 1000)
            body_low = (resp.text or "")[:8000].lower()

            if resp.status_code >= 400:
                return {
                    "state": "down",
                    "label": f"Offline (HTTP {resp.status_code})",
                    "detail": f"{player_url} returned HTTP {resp.status_code}",
                    "latency_ms": latency_ms,
                    "url": player_url,
                }

            # Verify valid webplayer HTML/assets loaded rather than a blank/error page
            has_html = ("<html" in body_low or "<!doctype" in body_low) and len(body_low.strip()) > 100
            if not has_html:
                return {
                    "state": "warn",
                    "label": f"Degraded ({latency_ms}ms)",
                    "detail": f"HTTP {resp.status_code}, but response body was unexpectedly empty.",
                    "latency_ms": latency_ms,
                    "url": player_url,
                }

            return {
                "state": "ok",
                "label": f"Online & Working ({latency_ms}ms)",
                "detail": f"HTTP {resp.status_code} OK at {resp.url}",
                "latency_ms": latency_ms,
                "url": player_url,
            }
        except Exception as e:
            latency_ms = int((time.monotonic() - t0) * 1000)
            return {
                "state": "down",
                "label": "Offline / Unreachable",
                "detail": str(e),
                "latency_ms": latency_ms,
                "url": player_url,
            }

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_xui = pool.submit(check_xui)
        f_web = pool.submit(check_webplayer)
        xui_res = f_xui.result()
        web_res = f_web.result()

    now_utc = datetime.now(timezone.utc)
    return jsonify({
        "xui": xui_res,
        "webplayer": web_res,
        # ISO for browser-local formatting; checked_at kept as a UTC fallback string.
        "checked_at_iso": now_utc.isoformat().replace("+00:00", "Z"),
        "checked_at": now_utc.strftime("%I:%M:%S %p").lstrip("0") + " UTC",
    })



import threading
_TG_LOCK = threading.Lock()
TG_SESSION_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tg_session", "iptv_monitor")


def _parse_target_chat(raw_chat_id):
    s = str(raw_chat_id or "").strip()
    if s.lstrip("-").isdigit():
        return int(s)
    return s


@app.route("/telegram/settings", methods=["GET", "POST"])
def telegram_settings():
    """Get or save Telegram API credentials and target Chat ID (admin only)."""
    if not telegram_feature_enabled():
        return jsonify({"error": "Telegram features are disabled.", "enabled": False}), 404
    if not is_admin():
        return jsonify({"error": "Forbidden — admin access required."}), 403

    conn = get_db_connection()
    try:
        if request.method == "POST":
            data = request.get_json(silent=True) or request.form
            api_id = (data.get("api_id") or "").strip()
            api_hash = (data.get("api_hash") or "").strip()
            chat_id = (data.get("chat_id") or "").strip()

            if api_id:
                set_setting(conn, "telegram_api_id", api_id)
            else:
                api_id = get_setting(conn, "telegram_api_id", os.getenv("TELEGRAM_API_ID", ""))

            if api_hash:
                set_setting(conn, "telegram_api_hash", api_hash)
            else:
                api_hash = get_setting(conn, "telegram_api_hash", os.getenv("TELEGRAM_API_HASH", ""))

            if chat_id:
                set_setting(conn, "telegram_chat_id", chat_id)

            return jsonify({"ok": True, "configured": bool(api_id and api_hash)})

        api_id = get_setting(conn, "telegram_api_id", os.getenv("TELEGRAM_API_ID", ""))
        api_hash = get_setting(conn, "telegram_api_hash", os.getenv("TELEGRAM_API_HASH", ""))
        chat_id = get_setting(conn, "telegram_chat_id", os.getenv("TELEGRAM_CHAT_ID", ""))
        session_exists = os.path.exists(TG_SESSION_PATH + ".session")
        masked = (api_hash[:6] + "..." + api_hash[-4:]) if len(api_hash) > 10 else ("Saved" if api_hash else "")
        return jsonify({
            "configured": bool(api_id and api_hash and session_exists),
            "session_ready": session_exists,
            "api_id": api_id,
            "masked_hash": masked,
            "chat_id": chat_id,
        })
    finally:
        conn.close()


@app.route("/telegram/messages", methods=["GET"])
def telegram_messages():
    """Fetch the 25 most recent messages (across all sub-chat topics) via Telethon."""
    if not telegram_feature_enabled():
        return jsonify({"error": "Telegram features are disabled.", "enabled": False, "messages": []}), 404
    if "user" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    conn = get_db_connection()
    try:
        api_id_str = get_setting(conn, "telegram_api_id", os.getenv("TELEGRAM_API_ID", "")).strip()
        api_hash = get_setting(conn, "telegram_api_hash", os.getenv("TELEGRAM_API_HASH", "")).strip()
        target_chat_raw = get_setting(conn, "telegram_chat_id", os.getenv("TELEGRAM_CHAT_ID", "")).strip()
        topic_filter = get_setting(conn, "telegram_topic_filter", "5, 6").strip()
    finally:
        conn.close()

    session_file = TG_SESSION_PATH + ".session"
    if not api_id_str or not api_hash or not os.path.exists(session_file):
        return jsonify({
            "configured": False,
            "messages": [],
            "error": "Telegram personal session not authorized yet. Run the 1-time login command in Terminal.",
        })

    import asyncio
    from telethon import TelegramClient
    try:
        from telethon.tl.functions.messages import GetForumTopicsByIDRequest
    except ImportError:
        try:
            from telethon.tl.functions.channels import GetForumTopicsByIDRequest
        except ImportError:
            GetForumTopicsByIDRequest = None

    async def _fetch():
        client = TelegramClient(TG_SESSION_PATH, int(api_id_str), api_hash)
        await client.connect()
        try:
            if not await client.is_user_authorized():
                return {"authorized": False, "messages": [], "chat_title": ""}

            entity = await client.get_entity(_parse_target_chat(target_chat_raw))
            chat_title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(target_chat_raw)

            parts = [p.strip() for p in topic_filter.split(",") if p.strip()] if topic_filter else []
            numeric_topic_ids = [int(p) for p in parts if p.isdigit()] if (parts and all(p.isdigit() for p in parts)) else []

            msg_topic_override = {}
            if numeric_topic_ids:
                seen_ids = set()
                raw_msgs = []
                for tid in numeric_topic_ids:
                    batch = await client.get_messages(entity, limit=25, reply_to=tid)
                    for m in batch:
                        if m.id not in seen_ids:
                            seen_ids.add(m.id)
                            msg_topic_override[m.id] = tid
                            raw_msgs.append(m)
                raw_msgs.sort(key=lambda m: (m.date.timestamp() if getattr(m, "date", None) else 0, m.id), reverse=True)
            else:
                raw_msgs = await client.get_messages(entity, limit=120 if topic_filter else 25)

            topic_ids = set(numeric_topic_ids)
            for m in raw_msgs:
                rto = getattr(m, "reply_to", None)
                if rto and getattr(rto, "forum_topic", False):
                    tid = getattr(rto, "reply_to_top_id", None) or getattr(rto, "reply_to_msg_id", None)
                    if tid:
                        topic_ids.add(int(tid))

            topic_names = {1: "General"}
            if GetForumTopicsByIDRequest and topic_ids and getattr(entity, "forum", False):
                try:
                    res = await client(GetForumTopicsByIDRequest(channel=entity, topics=list(topic_ids)))
                    for t in getattr(res, "topics", []):
                        tid = getattr(t, "id", None)
                        ttitle = getattr(t, "title", None)
                        if tid and ttitle:
                            topic_names[int(tid)] = ttitle
                except Exception:
                    pass

            formatted = []
            for m in raw_msgs:
                text = (getattr(m, "message", None) or "").strip()
                if not text:
                    if getattr(m, "photo", None):
                        text = "[Photo]"
                    elif getattr(m, "document", None) or getattr(m, "video", None):
                        text = "[Media / File]"
                    else:
                        continue

                sender = await m.get_sender()
                if sender:
                    sname = (
                        " ".join(filter(None, [getattr(sender, "first_name", None), getattr(sender, "last_name", None)]))
                        or getattr(sender, "title", None)
                        or getattr(sender, "username", None)
                        or "Member"
                    )
                else:
                    sname = chat_title

                topic_label = ""
                rto = getattr(m, "reply_to", None)
                if rto and getattr(rto, "forum_topic", False):
                    tid = getattr(rto, "reply_to_top_id", None) or getattr(rto, "reply_to_msg_id", None)
                    if tid:
                        topic_label = topic_names.get(int(tid), f"Topic #{tid}")
                elif getattr(entity, "forum", False):
                    topic_label = "General"

                if numeric_topic_ids:
                    tid = msg_topic_override.get(m.id, numeric_topic_ids[0])
                    topic_label = topic_names.get(tid, f"Topic #{tid}")
                elif topic_filter:
                    tl_low = (topic_label or "").lower()
                    tf_low = topic_filter.lower()
                    if tf_low not in tl_low and tl_low not in tf_low:
                        continue

                dt_local = m.date.astimezone() if getattr(m, "date", None) else None
                time_label = dt_local.strftime("%b %d, %I:%M %p") if dt_local else ""

                formatted.append({
                    "id": int(m.id),
                    "chat_id": str(target_chat_raw),
                    "chat_title": f"{chat_title} · {topic_label}" if topic_label else chat_title,
                    "sender_name": sname,
                    "text": text,
                    "time_label": time_label,
                })
                if len(formatted) >= 25:
                    break

            return {"authorized": True, "messages": formatted, "chat_title": chat_title}
        finally:
            await client.disconnect()

    with _TG_LOCK:
        try:
            result = asyncio.run(_fetch())
        except Exception as e:
            return jsonify({
                "configured": True,
                "messages": [],
                "warning": f"Telegram sync error: {e}",
                "checked_at": datetime.now().strftime("%I:%M:%S %p").lstrip("0"),
            })

    if not result.get("authorized"):
        return jsonify({
            "configured": False,
            "messages": [],
            "error": "Telegram session expired or not logged in yet.",
        })

    msgs = result["messages"]
    return jsonify({
        "configured": True,
        "messages": msgs,
        "latest_id": msgs[0]["id"] if msgs else 0,
        "filter_chat_id": target_chat_raw,
        "warning": "",
        "checked_at": datetime.now().strftime("%I:%M:%S %p").lstrip("0"),
    })


@app.route("/finance/summary", methods=["GET"])
def finance_summary():
    """Return monthly revenue vs XUI credit spend summary, run-rate, and recent ledger entries (admin only)."""
    filter_month = (request.args.get("month") or "").strip()
    filter_type = (request.args.get("type") or "all").strip().lower()
    try:
        months_back = max(1, min(24, int(request.args.get("months_back", 6))))
    except (TypeError, ValueError):
        months_back = 6

    conn = get_db_connection()
    try:
        data = build_finance_summary(
            conn,
            months_back=months_back,
            filter_month=filter_month,
            filter_type=filter_type,
        )
        return jsonify(data)
    finally:
        conn.close()


@app.route("/finance/entry", methods=["POST"])
def finance_add_entry():
    """Record a manual revenue payment or XUI credit spend entry (admin only)."""
    payload = request.get_json(silent=True) or request.form
    entry_type = (payload.get("entry_type") or "revenue").strip().lower()
    if entry_type not in ("revenue", "credit_spend"):
        return jsonify({"error": "Invalid entry_type; expected 'revenue' or 'credit_spend'."}), 400

    raw_date = (payload.get("entry_date") or "").strip()
    if raw_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", raw_date):
        return jsonify({"error": "entry_date must be YYYY-MM-DD."}), 400
    entry_date_str = raw_date or date.today().isoformat()

    try:
        months = max(1, int(payload.get("months") or 1))
    except (TypeError, ValueError):
        months = 1
    try:
        connections = max(1, int(payload.get("connections") or 1))
    except (TypeError, ValueError):
        connections = 1

    sub_id_raw = payload.get("subscriber_id")
    subscriber_id = None
    if sub_id_raw not in (None, ""):
        try:
            subscriber_id = int(sub_id_raw)
        except (TypeError, ValueError):
            subscriber_id = None

    userid = (payload.get("userid") or "").strip()[:64]
    customer_name = (payload.get("customer_name") or "").strip()[:120]
    method = (payload.get("method") or ("XUI Sync" if entry_type == "credit_spend" else "PayPal")).strip()[:32]
    notes = (payload.get("notes") or "").strip()[:255]

    conn = get_db_connection()
    try:
        cfg = get_finance_config(conn)
        if subscriber_id and (not customer_name or not userid):
            cur = conn.cursor(dictionary=True)
            cur.execute(f"SELECT firstname, lastname, userid, connections FROM {TABLE} WHERE id=%s", (subscriber_id,))
            sub_row = cur.fetchone()
            cur.close()
            if sub_row:
                if not customer_name:
                    customer_name = f"{sub_row.get('firstname', '')} {sub_row.get('lastname', '')}".strip()
                if not userid:
                    userid = (sub_row.get("userid") or "").strip()
                if payload.get("connections") in (None, ""):
                    connections = int(sub_row.get("connections") or 1)

        if entry_type == "credit_spend":
            credits_used = _parse_money(payload.get("credits_used"), float(months))
            default_amt = round(credits_used * cfg["credit_cost"], 2)
            amount = _parse_money(payload.get("amount"), default_amt) if payload.get("amount") not in (None, "") else default_amt
        else:
            credits_used = 0.0
            default_amt = default_price_for_plan(cfg, months, connections)
            amount = _parse_money(payload.get("amount"), default_amt) if payload.get("amount") not in (None, "") else default_amt

        if amount <= 0 and credits_used <= 0:
            return jsonify({"error": "Amount or credits must be greater than zero."}), 400

        record_finance_entry(
            conn,
            entry_type=entry_type,
            amount=amount,
            credits_used=credits_used,
            entry_date=entry_date_str,
            subscriber_id=subscriber_id,
            userid=userid,
            customer_name=customer_name,
            months=months,
            connections=connections,
            method=method,
            source="manual",
            notes=notes,
        )
        log_event(
            "System / Auth",
            "Recorded Finance Entry",
            f"{entry_type}: {cfg['currency']} {amount:.2f}"
            + (f" ({credits_used:g} cr)" if credits_used else "")
            + (f" — {customer_name or userid}" if (customer_name or userid) else ""),
            conn=conn,
        )
        return jsonify({"ok": True})
    finally:
        conn.close()


@app.route("/finance/entry/<int:entry_id>/delete", methods=["POST"])
def finance_delete_entry(entry_id):
    """Delete a ledger entry by ID (admin only)."""
    conn = get_db_connection()
    try:
        ensure_finance_ledger_table(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT id, entry_type, amount, credits_used, customer_name, userid FROM finance_ledger WHERE id=%s", (entry_id,))
        row = cur.fetchone()
        if not row:
            cur.close()
            return jsonify({"error": "Entry not found."}), 404
        cur.execute("DELETE FROM finance_ledger WHERE id=%s", (entry_id,))
        conn.commit()
        cur.close()
        log_event(
            "System / Auth",
            "Deleted Finance Entry",
            f"#{entry_id} ({row.get('entry_type')}: {row.get('amount')}, {row.get('customer_name') or row.get('userid') or 'unassigned'})",
            conn=conn,
        )
        return jsonify({"ok": True})
    finally:
        conn.close()


@app.route("/finance/settings", methods=["POST"])
def finance_save_settings():
    """Save default plan rates, credit unit cost, and auto-log toggle (admin only)."""
    payload = request.get_json(silent=True) or request.form
    currency = (payload.get("currency") or "CAD").strip().upper()
    if currency not in ("CAD", "USD", "EUR", "GBP"):
        currency = "CAD"

    auto_raw = payload.get("auto_log_revenue")
    if isinstance(auto_raw, bool):
        auto_str = "true" if auto_raw else "false"
    else:
        auto_str = "true" if str(auto_raw or "").strip().lower() in ("1", "true", "yes", "on") else "false"

    conn = get_db_connection()
    try:
        set_setting(conn, "finance_currency", currency)
        set_setting(conn, "finance_credit_cost", f"{_parse_money(payload.get('credit_cost'), FINANCE_DEFAULTS['credit_cost']):.2f}")
        set_setting(conn, "finance_price_1m_1", f"{_parse_money(payload.get('price_1m_1'), FINANCE_DEFAULTS['price_1m_1']):.2f}")
        set_setting(conn, "finance_price_1m_multi", f"{_parse_money(payload.get('price_1m_multi'), FINANCE_DEFAULTS['price_1m_multi']):.2f}")
        set_setting(conn, "finance_price_3m_1", f"{_parse_money(payload.get('price_3m_1'), FINANCE_DEFAULTS['price_3m_1']):.2f}")
        set_setting(conn, "finance_price_3m_multi", f"{_parse_money(payload.get('price_3m_multi'), FINANCE_DEFAULTS['price_3m_multi']):.2f}")
        set_setting(conn, "finance_price_12m_1", f"{_parse_money(payload.get('price_12m_1'), FINANCE_DEFAULTS['price_12m_1']):.2f}")
        set_setting(conn, "finance_price_12m_multi", f"{_parse_money(payload.get('price_12m_multi'), FINANCE_DEFAULTS['price_12m_multi']):.2f}")
        set_setting(conn, "finance_auto_log_revenue", auto_str)
        log_event("System / Auth", "Updated Finance Settings", f"Currency {currency}, credit cost {_parse_money(payload.get('credit_cost'), FINANCE_DEFAULTS['credit_cost']):.2f}, auto_log={auto_str}", conn=conn)
        return jsonify({"ok": True, "config": get_finance_config(conn)})
    finally:
        conn.close()


def get_app_build_info():
    """Deploy identity for About — prefer OpenShift build env, then generic commit env."""
    commit = (
        (os.getenv("OPENSHIFT_BUILD_COMMIT") or "").strip()
        or (os.getenv("SOURCE_GIT_COMMIT") or "").strip()
        or (os.getenv("GIT_COMMIT") or "").strip()
    )
    short = commit[:12] if commit else ""
    ref = (
        (os.getenv("OPENSHIFT_BUILD_REFERENCE") or "").strip()
        or (os.getenv("SOURCE_GIT_REF") or "").strip()
        or (os.getenv("GIT_REF") or "").strip()
        or "unknown"
    )
    build_name = (os.getenv("OPENSHIFT_BUILD_NAME") or "").strip()
    build_ns = (os.getenv("OPENSHIFT_BUILD_NAMESPACE") or "").strip()
    source = (os.getenv("OPENSHIFT_BUILD_SOURCE") or "").strip()
    platform = "openshift" if (build_name or os.getenv("KUBERNETES_SERVICE_HOST")) else "local"
    return {
        "app": "Subscriber Manager",
        "platform": platform,
        "commit": commit or None,
        "commit_short": short or "unknown",
        "ref": ref,
        "build_name": build_name or None,
        "build_namespace": build_ns or None,
        "source_repo": source or None,
    }


@app.route("/about", methods=["GET"])
def app_about():
    """Admin About panel — commit / build identity for verifying GitOps rollouts."""
    return jsonify(get_app_build_info())


@app.route("/livez", methods=["GET"])
def livez():
    """Process liveness — no DB dependency (MariaDB blips must not kill the web pod)."""
    return jsonify({"status": "ok"}), 200


@app.route("/healthz", methods=["GET"])
def healthz():
    """Readiness probe — requires a working DB connection."""
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()
        return jsonify({"status": "ok", "db": "up"}), 200
    except Exception as e:
        return jsonify({"status": "degraded", "db": "down", "error": str(e)}), 503
    finally:
        if conn:
            conn.close()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
