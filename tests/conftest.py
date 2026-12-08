"""
Shared fixtures for Subscriber Manager regression tests.

Env vars are set before importing `app` so module-level auth constants pick them up.
DB access is faked so tests do not need a live MySQL container.
"""

from __future__ import annotations

import os
import re
from datetime import date, timedelta
from typing import Any

import pytest

# --- test credentials / config (must precede app import; load_dotenv won't override) ---
os.environ["ADMIN_USER"] = "admin"
os.environ["ADMIN_PASSWORD"] = "test-admin-pass"
os.environ["ADMIN_PASSWORD_HASH"] = ""
os.environ["STAFF_USER"] = "ryan"
os.environ["STAFF_PASSWORD"] = "test-staff-pass"
os.environ["STAFF_PASSWORD_HASH"] = ""
os.environ["TEST_SERVICE_USER"] = "testplayer"
os.environ["TEST_SERVICE_PASSWORD"] = "testplayer-pass"
os.environ["WEBPLAYER_URL"] = "https://iptvottawa.ca/webplayer"
os.environ["TEST_SERVICE_LANDING_URL"] = (
    "https://iptvottawa.ca/webplayer/live?sort=number&category=88&filter=all"
)
os.environ["TABLE_NAME"] = "subscribers"
os.environ["XUI_ENABLED"] = "true"
os.environ["XUI_PHPSESSID"] = "test-phpsessid"
os.environ["STALE_XUI_MONTHS"] = "3"
os.environ["STALE_DELETE_NOTICE_DAYS"] = "14"
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_PORT", "3306")
os.environ.setdefault("DB_USER", "test")
os.environ.setdefault("DB_PASSWORD", "test")
os.environ.setdefault("DB_NAME", "video_service")

import app as app_module  # noqa: E402


class FakeCursor:
    def __init__(self, store: "FakeStore", dictionary: bool = False):
        self.store = store
        self.dictionary = dictionary
        self._result: list[Any] = []
        self.rowcount: int = 0

    def execute(self, query, params=None):
        params = params or ()
        sql = " ".join(str(query).split())
        low = sql.lower()
        self.rowcount = 0

        if low.startswith("create table"):
            self._result = []
            return

        if "insert into event_logs" in low:
            self.store.events.append(
                {
                    "category": params[0] if len(params) > 0 else "",
                    "action": params[1] if len(params) > 1 else "",
                    "actor": params[2] if len(params) > 2 else "",
                    "details": params[4] if len(params) > 4 else "",
                }
            )
            self._result = []
            return

        if "delete from event_logs" in low:
            self._result = []
            return

        if "insert into finance_ledger" in low:
            next_id = (max((r["id"] for r in self.store.finance_ledger), default=0) + 1)
            self.store.finance_ledger.append(
                {
                    "id": next_id,
                    "entry_date": params[0],
                    "entry_type": params[1],
                    "subscriber_id": params[2],
                    "userid": params[3],
                    "customer_name": params[4],
                    "months": params[5],
                    "connections": params[6],
                    "credits_used": params[7],
                    "amount": params[8],
                    "method": params[9],
                    "source": params[10],
                    "notes": params[11],
                    "actor": params[12],
                }
            )
            self.rowcount = 1
            self._result = []
            return

        if "from finance_ledger" in low:
            rows = list(self.store.finance_ledger)
            if "where id=%s" in low and params:
                target_id = int(params[0])
                rows = [r for r in rows if r["id"] == target_id]
            else:
                rows.sort(key=lambda r: (str(r.get("entry_date") or ""), r["id"]), reverse=True)
            self._result = [dict(r) for r in rows] if self.dictionary else [
                tuple(r.values()) for r in rows
            ]
            return

        if "delete from finance_ledger" in low and "where id=%s" in low and params:
            target_id = int(params[0])
            before = len(self.store.finance_ledger)
            self.store.finance_ledger = [r for r in self.store.finance_ledger if r["id"] != target_id]
            self.rowcount = before - len(self.store.finance_ledger)
            self._result = []
            return

        if "from app_settings" in low and "select setting_value" in low:
            key = params[0] if params else ""
            val = self.store.settings.get(key)
            if val is None:
                self._result = []
            else:
                self._result = [{"setting_value": val}] if self.dictionary else [(val,)]
            return

        if "insert into app_settings" in low:
            # INSERT ... ON DUPLICATE KEY UPDATE — params typically (key, value, value)
            if len(params) >= 2:
                self.store.settings[params[0]] = params[1]
            self._result = []
            return

        if low.startswith("update subscribers set expirydate=%s where lower(trim(userid))=lower(%s)") and len(params) >= 2:
            new_exp, uid = params[0], str(params[1]).strip().lower()
            count = 0
            for r in self.store.subscribers:
                if (r.get("userid") or "").strip().lower() == uid:
                    r["expirydate"] = new_exp
                    count += 1
            self.rowcount = count
            self._result = []
            return

        if low.startswith("update subscribers set expirydate=%s where id=%s") and len(params) >= 2:
            new_exp, sub_id = params[0], int(params[1])
            count = 0
            for r in self.store.subscribers:
                if r["id"] == sub_id:
                    r["expirydate"] = new_exp
                    count += 1
            self.rowcount = count
            self._result = []
            return

        if re.search(r"from\s+subscribers\b", low):
            rows = list(self.store.subscribers)
            if "where id=%s" in low and params:
                target_id = int(params[0])
                rows = [r for r in rows if r["id"] == target_id]
            elif "where id in (" in low and params:
                id_set = {int(p) for p in params}
                rows = [r for r in rows if r["id"] in id_set]
            elif "lower(trim(userid))=lower(%s)" in low and params:
                uid = str(params[0]).strip().lower()
                rows = [r for r in rows if (r.get("userid") or "").strip().lower() == uid]
            if "userid is not null" in low:
                rows = [r for r in rows if (r.get("userid") or "").strip()]
            if "like %s" in low and params:
                needle = str(params[0]).strip("%").lower()
                rows = [
                    r
                    for r in rows
                    if needle
                    in " ".join(
                        str(r.get(k) or "").lower()
                        for k in ("firstname", "lastname", "email", "userid", "notes")
                    )
                ]
            self._result = [dict(r) for r in rows] if self.dictionary else [
                tuple(r.values()) for r in rows
            ]
            return

        if "select" in low:
            self._result = []
            return

        self._result = []

    def fetchall(self):
        return list(self._result)

    def fetchone(self):
        return self._result[0] if self._result else None

    def close(self):
        pass


class FakeConnection:
    def __init__(self, store: "FakeStore"):
        self.store = store

    def cursor(self, dictionary=False):
        return FakeCursor(self.store, dictionary=dictionary)

    def commit(self):
        pass

    def close(self):
        pass


class FakeStore:
    def __init__(self):
        today = date.today()
        self.settings: dict[str, str] = {
            "xui_phpsessid": os.environ["XUI_PHPSESSID"],
            "xui_enabled": "true",
            "xui_cached_credits": "12",
            "stale_xui_notices": "{}",
        }
        self.events: list[dict] = []
        self.finance_ledger: list[dict] = []
        self.subscribers: list[dict] = [
            {
                "id": 1,
                "firstname": "Alice",
                "lastname": "Active",
                "email": "alice@example.com",
                "userid": "alice01",
                "expirydate": (today + timedelta(days=40)).isoformat(),
                "connections": 1,
                "notes": "",
            },
            {
                "id": 2,
                "firstname": "Bob",
                "lastname": "Expiring",
                "email": "bob@example.com",
                "userid": "bob02",
                "expirydate": (today + timedelta(days=5)).isoformat(),
                "connections": 1,
                "notes": "",
            },
            {
                "id": 3,
                "firstname": "Cara",
                "lastname": "NoEmail",
                "email": "",
                "userid": "staleuser1",
                "expirydate": (today - timedelta(days=120)).isoformat(),
                "connections": 1,
                "notes": "expired local",
            },
            {
                "id": 4,
                "firstname": "Dan",
                "lastname": "StaleMail",
                "email": "dan@example.com",
                "userid": "staleuser2",
                "expirydate": (today - timedelta(days=200)).isoformat(),
                "connections": 2,
                "notes": "",
            },
        ]

    def connection(self):
        return FakeConnection(self)


@pytest.fixture
def store():
    return FakeStore()


@pytest.fixture
def app(store, monkeypatch):
    app_module.app.config.update(
        TESTING=True,
        SECRET_KEY="test-secret-key",
    )
    app_module.app.secret_key = "test-secret-key"

    def _fake_get_db():
        return store.connection()

    monkeypatch.setattr(app_module, "get_db_connection", _fake_get_db)
    return app_module.app


@pytest.fixture
def client(app):
    return app.test_client()


def _login(client, username, password):
    return client.post(
        "/login",
        data={"username": username, "password": password, "remember_me": "on"},
        follow_redirects=False,
    )


@pytest.fixture
def admin_client(client):
    resp = _login(client, "admin", "test-admin-pass")
    assert resp.status_code in (302, 303)
    return client


@pytest.fixture
def staff_client(client):
    resp = _login(client, "ryan", "test-staff-pass")
    assert resp.status_code in (302, 303)
    return client
