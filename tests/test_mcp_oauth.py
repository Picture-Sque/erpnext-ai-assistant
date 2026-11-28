"""
OAuth 2.1 protected-resource behaviour of the MCP server (docs/MCP_OAUTH_DESIGN.md).

Frappe is the authorization server. These tests stand in for it with an httpx mock transport, so they check what
our server does with each answer: valid, expired, revoked, wrong client, missing scope, ERPNext down. They also check
that the two token types stay separate (legacy Desk token and Frappe OAuth token), that nothing secret is logged or
audited, and that an OAuth-authenticated caller gets no more than any other read-only caller.
"""

import asyncio
import datetime
import json
import logging
import sqlite3
import time

import httpx
import jwt
import pytest
from starlette.testclient import TestClient

from mcp_erpnext import audit, crud
from mcp_erpnext.auth import current_request_context
from mcp_erpnext.errors import ERPNextConfigError
from mcp_erpnext.oauth import (
    FailureLimiter,
    OAuthConfig,
    OAuthTokenVerifier,
    classify_token,
    protected_resource_metadata_url,
    request_context_from_access_token,
    resolve_oauth,
)
from mcp_erpnext.policy import READ_TOOLS, WRITE_TOOLS
from mcp_erpnext.server import BearerAuthMiddleware, create_http_app, create_server, dispatch_tool

SECRET = "super_secret_test_key_at_least_32_bytes_long"
CLIENT_ID = "mcp-test-client"
GOOD = "A" * 30  # Frappe's access tokens are opaque 30 character strings
ERP = "https://erp.test"

BASE = dict(
    erpnext_internal_base_url=ERP,
    erpnext_public_base_url=ERP,
    allowed_client_ids=frozenset({CLIENT_ID}),
)


def config(**over):
    values = dict(BASE, mode="both")
    values.update(over)
    return OAuthConfig(**values)


class FakeErp:
    """What Frappe answers to the three calls the verifier makes."""

    def __init__(self):
        self.active = True
        self.exp = int(time.time()) + 3600
        self.scope = "mcp.read"
        self.client_id = CLIENT_ID
        self.user = "jane@example.com"
        self.roles = ["Sales User", "All"]
        self.whoami_status = 200
        self.introspect_status = 200
        self.calls = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if request.url.path.endswith("introspect_token"):
            if self.introspect_status != 200:
                return httpx.Response(self.introspect_status, json={})
            return httpx.Response(200, json={"active": self.active, "exp": self.exp, "scope": self.scope, "client_id": self.client_id})
        if request.url.path.endswith("get_logged_user"):
            if self.whoami_status != 200:
                return httpx.Response(self.whoami_status, json={})
            return httpx.Response(200, json={"message": self.user})
        if request.url.path.endswith("get_roles"):
            return httpx.Response(200, json={"message": self.roles})
        return httpx.Response(404, json={})

    def factory(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def erp():
    return FakeErp()


@pytest.fixture(autouse=True)
def audit_db(tmp_path, monkeypatch):
    path = str(tmp_path / "audit.db")
    monkeypatch.setenv("MCP_AUDIT_DB_PATH", path)
    return path


def audit_rows(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()]
    finally:
        conn.close()


def verifier_for(erp, **over):
    clock = {"t": 1000.0}
    v = OAuthTokenVerifier(config(**over), http_client_factory=erp.factory, wall_clock=time.time, monotonic=lambda: clock["t"])
    v.clock = clock
    return v


def run(coro):
    return asyncio.run(coro)


def legacy_jwt(**claims):
    now = datetime.datetime.now(datetime.timezone.utc)
    payload = {"sub": "desk@example.com", "roles": ["Sales User"], "iat": now, "exp": now + datetime.timedelta(hours=1)}
    payload.update(claims)
    return jwt.encode(payload, SECRET, algorithm="HS256")


# ---------------------------------------------------------------------------------------------------------------
class TestTokenClassification:
    @pytest.mark.parametrize("token,kind", [
        (GOOD, "oauth"), ("abcDEF123", "oauth"), ("", "oauth"), ("a.b.c", "oauth"),
        ("mock_user_Sales User", "legacy"), ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig", "legacy"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.", "legacy"),
    ])
    def test_the_two_token_types_are_told_apart_by_shape(self, token, kind):
        assert classify_token(token) == kind

    def test_a_real_desk_token_is_legacy_and_a_frappe_token_is_oauth(self):
        assert classify_token(legacy_jwt()) == "legacy"
        assert classify_token(GOOD) == "oauth"


class TestConfiguration:
    def test_defaults_are_both_mode_and_a_30_second_cache(self):
        c = OAuthConfig.from_env({})
        assert c.mode == "both" and c.cache_seconds == 30 and c.scope == "mcp.read"

    def test_the_cache_can_be_shortened_but_never_lengthened(self):
        assert OAuthConfig.from_env({"MCP_OAUTH_CACHE_SECONDS": "5"}).cache_seconds == 5
        assert OAuthConfig.from_env({"MCP_OAUTH_CACHE_SECONDS": "600"}).cache_seconds == 30
        assert OAuthConfig.from_env({"MCP_OAUTH_CACHE_SECONDS": "junk"}).cache_seconds == 30

    def test_client_ids_are_read_from_a_list(self):
        c = OAuthConfig.from_env({"MCP_OAUTH_ALLOWED_CLIENT_IDS": "a, b  c"})
        assert c.allowed_client_ids == frozenset({"a", "b", "c"})

    @pytest.mark.parametrize("url", ["http://erp.example.com", "http://192.168.1.5:8081"])
    def test_plain_http_off_loopback_is_refused_even_with_the_dev_flag(self, url):
        problems = config(erpnext_public_base_url=url, allow_insecure_dev=True).problems()
        assert any("must be https" in p for p in problems)

    def test_plain_http_on_loopback_needs_the_dev_flag(self):
        local = dict(erpnext_internal_base_url="http://localhost:8081", erpnext_public_base_url="http://localhost:8081")
        assert any("MCP_ALLOW_INSECURE_DEV" in p for p in config(**local).problems())
        assert config(**local, allow_insecure_dev=True).problems() == []

    def test_https_is_always_fine_and_a_client_allow_list_is_required(self):
        assert config().problems() == []
        assert any("MCP_OAUTH_ALLOWED_CLIENT_IDS" in p for p in config(allowed_client_ids=frozenset()).problems())

    def test_legacy_mode_never_needs_oauth_settings(self):
        assert resolve_oauth(OAuthConfig(mode="legacy")) is None

    def test_both_mode_with_an_unusable_config_keeps_legacy_and_warns(self, caplog):
        with caplog.at_level(logging.WARNING, logger="mcp_erpnext.oauth"):
            assert resolve_oauth(OAuthConfig(mode="both")) is None
        assert any("OAuth is disabled" in r.message for r in caplog.records)

    def test_oauth_mode_with_an_unusable_config_refuses_to_start(self):
        with pytest.raises(ERPNextConfigError, match="OAuth mode cannot start"):
            resolve_oauth(OAuthConfig(mode="oauth"))

    def test_an_unknown_mode_is_an_error(self):
        with pytest.raises(ERPNextConfigError):
            resolve_oauth(OAuthConfig(mode="sometimes"))

    def test_the_metadata_url_puts_the_well_known_segment_before_the_path(self):
        assert protected_resource_metadata_url("https://mcp.example.com/mcp") == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp"
        assert protected_resource_metadata_url("https://mcp.example.com") == "https://mcp.example.com/.well-known/oauth-protected-resource"


class TestVerifier:
    def test_a_valid_token_becomes_the_erpnext_user_with_their_roles(self, erp):
        r = run(verifier_for(erp).verify(GOOD))
        a = r.access_token
        assert a and a.subject == "jane@example.com" and a.client_id == CLIENT_ID and a.scopes == ["mcp.read"]
        assert a.claims["roles"] == ["Sales User", "All"] and a.claims["auth_method"] == "oauth" and not r.from_cache

    def test_a_second_check_inside_the_window_is_served_from_the_cache(self, erp):
        v = verifier_for(erp)
        run(v.verify(GOOD))
        calls = len(erp.calls)
        r = run(v.verify(GOOD))
        assert r.from_cache and len(erp.calls) == calls

    def test_the_cache_is_gone_after_30_seconds_so_a_revoked_token_stops_working(self, erp):
        v = verifier_for(erp)
        run(v.verify(GOOD))
        erp.active = False  # revoked in Desk
        assert run(v.verify(GOOD)).from_cache  # still inside the window
        v.clock["t"] += 31
        r = run(v.verify(GOOD))
        assert r.access_token is None and r.reason == "not_active"

    def test_evicting_forces_a_fresh_check(self, erp):
        v = verifier_for(erp)
        run(v.verify(GOOD))
        erp.active = False
        v.evict(GOOD)
        assert run(v.verify(GOOD)).reason == "not_active"

    def test_the_cache_never_outlives_the_token(self, erp):
        erp.exp = int(time.time()) + 3
        v = verifier_for(erp)
        run(v.verify(GOOD))
        (entry,) = v._cache.values()
        assert entry[1] - v.clock["t"] <= 3.01

    @pytest.mark.parametrize("change,reason", [
        (dict(active=False), "not_active"),
        (dict(exp=int(time.time()) - 5), "expired"),
        (dict(scope="all openid"), "insufficient_scope"),
        (dict(scope=""), "insufficient_scope"),
        (dict(client_id="some-other-client"), "client_not_allowed"),
        (dict(client_id=""), "client_not_allowed"),
        (dict(whoami_status=401), "rejected_by_erpnext"),
        (dict(whoami_status=403), "rejected_by_erpnext"),
        (dict(user="Guest"), "no_user"),
    ])
    def test_a_token_that_fails_any_check_is_refused_with_a_reason(self, erp, change, reason):
        for k, v in change.items():
            setattr(erp, k, v)
        r = run(verifier_for(erp).verify(GOOD))
        assert r.access_token is None and r.reason == reason and not r.upstream_unavailable

    def test_erpnext_being_down_is_reported_as_unavailable_not_as_a_bad_token(self, erp):
        erp.introspect_status = 503
        r = run(verifier_for(erp).verify(GOOD))
        assert r.access_token is None and r.upstream_unavailable

    def test_a_network_failure_is_reported_as_unavailable(self):
        def boom(request):
            raise httpx.ConnectError("down")
        v = OAuthTokenVerifier(config(), http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(boom)))
        r = run(v.verify(GOOD))
        assert r.access_token is None and r.upstream_unavailable

    def test_nonsense_from_introspection_is_a_refusal(self):
        for body in ("not json", "[]", "null"):
            v = OAuthTokenVerifier(config(), http_client_factory=lambda b=body: httpx.AsyncClient(
                transport=httpx.MockTransport(lambda req: httpx.Response(200, text=b))))
            assert run(v.verify(GOOD)).access_token is None

    def test_a_scope_must_be_present_not_merely_a_substring(self, erp):
        erp.scope = "mcp.readonly all"
        assert run(verifier_for(erp).verify(GOOD)).reason == "insufficient_scope"
        erp.scope = "all mcp.read openid"
        assert run(verifier_for(erp).verify(GOOD)).access_token is not None

    def test_the_context_runs_as_the_user_read_only_with_the_bearer_token_forwarded(self, erp, monkeypatch):
        monkeypatch.setenv("ERPNEXT_BASE_URL", ERP)
        a = run(verifier_for(erp).verify(GOOD)).access_token
        ctx = request_context_from_access_token(a)
        assert ctx.user_id == "jane@example.com" and ctx.roles == ("Sales User", "All") and ctx.read_only is True
        assert ctx.credentials.get_headers()["Authorization"] == f"Bearer {GOOD}" and ctx.credentials.base_url == ERP
        assert "Cookie" not in ctx.credentials.get_headers()
        assert GOOD not in repr(ctx) and GOOD not in repr(ctx.credentials)


class TestFailureLimiter:
    def test_blocks_after_the_limit_and_recovers_after_the_window(self):
        t = {"now": 0.0}
        lim = FailureLimiter(limit=3, window_seconds=60, clock=lambda: t["now"])
        for _ in range(3):
            assert not lim.blocked("1.2.3.4")
            lim.record("1.2.3.4")
        assert lim.blocked("1.2.3.4") and not lim.blocked("5.6.7.8")
        t["now"] += 61
        assert not lim.blocked("1.2.3.4")


# ---------------------------------------------------------------------------------------------------------------
class Probe:
    """A stand-in for the MCP app that records who the request was authenticated as."""

    def __init__(self):
        self.seen = []

    async def __call__(self, scope, receive, send):
        info = audit.current_auth_info.get() or {}
        ctx = current_request_context.get()
        self.seen.append({"user": getattr(ctx, "user_id", None), "roles": getattr(ctx, "roles", None), "method": info.get("method"),
                          "client_id": info.get("client_id"), "auth": getattr(getattr(ctx, "credentials", None), "get_headers", lambda: {})()})
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b"{}"})


def middleware(erp, mode="both", probe=None, **over):
    probe = probe or Probe()
    cfg = config(mode=mode, **over)
    mw = BearerAuthMiddleware(
        probe, jwt_secret=SECRET, oauth_config=cfg,
        verifier=OAuthTokenVerifier(cfg, http_client_factory=erp.factory),
        limiter=FailureLimiter(limit=cfg.rate_limit),
    )
    return mw, probe


def client_for(mw):
    return TestClient(mw, base_url="http://localhost:8010")


def get(client, token=None, path="/mcp"):
    return client.get(path, headers={"Authorization": f"Bearer {token}"} if token else {})


@pytest.fixture(autouse=True)
def env_erpnext(monkeypatch):
    monkeypatch.setenv("ERPNEXT_BASE_URL", ERP)
    monkeypatch.delenv("ALLOW_DEV_MOCK_AUTH", raising=False)


class TestHttpLayer:
    def test_no_token_gets_a_401_that_points_at_the_resource_metadata(self, erp):
        mw, _ = middleware(erp)
        r = get(client_for(mw))
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == 'Bearer resource_metadata="http://localhost:8010/.well-known/oauth-protected-resource/mcp"'

    def test_the_resource_metadata_names_this_server_and_the_authorization_server(self, erp):
        mw, _ = middleware(erp)
        for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
            body = get(client_for(mw), path=path).json()
            assert body["resource"] == "http://localhost:8010/mcp" and body["authorization_servers"] == [ERP]
            assert body["scopes_supported"] == ["mcp.read"] and body["bearer_methods_supported"] == ["header"]

    def test_other_well_known_paths_are_404(self, erp):
        mw, _ = middleware(erp)
        assert get(client_for(mw), path="/.well-known/oauth-authorization-server").status_code == 404

    def test_the_public_base_url_setting_wins_over_the_request_host(self, erp):
        mw, _ = middleware(erp, mcp_public_base_url="https://mcp.example.com")
        body = get(client_for(mw), path="/.well-known/oauth-protected-resource/mcp").json()
        assert body["resource"] == "https://mcp.example.com/mcp"

    def test_forwarded_headers_are_ignored_unless_the_proxy_is_trusted(self, erp):
        headers = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.example.net"}
        mw, _ = middleware(erp)
        body = client_for(mw).get("/.well-known/oauth-protected-resource/mcp", headers=headers).json()
        assert body["resource"] == "http://localhost:8010/mcp"
        mw2, _ = middleware(erp, trust_proxy=True)
        body2 = client_for(mw2).get("/.well-known/oauth-protected-resource/mcp", headers=headers).json()
        assert body2["resource"] == "https://evil.example.net/mcp"

    def test_a_valid_oauth_token_reaches_the_app_as_that_user_with_the_token_forwarded(self, erp):
        mw, probe = middleware(erp)
        assert get(client_for(mw), GOOD).status_code == 200
        (seen,) = probe.seen
        assert seen["user"] == "jane@example.com" and seen["roles"] == ("Sales User", "All")
        assert seen["method"] == "oauth" and seen["client_id"] == CLIENT_ID
        assert seen["auth"]["Authorization"] == f"Bearer {GOOD}"

    @pytest.mark.parametrize("change", [dict(active=False), dict(exp=int(time.time()) - 5), dict(scope="all"), dict(client_id="x"), dict(whoami_status=401)])
    def test_an_invalid_oauth_token_gets_the_same_401_every_time(self, erp, change):
        for k, v in change.items():
            setattr(erp, k, v)
        mw, probe = middleware(erp)
        r = get(client_for(mw), GOOD)
        assert r.status_code == 401 and probe.seen == []
        assert r.json() == {"detail": "The access token is invalid or has expired."}
        assert r.headers["www-authenticate"].startswith('Bearer error="invalid_token"') and "resource_metadata=" in r.headers["www-authenticate"]

    def test_erpnext_down_is_a_503_not_a_401(self, erp):
        erp.introspect_status = 503
        mw, _ = middleware(erp)
        r = get(client_for(mw), GOOD)
        assert r.status_code == 503 and r.headers["retry-after"] == "5"

    def test_a_desk_token_still_works_in_both_mode(self, erp):
        mw, probe = middleware(erp, mode="both")
        assert get(client_for(mw), legacy_jwt()).status_code == 200
        assert probe.seen[0]["user"] == "desk@example.com" and probe.seen[0]["method"] == "legacy" and erp.calls == []

    def test_a_desk_token_is_refused_in_oauth_mode_with_the_same_answer_as_a_bad_oauth_token(self, erp):
        erp.active = False
        mw, probe = middleware(erp, mode="oauth")
        desk = get(client_for(mw), legacy_jwt())
        bad = get(client_for(mw), GOOD)
        assert desk.status_code == bad.status_code == 401 and probe.seen == []
        assert desk.json() == bad.json() and desk.headers["www-authenticate"] == bad.headers["www-authenticate"]

    def test_a_dev_mock_token_is_refused_in_oauth_mode(self, erp, monkeypatch):
        monkeypatch.setenv("ALLOW_DEV_MOCK_AUTH", "true")
        mw, probe = middleware(erp, mode="oauth")
        assert get(client_for(mw), "mock_dev_Sales User").status_code == 401 and probe.seen == []

    def test_an_oauth_token_is_not_accepted_when_oauth_is_off(self, erp):
        probe = Probe()
        mw = BearerAuthMiddleware(probe, jwt_secret=SECRET)  # legacy mode: no oauth configuration
        r = get(client_for(mw), GOOD)
        assert r.status_code == 401 and probe.seen == [] and erp.calls == []
        assert "www-authenticate" in r.headers and "resource_metadata" not in r.headers["www-authenticate"]
        assert get(client_for(mw), path="/.well-known/oauth-protected-resource").status_code == 404

    def test_a_desk_token_never_triggers_a_call_to_erpnext_for_validation(self, erp):
        mw, _ = middleware(erp, mode="both")
        get(client_for(mw), legacy_jwt())
        assert erp.calls == []

    def test_health_stays_open(self, erp):
        mw, probe = middleware(erp)
        assert get(client_for(mw), path="/health").status_code == 200

    def test_repeated_bad_tokens_are_rate_limited(self, erp):
        erp.active = False
        mw, _ = middleware(erp, rate_limit=3)
        c = client_for(mw)
        assert [get(c, GOOD).status_code for _ in range(3)] == [401, 401, 401]
        r = get(c, GOOD)
        assert r.status_code == 429 and r.headers["retry-after"] == "60"
        erp.active = True  # even a good token waits out the block from the same address
        assert get(c, GOOD).status_code == 429


class TestAuditAndSecrets:
    def test_a_validation_a_rejection_and_the_tool_call_rows_never_contain_the_token(self, erp, audit_db, caplog):
        mw, probe = middleware(erp)
        c = client_for(mw)
        with caplog.at_level(logging.DEBUG):
            get(c, GOOD)
            erp.active = False
            get(c, "B" * 30)
            audit.log_call("get_count", {"doctype": "Sales Order"}, {"status": "success", "data": 1}, probe.seen and None)
        rows = audit_rows(audit_db)
        events = [json.loads(r["details"]) for r in rows if r["operation"] == "mcp:auth"]
        assert [e["event"] for e in events] == ["token_validated", "token_rejected"]
        assert events[0]["client_id"] == CLIENT_ID and events[0]["auth_method"] == "oauth"
        assert events[1]["reason"] == "not_active"
        blob = json.dumps(rows) + caplog.text
        assert GOOD not in blob and "B" * 30 not in blob
        validated = [r for r in rows if r["operation"] == "mcp:auth"][0]
        assert validated["user_id"] == "jane@example.com" and validated["outcome"] == "success"

    def test_a_cached_check_is_not_audited_again(self, erp, audit_db):
        mw, _ = middleware(erp)
        c = client_for(mw)
        get(c, GOOD)
        get(c, GOOD)
        assert len([r for r in audit_rows(audit_db) if r["operation"] == "mcp:auth"]) == 1

    def test_tool_call_rows_record_the_auth_method_and_client_id(self, audit_db):
        token = audit.current_auth_info.set({"method": "oauth", "client_id": CLIENT_ID})
        try:
            audit.log_call("get_count", {"doctype": "Sales Order"}, {"status": "success", "data": 1}, None)
        finally:
            audit.current_auth_info.reset(token)
        (row,) = audit_rows(audit_db)
        d = json.loads(row["details"])
        assert d["auth_method"] == "oauth" and d["client_id"] == CLIENT_ID

    def test_legacy_requests_are_recorded_as_legacy(self, erp, audit_db):
        seen = {}

        async def app(scope, receive, send):
            audit.log_call("get_count", {"doctype": "Sales Order"}, {"status": "success", "data": 1}, current_request_context.get())
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        cfg = config()
        mw = BearerAuthMiddleware(app, jwt_secret=SECRET, oauth_config=cfg, verifier=OAuthTokenVerifier(cfg, http_client_factory=erp.factory))
        get(client_for(mw), legacy_jwt())
        d = json.loads(audit_rows(audit_db)[-1]["details"])
        assert d["auth_method"] == "legacy" and d["client_id"] is None

    def test_a_refusal_from_erpnext_evicts_the_cached_token(self, erp):
        mw, _ = middleware(erp)
        info = {}

        async def app(scope, receive, send):
            info.update(audit.current_auth_info.get() or {})
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        cfg = config()
        v = OAuthTokenVerifier(cfg, http_client_factory=erp.factory)
        mw = BearerAuthMiddleware(app, jwt_secret=SECRET, oauth_config=cfg, verifier=v)
        get(client_for(mw), GOOD)
        assert v._cache
        info["evict"]()
        assert not v._cache


class TestNothingNewIsReachable:
    """An OAuth-authenticated caller is a read-only caller like any other (protected.py and the registry are untouched)."""

    def ctx(self, erp):
        a = run(verifier_for(erp).verify(GOOD)).access_token
        return request_context_from_access_token(a)

    def test_write_tools_are_refused_and_not_listed(self, erp):
        ctx = self.ctx(erp)
        args = {"create_document": {"doctype": "Customer", "fields": {"customer_name": "X"}},
                "update_document": {"doctype": "Customer", "name": "X", "fields": {"phone": "1"}},
                "delete_document": {"doctype": "Customer", "name": "X"},
                "cancel_document": {"doctype": "Sales Order", "name": "X"},
                "submit_document": {"doctype": "Sales Order", "name": "X"}}
        for tool in WRITE_TOOLS:
            assert dispatch_tool(tool, args[tool], ctx)["status"] == "permission_denied", tool

        from mcp_erpnext import protected  # the guard stays in front of every request
        assert protected.is_protected_doctype("Server Script")

        async def listing():
            handler = create_server(default_context=ctx).get_request_handler("tools/list").handler
            from unittest.mock import MagicMock
            return {t.name for t in (await handler(MagicMock(), None)).tools}
        assert asyncio.run(listing()) == set(READ_TOOLS)

    @pytest.mark.parametrize("doctype", ["Server Script", "Client Script", "Custom Field", "Workflow", "Role", "System Settings"])
    def test_protected_doctypes_are_still_refused(self, erp, doctype):
        res = dispatch_tool("get_list", {"doctype": doctype}, self.ctx(erp))
        assert res["status"] == "permission_denied"
