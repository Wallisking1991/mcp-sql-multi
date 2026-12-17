"""One audit trail per stdio server and explicit, client-side confirmations."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import uuid4

from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from mcp_types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field, StrictBool, ValidationError

_LOG = Path(__file__).parent / "local" / "sql-audit"
_lock = Lock()
_current: ContextVar[dict | None] = ContextVar("sql_call", default=None)
_pending: dict[str, tuple[float, str, str]] = {}


def fingerprint(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode("utf8")
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def scope(event: dict):
    token = _current.set(event)
    try:
        yield
    finally:
        _current.reset(token)


def job_context(job_id: str) -> dict:
    """Give a worker an independent copy of the initiating request's audit data."""
    with _lock:
        return {**(_current.get() or {}), "kind": "maintenance", "job_id": job_id}


def identity(alias: str, principal: str, login: str) -> None:
    event = _current.get()
    if event is not None:
        with _lock:
            event.setdefault("principals", {})[alias] = principal
            event.setdefault("logins", {})[alias] = login


def record(**fields) -> None:
    """Only callers with fixed, non-sensitive metadata should use this."""
    event = _current.get()
    if event is not None:
        with _lock:
            event.update(fields)


# Never serialize a job, SQL text, tool arguments or driver exception text.
_AUDIT_FIELDS = frozenset(
    {
        "id",
        "kind",
        "tool",
        "database",
        "other",
        "sha256",
        "duration_ms",
        "row_counts",
        "principals",
        "logins",
        "job_id",
        "approval",
        "approval_id",
        "approver",
        "approver_source",
        "commit",
        "rollback",
    }
)


def log_event(event: dict, status: str) -> None:
    now = datetime.now(UTC)
    with _lock:
        fields = {k: v for k, v in event.items() if k in _AUDIT_FIELDS}
        line = json.dumps({**fields, "at": now.isoformat(), "status": status}, ensure_ascii=False)
        _LOG.mkdir(parents=True, exist_ok=True)
        with (_LOG / f"{now.date()}.jsonl").open("a", encoding="utf8") as output:
            output.write(line + "\n")


def finish(event: dict, status: str) -> None:
    try:
        log_event(event, status)
    except OSError:
        # Don't turn a committed operation into a retryable failure.
        logging.exception("Could not finish audit record %s", event.get("id"))


def outcome(kind: str, status: str, **fields) -> None:
    """The worker records the database outcome even after its caller disconnects."""
    event = _current.get()
    if event is not None:
        with _lock:
            event.update(fields)
            result = {**event, "kind": kind}
        finish(result, status)


class Audit(Middleware):
    async def on_call_tool(self, context, call_next):
        request = context.message
        args = request.arguments or {}
        event = {
            "id": uuid4().hex,
            "kind": "request",
            "tool": request.name,
            "database": args.get("database"),
            "sha256": fingerprint(args),
        }
        start = time.monotonic()
        try:
            log_event(event, "started")
        except OSError as exc:
            raise ToolError("Cannot write SQL audit log. No operation started.") from exc
        with scope(event):
            status = "error"
            try:
                result = await call_next(context)
                status = "error" if getattr(result, "is_error", False) else "ok"
                if event.get("approval") == "pending":
                    status = "pending"
                return result
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            finally:
                record(duration_ms=round((time.monotonic() - start) * 1000))
                finish(event, status)


class _Decision(BaseModel):
    value: StrictBool = Field(title="Approve")
    approver: str = Field(default="", title="Your operator ID (required to approve)")


async def confirm(
    ctx: Context, database: str, cfg: dict, detail: str
) -> InputRequiredResult | None:
    """The client must explicitly approve this exact invocation. No model-provided flag."""
    target = f"{database} ({cfg['server']},{cfg.get('port', 1433)} / {cfg['database']})"
    message = f"Approve one operation on {target}?\n{detail}"
    approval_id = uuid4().hex
    prompt = f"Approval {approval_id}\n{message}"
    record(approval="unavailable")
    rc = ctx.request_context
    if rc and rc.protocol_version in MODERN_PROTOCOL_VERSIONS:
        # Modern clients answer on a second tools/call. Consume the challenge
        # once, and bind it to both the target and exact proposed operation.
        now = time.monotonic()
        digest = fingerprint(message)
        if ctx.input_responses is None:
            nonce = uuid4().hex
            with _lock:
                for key in [k for k, (expiry, _, _) in _pending.items() if expiry < now]:
                    del _pending[key]
                if len(_pending) >= 1024:
                    raise ToolError("Too many pending confirmations")
                _pending[nonce] = (now + 300, digest, approval_id)
            record(approval="pending", approval_id=approval_id)
            form = ElicitRequestFormParams(
                message=prompt, requested_schema=_Decision.model_json_schema()
            )
            return InputRequiredResult(
                input_requests={"confirm": ElicitRequest(params=form)}, request_state=nonce
            )
        nonce = ctx.request_state if isinstance(ctx.request_state, str) else ""
        with _lock:
            deadline, original, approval_id = _pending.pop(nonce, (0.0, "", ""))
        if deadline < now or original != digest:
            raise ToolError("Refused: confirmation expired, already used or operation changed.")
        record(approval_id=approval_id)
        reply = ctx.input_responses.get("confirm")
        decision = None
        if isinstance(reply, ElicitResult) and reply.action == "accept":
            try:
                decision = _Decision.model_validate(reply.content)
            except ValidationError as exc:
                raise ToolError("Refused: invalid approval form. No changes made.") from exc
    else:
        record(approval_id=approval_id)
        try:
            response = await ctx.elicit(prompt, _Decision)
        except Exception as exc:
            raise ToolError("Refused: client confirmation unavailable. No changes made.") from exc
        decision = response.data if response.action == "accept" else None
    if not decision or not decision.value:
        record(approval="declined")
        raise ToolError("Refused: operation not approved. No changes made.")
    if not re.fullmatch(r"[\w@.+\\-]{1,128}", decision.approver):
        record(approval="invalid")
        raise ToolError("Refused: enter a valid approver ID. No changes made.")
    record(approval="approved", approver=decision.approver, approver_source="client_form")
    return None
