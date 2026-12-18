"""API tests (Phase 3): TestClient + FakeAdapter-backed poller, manual execution."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from fake_adapter import FakeAdapter, _msg
from modem_manager.api import create_app
from modem_manager.poller import ModemPoller, PollSettings
from modem_manager.store import Store

TOKEN = "test-token-123"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def env(tmp_path):
    store = Store(tmp_path / "archive.db")
    fake = FakeAdapter("modem-1")
    poller = ModemPoller(
        store, fake, PollSettings(page_size=2, send_spacing_seconds=0)
    )
    poller.cycle_once(force_full=True)  # device_info + archive seed data
    app = create_app(
        store, {"modem-1": poller}, TOKEN,
        alert_recipients=["+15550001001"],
    )
    return store, fake, poller, TestClient(app)


def test_auth_required_and_bearer(env) -> None:
    _store, _fake, _poller, client = env
    assert client.get("/messages").status_code == 401
    assert client.get("/messages", headers=AUTH).status_code == 200
    assert client.get("/messages", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_cookie_login_flow(env) -> None:
    _store, _fake, _poller, client = env
    bad = client.post("/auth/login", json={"token": "nope"})
    assert bad.status_code == 401
    ok = client.post("/auth/login", json={"token": TOKEN})
    assert ok.status_code == 200
    assert "mm_session" in ok.cookies
    assert client.get("/modems").status_code == 200  # cookie auth


def test_health_open_and_modems_shape(env) -> None:
    _store, _fake, _poller, client = env
    health = client.get("/health").json()
    assert health["status"] == "ok"
    assert health["modems"][0]["id"] == "modem-1"
    modems = client.get("/modems", headers=AUTH).json()["modems"]
    assert modems[0]["model"] == "FakeModem 3000"
    assert modems[0]["capabilities"]["supports_send"] is True
    assert "password" not in str(modems).lower()


def test_message_search_and_raw(env) -> None:
    _store, _fake, _poller, client = env
    data = client.get("/messages?q=invoice", headers=AUTH).json()
    assert data["total"] == 1
    msg = data["messages"][0]
    assert msg["box"] == "inbox"
    detail = client.get(f"/messages/{msg['id']}?raw=true", headers=AUTH).json()
    assert detail["raw_capture"] is None  # fake carries no captures
    assert detail["raw_element"] is None
    missing = client.get("/messages/99999", headers=AUTH)
    assert missing.status_code == 404


def test_send_flow_with_idempotency(env) -> None:
    _store, fake, poller, client = env
    payload = {
        "instance": "modem-1",
        "to": "+15550001001",
        "message": "deploy done",
        "idempotency_key": "deploy-42",
    }
    first = client.post("/sms/send", json=payload, headers=AUTH)
    assert first.status_code == 202
    replay = client.post("/sms/send", json=payload, headers=AUTH)
    assert replay.json()["command_id"] == first.json()["command_id"]

    poller.process_commands_once()
    cmd = client.get(f"/commands/{first.json()['command_id']}", headers=AUTH).json()
    assert cmd["status"] == "success"
    assert fake.sent == [(["+15550001001"], "deploy done")]  # sent exactly once
    sent = client.get("/messages?box=sent&q=deploy", headers=AUTH).json()
    assert sent["total"] == 1


def test_send_validation_never_echoes_values(env) -> None:
    _store, _fake, _poller, client = env
    res = client.post(
        "/sms/send",
        json={"instance": "modem-1", "to": "+15550001001", "message": ""},
        headers=AUTH,
    )
    assert res.status_code == 422
    assert "message" in res.json()["error"]["message"]
    assert "+15550001001" not in res.text


def test_unknown_instance_404(env) -> None:
    _store, _fake, _poller, client = env
    res = client.post(
        "/sms/send",
        json={"instance": "ghost", "to": "+1", "message": "x"},
        headers=AUTH,
    )
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "not_found"


def test_ussd_interactive_flow(env) -> None:
    _store, _fake, poller, client = env
    started = client.post(
        "/ussd", json={"instance": "modem-1", "code": "*123#"}, headers=AUTH
    )
    assert started.status_code == 202
    run_id = started.json()["run_id"]
    poller.process_commands_once()
    run = client.get(f"/ussd/{run_id}", headers=AUTH).json()
    assert run["status"] == "running"

    replied = client.post(
        f"/ussd/{run_id}/reply", json={"text": "1"}, headers=AUTH
    )
    assert replied.status_code == 202
    poller.process_commands_once()
    run = client.get(f"/ussd/{run_id}", headers=AUTH).json()
    assert run["status"] == "success"
    assert run["final_text"] == "Fake balance: 0.00"
    assert [s["type"] for s in run["steps"]] == ["send", "result", "reply", "result"]


def test_stk_run_flow(env) -> None:
    _store, _fake, poller, client = env
    started = client.post(
        "/stk/run",
        json={
            "instance": "modem-1",
            "script": [{"action": "select", "value": "Balance"}],
        },
        headers=AUTH,
    )
    assert started.status_code == 202
    poller.process_commands_once()
    run = client.get(f"/stk/{started.json()['run_id']}", headers=AUTH).json()
    assert run["status"] == "success"
    assert [s["cmd_type"] for s in run["steps"]] == [0, 1, 99]
    assert run["steps"][0]["items"] == ["Balance", "Help"]


def test_conversation_read_overlay(env) -> None:
    store, _fake, _poller, client = env
    store.upsert_message(
        "modem-1",
        _msg("49999", "inbox", "+15550001111", "overlay probe", "2026-01-01 00:00:00", None, False),
    )
    first = client.get("/conversations", params={"instance": "modem-1"}, headers=AUTH).json()
    mine = next(c for c in first["conversations"] if c["phone"] == "+15550001111")
    assert mine["unread"] == 1
    res = client.post(
        "/conversations/read",
        json={"instance": "modem-1", "phone": "+15550001111"},
        headers=AUTH,
    )
    assert res.status_code == 200 and res.json()["updated"] == 1
    convs = client.get("/conversations", params={"instance": "modem-1"}, headers=AUTH).json()["conversations"]
    mine = next(c for c in convs if c["phone"] == "+15550001111")
    assert mine["unread"] == 0
    assert client.get("/conversations", params={"instance": "modem-1"}, headers=AUTH).json()["unread_total"] < first["unread_total"]
    msgs = client.get(
        "/messages", params={"instance": "modem-1", "phone": "+15550001111"}, headers=AUTH
    ).json()["messages"]
    assert msgs and all(m["read"] and not m["modem_read"] for m in msgs)


def test_conversation_read_up_to_message_id(env) -> None:
    store, _fake, _poller, client = env
    store.upsert_message(
        "modem-1",
        _msg("49998", "inbox", "+155****2222", "first", "2026-01-01 00:00:00", None, False),
    )
    first_id = client.get(
        "/messages", params={"instance": "modem-1", "phone": "+155****2222"}, headers=AUTH
    ).json()["messages"][0]["id"]
    store.upsert_message(
        "modem-1",
        _msg("49997", "inbox", "+155****2222", "second arrived later", "2026-01-02 00:00:00", None, False),
    )
    res = client.post(
        "/conversations/read",
        json={"instance": "modem-1", "phone": "+155****2222", "up_to_message_id": first_id},
        headers=AUTH,
    )
    assert res.status_code == 200 and res.json()["updated"] == 1
    msgs = {
        m["id"]: m
        for m in client.get(
            "/messages", params={"instance": "modem-1", "phone": "+155****2222"}, headers=AUTH
        ).json()["messages"]
    }
    assert msgs[first_id]["read"] is True
    newer = next(m for mid, m in msgs.items() if mid != first_id)
    assert newer["read"] is False


def test_poll_now_endpoint(env) -> None:
    _store, _fake, poller, client = env
    res = client.post("/modems/poll-now", headers=AUTH)
    assert res.status_code == 200
    commands = res.json()["commands"]
    assert commands and commands[0]["instance_id"] == "modem-1"
    poller.process_commands_once()
    cmd = client.get(f"/commands/{commands[0]['command_id']}", headers=AUTH).json()
    assert cmd["status"] == "success"


def test_contacts_endpoint(env) -> None:
    store, _fake, _poller, client = env
    store.replace_phonebook("modem-1", [{"number": "+15550009999", "name": "Bob"}])
    body = client.get("/contacts", headers=AUTH).json()
    assert body["contacts"][0]["name"] == "Bob"
    assert client.get("/contacts").status_code == 401


def test_health_reports_down_when_poll_stale(tmp_path) -> None:
    store = Store(tmp_path / "h.db")
    poller = ModemPoller(store, FakeAdapter("modem-1"), PollSettings())
    client = TestClient(create_app(store, {"modem-1": poller}, "token123"))
    body = client.get("/health").json()
    assert body["modems"][0]["up"] is False  # never polled -> not fresh


def test_cleanup_modem_copies_endpoint(env) -> None:
    store, _fake, poller, client = env
    assert store.present_modem_indexes("modem-1")
    res = client.post("/modems/modem-1/cleanup", headers=AUTH)
    assert res.status_code == 202
    cmd_id = res.json()["command_id"]
    cmd = {}
    for _ in range(100):
        poller.process_commands_once()  # env poller runs manually
        cmd = client.get(f"/commands/{cmd_id}", headers=AUTH).json()
        if cmd["status"] in ("success", "error"):
            break
        time.sleep(0.01)
    assert cmd["status"] == "success"
    assert store.present_modem_indexes("modem-1") == []


def test_stk_session_flow(env) -> None:
    _store, _fake, poller, client = env
    started = client.post("/stk/session/start", json={"instance": "modem-1"}, headers=AUTH)
    assert started.status_code == 202
    sid = started.json()["session_id"]
    poller.process_commands_once()
    session = client.get(f"/stk/session/{sid}", headers=AUTH).json()
    assert session["status"] == "active"
    assert session["kind"] == "menu"
    assert session["items"] == ["Balance", "Help"]
    act = client.post(
        f"/stk/session/{sid}/action", json={"action": "select", "index": 1}, headers=AUTH
    )
    assert act.status_code == 202
    poller.process_commands_once()
    session = client.get(f"/stk/session/{sid}", headers=AUTH).json()
    assert session["kind"] == "display"
    latest = client.get("/stk/session/latest?instance=modem-1", headers=AUTH).json()
    assert latest["id"] == sid


def test_delete_modem_copy_endpoint(env) -> None:
    store, fake, poller, client = env
    msgs = client.get("/messages?box=inbox&limit=1", headers=AUTH).json()["messages"]
    target = msgs[0]
    res = client.post(
        f"/messages/{target['id']}/delete-modem-copy", json={}, headers=AUTH
    )
    assert res.status_code == 202
    poller.process_commands_once()
    after = client.get(f"/messages/{target['id']}", headers=AUTH).json()
    assert after["present_on_modem"] is False  # archive row remains
    assert fake.get_sms_count("inbox") == 2


def test_alertmanager_webhook_firing_and_resolved(env) -> None:
    _store, fake, poller, client = env
    payload = {
        "alerts": [
            {
                "status": "firing",
                "fingerprint": "abc123",
                "labels": {"alertname": "ModemDown"},
                "annotations": {"summary": "modem-1 unreachable"},
            },
            {
                "status": "resolved",
                "fingerprint": "def456",
                "labels": {"alertname": "ModemDown"},
                "annotations": {"summary": "modem-1 unreachable"},
            },
        ]
    }
    res = client.post("/webhooks/alertmanager", json=payload, headers=AUTH)
    assert res.status_code == 202
    body = res.json()
    assert body["firing"] == 1
    assert body["queued"] == 1
    assert body["resolved_skipped"] == 1

    # Replayed firing alert dedupes by fingerprint.
    replay = client.post("/webhooks/alertmanager", json=payload, headers=AUTH)
    assert replay.json()["queued"] == 0
    assert replay.json()["deduplicated"] == 1

    poller.process_commands_once()
    assert fake.sent == [(["+15550001001"], "ModemDown: modem-1 unreachable")]


def test_ui_served(env) -> None:
    _store, _fake, _poller, client = env
    page = client.get("/")
    assert page.status_code == 200
    assert "modem-manager" in page.text
    assert client.get("/static/app.js").status_code == 200


def test_message_contacts_and_phone_filter(env) -> None:
    _store, _fake, _poller, client = env
    contacts = client.get("/messages/contacts", headers=AUTH).json()
    assert "+15550001001" in contacts["phones"]
    filtered = client.get(
        "/conversations?phone=%2B15550001001", headers=AUTH
    ).json()
    assert filtered["total"] >= 1
    assert all(c["phone"] == "+15550001001" for c in filtered["conversations"])
