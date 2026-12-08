"""Renewal reminder-sent indicator (rolling 30 days)."""

import json
from datetime import datetime, timedelta

import app as app_module


def test_mark_reminded_persists(admin_client, store):
    resp = admin_client.post(
        "/subscribers/mark-reminded",
        json={"ids": [2, 2, "2", 999]},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["count"] == 1
    assert data["ids"] == [2]

    reminder_map = json.loads(store.settings["renewal_reminders"])
    assert "2" in reminder_map
    assert reminder_map["2"]["userid"] == "bob02"
    assert reminder_map["2"]["email"] == "bob@example.com"
    assert reminder_map["2"]["reminded_at"]


def test_mark_reminded_requires_auth(client):
    resp = client.post("/subscribers/mark-reminded", json={"ids": [2]})
    assert resp.status_code in (401, 302)


def test_mark_reminded_allowed_for_staff(staff_client, store):
    resp = staff_client.post("/subscribers/mark-reminded", json={"ids": [2]})
    assert resp.status_code == 200
    assert "2" in json.loads(store.settings["renewal_reminders"])


def test_index_shows_reminded_chip_within_30_days(admin_client, store):
    recent = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    store.settings["renewal_reminders"] = json.dumps({
        "2": {"reminded_at": recent, "userid": "bob02", "email": "bob@example.com"},
    })
    html = admin_client.get("/").get_data(as_text=True)
    assert "Reminded" in html
    assert 'data-reminder-cell="2"' in html
    assert "/subscribers/mark-reminded" in html or "markSubscribersReminded" in html


def test_index_hides_chip_when_older_than_30_days(admin_client, store):
    old = (datetime.now() - timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")
    store.settings["renewal_reminders"] = json.dumps({
        "2": {"reminded_at": old, "userid": "bob02", "email": "bob@example.com"},
    })
    html = admin_client.get("/").get_data(as_text=True)
    # Expiring bob row should not show Reminded chip for stale timestamp
    assert 'data-reminder-cell="2"' in html
    # Chip only rendered when reminded_recently — ensure that cell has no Reminded span nearby
    # by checking apply helper directly
    sub = {"id": 2}
    app_module._apply_renewal_reminder_flags(
        [sub],
        json.loads(store.settings["renewal_reminders"]),
    )
    assert sub["reminded_recently"] is False
    assert sub["reminder_sent_at"]


def test_prune_drops_entries_older_than_90_days():
    now = datetime(2026, 12, 7, 12, 0, 0)
    reminder_map = {
        "1": {"reminded_at": (now - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")},
        "2": {"reminded_at": (now - timedelta(days=100)).strftime("%Y-%m-%d %H:%M:%S")},
    }
    pruned = app_module._prune_renewal_reminder_map(reminder_map, now=now)
    assert "1" in pruned
    assert "2" not in pruned


def test_quick_extend_clears_reminder_flag(admin_client, store):
    recent = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    store.settings["renewal_reminders"] = json.dumps({
        "2": {"reminded_at": recent, "userid": "bob02", "email": "bob@example.com"},
        "1": {"reminded_at": recent, "userid": "alice01", "email": "alice@example.com"},
    })
    resp = admin_client.post("/extend/2", data={"months": "3"}, follow_redirects=False)
    assert resp.status_code in (302, 303)
    reminder_map = json.loads(store.settings.get("renewal_reminders") or "{}")
    assert "2" not in reminder_map
    assert "1" in reminder_map


def test_active_account_hides_and_clears_reminder_on_index(admin_client, store):
    # Alice is active (expiry ~40d out); seed a reminder that should clear on load
    recent = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    store.settings["renewal_reminders"] = json.dumps({
        "1": {"reminded_at": recent, "userid": "alice01", "email": "alice@example.com"},
        "2": {"reminded_at": recent, "userid": "bob02", "email": "bob@example.com"},
    })
    html = admin_client.get("/").get_data(as_text=True)
    reminder_map = json.loads(store.settings.get("renewal_reminders") or "{}")
    assert "1" not in reminder_map  # active -> cleared
    assert "2" in reminder_map  # still expiring
    # Bob (expiring) can still show the chip; Alice should not
    assert 'data-reminder-cell="2"' in html
