"""FastAPI application (docs/05-api.md, docs/04-architecture.md).

The API never talks to a modem directly: sends/USSD/STK/delete are
enqueued as commands and executed by the owning poller. Auth is either
`Authorization: Bearer <API_TOKEN>` or the httpOnly session cookie the
web UI obtains by exchanging the token at POST /auth/login.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from .metrics import render_metrics
from .poller import ModemPoller
from .store import Store

UI_DIR = Path(__file__).parent / "ui"
SESSION_COOKIE = "mm_session"
SESSION_TTL_SECONDS = 12 * 3600


def _error(status_code: int, code: str, message: str, instance: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {"error": {"code": code, "message": message}}
    if instance:
        body["error"]["instance"] = instance
    return JSONResponse(status_code=status_code, content=body)


class SendRequest(BaseModel):
    instance: str
    to: str | list[str]
    message: str
    idempotency_key: str | None = None


class UssdRequest(BaseModel):
    instance: str
    code: str


class UssdReplyRequest(BaseModel):
    text: str


class StkRunRequest(BaseModel):
    instance: str
    script: list[dict[str, Any]]


class LoginRequest(BaseModel):
    token: str


def create_app(
    store: Store,
    pollers: dict[str, ModemPoller],
    api_token: str,
    alert_recipients: list[str] | None = None,
    backup_dir: str | Path | None = None,
) -> FastAPI:
    app = FastAPI(title="modem-manager", docs_url=None, redoc_url=None)
    sessions: dict[str, float] = {}

    # -- error shaping ---------------------------------------------------------
    @app.exception_handler(RequestValidationError)
    async def _validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = sorted(
            {
                str(err["loc"][-1]) if err.get("loc") else "request"
                for err in exc.errors()
            }
        )
        return _error(
            422, "validation",
            "invalid request fields: " + ", ".join(fields),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            body = {"error": dict(exc.detail)}
            return JSONResponse(status_code=exc.status_code, content=body)
        return _error(exc.status_code, "error", "request failed")

    def require_auth(request: Request) -> bool:
        header = request.headers.get("authorization", "")
        if header.startswith("Bearer ") and secrets.compare_digest(
            header[7:], api_token
        ):
            return True
        sid = request.cookies.get(SESSION_COOKIE)
        if sid and sessions.get(sid, 0.0) > time.time():
            return True
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthorized", "message": "missing or bad credentials"},
        )

    def get_poller(instance: str) -> ModemPoller:
        poller = pollers.get(instance)
        if poller is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "not_found",
                    "message": "unknown modem instance",
                    "instance": instance,
                },
            )
        return poller

    def require_capability(instance: str, flag: str, what: str) -> ModemPoller:
        poller = get_poller(instance)
        if not getattr(poller.adapter.capabilities, flag, False):
            raise HTTPException(
                status_code=501,
                detail={
                    "code": "not_supported",
                    "message": f"adapter '{poller.adapter.slug}' does not support {what}",
                    "instance": instance,
                },
            )
        return poller

    def parse_json_maybe(value: Any, default: Any) -> Any:
        if value is None:
            return default
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return default

    def public_message(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "instance_id": row["instance_id"],
            "modem_index": row["modem_index"],
            "box": row["box"],
            "phone": row["phone"],
            "content": row["content"],
            "modem_date": row["modem_date_raw"],
            "modem_date_epoch": row["modem_date_epoch"],
            "batch_id": row["batch_id"] if "batch_id" in row.keys() else None,
            "read": bool(row["read"] or row.get("user_read_at")),
            "modem_read": bool(row["read"]),
            "read_at": row.get("user_read_at") if "user_read_at" in row.keys() else None,
            "is_part": bool(row["is_part"]),
            "present_on_modem": bool(row["present_on_modem"]),
            "first_seen_at": row["first_seen_at"],
            "last_seen_at": row["last_seen_at"],
        }

    def capture_payload(capture_id: int | None) -> dict[str, Any] | None:
        if not capture_id:
            return None
        cap = store.get_capture(int(capture_id))
        if cap is None:
            return None
        return {
            "endpoint": cap["endpoint"],
            "method": cap["method"],
            "http_status": cap["http_status"],
            "request_body": cap["request_body"],
            "response_body": cap["response_body"],
        }

    def up_state(instance_id: str) -> tuple[bool, int | None, str | None]:
        state = store.get_sync_state(instance_id)
        if not state:
            return False, None, None
        last_poll_at = state.get("last_poll_at")
        fresh = (
            last_poll_at is not None
            and (time.time() - float(last_poll_at)) < 300
        )
        up = int(state.get("consecutive_errors") or 0) == 0 and fresh
        return up, last_poll_at, state.get("last_error_class")

    # -- system ------------------------------------------------------------------
    @app.get("/health")
    def health() -> dict[str, Any]:
        modems = []
        for instance_id in sorted(pollers):
            up, last_poll_at, last_error = up_state(instance_id)
            modems.append(
                {
                    "id": instance_id,
                    "up": up,
                    "last_poll_at": last_poll_at,
                    "last_error": last_error,
                }
            )
        return {"status": "ok", "modems": modems}

    @app.get("/modems")
    def list_modems(_auth: bool = Depends(require_auth)) -> dict[str, Any]:
        out = []
        for instance_id in sorted(pollers):
            poller = pollers[instance_id]
            info = store.get_device_info(instance_id) or {}
            up, last_poll_at, _err = up_state(instance_id)
            out.append(
                {
                    "id": instance_id,
                    "brand": poller.adapter.slug,
                    "model": info.get("model"),
                    "firmware": info.get("firmware"),
                    "device_state": store.get_device_state(instance_id) or {},
                    "capabilities": asdict(poller.adapter.capabilities),
                    "up": up,
                    "last_poll_at": last_poll_at,
                }
            )
        return {"modems": out}

    @app.get("/modems/{instance}/signal")
    def signal_history(
        instance: str,
        since: int = 0,
        limit: int = 500,
        _auth: bool = Depends(require_auth),
    ) -> dict[str, Any]:
        get_poller(instance)
        samples = store.signal_history(instance, since=since, limit=min(limit, 5000))
        return {"instance": instance, "samples": samples}

    # -- auth (browser session) -----------------------------------------------------
    @app.post("/auth/login")
    def login(payload: LoginRequest) -> JSONResponse:
        if not secrets.compare_digest(payload.token, api_token):
            return _error(401, "unauthorized", "bad token")
        sid = secrets.token_urlsafe(32)
        sessions[sid] = time.time() + SESSION_TTL_SECONDS
        response = JSONResponse(content={"status": "ok"})
        response.set_cookie(
            SESSION_COOKIE, sid, httponly=True, samesite="lax",
            path="/", max_age=SESSION_TTL_SECONDS,
        )
        return response

    @app.post("/auth/logout")
    def logout(request: Request) -> JSONResponse:
        sid = request.cookies.get(SESSION_COOKIE)
        if sid:
            sessions.pop(sid, None)
        response = JSONResponse(content={"status": "ok"})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    # -- messages ---------------------------------------------------------------------
    @app.get("/messages")
    def search_messages(
        instance: str | None = None,
        phone: str | None = None,
        box: str | None = None,
        q: str | None = None,
        since: int | None = None,
        until: int | None = None,
        limit: int = 50,
        offset: int = 0,
        _auth: bool = Depends(require_auth),
    ) -> dict[str, Any]:
        total, rows = store.list_messages(
            instance=instance, phone=phone, box=box, q=q,
            since=since, until=until,
            limit=max(1, min(limit, 500)), offset=max(0, offset),
        )
        return {"total": total, "messages": [public_message(r) for r in rows]}

    @app.post("/conversations/read")
    def mark_conversation_read(payload: dict[str, Any], _auth: bool = Depends(require_auth)) -> Any:
        instance = payload.get("instance")
        phone = payload.get("phone")
        if not isinstance(instance, str) or not instance or not isinstance(phone, str) or not phone:
            return _error(422, "validation", "invalid request fields: instance, phone")
        up_to = payload.get("up_to_message_id")
        if up_to is not None and (not isinstance(up_to, int) or isinstance(up_to, bool) or up_to < 0):
            return _error(422, "validation", "invalid request fields: up_to_message_id")
        updated = store.mark_conversation_read(instance, phone, up_to)
        return {"instance": instance, "phone": phone, "updated": updated, "up_to_message_id": up_to}

    @app.get("/contacts")
    def list_contacts(
        instance: str | None = None, _auth: bool = Depends(require_auth)
    ) -> Any:
        return {"contacts": store.list_contacts(instance)}

    @app.get("/messages/contacts")
    def message_contacts(
        instance: str | None = None,
        _auth: bool = Depends(require_auth),
    ) -> dict[str, Any]:
        return {"phones": store.distinct_phones(instance=instance)}

    @app.get("/messages/{message_id}")
    def get_message(
        message_id: int,
        raw: bool = False,
        _auth: bool = Depends(require_auth),
    ) -> dict[str, Any]:
        row = store.get_message(message_id)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "unknown message id"},
            )
        out = public_message(row)
        if raw:
            out["raw_capture"] = capture_payload(row.get("raw_capture_id"))
            out["raw_element"] = row.get("raw_element")
        return out

    @app.get("/conversations")
    def conversations(
        instance: str | None = None,
        q: str | None = None,
        phone: str | None = None,
        limit: int = 50,
        offset: int = 0,
        _auth: bool = Depends(require_auth),
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 500))
        offset = max(0, offset)
        return {
            "total": store.conversations_total(instance=instance, q=q, phone=phone),
            "unread_total": store.conversations_unread_total(
                instance_id=instance, q=q, phone=phone
            ),
            "conversations": store.conversations(
                instance=instance, q=q, phone=phone, limit=limit, offset=offset
            ),
        }

    @app.post("/modems/poll-now")
    def poll_now(_auth: bool = Depends(require_auth)) -> Any:
        commands = []
        for instance_id in pollers:
            cmd_id, _created = store.enqueue_command(instance_id, "poll_now", {})
            commands.append({"instance_id": instance_id, "command_id": cmd_id})
        return {"commands": commands}

    @app.post("/modems/{instance_id}/cleanup")
    def cleanup_modem_copies(
        instance_id: str, _auth: bool = Depends(require_auth)
    ) -> JSONResponse:
        """Retroactive sweep: delete modem copies of archived messages."""
        require_capability(instance_id, "supports_delete", "message delete")
        cmd_id, _created = store.enqueue_command(
            instance_id, "cleanup_modem_copies", {}, actor="api"
        )
        return JSONResponse(
            status_code=202,
            content={"command_id": cmd_id, "instance": instance_id},
        )

    @app.post("/messages/{message_id}/delete-modem-copy")
    def delete_modem_copy(
        message_id: int, _auth: bool = Depends(require_auth)
    ) -> JSONResponse:
        row = store.get_message(message_id)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "unknown message id"},
            )
        require_capability(row["instance_id"], "supports_delete", "message delete")
        cmd_id, _created = store.enqueue_command(
            row["instance_id"], "delete_modem_copy",
            {"message_id": message_id}, actor="api",
        )
        return JSONResponse(
            status_code=202,
            content={"command_id": cmd_id, "instance": row["instance_id"]},
        )

    # -- commands ---------------------------------------------------------------------
    def public_command(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "instance": row["instance_id"],
            "type": row["type"],
            "status": row["status"],
            "result": parse_json_maybe(row.get("result_json"), None),
            "error_detail": row.get("error_detail"),
            "run_id": row.get("run_id"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @app.get("/commands/{command_id}")
    def get_command(
        command_id: int, _auth: bool = Depends(require_auth)
    ) -> dict[str, Any]:
        row = store.get_command(command_id)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "unknown command id"},
            )
        return public_command(row)

    @app.post("/sms/send", status_code=202)
    def send_sms(payload: SendRequest, _auth: bool = Depends(require_auth)) -> Any:
        require_capability(payload.instance, "supports_send", "SMS sending")
        recipients = (
            [payload.to] if isinstance(payload.to, str) else list(payload.to)
        )
        bad_fields = []
        if not recipients or any(not str(r).strip() for r in recipients):
            bad_fields.append("to")
        if not payload.message.strip():
            bad_fields.append("message")
        if bad_fields:
            return _error(422, "validation", "invalid request fields: " + ", ".join(bad_fields))
        cmd_id, _created = store.enqueue_command(
            payload.instance, "sms_send",
            {"to": recipients, "message": payload.message},
            idempotency_key=payload.idempotency_key, actor="api",
        )
        store.audit(
            "api", "sms_enqueue", "queued",
            instance_id=payload.instance, target=f"command:{cmd_id}",
            detail=json.dumps({"recipients": len(recipients)}),
        )
        return {"command_id": cmd_id, "instance": payload.instance}

    # -- USSD -----------------------------------------------------------------------------
    def public_ussd_run(row: dict[str, Any], raw: bool = False) -> dict[str, Any]:
        out = {
            "id": row["id"],
            "instance": row["instance_id"],
            "code": row["code"],
            "status": row["status"],
            "steps": parse_json_maybe(row.get("steps_json"), []),
            "final_text": row.get("final_text"),
            "error_detail": row.get("error_detail"),
            "started_at": row["started_at"],
            "finished_at": row.get("finished_at"),
        }
        if raw:
            ids = parse_json_maybe(row.get("capture_ids"), [])
            out["captures"] = [
                capture_payload(int(cid)) for cid in ids if cid
            ]
        return out

    @app.post("/ussd", status_code=202)
    def start_ussd(payload: UssdRequest, _auth: bool = Depends(require_auth)) -> Any:
        require_capability(payload.instance, "supports_ussd", "USSD")
        if not payload.code.strip():
            return _error(422, "validation", "invalid request fields: code")
        run_id = store.create_ussd_run(
            payload.instance, payload.code, status="queued"
        )
        cmd_id, _created = store.enqueue_command(
            payload.instance, "ussd_start",
            {"code": payload.code, "run_id": run_id}, actor="api",
        )
        return {"run_id": run_id, "command_id": cmd_id, "instance": payload.instance}

    @app.get("/ussd/{run_id}")
    def get_ussd(
        run_id: int, raw: bool = False, _auth: bool = Depends(require_auth)
    ) -> dict[str, Any]:
        row = store.get_ussd_run(run_id)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "unknown ussd run id"},
            )
        return public_ussd_run(row, raw=raw)

    @app.get("/ussd")
    def list_ussd(
        instance: str | None = None,
        limit: int = 20,
        _auth: bool = Depends(require_auth),
    ) -> dict[str, Any]:
        rows = store.list_ussd_runs(
            instance_id=instance, limit=max(1, min(limit, 100))
        )
        return {"runs": [public_ussd_run(r) for r in rows]}

    @app.post("/ussd/{run_id}/reply", status_code=202)
    def reply_ussd(
        run_id: int, payload: UssdReplyRequest, _auth: bool = Depends(require_auth)
    ) -> Any:
        row = store.get_ussd_run(run_id)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "unknown ussd run id"},
            )
        if not payload.text.strip():
            return _error(422, "validation", "invalid request fields: text")
        cmd_id, _created = store.enqueue_command(
            row["instance_id"], "ussd_reply",
            {"run_id": run_id, "text": payload.text}, actor="api",
        )
        return {"command_id": cmd_id, "run_id": run_id}

    @app.post("/ussd/{run_id}/release", status_code=202)
    def release_ussd(
        run_id: int, _auth: bool = Depends(require_auth)
    ) -> dict[str, Any]:
        row = store.get_ussd_run(run_id)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "unknown ussd run id"},
            )
        cmd_id, _created = store.enqueue_command(
            row["instance_id"], "ussd_release", {"run_id": run_id}, actor="api",
        )
        return {"command_id": cmd_id, "run_id": run_id}

    # -- STK --------------------------------------------------------------------------------
    def public_stk_run(run: dict[str, Any], raw: bool = False) -> dict[str, Any]:
        steps = []
        for step in run.get("steps", []):
            item = {
                "seq": step["seq"],
                "cmd_type": step.get("cmd_type"),
                "cmd_type_name": step.get("cmd_type_name"),
                "cmd_index": step.get("cmd_index"),
                "text": step.get("text") or "",
                "items": parse_json_maybe(step.get("items_json"), []),
                "response_sent": parse_json_maybe(
                    step.get("response_sent_json"), None
                ),
            }
            if raw:
                item["raw_capture"] = capture_payload(step.get("raw_capture_id"))
            steps.append(item)
        return {
            "id": run["id"],
            "instance": run["instance_id"],
            "status": run["status"],
            "script": parse_json_maybe(run.get("script_json"), []),
            "error_detail": run.get("error_detail"),
            "started_at": run["started_at"],
            "finished_at": run.get("finished_at"),
            "steps": steps,
        }

    def public_stk_session(row: dict[str, Any]) -> dict[str, Any]:
        state = parse_json_maybe(row.get("state_json"), {}) or {}
        items = state.get("items") or []
        return {
            "id": row["id"],
            "instance": row["instance_id"],
            "status": row["status"],
            "kind": state.get("kind") or "starting",
            "title": state.get("title") or "",
            "items": [
                it.get("name", "") if isinstance(it, dict) else str(it)
                for it in items
            ],
            "depth": state.get("depth", 0),
            "can_back": bool(state.get("back_stack")),
            "prompt_text": state.get("prompt_text") or "",
            "transcript": state.get("transcript") or [],
            "error_detail": row.get("error_detail"),
            "started_at": row["started_at"],
            "updated_at": row["updated_at"],
            "finished_at": row.get("finished_at"),
        }

    @app.post("/stk/run", status_code=202)
    def start_stk(payload: StkRunRequest, _auth: bool = Depends(require_auth)) -> Any:
        require_capability(payload.instance, "supports_stk", "SIM Toolkit")
        for step in payload.script:
            if not isinstance(step, dict) or step.get("action") not in (
                "select", "input", "back", "ok", "cancel",
            ):
                return _error(422, "validation", "invalid request fields: script")
            if step["action"] in ("select", "input") and "value" not in step:
                return _error(422, "validation", "invalid request fields: script")
        run_id = store.create_stk_run(payload.instance, payload.script)
        cmd_id, _created = store.enqueue_command(
            payload.instance, "stk_run",
            {"script": payload.script, "run_id": run_id}, actor="api",
        )
        return {"run_id": run_id, "command_id": cmd_id, "instance": payload.instance}

    @app.post("/stk/session/start", status_code=202)
    def start_stk_session(payload: dict[str, Any], _auth: bool = Depends(require_auth)) -> Any:
        instance = payload.get("instance")
        if not isinstance(instance, str) or not instance:
            return _error(422, "validation", "invalid request fields: instance")
        require_capability(instance, "supports_stk", "SIM Toolkit")
        session_id = store.create_stk_session(instance)
        cmd_id, _created = store.enqueue_command(
            instance, "stk_session_start", {"session_id": session_id}, actor="api"
        )
        return {"session_id": session_id, "command_id": cmd_id, "instance": instance}

    @app.get("/stk/session/latest")
    def latest_stk_session(instance: str, _auth: bool = Depends(require_auth)) -> Any:
        row = store.latest_stk_session(instance)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "no stk session"},
            )
        return public_stk_session(row)

    @app.get("/stk/session/{session_id}")
    def get_stk_session(session_id: int, _auth: bool = Depends(require_auth)) -> Any:
        row = store.get_stk_session(session_id)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "unknown stk session"},
            )
        return public_stk_session(row)

    @app.post("/stk/session/{session_id}/action", status_code=202)
    def stk_session_action(
        session_id: int, payload: dict[str, Any], _auth: bool = Depends(require_auth)
    ) -> Any:
        row = store.get_stk_session(session_id)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "unknown stk session"},
            )
        action = payload.get("action")
        if action not in ("select", "input", "ok", "cancel", "back"):
            return _error(422, "validation", "invalid request fields: action")
        if action == "select" and not isinstance(payload.get("index"), int):
            return _error(422, "validation", "invalid request fields: index")
        if action == "input" and "text" not in payload:
            return _error(422, "validation", "invalid request fields: text")
        if row["status"] != "active":
            return _error(409, "conflict", "stk session is not active")
        cmd_id, _created = store.enqueue_command(
            row["instance_id"], "stk_session_action",
            {
                "session_id": session_id, "action": action,
                "index": payload.get("index"), "text": payload.get("text"),
            },
            actor="api",
        )
        return {"session_id": session_id, "command_id": cmd_id, "instance": row["instance_id"]}

    @app.post("/stk/session/{session_id}/end", status_code=202)
    def stk_session_end(session_id: int, _auth: bool = Depends(require_auth)) -> Any:
        row = store.get_stk_session(session_id)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "unknown stk session"},
            )
        cmd_id, _created = store.enqueue_command(
            row["instance_id"], "stk_session_end",
            {"session_id": session_id}, actor="api",
        )
        return {"session_id": session_id, "command_id": cmd_id, "instance": row["instance_id"]}

    @app.get("/stk/{run_id}")
    def get_stk(
        run_id: int, raw: bool = False, _auth: bool = Depends(require_auth)
    ) -> dict[str, Any]:
        run = store.get_stk_run(run_id)
        if run is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "unknown stk run id"},
            )
        return public_stk_run(run, raw=raw)

    @app.get("/stk")
    def list_stk(
        instance: str | None = None,
        limit: int = 20,
        _auth: bool = Depends(require_auth),
    ) -> dict[str, Any]:
        rows = store.list_stk_runs(
            instance_id=instance, limit=max(1, min(limit, 100))
        )
        return {
            "runs": [
                {
                    "id": r["id"],
                    "instance": r["instance_id"],
                    "status": r["status"],
                    "started_at": r["started_at"],
                    "finished_at": r.get("finished_at"),
                }
                for r in rows
            ]
        }

    # -- Alertmanager webhook ---------------------------------------------------------------------
    @app.post("/webhooks/alertmanager", status_code=202)
    async def alertmanager_webhook(
        request: Request, _auth: bool = Depends(require_auth)
    ) -> Any:
        try:
            payload = await request.json()
        except Exception:
            return _error(422, "validation", "invalid request fields: body")
        alerts = payload.get("alerts") if isinstance(payload, dict) else None
        if not isinstance(alerts, list):
            return _error(422, "validation", "invalid request fields: alerts")
        recipients = alert_recipients or []
        send_instance = next(
            (
                iid
                for iid in sorted(pollers)
                if pollers[iid].adapter.capabilities.supports_send
            ),
            None,
        )
        firing = queued = deduplicated = resolved_skipped = 0
        for alert in alerts:
            if not isinstance(alert, dict):
                continue
            status_value = str(alert.get("status") or "firing")
            if status_value != "firing":
                resolved_skipped += 1
                continue
            firing += 1
            labels = alert.get("labels") or {}
            annotations = alert.get("annotations") or {}
            name = str(labels.get("alertname") or "alert")
            summary = str(annotations.get("summary") or "")
            template = f"{name}: {summary}".strip(": ")
            if not recipients or send_instance is None:
                continue
            fingerprint = str(
                alert.get("fingerprint")
                or hashlib.sha256(template.encode("utf-8")).hexdigest()[:16]
            )
            key = "alert:" + hashlib.sha256(
                f"{fingerprint}|{template}".encode("utf-8")
            ).hexdigest()[:32]
            _cmd_id, created = store.enqueue_command(
                send_instance, "sms_send",
                {"to": recipients, "message": template},
                idempotency_key=key, actor="webhook",
            )
            if created:
                queued += 1
            else:
                deduplicated += 1
        store.audit(
            "webhook", "alertmanager_webhook", "ok",
            instance_id=send_instance,
            detail=json.dumps(
                {
                    "firing": firing,
                    "queued": queued,
                    "deduplicated": deduplicated,
                    "resolved_skipped": resolved_skipped,
                }
            ),
        )
        out: dict[str, Any] = {
            "firing": firing,
            "queued": queued,
            "deduplicated": deduplicated,
            "resolved_skipped": resolved_skipped,
            "instance": send_instance,
        }
        if firing and (not recipients or send_instance is None):
            out["detail"] = "no send-capable instance or ALERT_SMS_TO recipient configured"
        return out

    # -- metrics (open scrape endpoint; carries no content) -------------------------
    @app.get("/metrics")
    def metrics() -> PlainTextResponse:
        return PlainTextResponse(
            render_metrics(store, pollers, backup_dir),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    # -- Web UI --------------------------------------------------------------------------------------
    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(UI_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=UI_DIR), name="static")
    return app
