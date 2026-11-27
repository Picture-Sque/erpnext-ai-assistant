"""
Every call an external agent makes to the MCP server is recorded in the audit log, allowed or refused.
Rows go in the same audit_log table as the chat assistant's, operation prefixed "mcp:". Data returned is never stored.
"""

import json
import sqlite3
from unittest.mock import patch

import pytest

from mcp_erpnext import audit, crud
from mcp_erpnext.policy import RequestContext

from test_mcp_external_clients import READ_CTX, run_client


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "audit.db")
    monkeypatch.setenv("MCP_AUDIT_DB_PATH", path)
    return path


def rows(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()]
    finally:
        conn.close()


def details(row):
    return json.loads(row["details"])


def call(tool, args, ctx=READ_CTX, patched=None):
    async def go(session, init):
        return await session.call_tool(tool, args)
    if patched is not None:
        with patched:
            return run_client(go, ctx)
    return run_client(go, ctx)


OK_LIST = {"status": "success", "data": [{"name": "A"}, {"name": "B"}, {"name": "C"}], "error": None, "has_more": False, "success": True, "total_count": 3}


def test_a_successful_read_is_recorded_with_who_what_and_how_many_rows(db):
    call("get_list", {"doctype": "Customer", "limit": 5}, patched=patch.object(crud, "get_list", return_value=OK_LIST))
    (row,) = rows(db)
    assert row["user_id"] == "claude-user" and row["operation"] == "mcp:get_list" and row["doctype"] == "Customer"
    assert row["outcome"] == "success" and row["failure_classification"] is None and row["request_id"]
    d = details(row)
    assert d["tool"] == "get_list" and d["rows"] == 3 and d["total_count"] == 3 and d["status"] == "success"
    assert d["read_only"] is True and d["user_session"] is False and d["ms"] >= 0
    assert '"limit": 5' in d["args"]


def test_the_data_that_came_back_is_never_stored(db):
    secret_row = {"status": "success", "data": [{"name": "X", "customer_name": "Very Private Customer Ltd"}], "error": None, "has_more": False, "success": True}
    call("get_list", {"doctype": "Customer"}, patched=patch.object(crud, "get_list", return_value=secret_row))
    (row,) = rows(db)
    assert "Very Private Customer Ltd" not in json.dumps(row)


def test_a_document_read_records_the_record_name(db):
    doc = {"status": "success", "data": {"name": "SAL-ORD-1"}, "error": None, "has_more": False, "success": True}
    call("get_document", {"doctype": "Sales Order", "name": "SAL-ORD-1"}, patched=patch.object(crud, "get_document", return_value=doc))
    (row,) = rows(db)
    assert row["doctype"] == "Sales Order" and row["target_name"] == "SAL-ORD-1" and details(row)["rows"] == 1


def test_a_refused_write_is_recorded_as_denied(db):
    call("submit_document", {"doctype": "Sales Order", "name": "SAL-ORD-1"})
    (row,) = rows(db)
    assert row["operation"] == "mcp:submit_document" and row["outcome"] == "denied" and row["failure_classification"] == "permission_denied"
    assert row["target_name"] == "SAL-ORD-1" and "read-only" in details(row)["error"]


def test_a_blocked_doctype_is_recorded_as_denied(db):
    call("get_list", {"doctype": "Server Script"})
    (row,) = rows(db)
    assert row["outcome"] == "denied" and row["doctype"] == "Server Script"


def test_an_erpnext_failure_is_recorded_as_failed(db):
    failure = {"status": "system_error", "data": None, "error": "boom", "has_more": False, "success": False}
    call("get_count", {"doctype": "Sales Order"}, patched=patch.object(crud, "get_count", return_value=failure))
    (row,) = rows(db)
    assert row["outcome"] == "failed" and row["failure_classification"] == "system_error" and details(row)["error"] == "boom"


def test_a_not_found_answer_counts_as_a_call_that_ran(db):
    nf = {"status": "not_found", "data": None, "error": "No such document", "has_more": False, "success": False}
    call("get_document", {"doctype": "Sales Order", "name": "NOPE"}, patched=patch.object(crud, "get_document", return_value=nf))
    (row,) = rows(db)
    assert row["outcome"] == "success" and details(row)["status"] == "not_found"


def test_a_schema_error_and_an_unknown_tool_are_recorded(db):
    call("get_list", {"limit": 3})  # no doctype
    call("drop_everything", {"x": 1})
    first, second = rows(db)
    assert first["outcome"] == "failed" and first["failure_classification"] == "error"
    assert second["operation"] == "mcp:drop_everything" and second["outcome"] == "failed" and second["doctype"] == "-"


def test_credentials_in_arguments_are_masked(db):
    call("search_document", {"doctype": "Customer", "query": "acme api_secret=SUPERSECRET123 password=hunter2"},
         patched=patch.object(crud, "search_document", return_value=OK_LIST))
    (row,) = rows(db)
    blob = json.dumps(row)
    assert "SUPERSECRET123" not in blob and "hunter2" not in blob and "***" in blob


def test_long_arguments_are_shortened(db):
    call("get_list", {"doctype": "Customer", "filters": [["name", "like", "x" * 5000]]}, patched=patch.object(crud, "get_list", return_value=OK_LIST))
    (row,) = rows(db)
    assert len(details(row)["args"]) <= audit.MAX_ARGS_CHARS


def test_each_call_gets_its_own_request_id_unless_the_context_has_one(db):
    call("get_count", {"doctype": "Sales Order"}, patched=patch.object(crud, "get_count", return_value=OK_LIST))
    call("get_count", {"doctype": "Sales Order"}, patched=patch.object(crud, "get_count", return_value=OK_LIST))
    a, b = rows(db)
    assert a["request_id"] and b["request_id"] and a["request_id"] != b["request_id"]
    with_id = RequestContext(user_id="u", roles=("Sales User",), read_only=True, request_id="req-123")
    call("get_count", {"doctype": "Sales Order"}, ctx=with_id, patched=patch.object(crud, "get_count", return_value=OK_LIST))
    assert rows(db)[-1]["request_id"] == "req-123"


def test_the_connecting_client_and_the_session_kind_are_recorded(db):
    # The in-memory test client names itself "mcp"; a real one sends its own name, for example claude-code.
    call("get_count", {"doctype": "Sales Order"}, patched=patch.object(crud, "get_count", return_value=OK_LIST))
    d = details(rows(db)[0])
    assert d["client"] and d["user_session"] is False
    with_session = RequestContext(user_id="u", roles=("Sales User",), read_only=True, credentials=object())
    call("get_count", {"doctype": "Sales Order"}, ctx=with_session, patched=patch.object(crud, "get_count", return_value=OK_LIST))
    assert details(rows(db)[-1])["user_session"] is True and details(rows(db)[-1])["identity"] == "user-session"
    from mcp_erpnext.client import Credentials
    shared = RequestContext(user_id="u", roles=("Sales User",), read_only=True, credentials=Credentials("http://x", "k", "s", is_service=True))
    call("get_count", {"doctype": "Sales Order"}, ctx=shared, patched=patch.object(crud, "get_count", return_value=OK_LIST))
    assert details(rows(db)[-1])["identity"] == "service-key" and details(rows(db)[-1])["user_session"] is False


def test_a_failure_to_write_the_audit_row_never_changes_the_answer(db, monkeypatch):
    monkeypatch.setenv("MCP_AUDIT_DB_PATH", "/nonexistent-folder/definitely/not/here/audit.db")
    res = call("get_count", {"doctype": "Sales Order"}, patched=patch.object(crud, "get_count", return_value=OK_LIST))
    assert not res.is_error and json.loads(res.content[0].text)["status"] == "success"


def test_log_call_never_raises_on_odd_input(db):
    audit.log_call(None, object(), None, None)
    audit.log_call(123, ["not", "a", "dict"], {"status": "success", "data": 5}, object())
    assert len(rows(db)) == 2


def test_the_table_is_shared_with_the_chat_assistant_and_created_on_demand(db):
    audit.log_call("get_count", {"doctype": "Sales Order"}, OK_LIST, READ_CTX)
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(audit_log)").fetchall()}
    conn.close()
    assert {"user_id", "operation", "doctype", "target_name", "outcome", "failure_classification", "details", "request_id"} <= cols
