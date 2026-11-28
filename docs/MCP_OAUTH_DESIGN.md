# OAuth 2.1 for the ERPNext MCP server: Phase 1 investigation and design

Status: 28 Nov 2026. Phase 1 (investigation and design) was approved; Phase 2 is implemented on branch `feat/mcp-oauth` (off `mcp-integration`) and checked end to end against the local ERPNext (section 10). Sections 1 to 9 are the design as approved; section 10 records what changed while building it.

## 1. Summary and recommendation

The MCP server can become a spec-compliant OAuth 2.1 protected resource with Frappe's own OAuth provider as the authorization server, and the MCP Python SDK already ships the resource-server pieces. Frappe 16.24 is further along than expected: it serves RFC 8414 and RFC 9728 metadata, supports authorization code with PKCE (S256), refresh tokens, revocation, introspection, and Dynamic Client Registration. Its OAuth bearer tokens are accepted on every `/api/` call.

Four things in the local environment and in Frappe stop the "no manual steps" goal from working as is, and each has a small answer:

1. **The local Docker nginx drops the port from the Host header.** Frappe then advertises `http://localhost/...` (port 80, not reachable) as the issuer and in every endpoint, and the login redirect after sign-in goes to port 80. Fix: `proxy_set_header Host $http_host;` in the frontend container. This is infrastructure, outside this repository.
2. **Frappe's Dynamic Client Registration rejects `http://localhost` redirect URIs** unless `developer_mode` is on, and its redirect URI match is exact (no loopback port wildcard). So Claude Code cannot self-register against Frappe. Stage 1 therefore uses one pre-registered public OAuth Client and a fixed callback port: `claude mcp add --transport http erpnext <url> --client-id <id> --callback-port <port>`. That is two flags, still no token copying. Fully flag-free needs an authorization-server proxy inside the MCP server, which I recommend against (section 9, decision 1).
3. **Frappe does not enforce PKCE, accepts the implicit and hybrid response types, and never revokes the old refresh token** (so refresh tokens do not rotate and never expire). These need a small guard in the `ai_assistant` Frappe app (a `before_request` hook and one document event), not changes to Frappe itself.
4. **An OAuth access token is a full ERPNext API token for that user.** ERPNext does not enforce the `mcp.read` scope. Our server is read-only, but whoever holds the token (Claude Code keeps it locally) could call the ERPNext REST API directly with the user's full permissions. The legacy Desk token has the same property. Option in section 6 makes `mcp.read` real by restricting such tokens at ERPNext.

## 2. What was found

### 2.1 The MCP server today

- `mcp_erpnext/server.py`: uses the SDK low-level `Server`, not FastMCP (renamed `MCPServer` in SDK 2.x). The HTTP app is `server.streamable_http_app(transport_security=...)` with our own `BearerAuthMiddleware` added around it.
- `BearerAuthMiddleware` does everything inline: reads `Authorization: Bearer`, accepts a dev mock token, otherwise verifies an HS256 JWT (`verify_jwt`), decrypts the `ctx` claim to get the user's session id (`decrypt_session_credentials`), builds a `RequestContext` with `force_read_only=True`, and sets it in a ContextVar. Errors are 401 JSON with a detail message. I added a Bearer challenge and a 404 for `/.well-known/*` earlier.
- Legacy path separation is not clean today: it is one method. Phase 2 splits it into an authenticator per token type behind one classifier (section 7).
- Identity reaches ERPNext through `RequestContext.credentials`, a `Credentials` object with custom headers (`Cookie: sid=...`). `ERPNextClient._send` runs the protected-resource guard first, then uses those headers. An OAuth context would carry `Authorization: Bearer <access token>` instead; the client already supports custom headers.
- Audit: `mcp_erpnext/audit.py` writes `mcp:<tool>` rows with user, request id and an `identity` field. It has no auth method or client id yet.
- `mcp_erpnext/protected.py` allows only `/api/resource/<doctype>` and four method names. Token checks against ERPNext (introspection, whoami) are not tool calls and must use a separate small HTTP helper, so `protected.py` stays unchanged.

### 2.2 Frappe 16.24 / ERPNext 16.25 OAuth provider (read from the running container)

| Capability | Present? | Detail |
|---|---|---|
| Authorize, token, revoke, introspect, userinfo endpoints | Yes | `/api/method/frappe.integrations.oauth2.{authorize,get_token,revoke_token,introspect_token,openid_profile}` |
| `/.well-known/oauth-authorization-server` (RFC 8414) | Yes, but wrong URLs here | Enabled by default. Issuer is built from the request Host; behind this nginx it is `http://localhost` |
| `/.well-known/oauth-protected-resource` (RFC 9728) | Yes, describes ERPNext itself | `resource` is ERPNext, not our MCP server; we serve our own |
| `/.well-known/openid-configuration` | Yes | Same Host problem |
| PKCE S256 | Supported, not required | Verified only when the authorization request carried a challenge. No challenge means no verifier is needed. `plain` is also accepted by the code |
| Dynamic Client Registration (RFC 7591) | Yes, enabled on this site | Unauthenticated, no rate limit, redirect URIs must be https unless `developer_mode`; grants default scope `all`; creates a new OAuth Client per call |
| Redirect URI check | Exact string match | No loopback port wildcard |
| Refresh tokens | Yes | New refresh token on each refresh, but the previous token record stays Active, so refresh tokens do not rotate and have no expiry until revoked |
| Access token lifetime | 3600 seconds | oauthlib default; no setting |
| Implicit and hybrid response types | Accepted by the validator | Must be refused by a guard |
| Revocation | Yes | Setting the `OAuth Bearer Token` status to Revoked (Desk list view, or the revoke endpoint) ends it; checked on every API call |
| Introspection | Yes | Guest-callable. Returns `active` (status only: it ignores expiry), `exp`, `scope`, `client_id`. It does not return the Frappe user unless the `openid` scope and a social login entry exist |
| Audience / `resource` binding (RFC 8707) | No | Tokens are not bound to a resource. The `resource` parameter is ignored |
| Bearer token accepted on `/api/` | Yes (source: `frappe/auth.py validate_oauth`) | Not yet exercised live; that needs a throwaway OAuth Client, which would write to your ERPNext (decision 6) |
| Roles allowed to authorize a client | Yes | `OAuth Client` has `allowed_roles` |

Site facts: no `developer_mode`, no `host_name`, DCR on, metadata on, no OAuth Client or token inspected (counts could not be read).

### 2.3 MCP Python SDK 2.3.0

The low-level `Server.streamable_http_app` accepts `auth` (`AuthSettings`), `token_verifier` (a protocol with `async verify_token(token) -> AccessToken | None`) and `custom_starlette_routes`. With those it adds the authentication middleware, protects `/mcp` with a middleware that returns `401 WWW-Authenticate: Bearer error=..., resource_metadata="<url>"` and `403 insufficient_scope`, enforces `required_scopes`, and serves the RFC 9728 protected-resource metadata at the path-suffixed well-known URL. `AccessToken` has `client_id`, `scopes`, `expires_at`, `resource`, `subject` and free `claims`, which is enough to carry the Frappe user. `AuthSettings.validate_token_resource` exists but Frappe cannot supply a resource, so it stays False and the verifier checks the client id allow-list instead. Use the SDK for all of this; hand-roll only the verifier.

### 2.4 Claude Code 2.1.332

`claude mcp add` has `--client-id`, `--client-secret` and `--callback-port` ("for servers requiring pre-registered redirect URIs"), plus `/mcp` to authenticate. With no client id it relies on Dynamic Client Registration. What exact callback path and redirect form it uses is not in the help text; I will confirm that in Phase 2 against the real client before registering the OAuth Client.

### 2.5 Baseline

`tests`: 1280 passed, 1 failed. `agent/tests`: 873 passed. The one failure, `test_static_scan_for_hardcoded_literals`, was failing before any of this work.

## 3. Architecture

```
Claude Code
  1. POST /mcp (no token) ---------------------------> MCP server: 401, WWW-Authenticate: resource_metadata=<MCP>/.well-known/oauth-protected-resource/mcp
  2. GET  PRM -----------------------------------------> MCP server: { resource: <MCP>/mcp, authorization_servers: [<ERPNEXT_PUBLIC>], scopes: [mcp.read] }
  3. GET  <ERPNEXT_PUBLIC>/.well-known/oauth-authorization-server --> Frappe metadata
  4. Browser: <ERPNEXT_PUBLIC>/api/method/frappe.integrations.oauth2.authorize?...code_challenge=...S256 --> Frappe login --> consent --> redirect to http://localhost:<port>/callback?code=...
  5. POST <ERPNEXT_PUBLIC>/api/method/frappe.integrations.oauth2.get_token (code + verifier) --> access + refresh token
  6. POST /mcp  Authorization: Bearer <opaque token> --> MCP server verifies, then calls ERPNext as that user
```

Token verification in the MCP server (`OAuthTokenVerifier`):

1. Classify the bearer string without guessing: a three-part `eyJ...` string is a legacy JWT and goes only to the legacy verifier; anything else goes only to the OAuth verifier (Frappe issues opaque random tokens; confirm in Phase 2). `MCP_AUTH_MODE` then decides which verifier may accept which type, and an unaccepted type gets the same generic 401 as an invalid token.
2. Introspect against `ERPNEXT_BASE_URL` (internal URL): require `active`, `exp` in the future (introspection ignores expiry, so we check), `scope` contains `mcp.read`, and `client_id` in `MCP_OAUTH_ALLOWED_CLIENT_IDS` (the substitute for audience, since Frappe has none).
3. Resolve the user with `GET /api/method/frappe.auth.get_logged_user` and the roles with `GET /api/method/frappe.core.doctype.user.user.get_roles`, both sent with the same bearer token. This also proves ERPNext accepts the token.
4. Cache the result per token hash for at most 30 seconds and never past `exp`. Any 401 or 403 from ERPNext on a later tool call evicts the entry, so a revoked token stops working at the next call, not after 30 seconds.
5. Build a `RequestContext` with `user_id`, `roles`, `read_only=True`, and `credentials` carrying `Authorization: Bearer <token>`. Every tool call then runs as that user. No admin or service account is used.

Token values are never logged or audited; audit rows carry a short non-reversible fingerprint at most.

## 4. Gaps in Frappe and how each is covered

| Gap | Answer | Where |
|---|---|---|
| Metadata URLs wrong behind nginx; login redirect goes to port 80 | `proxy_set_header Host $http_host;` for the local Docker frontend. Stage 2 avoids it with a real public host | Infrastructure (documented, not in this repo) |
| DCR needs https redirects; exact redirect match | Stage 1: one pre-registered public OAuth Client (`token_endpoint_auth_method` None) with redirect `http://localhost:<port>/callback` and the `127.0.0.1` twin; Claude Code gets `--client-id` and `--callback-port` | Admin steps, README |
| PKCE optional, `plain` accepted, implicit/hybrid accepted | `before_request` guard in `ai_assistant`: on `authorize` require `response_type=code`, `code_challenge`, `code_challenge_method=S256`, and a redirect URI that is loopback or on a configured extra list; on `get_token` require `code_verifier` for the authorization code grant and refuse any grant other than `authorization_code` and `refresh_token` | `ai_assistant/` Frappe app |
| Refresh tokens do not rotate or expire | `after_insert` document event on `OAuth Bearer Token`: when the request is a refresh grant, revoke the record that held the presented refresh token; optional maximum refresh age checked in the same guard | `ai_assistant/` Frappe app |
| Access token TTL fixed at 1 hour | Accept the default (the spec's default is 1 hour). A shorter cap is possible with a `before_insert` event; not planned | Optional |
| No audience binding | `client_id` allow-list in the verifier; the OAuth Client is dedicated to MCP | MCP server |
| `mcp.read` not enforced by ERPNext | Section 6 option A | `ai_assistant/` Frappe app |
| DCR left on is open to anyone | Recommend turning it off in OAuth Settings once the client is pre-registered, and the guard blocks registration unless explicitly enabled | Admin step, guard |

None of this edits Frappe or ERPNext source. The guard and event live in our app's hooks and are deployed the way the app already is (copy and restart the workers).

## 5. Every URL in the flow and who calls it

`<MCP>` is `MCP_PUBLIC_BASE_URL`, `<ERP-PUB>` is `ERPNEXT_PUBLIC_BASE_URL` (what a browser or client reaches), `<ERP-INT>` is `ERPNEXT_BASE_URL` (server to server).

| URL | Caller in Stage 1 (localhost) | Caller in Stage 2 (public HTTPS) | Must be public in Stage 2 |
|---|---|---|---|
| `POST <MCP>/mcp` (and every tool call) | Claude Code | Anthropic backend or Claude Desktop | Yes |
| `GET <MCP>/.well-known/oauth-protected-resource/mcp` | Claude Code | Anthropic backend | Yes |
| `GET <ERP-PUB>/.well-known/oauth-authorization-server` | Claude Code | Anthropic backend | Yes |
| `POST <ERP-PUB>/api/method/frappe.integrations.oauth2.register_client` | Claude Code, only if DCR is used | Anthropic backend, only if DCR is used | Only if DCR is on (CORS via `allowed_public_client_origins`) |
| `GET <ERP-PUB>/api/method/frappe.integrations.oauth2.authorize` and `/login`, `/approve` | The user's browser, opened by Claude Code | The user's browser | Yes |
| Redirect to `http://localhost:<port>/callback` | The user's browser to Claude Code's local listener | `https://claude.ai/api/mcp/auth_callback`, browser to Anthropic | Not our server |
| `POST <ERP-PUB>/api/method/frappe.integrations.oauth2.get_token` | Claude Code | Anthropic backend | Yes |
| `POST <ERP-PUB>/api/method/frappe.integrations.oauth2.revoke_token` | Claude Code (optional); admins use Desk | Anthropic backend (optional) | Optional |
| `POST <ERP-INT>/api/method/frappe.integrations.oauth2.introspect_token` | MCP server | MCP server | No |
| `GET <ERP-INT>/api/method/frappe.auth.get_logged_user` and `get_roles` | MCP server | MCP server | No |
| `GET <ERP-INT>/api/resource/...` tool calls with the forwarded bearer | MCP server | MCP server | No |

Stage 2 design only (not built): MCP and ERPNext both on public HTTPS with correct forwarded headers (the Host problem disappears), `MCP_PUBLIC_BASE_URL` and `ERPNEXT_PUBLIC_BASE_URL` set to those, `MCP_TRUST_PROXY=1`, Frappe `host_name` set, an OAuth Client for Claude with redirect `https://claude.ai/api/mcp/auth_callback` pre-registered (exact match fits), CORS origins for the token endpoint if required, and DCR kept off because an open registration endpoint on a public ERPNext is abuse surface. Claude Desktop's STDIO mode is unaffected.

## 6. Security analysis and tradeoffs

- **Token blast radius (the main one).** Frappe accepts the bearer token on all of `/api/` with the user's permissions, and does not enforce scopes there. Option A, recommended: a `before_request` guard in our app that looks up the bearer token and, when its scope list is exactly `mcp.read`, allows only GET requests to `/api/resource/<doctype>` for doctypes outside the protected list and the four approved method names, and refuses everything else. That makes `mcp.read` real at ERPNext, so a leaked token cannot write. Cost: one cached token lookup per request, and the order of Frappe's `before_request` hooks against authentication has to be confirmed first. Option B: accept the exposure, rely on 1-hour access tokens, revocation, and the forward-only design. I recommend A.
- **Revocation.** Revoked tokens fail at ERPNext on the very next forwarded call, and our cache is evicted on that failure. Worst case for a call that is served entirely from cache is 30 seconds.
- **No impersonation.** The server never holds a credential stronger than the token it was given.
- **Plain HTTP.** OAuth mode is refused over any non-loopback `http` URL; loopback is allowed only with `MCP_ALLOW_INSECURE_DEV=1`. Forwarded headers are honoured only with `MCP_TRUST_PROXY=1`.
- **Secrets.** Tokens, codes and secrets are never logged or audited, including error paths. Rate limiting on token validation per client address (and on registration if ever enabled).
- **Unchanged protections.** `protected.py`, the read-only tool list, the registry, and audit stay as they are. A regression test proves OAuth-authenticated calls still cannot touch protected doctypes and that write tools are not available.
- **Legacy tokens.** `MCP_AUTH_MODE=both` (default) keeps the Desk-minted token working. The two types are told apart by shape, with no try-one-then-the-other, so timing and error text do not reveal which verifier a token reached.

## 7. File-by-file change list (Phase 2)

| File | Change |
|---|---|
| `mcp_erpnext/oauth.py` (new) | `OAuthSettings` (env), token classifier, `OAuthTokenVerifier`, 30 s cache, rate limiter, `current_auth_info` ContextVar (`method`, `client_id`) |
| `mcp_erpnext/server.py` | Split `BearerAuthMiddleware` into legacy and OAuth authenticators behind the classifier; use the SDK `auth`, `token_verifier` and `custom_starlette_routes` for OAuth mode; add `MCP_AUTH_MODE`, startup checks (refuse OAuth over non-loopback http; `MCP_TRUST_PROXY`); keep `/health` open |
| `mcp_erpnext/audit.py` | Auth events (`mcp:auth` validated, rejected with reason, revoked-detected); add `auth_method` and `client_id` to `mcp:<tool>` details; never store secrets |
| `mcp_erpnext/auth.py` | No change planned (the new context data lives in the ContextVar) |
| `mcp_erpnext/protected.py`, `policy.py`, `write_registry.py`, `crud.py` | No change |
| `ai_assistant/hooks.py`, `ai_assistant/ai_assistant/oauth_guard.py` (new) | `before_request` guard (PKCE, response types, redirect URIs, DCR switch, option A scope restriction) and `OAuth Bearer Token` `after_insert` refresh rotation |
| `tests/test_mcp_oauth.py` (new), `tests/test_mcp_oauth_guard.py` (new) | Valid, expired, revoked, wrong client, missing scope; 401 and WWW-Authenticate shape; legacy and OAuth in each `MCP_AUTH_MODE`; protected doctypes and write tools still blocked; audit rows without secrets; guard behavior |
| `scripts/mcp_oauth_e2e.py` (new) | Discovery, authorize with PKCE, token exchange, tool call, refresh, revoke, then confirm the call fails |
| `README.md`, `docs/MCP_EXTERNAL_CLIENTS.md`, `agent/.env.example` | OAuth setup, admin steps, Claude Code usage, revoke, Stage 2 checklist, all new variables |

New variables: `MCP_AUTH_MODE` (`oauth`, `legacy`, `both`; default `both`), `MCP_PUBLIC_BASE_URL`, `ERPNEXT_PUBLIC_BASE_URL`, `MCP_TRUST_PROXY`, `MCP_ALLOW_INSECURE_DEV`, `MCP_OAUTH_ALLOWED_CLIENT_IDS`, `MCP_OAUTH_SCOPE` (default `mcp.read`), `MCP_OAUTH_CACHE_SECONDS` (default 30, capped at 30), `MCP_OAUTH_RATE_LIMIT`.

## 8. What stays manual after Phase 2

Creating the OAuth Client in Desk and giving the developer its client id; the nginx Host fix for the local Docker setup; deploying the `ai_assistant` app change to the Frappe container and restarting its workers; turning DCR off; Stage 2 hosting.

## 9. Decisions needed before Phase 2

1. **Zero flags versus two flags.** Frappe cannot register `http://localhost` clients or match a loopback port, so Stage 1 needs `--client-id` and `--callback-port` (two flags, no token copying). A true "just the URL" flow needs the MCP server to act as an authorization-server proxy that issues its own tokens, which doubles the security surface. Recommendation: two flags.
2. **The nginx Host fix** for the local Docker frontend is required for the browser flow to work at all. Confirm you will apply it (or whether another local port setup is used).
3. **Frappe-side guard and rotation in the `ai_assistant` app.** Needed for PKCE enforcement, refusing implicit/hybrid, and refresh token rotation. It runs inside ERPNext's request handling, so it should be approved explicitly.
4. **Scope restriction at ERPNext (option A)**, so `mcp.read` is enforced and a leaked token cannot write. Recommended; it is the same kind of guard as decision 3.
5. **Client id allow-list instead of audience checking**, because Frappe tokens carry no resource.
6. **Live testing needs your OK to write to ERPNext.** A real flow means one throwaway OAuth Client and a few tokens, which are deleted afterwards (they are not ledger documents). The DCR route would create extra clients; I will not use it.

## 10. As built: differences from the design, and what the live run found

Live result: `scripts/mcp_oauth_e2e.py` passes 24 of 24 against Frappe 16.24 and the MCP server on localhost: discovery from the 401 challenge, PKCE sign-in, token exchange, MCP tool calls as the signed-in user, read-only enforcement at ERPNext, refresh with rotation, revoke and refusal afterwards, and the guard refusals (implicit flow, no PKCE, outside redirect, password grant, open registration). Unit tests cover the verifier, the middleware, the mode matrix and the guard.

Differences from the design:

- **The SDK's authentication middleware is not used.** The server keeps its own `BearerAuthMiddleware`, now split by token type behind one classifier, and uses the SDK for the `AccessToken` model and the `TokenVerifier` shape. Switching the whole pipeline to the SDK's `auth=` option would have changed the 401 shape and the legacy messages that existing tests and clients rely on. The verifier can be moved there unchanged later.
- **Protected-resource metadata is built per request** so the resource URL matches the host the client connected with (`localhost` versus `127.0.0.1`) unless `MCP_PUBLIC_BASE_URL` is set.
- **Scope restriction at ERPNext applies to any token that carries `mcp.read`** (not only tokens whose scope is exactly that), which is the safer reading of option A.
- **Dynamic client registration is blocked by the guard** unless a site setting allows it, in addition to being unusable for `http://localhost` redirects.

Findings while building and testing:

- **Redirect URIs in an OAuth Client are separated by a space**, not a newline. Two URIs on separate lines made Frappe answer "Mismatching redirect URI" for both.
- **In this local Docker bench `ai_assistant` was installed on the site but missing from `sites/apps.txt`**, so none of its hooks loaded (including the widget's `app_include_js`). Registering it fixed that; a normal `bench install-app` does this itself.
- **The local nginx passed `Host $host`**, which drops the port; `$http_host` fixes it. The running container's configuration was edited for the test (a backup is at `/etc/nginx/frappe.conf.before-host-fix` in the frontend container) and the change is lost if the container is recreated; the permanent fix belongs in the compose or entrypoint that renders the nginx template.
- **A refreshed token's predecessor stays usable for up to 30 seconds** because of the validation cache (ERPNext itself refuses it at once, so any tool call fails immediately).
- **A trailing newline in an OAuth Client's scopes breaks every API call with 401** (found in the first real sign-in). Frappe checks the client at sign-in with `split()` but checks each token on API calls with `split(" ")`, so `mcp.read` plus a newline typed in Desk matches at sign-in and never afterwards. Claude Code then retried the refresh grant five times in two seconds, each retry rotating the token. The `ai_assistant` app now stores an OAuth Client's scopes and redirect URIs with single spaces and no trailing whitespace (`normalize_oauth_client`, a `validate` event), which also fixes redirect URIs typed on separate lines.
- **Per-request identity is correct inside a shared MCP session**: two different valid tokens on one session id each ran as their own user.
- **Not verified:** the exact callback path Claude Code uses with `--callback-port` (the OAuth Client's redirect URI must match it exactly; `/callback` is expected), and a real browser sign-in with a person who is not the API-key stand-in user.
