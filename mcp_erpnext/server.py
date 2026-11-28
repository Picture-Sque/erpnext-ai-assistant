"""
ERPNext MCP Server.

Exposes approved ERPNext operations as Model Context Protocol (MCP) tools
over STDIO and HTTP (Streamable HTTP / SSE) transports.

Enforces:
- Schema validation via mcp_erpnext.schemas
- Security and authorization via mcp_erpnext.policy
- Safe credential masking and error envelope handling
- Identity context propagation via contextvars and transport headers
- Default read-only protection for external clients
"""

import argparse
import asyncio
import contextvars
import json
import logging
import os
import re
import sys
import time
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

import jwt
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.server.transport_security import TransportSecuritySettings
import mcp.types as types
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from mcp_erpnext import audit, crud
from mcp_erpnext.oauth import (
    FailureLimiter,
    OAuthConfig,
    OAuthTokenVerifier,
    VerifyResult,
    classify_token,
    protected_resource_metadata,
    protected_resource_metadata_url,
    public_base_url,
    request_context_from_access_token,
    resolve_oauth,
    resource_url,
    www_authenticate,
)
from mcp_erpnext import reports
from mcp_erpnext.client import Credentials, ERPNextClient, is_strict_identity
from mcp_erpnext.errors import ERPNextConfigError, ERPNextError
from mcp_erpnext.auth import (
    current_request_context,
    verify_jwt,
    build_request_context_from_payload,
    AuthTokenError,
    TokenExpiredError,
)
from mcp_erpnext.policy import (
    ALL_TOOLS,
    READ_TOOLS,
    WRITE_TOOLS,
    PolicyDecision,
    RequestContext,
    authorize_tool_call,
    denied_envelope,
)
from mcp_erpnext.schemas import (
    TOOL_INPUT_SCHEMAS,
    validate_tool_arguments,
)

# Configure logger to output to stderr (never pollute stdout in stdio mode)
logger = logging.getLogger("mcp_erpnext.server")
if not logger.handlers:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(handler)
logger.setLevel(logging.INFO)

# Request-scoped context variable for identity propagation (aliased to canonical auth ContextVar)
_current_request_context: contextvars.ContextVar[Optional[RequestContext]] = current_request_context

# Tool metadata and descriptions
TOOL_METADATA: Dict[str, Dict[str, str]] = {
    "get_list": {
        "description": "Fetch a list of documents for a specified DocType with optional filters, fields, pagination, and sorting.",
    },
    "get_document": {
        "description": "Fetch a single document by DocType and name.",
    },
    "search_document": {
        "description": "Search for documents in a DocType matching a text query.",
    },
    "get_count": {
        "description": "Get the count of documents matching given filters.",
    },
    "aggregate": {
        "description": "Perform database-level aggregation (SUM, COUNT, AVG, MIN, MAX) on a DocType.",
    },
    "run_report": {
        "description": "Run an approved ERPNext report with role verification.",
    },
    "create_document": {
        "description": "Create a new document in ERPNext (requires write authorization).",
    },
    "update_document": {
        "description": "Update an existing document in ERPNext (requires write authorization).",
    },
    "delete_document": {
        "description": "Delete a document in ERPNext (requires write authorization).",
    },
    "cancel_document": {
        "description": "Cancel a submitted document in ERPNext (requires write authorization).",
    },
    "submit_document": {
        "description": "Submit a document in ERPNext (requires write authorization).",
    },
}

SERVER_INSTRUCTIONS = (
    "ERPNext data server. Read questions only: use get_list, get_document, search_document, get_count, aggregate and "
    "run_report. This connection is read-only, so documents cannot be created, changed, submitted, cancelled or deleted "
    "through it; if the user asks for that, say so once and tell them to make the change in ERPNext or in the ERPNext "
    "assistant, which asks for a Yes before any change. Only the DocTypes named in the tool descriptions can be read, and "
    "scripts, settings and workflows are never available. If a tool returns permission_denied or system_error, report it "
    "to the user instead of calling the same tool again with the same input, and do not page through results more than "
    "needed: ask for a narrower question instead."
)

READ_ONLY_WRITE_MESSAGE = (
    "This connection is in read-only mode, so no document can be created, changed, submitted, cancelled or deleted here. "
    "Do not retry. Tell the user to make this change in ERPNext or in the ERPNext assistant."
)

NO_SESSION_MESSAGE = (
    "This connection has no ERPNext session, so no data can be read. Do not retry. Tell the user to get a fresh access "
    "token from ERPNext (the get_readonly_auth_token method, while signed in) and reconnect with it."
)

TOKEN_HELP = " Get a new token from ERPNext Desk (get_readonly_auth_token, while signed in) and reconnect."


def add_guidance(result: Dict[str, Any]) -> Dict[str, Any]:
    """Make a failure tell the model what to do next, so it reports it instead of calling the tool again."""
    error = str(result.get("error") or "")
    if result.get("status") in ERROR_STATUSES and (
        "No per-user credentials" in error or "Strict identity enforcement" in error or "No request context is active" in error
    ):
        result = dict(result, error=NO_SESSION_MESSAGE)
    return result


# Envelope statuses that a client should treat as a failed tool call rather than a normal answer.
ERROR_STATUSES = frozenset({"error", "permission_denied", "system_error"})

SENSITIVE_PATTERNS = [
    re.compile(r"(token\s+)([a-zA-Z0-9_-]+):([a-zA-Z0-9_-]+)", re.IGNORECASE),
    re.compile(r"(Bearer\s+)([a-zA-Z0-9._-]+)", re.IGNORECASE),
    re.compile(r"(api_secret['\"]?\s*[:=]\s*['\"]?)([^'\";\s]+)", re.IGNORECASE),
    re.compile(r"(api_key['\"]?\s*[:=]\s*['\"]?)([^'\";\s]+)", re.IGNORECASE),
    re.compile(r"(password['\"]?\s*[:=]\s*['\"]?)([^'\";\s]+)", re.IGNORECASE),
]

PROD_ENV_VARS: Tuple[str, ...] = ("ENVIRONMENT", "ENV", "NODE_ENV", "STAGE", "DEPLOYMENT_ENV")
PROD_VALUES: FrozenSet[str] = frozenset({"production", "prod", "live", "staging"})


def is_production_environment() -> bool:
    """Check whether the process is configured to run in a production environment."""
    for var in PROD_ENV_VARS:
        val = os.environ.get(var, "").strip().lower()
        if val in PROD_VALUES:
            return True
    return False


def resolve_jwt_secret(explicit_secret: Optional[str] = None) -> Optional[str]:
    """
    Resolve JWT secret key from explicit argument or environment configuration.

    Resolution order:
    1. Explicit function argument
    2. JWT_SECRET (canonical application secret)
    3. JWT_SECRET_KEY
    4. MCP_JWT_SECRET

    Fails closed: returns None if no non-empty secret is configured (no insecure fallback).
    """
    if explicit_secret and isinstance(explicit_secret, str) and explicit_secret.strip():
        return explicit_secret.strip()
    for env_var in ("JWT_SECRET", "JWT_SECRET_KEY", "MCP_JWT_SECRET"):
        val = os.environ.get(env_var)
        if val and isinstance(val, str) and val.strip():
            return val.strip()
    return None


def get_transport_security_settings(
    allowed_hosts: Optional[Iterable[str]] = None,
) -> TransportSecuritySettings:
    """
    Construct TransportSecuritySettings with DNS rebinding protection enabled.
    Configures explicit allowed hosts, including local development hosts and test client hosts.
    """
    hosts: Set[str] = {
        "127.0.0.1",
        "127.0.0.1:*",
        "localhost",
        "localhost:*",
        "[::1]",
        "[::1]:*",
        "testserver",
        "testserver:*",
    }

    env_hosts = os.environ.get("MCP_ALLOWED_HOSTS", "").strip()
    if env_hosts:
        for h in env_hosts.split(","):
            cleaned = h.strip()
            if cleaned:
                hosts.add(cleaned)
                if ":" not in cleaned:
                    hosts.add(f"{cleaned}:*")

    if allowed_hosts:
        for h in allowed_hosts:
            cleaned = h.strip()
            if cleaned:
                hosts.add(cleaned)
                if ":" not in cleaned:
                    hosts.add(f"{cleaned}:*")

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=sorted(list(hosts)),
    )


def mask_sensitive(text: Any) -> str:
    """Mask sensitive tokens, secrets, and credentials in strings."""
    if not isinstance(text, str):
        text = str(text)
    for pattern in SENSITIVE_PATTERNS:
        text = pattern.sub(r"\1***", text)
    return text


def get_default_context() -> RequestContext:
    """
    Construct default RequestContext from environment variables.
    Defaults to read_only=True for safety.
    """
    user_id = os.environ.get("MCP_USER_ID", "anonymous")
    roles_str = os.environ.get("MCP_USER_ROLES", "")
    roles = tuple(r.strip() for r in roles_str.split(",") if r.strip())
    read_only_env = os.environ.get("MCP_READ_ONLY", "true").strip().lower()
    read_only = read_only_env not in ("false", "0", "no")
    return RequestContext(user_id=user_id, roles=roles, read_only=read_only)


def dispatch_tool(
    tool_name: str,
    args: Dict[str, Any],
    ctx: RequestContext,
    client: Optional[ERPNextClient] = None,
) -> Dict[str, Any]:
    """
    Execute tool invocation through schema validation and policy authorization.

    Returns standard response envelope matching existing contracts.
    """
    if tool_name not in ALL_TOOLS:
        return {
            "status": "error",
            "message": f"Unknown tool '{tool_name}'.",
            "error": f"Unknown tool '{tool_name}'.",
            "success": False,
        }

    # Step 1: Validate input against registered Pydantic schema
    try:
        model = validate_tool_arguments(tool_name, args)
        validated_args = model.model_dump(exclude_unset=True)
    except Exception as exc:
        clean_msg = mask_sensitive(str(exc))
        return {
            "status": "error",
            "message": f"Schema validation error: {clean_msg}",
            "error": clean_msg,
            "success": False,
        }

    # Step 2: Authorize tool call via shared security policy
    decision = authorize_tool_call(ctx, tool_name, validated_args)
    if not decision.allowed:
        envelope = denied_envelope(decision)
        if tool_name in WRITE_TOOLS and ctx.read_only:
            envelope["error"] = READ_ONLY_WRITE_MESSAGE  # tell the model to stop, not just that it was refused
        return envelope

    # Step 3: Dispatch to business logic
    try:
        if tool_name == "get_list":
            return crud.get_list(
                doctype=validated_args["doctype"],
                filters=validated_args.get("filters"),
                fields=validated_args.get("fields"),
                limit=validated_args.get("limit"),
                order_by=validated_args.get("order_by"),
                offset=validated_args.get("offset", 0),
                include_total=validated_args.get("include_total", False),
                group_by=validated_args.get("group_by"),
                parent_doctype=validated_args.get("parent_doctype"),
                or_filters=validated_args.get("or_filters"),
                client=client,
            )
        elif tool_name == "get_document":
            return crud.get_document(
                doctype=validated_args["doctype"],
                name=validated_args["name"],
                client=client,
            )
        elif tool_name == "search_document":
            return crud.search_document(
                doctype=validated_args["doctype"],
                query=validated_args["query"],
                limit=validated_args.get("limit", 10),
                client=client,
            )
        elif tool_name == "get_count":
            return crud.get_count(
                doctype=validated_args["doctype"],
                filters=validated_args.get("filters"),
                client=client,
            )
        elif tool_name == "aggregate":
            return crud.aggregate(
                doctype=validated_args["doctype"],
                group_by=validated_args["group_by"],
                metric=validated_args["metric"],
                aggregation_fn=validated_args["aggregation_fn"],
                filters=validated_args.get("filters"),
                sort=validated_args.get("sort"),
                limit=validated_args.get("limit"),
                parent_doctype=validated_args.get("parent_doctype"),
                client=client,
            )
        elif tool_name == "run_report":
            return reports.run_report(
                report_name=validated_args["report_name"],
                filters=validated_args.get("filters"),
                user_roles=ctx.roles,
                row_filters=validated_args.get("row_filters"),
                group_by=validated_args.get("group_by"),
                metric=validated_args.get("metric"),
                aggregation_fn=validated_args.get("aggregation_fn"),
                sort=validated_args.get("sort"),
                limit=validated_args.get("limit"),
                client=client,
            )
        elif tool_name == "create_document":
            return crud.create_document(
                doctype=validated_args["doctype"],
                fields=validated_args["fields"],
                client=client,
            )
        elif tool_name == "update_document":
            return crud.update_document(
                doctype=validated_args["doctype"],
                name=validated_args["name"],
                fields=validated_args["fields"],
                client=client,
            )
        elif tool_name == "delete_document":
            return crud.delete_document(
                doctype=validated_args["doctype"],
                name=validated_args["name"],
                client=client,
            )
        elif tool_name == "cancel_document":
            return crud.cancel_document(
                doctype=validated_args["doctype"],
                name=validated_args["name"],
                client=client,
            )
        elif tool_name == "submit_document":
            return crud.submit_document(
                doctype=validated_args["doctype"],
                name=validated_args["name"],
                client=client,
            )
        else:
            return {
                "status": "error",
                "message": f"Unhandled tool '{tool_name}'.",
                "error": f"Unhandled tool '{tool_name}'.",
                "success": False,
            }
    except Exception as exc:
        clean_msg = mask_sensitive(str(exc))
        logger.error("Execution failed for tool '%s': %s", tool_name, clean_msg)
        return {
            "status": "error",
            "message": "ERPNext request failed",
            "error": clean_msg,
            "success": False,
        }


def _client_name(server_ctx: Any) -> Optional[str]:
    """The name the connecting program gave itself (for example claude-code), if the SDK exposes it."""
    for path in (("session", "client_params"), ("connection", "client_params"), ("client_params",)):
        obj = server_ctx
        for attr in path:
            obj = getattr(obj, attr, None)
            if obj is None:
                break
        info = getattr(obj, "client_info", None) if obj is not None else None
        name = getattr(info, "name", None)
        if isinstance(name, str) and name:
            return name
    return None


def create_server(
    server_name: str = "erpnext-mcp-server",
    default_context: Optional[RequestContext] = None,
    client: Optional[ERPNextClient] = None,
) -> Server:
    """
    Create and configure an MCP Server instance with all 11 ERPNext tools.
    """
    async def handle_list_tools(req_ctx, params) -> types.ListToolsResult:
        # A read-only connection is not offered the write tools: a model that is shown a tool tries to use it, and
        # every call would only be refused.
        list_ctx = current_request_context.get() or default_context or get_default_context()
        visible = [t for t in ALL_TOOLS if not (list_ctx.read_only and t in WRITE_TOOLS)]
        readable = ", ".join(sorted(d for d in crud.get_allowed_doctypes()))
        tool_list: List[types.Tool] = []
        for tool_name in sorted(visible, key=lambda t: (t in WRITE_TOOLS, t)):
            meta = TOOL_METADATA.get(tool_name, {})
            schema_model = TOOL_INPUT_SCHEMAS.get(tool_name)
            input_schema = schema_model.model_json_schema() if schema_model else {"type": "object"}
            description = meta.get("description", f"ERPNext {tool_name} tool")
            if tool_name in READ_TOOLS and tool_name != "run_report":
                description += f" Readable DocTypes: {readable}."
            tool_list.append(
                types.Tool(
                    name=tool_name,
                    description=description,
                    inputSchema=input_schema,
                )
            )
        return types.ListToolsResult(tools=tool_list)

    async def handle_call_tool(
        server_ctx, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        tool_name = params.name
        arguments = params.arguments or {}

        ctx = current_request_context.get() or default_context or get_default_context()
        token = current_request_context.set(ctx)
        started = time.perf_counter()
        try:
            result = await asyncio.to_thread(dispatch_tool, tool_name, arguments, ctx, client)
        finally:
            current_request_context.reset(token)

        result = add_guidance(result)
        # Record the call, allowed or refused. Best effort: this never raises and never changes the answer.
        await asyncio.to_thread(
            audit.log_call, tool_name, arguments, result, ctx, _client_name(server_ctx), (time.perf_counter() - started) * 1000.0
        )
        auth_info = audit.current_auth_info.get()
        if auth_info and callable(auth_info.get("evict")) and result.get("status") == "permission_denied":
            auth_info["evict"]()  # ERPNext refused: the token may have been revoked, so do not trust the cache
        is_error = result.get("status") in ERROR_STATUSES
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, indent=2))],
            is_error=is_error,
        )

    return Server(
        name=server_name,
        instructions=SERVER_INSTRUCTIONS,
        on_list_tools=handle_list_tools,
        on_call_tool=handle_call_tool,
    )


class BearerAuthMiddleware:
    """
    ASGI middleware enforcing Bearer token authentication on HTTP endpoints.
    Decodes JWT to extract user_id, roles, and read_only status into RequestContext.
    Rejects unauthenticated, invalid, or expired requests with 401 Unauthorized.
    Fails closed with 500 if no JWT secret is configured.
    """

    def __init__(
        self,
        app: Any,
        jwt_secret: Optional[str] = None,
        default_read_only: bool = True,
        exempt_paths: Optional[Iterable[str]] = None,
        oauth_config: Optional[OAuthConfig] = None,
        verifier: Optional[OAuthTokenVerifier] = None,
        limiter: Optional[FailureLimiter] = None,
    ):
        self.app = app
        self.jwt_secret = resolve_jwt_secret(jwt_secret)
        self.default_read_only = default_read_only
        self.exempt_paths = set(exempt_paths or ("/health",))
        # `oauth_config` is the resolved configuration (see oauth.resolve_oauth), or None when OAuth is off. With it,
        # Frappe OAuth access tokens are accepted next to the Desk-minted ones, as MCP_AUTH_MODE allows.
        self.oauth = oauth_config
        self.verifier = verifier or (OAuthTokenVerifier(oauth_config) if oauth_config else None)
        self.limiter = limiter or FailureLimiter(oauth_config.rate_limit if oauth_config else 20)
        self._block_logged: Dict[str, float] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        original_send = send

        async def send(message):  # noqa: F811 - every 401 carries a Bearer challenge, as clients expect
            if message.get("type") == "http.response.start" and message.get("status") == 401:
                headers = list(message.get("headers") or [])
                if not any(k.lower() == b"www-authenticate" for k, _ in headers):
                    headers.append((b"www-authenticate", b'Bearer realm="erpnext-mcp"'))
                message = dict(message, headers=headers)
            await original_send(message)

        path = scope.get("path", "")
        if path.startswith("/.well-known/"):
            if self.oauth is not None and path.rstrip("/") in (
                "/.well-known/oauth-protected-resource",
                "/.well-known/oauth-protected-resource/mcp",
            ):
                await self._serve_resource_metadata(scope, receive, send)
                return
            # Not served here. A plain 404 tells a client to use the Bearer token it was given instead of starting
            # a sign-in flow that can never finish.
            detail = (
                "Not found."
                if self.oauth is not None
                else "OAuth is not used here. Send the access token as 'Authorization: Bearer <token>'."
            )
            response = JSONResponse({"detail": detail}, status_code=404)
            await response(scope, receive, send)
            return
        if path in self.exempt_paths:
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        auth_header = headers.get(b"authorization", b"").decode("utf-8")

        if not auth_header or not auth_header.startswith("Bearer "):
            # With OAuth on, the challenge points the client at the resource metadata so it can start sign-in.
            challenge_headers = (
                {"WWW-Authenticate": www_authenticate(self._metadata_url(scope))} if self.oauth is not None else None
            )
            response = JSONResponse(
                {"detail": "Missing or invalid Authorization header"},
                status_code=401,
                headers=challenge_headers,
            )
            await response(scope, receive, send)
            return

        token = auth_header[7:].strip()
        if self.oauth is not None:
            kind = classify_token(token)
            if kind == "oauth" or self.oauth.mode == "oauth":
                await self._handle_oauth(scope, receive, send, token, kind)
                return
            # A Desk-minted token while the mode is `both`: continue on the unchanged legacy path below.
        secret = self.jwt_secret or resolve_jwt_secret()

        if not secret:
            logger.error("No JWT secret key configured for HTTP authentication.")
            response = JSONResponse(
                {"detail": "Server security error: JWT secret key is unconfigured."},
                status_code=500,
            )
            await response(scope, receive, send)
            return

        allow_mock = os.environ.get("ALLOW_DEV_MOCK_AUTH", "false").strip().lower() in ("true", "1")

        if allow_mock and token.startswith("mock_"):
            if is_production_environment():
                logger.error("Rejected mock auth token: production environment detected.")
                response = JSONResponse(
                    {"detail": "Mock authentication is forbidden in production environments."},
                    status_code=403,
                )
                await response(scope, receive, send)
                return

            parts = token.split("_", 2)
            user_id = parts[1] if len(parts) > 1 else "dev_user"
            roles_str = parts[2] if len(parts) > 2 else ""
            roles = tuple(r.strip() for r in roles_str.split(",") if r.strip())
            mock_claims = {"sub": user_id, "roles": roles, "is_dev_mock": True}
            ctx = build_request_context_from_payload(mock_claims, force_read_only=True, require_ctx=False)
        else:
            try:
                claims = verify_jwt(token, secret, require_exp=True, require_sub=True)
                ctx = build_request_context_from_payload(claims, force_read_only=True, require_ctx=False)
            except TokenExpiredError as exc:
                clean_msg = mask_sensitive(str(exc))
                response = JSONResponse(
                    {"detail": f"Invalid or expired token: {clean_msg}.{TOKEN_HELP}"},
                    status_code=401,
                )
                await response(scope, receive, send)
                return
            except ERPNextConfigError as exc:
                clean_msg = mask_sensitive(str(exc))
                response = JSONResponse(
                    {"detail": clean_msg},
                    status_code=401,
                )
                await response(scope, receive, send)
                return
            except AuthTokenError as exc:
                clean_msg = mask_sensitive(str(exc))
                detail = f"Invalid session credentials in token: {clean_msg}" if "credentials" in str(exc).lower() else f"Invalid or expired token: {clean_msg}"
                response = JSONResponse(
                    {"detail": detail},
                    status_code=401,
                )
                await response(scope, receive, send)
                return
            except Exception as exc:
                clean_msg = mask_sensitive(str(exc))
                response = JSONResponse(
                    {"detail": f"Invalid or expired token: {clean_msg}"},
                    status_code=401,
                )
                await response(scope, receive, send)
                return

        token_ctx = current_request_context.set(ctx)
        info_token = audit.current_auth_info.set({"method": "legacy", "client_id": None})
        try:
            await self.app(scope, receive, send)
        finally:
            audit.current_auth_info.reset(info_token)
            current_request_context.reset(token_ctx)

    # -- OAuth ------------------------------------------------------------------------------------------------------

    def _metadata_url(self, scope: Scope) -> str:
        base = public_base_url(scope, self.oauth)
        return protected_resource_metadata_url(resource_url(base))

    async def _serve_resource_metadata(self, scope: Scope, receive: Receive, send: Send) -> None:
        base = public_base_url(scope, self.oauth)
        response = JSONResponse(
            protected_resource_metadata(resource_url(base), self.oauth),
            headers={"Cache-Control": "public, max-age=300"},
        )
        await response(scope, receive, send)

    async def _audit_auth(self, event: str, outcome: str, **kwargs: Any) -> None:
        await asyncio.to_thread(audit.log_auth_event, event, outcome, **kwargs)

    async def _handle_oauth(self, scope: Scope, receive: Receive, send: Send, token: str, kind: str) -> None:
        """
        Authenticate a request whose bearer token is not a Desk JWT, or any token when the mode is `oauth`. A token the
        mode does not accept gets exactly the answer an invalid OAuth token gets, so the two cannot be told apart.
        """
        remote = (scope.get("client") or ("",))[0] or "unknown"
        metadata = self._metadata_url(scope)

        def challenge(description: str) -> Dict[str, str]:
            return {"WWW-Authenticate": www_authenticate(metadata, "invalid_token", description)}

        if kind == "legacy":
            result = VerifyResult(None, "token_type_not_accepted")
        else:
            if self.limiter.blocked(remote):
                if self._should_log_block(remote):
                    await self._audit_auth("rate_limited", "denied", method="oauth", reason="too_many_failures", remote=remote)
                response = JSONResponse(
                    {"detail": "Too many failed attempts. Try again in a minute."},
                    status_code=429,
                    headers={"Retry-After": "60"},
                )
                await response(scope, receive, send)
                return
            result = await self.verifier.verify(token)

        if result.access_token is None:
            if result.upstream_unavailable:
                await self._audit_auth("token_rejected", "failed", method="oauth", reason=result.reason, remote=remote)
                response = JSONResponse(
                    {"detail": "The authorization server is unavailable. Try again shortly."},
                    status_code=503,
                    headers={"Retry-After": "5"},
                )
                await response(scope, receive, send)
                return
            count = self.limiter.record(remote)
            if count <= self.limiter.limit:  # bounded: a flood of bad tokens cannot flood the audit log
                await self._audit_auth("token_rejected", "denied", method="oauth", reason=result.reason, remote=remote)
            response = JSONResponse(
                {"detail": "The access token is invalid or has expired."},
                status_code=401,
                headers=challenge("The access token is invalid or has expired"),
            )
            await response(scope, receive, send)
            return

        access = result.access_token
        ctx = request_context_from_access_token(access)
        if not result.from_cache:
            await self._audit_auth(
                "token_validated", "success", user_id=ctx.user_id, client_id=access.client_id, method="oauth",
                remote=remote, request_id=ctx.request_id,
            )
        ctx_token = current_request_context.set(ctx)
        info_token = audit.current_auth_info.set(
            {"method": "oauth", "client_id": access.client_id, "evict": lambda: self.verifier.evict(token)}
        )
        try:
            await self.app(scope, receive, send)
        finally:
            audit.current_auth_info.reset(info_token)
            current_request_context.reset(ctx_token)

    def _should_log_block(self, remote: str) -> bool:
        """Log a rate-limit block once per minute per address."""
        now = time.monotonic()
        last = self._block_logged.get(remote, 0.0)
        if now - last < 60.0:
            return False
        self._block_logged[remote] = now
        return True


def create_http_app(
    server: Optional[Server] = None,
    default_context: Optional[RequestContext] = None,
    jwt_secret: Optional[str] = None,
    default_read_only: bool = True,
    client: Optional[ERPNextClient] = None,
    allowed_hosts: Optional[Iterable[str]] = None,
    oauth_config: Optional[OAuthConfig] = None,
    verifier: Optional[OAuthTokenVerifier] = None,
) -> Starlette:
    """
    Create a Starlette ASGI application with Streamable HTTP transport and Bearer Auth.
    Fails closed if no JWT secret is configured.
    Enforces DNS rebinding protection with explicit allowed hostnames.
    """
    resolved_secret = resolve_jwt_secret(jwt_secret)
    if not resolved_secret:
        raise RuntimeError(
            "Server security error: JWT secret key is unconfigured. "
            "Set JWT_SECRET environment variable or pass jwt_secret to create_http_app."
        )

    allow_mock = os.environ.get("ALLOW_DEV_MOCK_AUTH", "false").strip().lower() in ("true", "1")
    if allow_mock and is_production_environment():
        raise RuntimeError(
            "Security violation: ALLOW_DEV_MOCK_AUTH cannot be enabled in a production environment."
        )

    if server is None:
        server = create_server(default_context=default_context, client=client)

    transport_sec = get_transport_security_settings(allowed_hosts=allowed_hosts)
    app = server.streamable_http_app(transport_security=transport_sec)

    async def health_endpoint(request: Request) -> Response:
        return JSONResponse({"status": "healthy", "service": "erpnext-mcp-server"})

    app.add_route("/health", health_endpoint, methods=["GET"])
    # OAuth is on when MCP_AUTH_MODE is oauth or both and the settings allow it (see mcp_erpnext/oauth.py). In both
    # mode a configuration that cannot run OAuth leaves the Desk-token path working; in oauth mode it is an error.
    resolved_oauth = resolve_oauth(oauth_config if oauth_config is not None else OAuthConfig.from_env())
    app.add_middleware(
        BearerAuthMiddleware,
        jwt_secret=resolved_secret,
        default_read_only=default_read_only,
        exempt_paths={"/health"},
        oauth_config=resolved_oauth,
        verifier=verifier if resolved_oauth is not None else None,
    )
    return app


class InMemoryMCPClient:
    """
    In-process MCP client that validates schema, enforces policy,
    and dispatches tools while preserving ContextVar user identity.
    """

    def __init__(self, client: Optional[ERPNextClient] = None):
        self._connected = True
        self._client = client

    def connect(self) -> List[str]:
        self._connected = True
        return list(ALL_TOOLS)

    def close(self) -> None:
        self._connected = False

    def list_tools(self) -> List[str]:
        return list(ALL_TOOLS)

    def is_tool_registered(self, tool_name: str) -> bool:
        return tool_name in ALL_TOOLS

    def call_tool(
        self,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        context: Optional[RequestContext] = None,
    ) -> Dict[str, Any]:
        if not self._connected:
            raise RuntimeError("InMemoryMCPClient is closed.")
        ctx = context or current_request_context.get()
        if ctx is None:
            strict = is_strict_identity(default=True)
            allow_mock = os.environ.get("ALLOW_DEV_MOCK_AUTH", "false").strip().lower() in ("true", "1")
            if not strict and allow_mock:
                ctx = get_default_context()
            else:
                raise ERPNextConfigError(
                    "No active RequestContext found. InMemoryMCPClient requires an active "
                    "request context when ERPNEXT_STRICT_IDENTITY is enabled."
                )
        token = current_request_context.set(ctx)
        try:
            return dispatch_tool(tool_name, arguments or {}, ctx, client=self._client)
        finally:
            current_request_context.reset(token)


async def run_stdio(
    server: Optional[Server] = None,
    default_context: Optional[RequestContext] = None,
    client: Optional[ERPNextClient] = None,
) -> None:
    """
    Run MCP server using STDIO transport.
    Refuses to start unless an explicit read-only service credential is configured.
    STDIO transport is never writable.
    """
    if default_context is not None and not default_context.read_only:
        raise RuntimeError("STDIO transport is never writable: read_only must be True.")

    creds = None
    if client is not None and getattr(client, "_credentials", None) is not None:
        creds = client._credentials
    elif default_context is not None and default_context.credentials is not None:
        creds = default_context.credentials
    else:
        try:
            from mcp_erpnext.client import get_env_credentials
            creds = get_env_credentials()
        except Exception:
            creds = None

    if creds is None:
        raise RuntimeError(
            "STDIO transport refuses to start: no explicit read-only service credential configured. "
            "Provide credentials in default_context, a configured client, or environment service credentials."
        )

    if default_context is None:
        default_context = RequestContext(
            user_id="stdio_service",
            roles=("System Manager",),
            credentials=creds,
            read_only=True,
            is_service=True,
        )
    elif default_context.credentials is None:
        default_context = RequestContext(
            user_id=default_context.user_id,
            roles=default_context.roles,
            credentials=creds,
            read_only=True,
            is_service=True,
        )

    if server is None:
        server = create_server(default_context=default_context, client=client)

    async with stdio_server() as (read_stream, write_stream):
        init_options = server.create_initialization_options()
        await server.run(read_stream, write_stream, init_options)


def main() -> None:
    """
    Standalone entry point for launching the MCP server.
    """
    parser = argparse.ArgumentParser(description="ERPNext Model Context Protocol (MCP) Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http", "sse", "streamable-http"],
        default=os.environ.get("MCP_TRANSPORT", "stdio"),
        help="Transport type (stdio, http, sse, streamable-http)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("MCP_HOST", "127.0.0.1"),
        help="Host for HTTP transport",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MCP_PORT", "8000")),
        help="Port for HTTP transport",
    )
    parser.add_argument(
        "--read-only",
        dest="read_only",
        action="store_true",
        default=None,
        help="Enforce read-only mode (default: True)",
    )
    parser.add_argument(
        "--read-write",
        dest="read_only",
        action="store_false",
        help="Allow write tools if authorized",
    )
    parser.add_argument(
        "--user-id",
        default=os.environ.get("MCP_USER_ID", "anonymous"),
        help="Default user ID for STDIO context",
    )
    parser.add_argument(
        "--roles",
        default=os.environ.get("MCP_USER_ROLES", ""),
        help="Comma-separated roles for STDIO context",
    )

    args = parser.parse_args()

    from mcp_erpnext.protected import ProtectedResourceError, validate_configuration

    try:
        validate_configuration()  # never start with ERPNext scripts or settings made reachable
    except ProtectedResourceError as exc:
        logger.error("%s", exc)
        sys.exit(1)
    if args.transport != "stdio":
        try:
            resolve_oauth(OAuthConfig.from_env())  # in oauth mode a configuration that cannot run OAuth stops here
        except ERPNextConfigError as exc:
            logger.error("%s", exc)
            sys.exit(1)

    # Determine read_only flag
    if args.read_only is not None:
        read_only = args.read_only
    else:
        read_only_env = os.environ.get("MCP_READ_ONLY", "true").strip().lower()
        read_only = read_only_env not in ("false", "0", "no")

    roles = tuple(r.strip() for r in args.roles.split(",") if r.strip())
    default_context = RequestContext(
        user_id=args.user_id,
        roles=roles,
        read_only=read_only,
    )

    logger.info(
        "Starting ERPNext MCP server (transport=%s, read_only=%s, user_id=%s)",
        args.transport,
        read_only,
        args.user_id,
    )

    if args.transport == "stdio":
        if read_only is False:
            logger.error("STDIO transport is never writable: read_only must be True.")
            sys.exit(1)
        asyncio.run(run_stdio(default_context=default_context))
    else:
        secret = resolve_jwt_secret()
        if not secret:
            logger.error("Failed to start HTTP server: JWT_SECRET environment variable is not set.")
            sys.exit(1)

        allow_mock = os.environ.get("ALLOW_DEV_MOCK_AUTH", "false").strip().lower() in ("true", "1")
        if allow_mock and is_production_environment():
            logger.error("Failed to start HTTP server: ALLOW_DEV_MOCK_AUTH cannot be enabled in production.")
            sys.exit(1)

        import uvicorn

        app = create_http_app(
            default_context=default_context,
            jwt_secret=secret,
            default_read_only=read_only,
        )
        uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
