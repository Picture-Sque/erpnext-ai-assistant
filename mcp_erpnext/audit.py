"""
Audit trail for calls made to the ERPNext MCP server by external agents.

Every tool call that reaches the server is recorded, allowed or not: who made it (from the verified token), which
tool, which DocType and record, what came back (status, number of rows, never the data), whether the call used a real
per-user ERPNext session, which client program connected, and how long it took. Refused calls, schema errors and
unknown tools are recorded too, because those are the ones a reviewer most wants to see.

The rows go into the same `audit_log` table the chat assistant writes to (same file, `SQLITE_AUDIT_DB_PATH`, default
`agent/audit_log.db`), with the operation prefixed `mcp:`, so one query shows both. This package may not import the
agent, so the small table definition is repeated here (CREATE IF NOT EXISTS, so either side may create it first).

Logging is best effort and never raises: a failure to write an audit row must not block or change a tool call.
Argument values are masked for credentials and shortened; returned data is never stored.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger("mcp_erpnext.audit")

_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_AUDIT_DB_PATH = os.path.join(_PACKAGE_ROOT, "agent", "audit_log.db")

# How the current request was authenticated: {"method": "oauth" | "legacy", "client_id": str | None, ...}. Set by the HTTP
# middleware for the duration of a request; audit rows record the method and client id (never a token).
current_auth_info: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar("current_auth_info", default=None)

MAX_ARGS_CHARS = 500
MAX_ERROR_CHARS = 200

_SENSITIVE = [
    re.compile(r"(token\s+)([a-zA-Z0-9_-]+):([a-zA-Z0-9_-]+)", re.IGNORECASE),
    re.compile(r"(Bearer\s+)([a-zA-Z0-9._-]+)", re.IGNORECASE),
    re.compile(r"(api_secret['\"]?\s*[:=]\s*['\"]?)([^'\";\s,}]+)", re.IGNORECASE),
    re.compile(r"(api_key['\"]?\s*[:=]\s*['\"]?)([^'\";\s,}]+)", re.IGNORECASE),
    re.compile(r"(password['\"]?\s*[:=]\s*['\"]?)([^'\";\s,}]+)", re.IGNORECASE),
    re.compile(r"(\bsid['\"]?\s*[:=]\s*['\"]?)([^'\";\s,}]+)", re.IGNORECASE),
]

_SUCCESS_STATUSES = frozenset({"success", "empty", "not_found"})


def audit_db_path() -> str:
    """Read at call time so a deployment (or a test) can point it elsewhere."""
    return os.getenv("MCP_AUDIT_DB_PATH") or os.getenv("SQLITE_AUDIT_DB_PATH") or DEFAULT_AUDIT_DB_PATH


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(audit_db_path(), timeout=15.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
    except Exception as exc:  # pragma: no cover - a pragma failure does not stop logging
        logger.warning("Could not configure the audit database: %s", exc)
    return conn


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            user_id TEXT,
            operation TEXT NOT NULL,
            doctype TEXT NOT NULL,
            target_name TEXT NOT NULL,
            outcome TEXT NOT NULL,
            failure_classification TEXT,
            details TEXT,
            request_id TEXT
        )
        """
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(audit_log)").fetchall()}
    if "request_id" not in columns:
        conn.execute("ALTER TABLE audit_log ADD COLUMN request_id TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_log(timestamp)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_doctype_target ON audit_log(doctype, target_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id)")


def mask(text: Any) -> str:
    text = text if isinstance(text, str) else str(text)
    for pattern in _SENSITIVE:
        text = pattern.sub(lambda m: m.group(1) + "***", text)
    return text


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def summarize_arguments(args: Any) -> str:
    try:
        text = json.dumps(args, default=str, ensure_ascii=False, sort_keys=True)
    except Exception:
        text = str(args)
    return _short(mask(text), MAX_ARGS_CHARS)


def _outcome(status: Optional[str]) -> str:
    if status in _SUCCESS_STATUSES:
        return "success"
    if status == "permission_denied":
        return "denied"
    return "failed"


def _row_count(result: Dict[str, Any]) -> Optional[int]:
    data = result.get("data")
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        return 1
    return None


def _target(args: Dict[str, Any]) -> str:
    for key in ("name", "query", "report_name", "group_by"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return _short(mask(value.strip()), 100)
    return "-"


def _doctype(args: Dict[str, Any]) -> str:
    for key in ("doctype", "report_name"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return _short(value.strip(), 100)
    return "-"


def _identity(ctx: Any) -> str:
    """How ERPNext was reached: the signed-in person's own session, the shared service key, or nothing usable."""
    creds = getattr(ctx, "credentials", None)
    if creds is None:
        return "none"
    if getattr(creds, "is_service", False) or getattr(ctx, "is_service", False):
        return "service-key"
    return "user-session"


def log_auth_event(
    event: str,
    outcome: str,
    user_id: Optional[str] = None,
    client_id: Optional[str] = None,
    method: Optional[str] = None,
    reason: Optional[str] = None,
    remote: Optional[str] = None,
    request_id: Optional[str] = None,
) -> None:
    """
    Record an authentication event: a token validated, rejected (with the reason), or found revoked. The operation is
    "mcp:auth". Nothing secret is stored: no token, no code, no header. Never raises.
    """
    try:
        details = {
            "event": str(event)[:40],
            "auth_method": method,
            "client_id": _short(str(client_id), 120) if client_id else None,
            "reason": _short(mask(reason), 120) if reason else None,
            "remote": _short(str(remote), 64) if remote else None,
        }
        row = (
            datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            str(user_id or "unknown"),
            "mcp:auth",
            "-",
            "-",
            str(outcome)[:20],
            None if outcome == "success" else (reason or "rejected")[:60],
            json.dumps(details, ensure_ascii=False, default=str),
            request_id or uuid.uuid4().hex,
        )
        conn = _connect()
        try:
            _ensure_table(conn)
            conn.execute(
                "INSERT INTO audit_log (timestamp, user_id, operation, doctype, target_name, outcome, "
                "failure_classification, details, request_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                row,
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.error("Failed to write MCP auth audit row (%s): %s", event, exc)


def log_call(
    tool_name: Any,
    arguments: Any,
    result: Optional[Dict[str, Any]],
    ctx: Any = None,
    client_name: Optional[str] = None,
    duration_ms: Optional[float] = None,
    request_id: Optional[str] = None,
) -> None:
    """Record one MCP tool call. Never raises."""
    try:
        args = arguments if isinstance(arguments, dict) else {}
        result = result if isinstance(result, dict) else {}
        status = result.get("status")
        user_id = getattr(ctx, "user_id", None) or "unknown"
        request_id = request_id or getattr(ctx, "request_id", None) or getattr(ctx, "correlation_id", None) or uuid.uuid4().hex
        details: Dict[str, Any] = {
            "tool": str(tool_name)[:60],
            "args": summarize_arguments(arguments),
            "status": status,
            "rows": _row_count(result),
            "total_count": result.get("total_count"),
            "ms": round(duration_ms, 1) if duration_ms is not None else None,
            "client": _short(str(client_name), 80) if client_name else None,
            "identity": _identity(ctx),
            "user_session": _identity(ctx) == "user-session",
            "auth_method": (current_auth_info.get() or {}).get("method"),
            "client_id": (current_auth_info.get() or {}).get("client_id"),
            "read_only": bool(getattr(ctx, "read_only", True)),
        }
        error = result.get("error")
        if error:
            details["error"] = _short(mask(error), MAX_ERROR_CHARS)
        row = (
            datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            str(user_id),
            f"mcp:{str(tool_name)[:60]}",
            _doctype(args),
            _target(args),
            _outcome(status),
            None if status in _SUCCESS_STATUSES else (status or "error"),
            json.dumps(details, ensure_ascii=False, default=str),
            request_id,
        )
        conn = _connect()
        try:
            _ensure_table(conn)
            conn.execute(
                "INSERT INTO audit_log (timestamp, user_id, operation, doctype, target_name, outcome, "
                "failure_classification, details, request_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                row,
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # audit logging must never block or change a tool call
        logger.error("Failed to write MCP audit row (%s): %s", tool_name, exc)
