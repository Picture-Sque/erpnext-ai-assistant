"""
Guards for Frappe's OAuth provider and for read-only OAuth tokens (see docs/MCP_OAUTH_DESIGN.md).

Frappe's provider is used as it is; nothing in Frappe or ERPNext is edited. Two hooks of this app add what it lacks:

``before_request``
  * OAuth endpoints: only the authorization code flow with PKCE (S256), a loopback or explicitly allowed redirect
    URI, only the authorization_code and refresh_token grants, an optional maximum refresh token age, and no open
    client registration unless a site setting turns it on.
  * Tokens that carry the ``mcp.read`` scope: ERPNext itself then refuses everything except reads. Without this the
    scope would be only a label, and anyone holding the token could call the ERPNext REST API with the user's full
    permissions. A token with that scope may only GET ``/api/resource/<doctype>`` for doctypes outside the protected
    list, and call a short list of read-only methods.

``OAuth Client`` ``validate``
  * Scopes and redirect URIs are stored with single spaces (see normalize_oauth_client).

``OAuth Bearer Token`` ``after_insert``
  * Refresh token rotation: when a token is issued by a refresh grant, the record that held the presented refresh
    token is revoked, so a refresh token can be used once.

Site configuration (all optional): ``mcp_oauth_extra_redirect_uris`` (list or one per line; exact match, for example
``https://claude.ai/api/mcp/auth_callback`` in Stage 2), ``mcp_oauth_allow_dcr`` (default off),
``mcp_oauth_refresh_max_age_days`` (default 30, 0 means no limit).

The decisions are pure functions of plain values so they can be tested without Frappe; the two hook functions at the
bottom are the thin glue that reads the request and the database. frappe is imported only inside them.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Callable, Iterable, List, Mapping, Optional

READ_SCOPE = "mcp.read"
DEFAULT_REFRESH_MAX_AGE_DAYS = 30

OAUTH_BASE = "/api/method/frappe.integrations.oauth2."
AUTHORIZE_PATHS = (OAUTH_BASE + "authorize", OAUTH_BASE + "approve")
TOKEN_PATH = OAUTH_BASE + "get_token"
REGISTER_PATH = OAUTH_BASE + "register_client"

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
ALLOWED_GRANTS = frozenset({"authorization_code", "refresh_token"})
_CODE_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")

# Keep in step with mcp_erpnext/protected.py PROTECTED_DOCTYPES; tests/test_oauth_guard.py compares the two.
PROTECTED_DOCTYPES = frozenset(
    name.lower()
    for name in (
        "Server Script", "Client Script", "Custom Script", "Custom HTML Block", "Website Script", "Scheduled Job Type",
        "Webhook", "Notification", "Assignment Rule", "Auto Email Report", "Report", "Print Format", "Print Style", "Page",
        "DocType", "DocField", "DocType Action", "DocType Link", "DocType State", "Custom Field", "Property Setter",
        "Customize Form", "Module Def", "Patch Log",
        "Workflow", "Workflow State", "Workflow Action", "Workflow Action Master", "Workflow Transition", "Workflow Document State",
        "DocPerm", "Custom DocPerm", "Role", "Has Role", "Role Permission for Page and Report", "User Permission",
        "System Settings", "Website Settings",
    )
)

# Read-only server methods a read-only token may call: what the MCP server uses, and nothing else.
READ_ONLY_METHODS = frozenset(
    {
        "frappe.client.get_count",
        "frappe.client.has_permission",
        "frappe.desk.query_report.run",
        "frappe.auth.get_logged_user",
        "frappe.core.doctype.user.user.get_roles",
    }
)


@dataclass(frozen=True)
class Refusal:
    status: int
    error: str
    description: str


@dataclass(frozen=True)
class GuardSettings:
    extra_redirect_uris: frozenset = frozenset()
    allow_dcr: bool = False
    refresh_max_age_days: int = DEFAULT_REFRESH_MAX_AGE_DAYS


def settings_from_conf(conf: Mapping) -> GuardSettings:
    extra = conf.get("mcp_oauth_extra_redirect_uris") or []
    if isinstance(extra, str):
        extra = [line.strip() for line in extra.splitlines()]
    try:
        days = int(conf.get("mcp_oauth_refresh_max_age_days", DEFAULT_REFRESH_MAX_AGE_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_REFRESH_MAX_AGE_DAYS
    return GuardSettings(
        extra_redirect_uris=frozenset(u for u in extra if isinstance(u, str) and u),
        allow_dcr=bool(conf.get("mcp_oauth_allow_dcr")),
        refresh_max_age_days=max(0, days),
    )


def is_protected_doctype(name: str) -> bool:
    return re.sub(r"\s+", " ", urllib.parse.unquote(name or "")).strip().lower() in PROTECTED_DOCTYPES


def redirect_uri_allowed(uri: Optional[str], extra: Iterable[str] = ()) -> bool:
    """A loopback http(s) address on any port, or an exact entry of the extra list. Nothing else."""
    if not uri or not isinstance(uri, str):
        return False
    if uri in set(extra):
        return True
    parsed = urllib.parse.urlparse(uri)
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and host in LOOPBACK_HOSTS and not parsed.fragment


def check_oauth_endpoint(
    method: str,
    path: str,
    form: Mapping,
    settings: GuardSettings,
    refresh_token_age_days: Optional[Callable[[str], Optional[float]]] = None,
) -> Optional[Refusal]:
    """Rules for Frappe's OAuth endpoints. Returns a Refusal, or None when the request may continue."""
    if path in AUTHORIZE_PATHS:
        if form.get("response_type") != "code":
            return Refusal(400, "unsupported_response_type", "Only the authorization code flow is allowed.")
        challenge = form.get("code_challenge")
        if not isinstance(challenge, str) or not _CODE_CHALLENGE.match(challenge) or form.get("code_challenge_method") != "S256":
            return Refusal(400, "invalid_request", "PKCE with the S256 method is required.")
        if not redirect_uri_allowed(form.get("redirect_uri"), settings.extra_redirect_uris):
            return Refusal(400, "invalid_request", "The redirect_uri is not allowed.")
        return None

    if path == TOKEN_PATH:
        grant = form.get("grant_type")
        if grant not in ALLOWED_GRANTS:
            return Refusal(400, "unsupported_grant_type", "Only authorization_code and refresh_token are allowed.")
        if grant == "authorization_code":
            verifier = form.get("code_verifier")
            if not isinstance(verifier, str) or not 43 <= len(verifier) <= 128:
                return Refusal(400, "invalid_request", "The PKCE code_verifier is required.")
        elif settings.refresh_max_age_days > 0 and refresh_token_age_days is not None:
            token = form.get("refresh_token")
            age = refresh_token_age_days(token) if isinstance(token, str) and token else None
            if age is not None and age > settings.refresh_max_age_days:
                return Refusal(400, "invalid_grant", "The refresh token is too old. Sign in again.")
        return None

    if path == REGISTER_PATH and not settings.allow_dcr:
        return Refusal(404, "not_found", "Not found.")
    return None


def split_scopes(value: Optional[str]) -> List[str]:
    return [s for s in re.split(r"[\s,]+", value or "") if s]


def bearer_token(authorization: Optional[str]) -> Optional[str]:
    parts = (authorization or "").split(" ")
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1]:
        return parts[1]
    return None


def check_read_only_token(method: str, path: str) -> Optional[Refusal]:
    """What a token carrying the read scope may do: read allowed doctypes and call the read-only methods."""
    refusal = Refusal(403, "insufficient_scope", "This token may only read data.")
    if method.upper() not in ("GET", "HEAD"):
        return refusal
    clean = urllib.parse.unquote(path or "")
    if "//" in clean or ".." in clean.split("/"):
        return refusal
    if clean.startswith("/api/resource/"):
        doctype = clean[len("/api/resource/"):].split("/", 1)[0]
        return None if doctype.strip() and not is_protected_doctype(doctype) else refusal
    if clean.startswith("/api/method/"):
        return None if clean[len("/api/method/"):] in READ_ONLY_METHODS else refusal
    return refusal


def check_request(
    method: str,
    path: str,
    form: Mapping,
    authorization: Optional[str],
    settings: GuardSettings,
    token_scopes: Callable[[str], Optional[str]],
    refresh_token_age_days: Optional[Callable[[str], Optional[float]]] = None,
) -> Optional[Refusal]:
    """The whole decision for one request."""
    refusal = check_oauth_endpoint(method, path, form, settings, refresh_token_age_days)
    if refusal is not None:
        return refusal
    token = bearer_token(authorization)
    if token is not None and path not in (TOKEN_PATH, OAUTH_BASE + "revoke_token", OAUTH_BASE + "introspect_token"):
        scopes = token_scopes(token)
        if scopes is not None and READ_SCOPE in split_scopes(scopes):
            return check_read_only_token(method, path)
    return None


# ---- Frappe glue ------------------------------------------------------------------------------------------------


def _refuse(refusal: Refusal):
    import json

    from werkzeug.exceptions import HTTPException
    from werkzeug.wrappers import Response

    body = {"error": refusal.error, "error_description": refusal.description}
    error = HTTPException(description=refusal.description)
    error.code = refusal.status
    error.response = Response(json.dumps(body), status=refusal.status, mimetype="application/json")
    raise error


def before_request():
    """Hook: runs on every request, before Frappe authenticates it. Does nothing unless the request is OAuth related."""
    import frappe

    request = getattr(frappe.local, "request", None)
    if request is None:
        return
    path = request.path or ""
    authorization = frappe.get_request_header("Authorization")
    is_oauth_path = path.startswith(OAUTH_BASE)
    if not is_oauth_path and bearer_token(authorization) is None:
        return

    def token_scopes(token: str) -> Optional[str]:
        return frappe.db.get_value("OAuth Bearer Token", token, "scopes")

    def refresh_age(refresh_token: str) -> Optional[float]:
        created = frappe.db.get_value("OAuth Bearer Token", {"refresh_token": refresh_token}, "creation")
        if not created:
            return None
        return (frappe.utils.now_datetime() - frappe.utils.get_datetime(created)).total_seconds() / 86400.0

    form = dict(frappe.local.form_dict or {})
    refusal = check_request(
        request.method, path, form, authorization, settings_from_conf(frappe.conf), token_scopes, refresh_age
    )
    if refusal is not None:
        _refuse(refusal)


def normalize_whitespace(value: Optional[str]) -> str:
    """One space between items, nothing at either end. Frappe splits these fields on a single space."""
    return " ".join((value or "").split())


def normalize_oauth_client(doc, method=None):
    """
    Hook (OAuth Client, validate). When Frappe checks an access token on an API call it splits the client's scopes
    on one space, so a trailing newline (easy to type in Desk) or a double space makes every token of that client fail
    with 401, although signing in worked. Redirect URIs are split the same way, so two URIs on separate lines never
    match. Store both with single spaces and no trailing whitespace.
    """
    if getattr(doc, "scopes", None):
        doc.scopes = normalize_whitespace(doc.scopes)
    if getattr(doc, "redirect_uris", None):
        doc.redirect_uris = normalize_whitespace(doc.redirect_uris)


def revoke_previous_refresh_token(doc, method=None):
    """
    Hook (OAuth Bearer Token, after_insert): a refresh grant issues a new token record. Revoke the record that held the
    refresh token that was presented, so each refresh token works once. A replayed one is then refused by Frappe.
    """
    import frappe

    form = frappe.local.form_dict or {}
    if form.get("grant_type") != "refresh_token":
        return
    presented = form.get("refresh_token")
    if not presented or presented == getattr(doc, "refresh_token", None):
        return
    frappe.db.set_value(
        "OAuth Bearer Token",
        {"refresh_token": presented, "name": ("!=", doc.name)},
        "status",
        "Revoked",
        update_modified=False,
    )
