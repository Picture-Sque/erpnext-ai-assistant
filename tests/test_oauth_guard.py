"""
The Frappe-side guard (ai_assistant/ai_assistant/oauth_guard.py): PKCE and redirect rules for the OAuth endpoints,
and read-only enforcement for tokens that carry the mcp.read scope. The decisions are pure functions, so Frappe is not
needed to test them.
"""

import pathlib

import pytest

from ai_assistant.ai_assistant import oauth_guard as g
from mcp_erpnext import protected

CHALLENGE = "a" * 43
VERIFIER = "v" * 43
LOCAL = "http://localhost:8765/callback"
DEFAULT = g.GuardSettings()


def authorize(**over):
    form = {"response_type": "code", "code_challenge": CHALLENGE, "code_challenge_method": "S256", "redirect_uri": LOCAL, "client_id": "c"}
    form.update(over)
    return form


def decide(method="GET", path="/api/resource/Customer", form=None, authorization=None, settings=DEFAULT, scopes=None, age=None):
    return g.check_request(method, path, form or {}, authorization, settings, lambda t: scopes, age)


class TestSharedLists:
    def test_the_protected_doctype_list_matches_the_mcp_servers(self):
        assert g.PROTECTED_DOCTYPES == protected.PROTECTED_DOCTYPES

    def test_the_read_only_methods_are_ones_the_mcp_server_may_call(self):
        assert {"frappe.client.get_count", "frappe.client.has_permission", "frappe.desk.query_report.run"} <= g.READ_ONLY_METHODS
        # the two identity lookups are made by the verifier, not by the tools
        assert {"frappe.auth.get_logged_user", "frappe.core.doctype.user.user.get_roles"} <= g.READ_ONLY_METHODS
        assert not any("convert" in m or m.endswith(("make_delivery_note", "make_sales_invoice")) for m in g.READ_ONLY_METHODS)


class TestAuthorize:
    @pytest.mark.parametrize("path", g.AUTHORIZE_PATHS)
    def test_a_good_request_passes(self, path):
        assert decide(path=path, form=authorize()) is None

    @pytest.mark.parametrize("path", g.AUTHORIZE_PATHS)
    @pytest.mark.parametrize("rt", ["token", "id_token", "code id_token", "code token", "", None])
    def test_implicit_and_hybrid_flows_are_refused(self, path, rt):
        r = decide(path=path, form=authorize(response_type=rt))
        assert r and r.status == 400 and r.error == "unsupported_response_type"

    @pytest.mark.parametrize("over", [
        dict(code_challenge=None), dict(code_challenge=""), dict(code_challenge="short"), dict(code_challenge="a" * 129),
        dict(code_challenge="a" * 42 + "+"), dict(code_challenge_method="plain"), dict(code_challenge_method=None),
        dict(code_challenge_method="s256"),
    ])
    def test_pkce_with_s256_is_required(self, over):
        r = decide(path=g.AUTHORIZE_PATHS[0], form=authorize(**over))
        assert r and r.error == "invalid_request" and "PKCE" in r.description

    @pytest.mark.parametrize("uri", [
        "http://localhost:1234/callback", "http://127.0.0.1:9/cb", "http://[::1]:5000/cb", "https://localhost/cb",
    ])
    def test_loopback_redirects_are_allowed_on_any_port(self, uri):
        assert decide(path=g.AUTHORIZE_PATHS[0], form=authorize(redirect_uri=uri)) is None

    @pytest.mark.parametrize("uri", [
        None, "", "https://evil.example.com/cb", "http://localhost.evil.com/cb", "http://evil.com/?x=http://localhost/",
        "javascript:alert(1)", "http://localhost/cb#frag", "ftp://localhost/cb", "http://127.0.0.1.evil.com/cb",
        "https://claude.ai/api/mcp/auth_callback",
    ])
    def test_every_other_redirect_is_refused(self, uri):
        r = decide(path=g.AUTHORIZE_PATHS[0], form=authorize(redirect_uri=uri))
        assert r and r.error == "invalid_request" and "redirect_uri" in r.description

    def test_extra_redirect_uris_are_exact_match_only(self):
        s = g.GuardSettings(extra_redirect_uris=frozenset({"https://claude.ai/api/mcp/auth_callback"}))
        assert decide(path=g.AUTHORIZE_PATHS[0], form=authorize(redirect_uri="https://claude.ai/api/mcp/auth_callback"), settings=s) is None
        assert decide(path=g.AUTHORIZE_PATHS[0], form=authorize(redirect_uri="https://claude.ai/api/mcp/auth_callback/x"), settings=s)
        assert decide(path=g.AUTHORIZE_PATHS[0], form=authorize(redirect_uri="https://claude.ai/other"), settings=s)


class TestTokenEndpoint:
    def test_the_code_grant_needs_a_verifier(self):
        assert decide("POST", g.TOKEN_PATH, {"grant_type": "authorization_code", "code_verifier": VERIFIER}) is None
        for form in ({"grant_type": "authorization_code"}, {"grant_type": "authorization_code", "code_verifier": "short"},
                     {"grant_type": "authorization_code", "code_verifier": "v" * 129}):
            r = decide("POST", g.TOKEN_PATH, form)
            assert r and r.error == "invalid_request"

    @pytest.mark.parametrize("grant", ["password", "client_credentials", "implicit", "urn:ietf:params:oauth:grant-type:jwt-bearer", "", None])
    def test_other_grants_are_refused(self, grant):
        r = decide("POST", g.TOKEN_PATH, {"grant_type": grant})
        assert r and r.error == "unsupported_grant_type"

    def test_a_refresh_grant_passes_when_the_token_is_young(self):
        assert decide("POST", g.TOKEN_PATH, {"grant_type": "refresh_token", "refresh_token": "r"}, age=lambda t: 3.0) is None

    def test_an_old_refresh_token_is_refused(self):
        r = decide("POST", g.TOKEN_PATH, {"grant_type": "refresh_token", "refresh_token": "r"}, age=lambda t: 31.0)
        assert r and r.error == "invalid_grant"

    def test_the_age_limit_can_be_turned_off_and_an_unknown_token_is_left_to_frappe(self):
        no_limit = g.GuardSettings(refresh_max_age_days=0)
        assert decide("POST", g.TOKEN_PATH, {"grant_type": "refresh_token", "refresh_token": "r"}, settings=no_limit, age=lambda t: 999.0) is None
        assert decide("POST", g.TOKEN_PATH, {"grant_type": "refresh_token", "refresh_token": "r"}, age=lambda t: None) is None


class TestRegistration:
    def test_open_client_registration_is_off_unless_the_site_turns_it_on(self):
        r = decide("POST", g.REGISTER_PATH, {"redirect_uris": ["https://x"]})
        assert r and r.status == 404
        assert decide("POST", g.REGISTER_PATH, {}, settings=g.GuardSettings(allow_dcr=True)) is None


class TestReadOnlyTokens:
    TOKEN = "Bearer " + "T" * 30

    def read(self, method="GET", path="/api/resource/Customer", scopes="mcp.read"):
        return decide(method, path, {}, self.TOKEN, scopes=scopes)

    @pytest.mark.parametrize("path", [
        "/api/resource/Customer", "/api/resource/Sales Order", "/api/resource/Sales%20Order/SAL-ORD-1", "/api/resource/Item",
        "/api/method/frappe.client.get_count", "/api/method/frappe.client.has_permission", "/api/method/frappe.desk.query_report.run",
        "/api/method/frappe.auth.get_logged_user", "/api/method/frappe.core.doctype.user.user.get_roles",
    ])
    def test_reads_of_ordinary_data_are_allowed(self, path):
        assert self.read(path=path) is None

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_writes_are_refused_for_every_verb(self, method):
        r = self.read(method, "/api/resource/Customer/CUST-1")
        assert r and r.status == 403 and r.error == "insufficient_scope"

    @pytest.mark.parametrize("path", [
        "/api/resource/Server Script", "/api/resource/server%20script", "/api/resource/Server%2520Script", "/api/resource/Client Script/x",
        "/api/resource/Custom Field", "/api/resource/Workflow", "/api/resource/Role", "/api/resource/System Settings", "/api/resource/",
        "/api/method/frappe.client.set_value", "/api/method/frappe.client.insert", "/api/method/frappe.client.submit",
        "/api/method/frappe.desk.form.save.savedocs", "/api/method/run_doc_method", "/api/method/frappe.client.get_count/extra",
        "/api/method/erpnext.selling.doctype.sales_order.sales_order.make_delivery_note",
        "/app/server-script", "/files/x", "/private/files/x", "/api/v2/document/Customer", "/api/resource//Customer", "/api/resource/Customer/../Role",
    ])
    def test_anything_else_is_refused(self, path):
        assert self.read(path=path) is not None

    def test_a_token_without_the_read_scope_is_not_restricted_here(self):
        assert decide("POST", "/api/resource/Customer", {}, self.TOKEN, scopes="all openid") is None

    def test_a_token_that_carries_the_read_scope_alongside_others_is_still_read_only(self):
        assert self.read("POST", "/api/resource/Customer", scopes="all mcp.read") is not None

    def test_an_unknown_token_is_left_to_frappe_to_reject(self):
        assert decide("POST", "/api/resource/Customer", {}, self.TOKEN, scopes=None) is None

    @pytest.mark.parametrize("header", [None, "", "token key:secret", "Basic abc", "Bearer", "Bearer a b"])
    def test_other_credentials_are_not_affected(self, header):
        assert decide("POST", "/api/resource/Customer", {}, header, scopes="mcp.read") is None


class TestSettings:
    def test_defaults(self):
        s = g.settings_from_conf({})
        assert s.allow_dcr is False and s.refresh_max_age_days == 30 and s.extra_redirect_uris == frozenset()

    def test_values_from_the_site_configuration(self):
        s = g.settings_from_conf({"mcp_oauth_extra_redirect_uris": "https://a.example/cb\n https://b.example/cb \n", "mcp_oauth_allow_dcr": 1,
                                  "mcp_oauth_refresh_max_age_days": "7"})
        assert s.extra_redirect_uris == frozenset({"https://a.example/cb", "https://b.example/cb"}) and s.allow_dcr and s.refresh_max_age_days == 7
        assert g.settings_from_conf({"mcp_oauth_extra_redirect_uris": ["https://a.example/cb"], "mcp_oauth_refresh_max_age_days": "x"}).refresh_max_age_days == 30
        assert g.settings_from_conf({"mcp_oauth_refresh_max_age_days": -5}).refresh_max_age_days == 0

    def test_the_hooks_are_registered(self):
        text = pathlib.Path(g.__file__).resolve().parents[1].joinpath("hooks.py").read_text(encoding="utf-8")
        assert "ai_assistant.ai_assistant.oauth_guard.before_request" in text
        assert "ai_assistant.ai_assistant.oauth_guard.revoke_previous_refresh_token" in text


class TestClientNormalisation:
    """A trailing newline in an OAuth Client's scopes made every token fail with 401 (seen live): Frappe splits on one space."""

    def doc(self, **values):
        from types import SimpleNamespace
        return SimpleNamespace(**values)

    @pytest.mark.parametrize("raw,clean", [
        ("mcp.read\n", "mcp.read"), ("mcp.read", "mcp.read"), ("  mcp.read  ", "mcp.read"), ("mcp.read   openid", "mcp.read openid"),
        ("mcp.read\nopenid\n", "mcp.read openid"), ("\tmcp.read\r\n", "mcp.read"),
    ])
    def test_scopes_are_stored_with_single_spaces_and_no_trailing_whitespace(self, raw, clean):
        d = self.doc(scopes=raw, redirect_uris="http://localhost:8765/callback")
        g.normalize_oauth_client(d)
        assert d.scopes == clean

    def test_redirect_uris_on_separate_lines_become_space_separated(self):
        d = self.doc(scopes="mcp.read", redirect_uris="http://localhost:8765/callback\nhttp://127.0.0.1:8765/callback\n")
        g.normalize_oauth_client(d)
        assert d.redirect_uris == "http://localhost:8765/callback http://127.0.0.1:8765/callback"

    def test_empty_or_missing_values_are_left_alone(self):
        d = self.doc(scopes=None, redirect_uris="")
        g.normalize_oauth_client(d)
        assert d.scopes is None and d.redirect_uris == ""
        g.normalize_oauth_client(self.doc())

    def test_the_hook_is_registered(self):
        text = pathlib.Path(g.__file__).resolve().parents[1].joinpath("hooks.py").read_text(encoding="utf-8")
        assert "ai_assistant.ai_assistant.oauth_guard.normalize_oauth_client" in text
