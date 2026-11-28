# Connecting other chat agents (Claude, Gemini) to the ERPNext MCP server

Status: 27 Nov 2026. Draft for team review. Branch `mcp-integration`.

## What an external agent gets

Six read tools: `get_list`, `get_document`, `search_document`, `get_count`, `aggregate`, `run_report`. Nothing else. External connections are read-only by design. The five write tools are not listed to them, and a direct call is refused with a message that tells the model to stop and send the user to ERPNext or the ERPNext assistant. The conversion tool and everything else the chat assistant can write exists only inside the chat assistant. ERPNext scripts, settings and workflows are blocked for every caller (docs/WRITE_ACCESS_PLAN.md, 6p).

The server also sends the model a short set of rules when it connects (read-only, do not retry a refused or failed call, do not page endlessly), and each read tool lists the DocTypes that can be read.

## How to connect

Local test over STDIO (no token needed). The server reads ERPNext with the service key in its environment, so every user sees what that service user sees, and the roles are whatever `MCP_USER_ROLES` says. Use this for development only.

```
claude mcp add erpnext --env ERPNEXT_BASE_URL=http://localhost:8081 --env ERPNEXT_API_KEY=... --env ERPNEXT_API_SECRET=... --env MCP_USER_ID=me --env MCP_USER_ROLES="Sales User" --env PYTHONPATH=<repo root> -- <python> -m mcp_erpnext.server --transport stdio
```

Per-user access over HTTP with OAuth sign-in (no token to copy) is described in the README section "Signing in with OAuth" and `docs/MCP_OAUTH_DESIGN.md`. The Desk-token route below still works while `MCP_AUTH_MODE` is `both` or `legacy`.

Per-user access over HTTP, which is how it should be used beyond a laptop. Start the server with `JWT_SECRET` and `CREDENTIAL_ENC_KEY` set to the same values as the ERPNext site, then give the client a token minted by ERPNext for the signed-in user:

1. Sign in to ERPNext Desk in a browser and open `/api/method/ai_assistant.ai_assistant.api.get_readonly_auth_token`. Copy the `token` value.
2. `claude mcp add --transport http erpnext http://127.0.0.1:8000/mcp --header "Authorization: Bearer <token>"`

The token carries the user's ERPNext session, so reads run with that person's own permissions. It expires after 15 minutes by default (`READONLY_TOKEN_TTL_MINUTES`); after that the client gets a 401 and needs a new token. Claude Desktop and the claude.ai custom connector expect OAuth, which this server does not provide, so they cannot use the HTTP route directly. Gemini CLI takes the same URL and Authorization header in its MCP settings (`httpUrl` and `headers`); that setting was not tested here.

## What was found and fixed

A hand-made or non-Desk token connects fine but every read fails with "No per-user credentials". Failures were returned as ordinary results (`isError` false), write tools were advertised although every call was refused, a 401 had no challenge header, and OAuth discovery returned 401 instead of "not here". A model facing a tool that looks usable and an answer that looks normal tries again, which is the loop that was reported. Now: only usable tools are listed, refusals and failures are flagged as errors with a plain next step, 401s carry `WWW-Authenticate: Bearer`, and `/.well-known/*` returns 404. Also `mcp`, `PyJWT`, `cryptography`, `pydantic` and `PyYAML` were imported but missing from `agent/requirements.txt` and `pyproject.toml`; a fresh install could not start the server. They are declared now (`mcp>=2.3.0`; the server uses the 2.x API).

## The Yes/No confirmation

It lives in the chat assistant (the LangGraph workflow), not in the MCP server. It does not carry over to another agent, and nothing needs it today because external connections cannot write. Claude's own approval prompt before a tool call is the client's feature, not a control of ours. If the business later wants writes from external agents, build it on the server: a prepare tool that returns what would change and a one-time confirmation id, and an execute tool that only runs with that id after the human says Yes, with the same stale-document check, role check and audit entry the chat assistant has. Until then keep external connections read-only.

## In the chat assistant but not in the MCP server

| In the chat assistant | In MCP today | Suggested |
|---|---|---|
| Intent skills (22+) with role rules per skill | Not present; reads follow the user's ERPNext permissions | Expose the skill descriptions and example questions as an MCP resource or prompt so a model knows what to ask |
| Name to ID resolution (a customer or item named loosely) | `search_document` only | Say in the instructions to search first, then read by exact name |
| Yes/No confirmation, stale-document check, duplicate checks | Not needed while read-only | Server-side prepare and execute, only if writes are ever opened |
| Conversions, submit offers, the write registry | Registry and script block apply to every caller; conversion is chat-only | Keep chat-only |
| Audit log with user and request id (`agent/audit_logger.py`) | Done: every MCP call is recorded (see Audit trail below) | None |
| Answer formatting, follow-ups, compound requests | The model does this itself | None |
| Default company and warehouse | Shared (in `mcp_erpnext`) | None |
| Discovery of what exists | Nothing lists doctypes or reports | Add a `list_reports` tool or resource, and a short doctype and field guide |

## Audit trail

Every tool call that reaches the MCP server is recorded, allowed or refused, in the same `audit_log` table the chat assistant uses (file from `SQLITE_AUDIT_DB_PATH`, or `MCP_AUDIT_DB_PATH` to use another; default `agent/audit_log.db`). The operation is `mcp:<tool>`, so `WHERE operation LIKE 'mcp:%'` shows only external use. Each row has the user from the verified token, the DocType and record, the outcome (`success`, `denied` or `failed`), a request id, and a details field with the tool, the arguments (credentials masked, cut to 500 characters), the status, how many rows came back, the time taken, the name of the connecting client, and how ERPNext was reached (`identity`: `user-session` for a real signed-in person, `service-key` for the shared key as in STDIO, or `none`). Returned data is never stored. Refused writes, blocked doctypes, schema errors and unknown tools are all recorded. Writing the row is best effort and never changes or blocks the answer.

Not covered: sign-in failures at the HTTP layer (a 401 happens before any tool call, so no row is written; logging them would let an unauthenticated caller fill the database), and there is no retention or tamper protection, as for the chat assistant's log. Calls made by the chat assistant's own MCP backend (`TOOL_BACKEND=mcp`) are recorded too; filter on the client name in details if you want them apart.

## Not verified

A real Claude Code or Gemini session against the HTTP server with a Desk-minted token, because that needs a signed-in browser session. Everything above was checked with the MCP Python client over STDIO and HTTP against the local ERPNext, and with tests (`tests/test_mcp_external_clients.py`).
