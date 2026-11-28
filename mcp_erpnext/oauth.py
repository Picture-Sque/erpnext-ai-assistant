"""
OAuth 2.1 protected-resource support for the ERPNext MCP server.

Frappe's own OAuth provider (OAuth Client, OAuth Bearer Token) is the authorization server. This module is the
resource-server half: it advertises where to sign in (RFC 9728 metadata), recognises the kind of bearer token it was
given, validates Frappe access tokens, and resolves the ERPNext user so that every call runs as that person.

Design points (docs/MCP_OAUTH_DESIGN.md):
  * Two token types exist: the Desk-minted JWT ("legacy") and Frappe's opaque OAuth access token. They are told apart by
    shape, never by trying one verifier and then the other, so an invalid token of either kind gets the same answer.
  * A Frappe token is validated by introspection (active, not expired, scope, issuing client on an allow-list) and then
    by calling ERPNext with it (`get_logged_user`, `get_roles`). The result is cached for at most 30 seconds and never past
    the token's expiry; a 401 or 403 from ERPNext later evicts it at once.
  * The token is forwarded to ERPNext for tool calls, so ERPNext enforces the user's own permissions. No admin or service
    account is ever used to act for someone.
  * These checks are not tool calls. They use their own small HTTP helper with three fixed paths, so
    `mcp_erpnext/protected.py` and the tool client stay exactly as they were.
  * Tokens, codes and secrets are never logged or audited.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Deque, Dict, FrozenSet, List, Mapping, Optional, Tuple

import httpx
from mcp.server.auth.provider import AccessToken

from mcp_erpnext.errors import ERPNextConfigError

logger = logging.getLogger("mcp_erpnext.oauth")

AUTH_MODES: Tuple[str, ...] = ("oauth", "legacy", "both")
DEFAULT_SCOPE = "mcp.read"
MAX_CACHE_SECONDS = 30
DEFAULT_RATE_LIMIT = 20  # failed validations per client address per minute
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

INTROSPECT_PATH = "/api/method/frappe.integrations.oauth2.introspect_token"
WHOAMI_PATH = "/api/method/frappe.auth.get_logged_user"
ROLES_PATH = "/api/method/frappe.core.doctype.user.user.get_roles"

# A Desk-minted token is a signed JWT (three base64url parts starting "eyJ"). A development mock token starts "mock_".
# Frappe's OAuth access tokens are opaque random strings. Anything else is treated as OAuth.
_JWT_SHAPE = re.compile(r"^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*$")


def classify_token(token: str) -> str:
    """'legacy' for a Desk-minted JWT or a dev mock token, 'oauth' for everything else. Pure, no network, no timing difference."""
    if not isinstance(token, str):
        return "oauth"
    if token.startswith("mock_") or _JWT_SHAPE.match(token):
        return "legacy"
    return "oauth"


def token_fingerprint(token: str) -> str:
    """Short one-way fingerprint for cache keys and diagnostics. Never the token itself."""
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()[:16]


def is_loopback_host(host: Optional[str]) -> bool:
    if not host:
        return False
    host = host.strip().lower().strip("[]")
    return host in LOOPBACK_HOSTS


def _truthy(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _split_ids(value: Optional[str]) -> FrozenSet[str]:
    return frozenset(p.strip() for p in re.split(r"[,\s]+", value or "") if p.strip())


@dataclass(frozen=True)
class OAuthConfig:
    mode: str = "both"
    mcp_public_base_url: Optional[str] = None
    erpnext_public_base_url: Optional[str] = None
    erpnext_internal_base_url: Optional[str] = None
    trust_proxy: bool = False
    allow_insecure_dev: bool = False
    allowed_client_ids: FrozenSet[str] = frozenset()
    scope: str = DEFAULT_SCOPE
    cache_seconds: int = MAX_CACHE_SECONDS
    rate_limit: int = DEFAULT_RATE_LIMIT

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "OAuthConfig":
        env = environ if environ is not None else os.environ
        mode = (env.get("MCP_AUTH_MODE") or "both").strip().lower()
        internal = (env.get("ERPNEXT_BASE_URL") or env.get("ERPNEXT_URL") or "").strip().rstrip("/") or None
        public = (env.get("ERPNEXT_PUBLIC_BASE_URL") or "").strip().rstrip("/") or internal
        mcp_public = (env.get("MCP_PUBLIC_BASE_URL") or "").strip().rstrip("/") or None
        try:
            cache = int(env.get("MCP_OAUTH_CACHE_SECONDS", MAX_CACHE_SECONDS))
        except (TypeError, ValueError):
            cache = MAX_CACHE_SECONDS
        try:
            limit = int(env.get("MCP_OAUTH_RATE_LIMIT", DEFAULT_RATE_LIMIT))
        except (TypeError, ValueError):
            limit = DEFAULT_RATE_LIMIT
        return cls(
            mode=mode,
            mcp_public_base_url=mcp_public,
            erpnext_public_base_url=public,
            erpnext_internal_base_url=internal,
            trust_proxy=_truthy(env.get("MCP_TRUST_PROXY")),
            allow_insecure_dev=_truthy(env.get("MCP_ALLOW_INSECURE_DEV")),
            allowed_client_ids=_split_ids(env.get("MCP_OAUTH_ALLOWED_CLIENT_IDS")),
            scope=(env.get("MCP_OAUTH_SCOPE") or DEFAULT_SCOPE).strip() or DEFAULT_SCOPE,
            cache_seconds=max(0, min(cache, MAX_CACHE_SECONDS)),
            rate_limit=max(1, limit),
        )

    @property
    def wants_oauth(self) -> bool:
        return self.mode in ("oauth", "both")

    def problems(self) -> List[str]:
        """Why OAuth cannot be enabled with this configuration. Empty when it can."""
        out: List[str] = []
        if self.mode not in AUTH_MODES:
            out.append(f"MCP_AUTH_MODE must be one of {', '.join(AUTH_MODES)}, got {self.mode!r}.")
            return out
        if not self.wants_oauth:
            return out
        if not self.allowed_client_ids:
            out.append("MCP_OAUTH_ALLOWED_CLIENT_IDS is empty: name the OAuth Client id(s) created for MCP in Desk.")
        if not self.erpnext_internal_base_url:
            out.append("ERPNEXT_BASE_URL is not set.")
        if not self.erpnext_public_base_url:
            out.append("ERPNEXT_PUBLIC_BASE_URL is not set.")
        for label, url in (
            ("MCP_PUBLIC_BASE_URL", self.mcp_public_base_url),
            ("ERPNEXT_PUBLIC_BASE_URL", self.erpnext_public_base_url),
            ("ERPNEXT_BASE_URL", self.erpnext_internal_base_url),
        ):
            if not url:
                continue
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme == "https":
                continue
            if parsed.scheme == "http" and is_loopback_host(parsed.hostname) and self.allow_insecure_dev:
                continue
            if parsed.scheme == "http" and is_loopback_host(parsed.hostname):
                out.append(f"{label} is plain http on a loopback address: set MCP_ALLOW_INSECURE_DEV=1 for local development.")
            else:
                out.append(f"{label} must be https (plain http is refused for OAuth outside local development).")
        return out


def resolve_oauth(config: OAuthConfig) -> Optional[OAuthConfig]:
    """
    The config when OAuth can run, otherwise None. In `both` mode a configuration that cannot run OAuth leaves the
    legacy path working and says why; in `oauth` mode it is a startup error, because there would be no way in.
    """
    problems = config.problems()
    if config.mode not in AUTH_MODES:
        raise ERPNextConfigError(problems[0])
    if not config.wants_oauth:
        return None
    if problems:
        if config.mode == "oauth":
            raise ERPNextConfigError("OAuth mode cannot start: " + " ".join(problems))
        logger.warning("OAuth is disabled, the legacy token path stays available: %s", " ".join(problems))
        return None
    return config


def public_base_url(scope: Mapping[str, Any], config: OAuthConfig) -> str:
    """This server's public base URL: the configured one, else built from the request (forwarded headers only if trusted)."""
    if config.mcp_public_base_url:
        return config.mcp_public_base_url
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
    scheme = scope.get("scheme") or "http"
    host = headers.get("host") or ""
    if config.trust_proxy:
        scheme = headers.get("x-forwarded-proto", scheme).split(",")[0].strip() or scheme
        host = headers.get("x-forwarded-host", host).split(",")[0].strip() or host
    return f"{scheme}://{host}".rstrip("/")


def resource_url(base_url: str, path: str = "/mcp") -> str:
    return base_url.rstrip("/") + path


def protected_resource_metadata_url(resource: str) -> str:
    """RFC 9728 well-known location: the well-known segment goes before the resource path."""
    parsed = urllib.parse.urlparse(resource)
    path = parsed.path if parsed.path not in ("", "/") else ""
    return f"{parsed.scheme}://{parsed.netloc}/.well-known/oauth-protected-resource{path}"


def protected_resource_metadata(resource: str, config: OAuthConfig) -> Dict[str, Any]:
    return {
        "resource": resource,
        "authorization_servers": [config.erpnext_public_base_url],
        "scopes_supported": [config.scope],
        "bearer_methods_supported": ["header"],
        "resource_name": "ERPNext MCP server (read-only)",
    }


def www_authenticate(resource_metadata: str, error: Optional[str] = None, description: Optional[str] = None) -> str:
    parts: List[str] = []
    if error:
        parts.append(f'error="{error}"')
    if description:
        parts.append(f'error_description="{description}"')
    parts.append(f'resource_metadata="{resource_metadata}"')
    return "Bearer " + ", ".join(parts)


class FailureLimiter:
    """Counts failed validations per client address in a sliding window, so token guessing is slowed and logging is bounded."""

    def __init__(self, limit: int = DEFAULT_RATE_LIMIT, window_seconds: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.window = window_seconds
        self._clock = clock
        self._failures: Dict[str, Deque[float]] = {}

    def _prune(self, key: str) -> Deque[float]:
        q = self._failures.setdefault(key, deque())
        cutoff = self._clock() - self.window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            self._failures.pop(key, None)
            return deque()
        return q

    def blocked(self, key: str) -> bool:
        return len(self._prune(key)) >= self.limit

    def record(self, key: str) -> int:
        q = self._failures.setdefault(key, deque())
        q.append(self._clock())
        return len(self._prune(key))


@dataclass
class VerifyResult:
    access_token: Optional[AccessToken]
    reason: str = ""
    from_cache: bool = False
    upstream_unavailable: bool = False


class OAuthTokenVerifier:
    """
    Validates Frappe OAuth access tokens. `verify_token` satisfies the MCP SDK `TokenVerifier` protocol; `verify` also
    reports why a token was refused, for the audit trail.
    """

    def __init__(
        self,
        config: OAuthConfig,
        http_client_factory: Optional[Callable[[], httpx.AsyncClient]] = None,
        wall_clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self._factory = http_client_factory or (lambda: httpx.AsyncClient(timeout=10.0))
        self._wall = wall_clock
        self._mono = monotonic
        self._cache: Dict[str, Tuple[AccessToken, float]] = {}
        self._lock = asyncio.Lock()

    # -- cache --------------------------------------------------------------------------------------------------

    def evict(self, token: str) -> None:
        self._cache.pop(token_fingerprint(token), None)

    def _cached(self, token: str) -> Optional[AccessToken]:
        entry = self._cache.get(token_fingerprint(token))
        if entry is None:
            return None
        access, valid_until = entry
        if self._mono() >= valid_until or (access.expires_at is not None and self._wall() >= access.expires_at):
            self._cache.pop(token_fingerprint(token), None)
            return None
        return access

    def _remember(self, token: str, access: AccessToken) -> None:
        ttl = float(self.config.cache_seconds)
        if access.expires_at is not None:
            ttl = min(ttl, max(0.0, access.expires_at - self._wall()))
        if ttl <= 0:
            return
        if len(self._cache) > 1024:  # bound memory; the cache is only ever a 30 second convenience
            self._cache.clear()
        self._cache[token_fingerprint(token)] = (access, self._mono() + ttl)

    # -- validation ---------------------------------------------------------------------------------------------

    async def verify_token(self, token: str) -> Optional[AccessToken]:
        return (await self.verify(token)).access_token

    async def verify(self, token: str) -> VerifyResult:
        try:
            hit = self._cached(token)
            if hit is not None:
                return VerifyResult(hit, from_cache=True)
            return await self._verify_uncached(token)
        except Exception as exc:  # never let a verifier error become a 500 or a pass
            logger.error("OAuth token validation failed unexpectedly: %s", type(exc).__name__)
            return VerifyResult(None, "validation_error")

    async def _verify_uncached(self, token: str) -> VerifyResult:
        base = self.config.erpnext_internal_base_url
        async with self._factory() as client:
            try:
                intro = await client.post(
                    base + INTROSPECT_PATH, data={"token": token, "token_type_hint": "access_token"}
                )
            except httpx.HTTPError:
                return VerifyResult(None, "introspection_unavailable", upstream_unavailable=True)
            if intro.status_code >= 500:
                return VerifyResult(None, "introspection_unavailable", upstream_unavailable=True)
            body = _json(intro)
            data = body.get("message") if isinstance(body.get("message"), dict) else body
            if not isinstance(data, dict) or data.get("active") is not True:
                return VerifyResult(None, "not_active")
            exp = data.get("exp")
            try:
                exp = int(exp)
            except (TypeError, ValueError):
                return VerifyResult(None, "no_expiry")
            if exp <= self._wall():
                return VerifyResult(None, "expired")
            scopes = [s for s in re.split(r"[\s,]+", str(data.get("scope") or "")) if s]
            if self.config.scope not in scopes:
                return VerifyResult(None, "insufficient_scope")
            client_id = str(data.get("client_id") or "")
            if client_id not in self.config.allowed_client_ids:
                return VerifyResult(None, "client_not_allowed")

            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            try:
                who = await client.get(base + WHOAMI_PATH, headers=headers)
                if who.status_code in (401, 403):
                    return VerifyResult(None, "rejected_by_erpnext")
                if who.status_code >= 500:
                    return VerifyResult(None, "erpnext_unavailable", upstream_unavailable=True)
                user = _json(who).get("message")
                if not isinstance(user, str) or not user or user == "Guest":
                    return VerifyResult(None, "no_user")
                roles_resp = await client.get(base + ROLES_PATH, headers=headers)
                if roles_resp.status_code in (401, 403):
                    return VerifyResult(None, "rejected_by_erpnext")
                if roles_resp.status_code >= 500:
                    return VerifyResult(None, "erpnext_unavailable", upstream_unavailable=True)
                roles = _json(roles_resp).get("message")
            except httpx.HTTPError:
                return VerifyResult(None, "erpnext_unavailable", upstream_unavailable=True)
            roles = [r for r in roles if isinstance(r, str) and r] if isinstance(roles, list) else []

        access = AccessToken(
            token=token,
            client_id=client_id,
            scopes=scopes,
            expires_at=exp,
            subject=user,
            claims={"auth_method": "oauth", "user": user, "roles": roles},
        )
        self._remember(token, access)
        return VerifyResult(access)


def _json(response: httpx.Response) -> Dict[str, Any]:
    try:
        body = response.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def request_context_from_access_token(access: AccessToken, request_id: Optional[str] = None) -> Any:
    """The RequestContext for a validated OAuth token: the ERPNext user, their roles, read-only, and the bearer token as credentials."""
    from mcp_erpnext.auth import RequestContext
    from mcp_erpnext.client import Credentials
    import uuid

    claims = access.claims or {}
    base = os.environ.get("ERPNEXT_BASE_URL") or os.environ.get("ERPNEXT_URL") or ""
    credentials = Credentials(base_url=base.strip().rstrip("/"), auth_headers={"Authorization": f"Bearer {access.token}"})
    return RequestContext(
        user_id=claims.get("user") or access.subject,
        roles=tuple(claims.get("roles") or ()),
        credentials=credentials,
        read_only=True,
        request_id=request_id or f"req-{uuid.uuid4().hex[:12]}",
    )
