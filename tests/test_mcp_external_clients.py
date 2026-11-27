"""
What an external chat agent (Claude, Gemini, any MCP client) sees when it connects to the ERPNext MCP server.

A model that is offered a tool tries it, and a model that gets a failure that looks like a normal answer tries
again. These tests pin the behaviour that stops that: only usable tools are listed, the server tells the model the
rules when it connects, every refusal and failure is flagged as an error with a plain next step, and the
HTTP layer answers sign-in questions in the way MCP clients expect.

The Yes/No confirmation lives in the chat assistant (LangGraph), not here. External connections are read-only,
so there is nothing to confirm; test_writes_are_never_offered_or_run_over_mcp pins that.
"""

import datetime
import json
from unittest.mock import MagicMock, patch

import anyio
import jwt
import pytest
from mcp import ClientSession
from starlette.testclient import TestClient

from mcp_erpnext import crud
from mcp_erpnext.policy import ALL_TOOLS, READ_TOOLS, WRITE_TOOLS, RequestContext
from mcp_erpnext.server import (
    ERROR_STATUSES,
    SERVER_INSTRUCTIONS,
    add_guidance,
    create_http_app,
    create_server,
    dispatch_tool,
)

SECRET = "super_secret_test_key_at_least_32_bytes_long"
READ_CTX = RequestContext(user_id="claude-user", roles=("Sales User",), read_only=True)
WRITE_CTX = RequestContext(user_id="admin", roles=("System Manager",), read_only=False)


def token(exp_delta=datetime.timedelta(hours=1), **claims):
    now = datetime.datetime.now(datetime.timezone.utc)
    payload = {"sub": "claude@example.com", "roles": ["Sales User"], "iat": now, "exp": now + exp_delta}
    payload.update(claims)
    return jwt.encode(payload, SECRET, algorithm="HS256")


async def _session(server, fn):
    c2s_send, s_recv = anyio.create_memory_object_stream(10)
    s2c_send, c_recv = anyio.create_memory_object_stream(10)
    async with anyio.create_task_group() as tg:
        tg.start_soon(server.run, s_recv, s2c_send, server.create_initialization_options())
        async with ClientSession(c_recv, c2s_send) as session:
            init = await session.initialize()
            out = await fn(session, init)
        tg.cancel_scope.cancel()
    return out


def run_client(fn, default_context=None):
    return anyio.run(_session, create_server(default_context=default_context), fn)


class TestWhatTheModelIsOffered:
    def test_a_read_only_connection_lists_only_the_read_tools(self):
        async def go(session, init):
            return {t.name for t in (await session.list_tools()).tools}
        assert run_client(go, READ_CTX) == set(READ_TOOLS)

    def test_a_writable_in_process_context_still_lists_everything(self):
        async def go(session, init):
            return {t.name for t in (await session.list_tools()).tools}
        assert run_client(go, WRITE_CTX) == set(ALL_TOOLS)

    def test_the_chat_only_conversion_tool_is_never_offered(self):
        async def go(session, init):
            return {t.name for t in (await session.list_tools()).tools}
        assert "convert_document" not in run_client(go, WRITE_CTX)

    def test_the_server_tells_the_model_the_rules_when_it_connects(self):
        async def go(session, init):
            return init.instructions
        text = run_client(go, READ_CTX)
        assert text == SERVER_INSTRUCTIONS
        for phrase in ("read-only", "ERPNext assistant", "instead of calling the same tool again"):
            assert phrase in text

    def test_read_tool_descriptions_name_the_doctypes_that_can_be_read(self):
        async def go(session, init):
            return {t.name: t.description for t in (await session.list_tools()).tools}
        descriptions = run_client(go, READ_CTX)
        for name in ("get_list", "get_document", "search_document", "get_count", "aggregate"):
            assert "Readable DocTypes:" in descriptions[name] and "Sales Order" in descriptions[name]
        assert "Server Script" not in " ".join(descriptions.values())


class TestFailuresAreFlaggedAndSayWhatToDo:
    @pytest.mark.parametrize("status,flagged", [
        ("permission_denied", True), ("system_error", True), ("error", True),
        ("success", False), ("empty", False), ("not_found", False),
    ])
    def test_only_real_failures_are_flagged_as_errors(self, status, flagged):
        assert (status in ERROR_STATUSES) is flagged

    def _call(self, tool, args, ctx=READ_CTX, patched=None):
        async def go(session, init):
            return await session.call_tool(tool, args)
        if patched:
            with patched:
                return run_client(go, ctx)
        return run_client(go, ctx)

    def test_a_refused_call_is_an_error_result(self):
        res = self._call("get_list", {"doctype": "Server Script"})
        body = json.loads(res.content[0].text)
        assert res.is_error and body["status"] == "permission_denied"

    def test_an_erpnext_failure_is_an_error_result(self):
        envelope = {"status": "system_error", "data": None, "error": "boom", "has_more": False, "success": False}
        res = self._call("get_count", {"doctype": "Sales Order"}, patched=patch.object(crud, "get_count", return_value=envelope))
        assert res.is_error

    def test_a_normal_answer_and_an_empty_answer_are_not_errors(self):
        for envelope in ({"status": "success", "data": 3, "error": None, "has_more": False, "success": True},
                         {"status": "empty", "data": [], "error": None, "has_more": False, "success": True}):
            res = self._call("get_count", {"doctype": "Sales Order"}, patched=patch.object(crud, "get_count", return_value=envelope))
            assert not res.is_error

    def test_a_missing_session_tells_the_model_to_stop_and_how_to_fix_it(self):
        for raw in ("No per-user credentials available in request context for user 'x'.",
                    "Strict identity enforcement enabled: tool execution requires an authenticated per-user session",
                    "No request context is active and ERPNEXT_STRICT_IDENTITY is enabled."):
            fixed = add_guidance({"status": "system_error", "data": None, "error": raw, "success": False})
            assert "Do not retry" in fixed["error"] and "get_readonly_auth_token" in fixed["error"]
        other = {"status": "system_error", "data": None, "error": "boom", "success": False}
        assert add_guidance(other) == other

    def test_writes_are_never_offered_or_run_over_mcp(self):
        args = {
            "create_document": {"doctype": "Sales Order", "fields": {"a": 1}},
            "update_document": {"doctype": "Sales Order", "name": "X", "fields": {"a": 1}},
            "delete_document": {"doctype": "Sales Order", "name": "X"},
            "cancel_document": {"doctype": "Sales Order", "name": "X"},
            "submit_document": {"doctype": "Sales Order", "name": "X"},
        }
        assert set(args) == set(WRITE_TOOLS)
        for tool in sorted(WRITE_TOOLS):
            res = dispatch_tool(tool, args[tool], READ_CTX)
            assert res["status"] == "permission_denied" and "Do not retry" in res["error"], tool
        res = dispatch_tool("convert_document", {"target_doctype": "Delivery Note"}, WRITE_CTX)
        assert res["status"] == "error" and "Unknown tool" in res["message"]


class TestHttpSignIn:
    def app(self):
        return create_http_app(jwt_secret=SECRET)

    def post(self, client, headers=None):
        base = {"Accept": "application/json, text/event-stream"}
        base.update(headers or {})
        return client.post("/mcp", headers=base, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}}})

    def test_a_missing_token_gets_a_bearer_challenge(self):
        with TestClient(self.app()) as client:
            res = self.post(client)
        assert res.status_code == 401 and res.headers["www-authenticate"].startswith("Bearer")

    def test_an_expired_token_says_how_to_get_a_new_one(self):
        with TestClient(self.app()) as client:
            res = self.post(client, {"Authorization": f"Bearer {token(exp_delta=datetime.timedelta(minutes=-5))}"})
        assert res.status_code == 401 and res.headers["www-authenticate"].startswith("Bearer")
        assert "get_readonly_auth_token" in res.json()["detail"]

    @pytest.mark.parametrize("path", ["/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"])
    def test_oauth_discovery_is_a_plain_404_so_clients_use_the_bearer_token(self, path):
        with TestClient(self.app()) as client:
            res = client.get(path)
        assert res.status_code == 404 and "Bearer" in res.json()["detail"]

    def test_a_valid_token_connects(self):
        with TestClient(self.app()) as client:
            res = self.post(client, {"Authorization": f"Bearer {token()}"})
        assert res.status_code == 200 and "instructions" in res.text

    def test_the_health_check_stays_open(self):
        with TestClient(self.app()) as client:
            assert client.get("/health").status_code == 200


class TestAggregateSortHint:
    """Seen in the first real Claude Code session: it sorted by the alias 'count desc', was refused with a bare
    'Invalid sort parameter', and had to guess again. The refusal now says what is accepted."""

    def test_an_alias_sort_is_refused_with_the_accepted_form(self):
        res = dispatch_tool("aggregate", {"doctype": "Sales Order", "group_by": "customer", "metric": "name",
                                          "aggregation_fn": "count", "sort": "count desc"}, READ_CTX)
        assert res["status"] == "permission_denied"
        assert "'customer'" in res["error"] and "'name'" in res["error"] and "name desc" in res["error"]

    def test_the_accepted_forms_still_work(self):
        ok = {"status": "success", "data": [], "error": None, "has_more": False, "success": True}
        for sort in ("name desc", "customer asc", "name"):
            with patch.object(crud, "aggregate", return_value=ok):
                res = dispatch_tool("aggregate", {"doctype": "Sales Order", "group_by": "customer", "metric": "name",
                                                  "aggregation_fn": "count", "sort": sort}, READ_CTX)
            assert res["status"] == "success", sort

    def test_the_tool_schema_explains_sort(self):
        from mcp_erpnext.schemas import TOOL_INPUT_SCHEMAS
        text = TOOL_INPUT_SCHEMAS["aggregate"].model_json_schema()["properties"]["sort"]["description"]
        assert "group_by field or the metric field" in text
