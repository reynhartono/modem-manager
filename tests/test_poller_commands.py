"""Poller command-execution tests with FakeAdapter (Phase 3)."""

from __future__ import annotations

import json

import pytest

from fake_adapter import FakeAdapter
from modem_manager.poller import ModemPoller, PollSettings
from modem_manager.store import Store


@pytest.fixture()
def env(tmp_path):
    store = Store(tmp_path / "archive.db")
    fake = FakeAdapter("modem-1")
    poller = ModemPoller(
        store, fake, PollSettings(page_size=2, send_spacing_seconds=0)
    )
    return poller, store, fake


def enqueue(store, ctype, payload, instance="modem-1"):
    cmd_id, _created = store.enqueue_command(instance, ctype, payload)
    return cmd_id


def test_sms_send_executes_and_archives_sent(env) -> None:
    poller, store, fake = env
    cmd_id = enqueue(
        store, "sms_send",
        {"to": "+15550001001", "message": "deploy done"},
    )
    assert poller.process_commands_once() == 1
    assert store.get_command(cmd_id)["status"] == "success"
    assert fake.sent == [(["+15550001001"], "deploy done")]
    total, rows = store.list_messages(instance="modem-1", box="sent", q="deploy done")
    assert total == 1
    assert rows[0]["phone"] == "+15550001001"


def test_poll_now_command_syncs(env) -> None:
    from fake_adapter import _msg

    poller, store, fake = env
    fake._boxes["inbox"].append(
        _msg("40010", "inbox", "+155****3333", "poll now probe", "2026-01-03 00:00:00", None, False)
    )
    cmd_id = enqueue(store, "poll_now", {})
    assert poller.process_commands_once() == 1
    assert store.get_command(cmd_id)["status"] == "success"
    total, _rows = store.list_messages(instance="modem-1", box="inbox", q="poll now probe")
    assert total == 1


def test_send_spacing_gates_second_send(env) -> None:
    poller, store, fake = env
    poller.settings.send_spacing_seconds = 60
    first = enqueue(store, "sms_send", {"to": "+15550001001", "message": "one"})
    second = enqueue(store, "sms_send", {"to": "+15550001001", "message": "two"})
    assert poller.process_commands_once() == 1
    assert poller.process_commands_once() == 0  # spaced out, still queued
    assert store.get_command(second)["status"] == "queued"
    poller._last_send_at -= 61  # simulate time passing (test-only)
    assert poller.process_commands_once() == 1
    assert len(fake.sent) == 2
    assert store.get_command(first)["status"] == "success"


def test_ussd_interactive_flow(env) -> None:
    poller, store, _fake = env
    run_id = store.create_ussd_run("modem-1", "*123#", status="queued")
    start_cmd = enqueue(
        store, "ussd_start", {"code": "*123#", "run_id": run_id}
    )
    assert poller.process_commands_once() == 1
    assert store.get_command(start_cmd)["status"] == "success"
    run = store.get_ussd_run(run_id)
    assert run["status"] == "running"
    assert "Fake menu" in run["steps_json"]

    reply_cmd = enqueue(store, "ussd_reply", {"run_id": run_id, "text": "1"})
    assert poller.process_commands_once() == 1
    assert store.get_command(reply_cmd)["status"] == "success"
    run = store.get_ussd_run(run_id)
    assert run["status"] == "success"
    assert run["final_text"] == "Fake balance: 0.00"


def test_ussd_empty_result_after_reply_preserves_final(env) -> None:
    poller, store, fake = env
    from modem_manager.adapters.base import UssdPollResult

    seq = [
        UssdPollResult(has_dialog=False, content="Menu"),
        UssdPollResult(has_dialog=False, content=""),
    ]
    fake.ussd_poll = lambda: seq.pop(0)
    run_id = store.create_ussd_run("modem-1", "*888#", status="queued")
    enqueue(store, "ussd_start", {"code": "*888#", "run_id": run_id})
    assert poller.process_commands_once() == 1
    assert store.get_ussd_run(run_id)["final_text"] == "Menu"
    enqueue(store, "ussd_reply", {"run_id": run_id, "text": "8"})
    assert poller.process_commands_once() == 1
    run = store.get_ussd_run(run_id)
    assert run["status"] == "success"
    assert run["final_text"] == "Menu"  # preserved, not wiped by empty result
    assert "no response" in run["error_detail"]
    assert '"type": "error"' in run["steps_json"]


def test_stk_session_lifecycle(env) -> None:
    poller, store, fake = env
    sid = store.create_stk_session("modem-1")
    enqueue(store, "stk_session_start", {"session_id": sid})
    assert poller.process_commands_once() == 1
    row = store.get_stk_session(sid)
    assert row["status"] == "active"
    assert json.loads(row["state_json"])["kind"] == "menu"
    enqueue(store, "stk_session_action", {"session_id": sid, "action": "select", "index": 1})
    poller.process_commands_once()
    state = json.loads(store.get_stk_session(sid)["state_json"])
    assert state["kind"] == "display"
    enqueue(store, "stk_session_action", {"session_id": sid, "action": "ok"})
    poller.process_commands_once()
    row = store.get_stk_session(sid)
    assert row["status"] == "ended"
    assert json.loads(row["state_json"])["kind"] == "ended"


def test_ussd_start_send_failure_marks_run_error(env) -> None:
    poller, store, fake = env

    def boom(code):
        raise RuntimeError("modem rejected code")

    fake.ussd_send = boom
    run_id = store.create_ussd_run("modem-1", "*999#", status="queued")
    cmd = enqueue(store, "ussd_start", {"code": "*999#", "run_id": run_id})
    assert poller.process_commands_once() == 1
    assert store.get_command(cmd)["status"] == "error"
    run = store.get_ussd_run(run_id)
    assert run["status"] == "error"
    assert "modem rejected code" in run["error_detail"]
    assert '"error"' in run["steps_json"]


def test_ussd_reply_after_success(env) -> None:
    poller, store, fake = env
    from modem_manager.adapters.base import UssdPollResult

    seq = [
        UssdPollResult(has_dialog=False, content="Menu: reply 1"),
        UssdPollResult(has_dialog=False, content="Balance 0"),
    ]
    fake.ussd_poll = lambda: seq.pop(0)
    run_id = store.create_ussd_run("modem-1", "*888#", status="queued")
    enqueue(store, "ussd_start", {"code": "*888#", "run_id": run_id})
    assert poller.process_commands_once() == 1
    run = store.get_ussd_run(run_id)
    assert run["status"] == "success"
    assert run["final_text"] == "Menu: reply 1"
    cmd = enqueue(store, "ussd_reply", {"run_id": run_id, "text": "1"})
    assert poller.process_commands_once() == 1
    assert store.get_command(cmd)["status"] == "success"
    run = store.get_ussd_run(run_id)
    assert run["status"] == "success"
    assert run["final_text"] == "Balance 0"
    assert '"reply"' in run["steps_json"]


def test_ussd_first_poll_transient_error_keeps_command_success(env) -> None:
    poller, store, fake = env
    run_id = store.create_ussd_run("modem-1", "*123#", status="queued")
    cmd = enqueue(store, "ussd_start", {"code": "*123#", "run_id": run_id})
    original = fake.ussd_poll
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("dialog not ready")
        return original()

    fake.ussd_poll = flaky
    assert poller.process_commands_once() == 1
    assert store.get_command(cmd)["status"] == "success"
    assert store.get_ussd_run(run_id)["status"] == "running"
    poller.poll_ussd_once()
    run = store.get_ussd_run(run_id)
    assert run["status"] == "running"
    assert "Fake menu" in run["steps_json"]


def test_ussd_new_start_releases_previous_dialog(env) -> None:
    poller, store, _fake = env
    run_id = store.create_ussd_run("modem-1", "*123#", status="queued")
    enqueue(store, "ussd_start", {"code": "*123#", "run_id": run_id})
    poller.process_commands_once()
    assert store.get_ussd_run(run_id)["status"] == "running"
    second_run = store.create_ussd_run("modem-1", "*124#", status="queued")
    second_cmd = enqueue(
        store, "ussd_start", {"code": "*124#", "run_id": second_run}
    )
    assert poller.process_commands_once() == 1
    assert store.get_command(second_cmd)["status"] == "success"
    assert store.get_ussd_run(run_id)["status"] == "released"
    assert store.get_ussd_run(second_run)["status"] == "running"


def test_stk_run_archives_transcript(env) -> None:
    poller, store, _fake = env
    run_id = store.create_stk_run(
        "modem-1", [{"action": "select", "value": "Balance"}]
    )
    cmd_id = enqueue(
        store, "stk_run",
        {"script": [{"action": "select", "value": "Balance"}], "run_id": run_id},
    )
    assert poller.process_commands_once() == 1
    assert store.get_command(cmd_id)["status"] == "success"
    run = store.get_stk_run(run_id)
    assert run["status"] == "success"
    assert [s["cmd_type"] for s in run["steps"]] == [0, 1, 99]
    assert run["steps"][0]["items_json"]


def test_delete_modem_copy(env) -> None:
    poller, store, fake = env
    poller.cycle_once(force_full=True)
    _total, rows = store.list_messages(instance="modem-1", box="inbox", limit=1)
    target = rows[0]
    assert target["present_on_modem"] == 1
    cmd_id = enqueue(
        store, "delete_modem_copy", {"message_id": target["id"]}
    )
    assert poller.process_commands_once() == 1
    assert store.get_command(cmd_id)["status"] == "success"
    assert fake.get_sms_count("inbox") == 2
    archived = store.get_message(target["id"])
    assert archived["present_on_modem"] == 0  # archive row remains
