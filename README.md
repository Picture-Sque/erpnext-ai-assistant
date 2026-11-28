# AI Assistant for ERPNext

An AI chat agent for **ERPNext / Frappe Desk**, built with **FastAPI**, **LangGraph**, **React**, and LLMs served through **Groq** (or **xAI**). It also ships a **Model Context Protocol (MCP) server**, so other chat agents such as Claude can read ERPNext data through the same security layer.

The assistant turns natural-language requests into verified ERPNext REST API operations. It enforces role-based access control (RBAC), validates required fields before acting, asks for a Yes before the changes that matter (submitting, cancelling, converting, master data, quantities and prices), checks the result afterwards, and records what it did in an audit log.

> [!IMPORTANT]
> **Branch**: this README describes **`mcp-integration`**, the current working branch. `main` and `integration-fixed` do not contain the write-access work, the script block or the MCP server described below.

---

## Key Features

* **43 declarative skills** in `skills/`: 16 read skills (lookups, stock, reports, analytics) and 27 write skills (create, update, convert, submit, cancel). See [What the assistant can do](#what-the-assistant-can-do).
* **Role-based write access.** Every write goes through one registry (`mcp_erpnext/write_registry.py`) that lists, for each document type and action, which roles may do it and which fields may be touched. Anything not in the registry is refused. ERPNext's own permission check runs as the signed-in user as well.
* **Safety pipeline.** A LangGraph state machine handles intent classification, slot collection, validation, entity resolution, RBAC, precondition checks, a Yes/No confirmation gate (for the actions that need one), execution, and result verification.
* **Hard block on ERPNext logic.** The assistant can never read or change Server Scripts, Client Scripts, custom fields, workflows, permissions or settings, and can only call a fixed list of server methods. There is no setting that turns this off. See [Security model](#security-model).
* **MCP server for other agents.** Six read tools over STDIO or HTTP, read-only by design, signed in with OAuth through ERPNext (or a Desk token), per-user ERPNext permissions, and its own audit trail. See [MCP server](#mcp-server-and-other-chat-agents).
* **Audit log.** Writes made by the assistant and every call made to the MCP server are recorded in SQLite (`audit_log.db`) with the user and a request id.
* **Session state and chat history.** Messages and slot state are saved in SQLite (`chat_history.db`). The widget has a history sidebar with new chat, rename and delete.
* **Embedded Frappe Desk UI.** A React + TypeScript widget bundled as a Desk asset (`assistant.bundle.js`) and shown as a drawer inside ERPNext.

---

## Architecture

```mermaid
flowchart TD
    A[ERPNext Desk / React Chat Widget] -->|POST /chat + JWT| B[FastAPI Gateway - agent/main.py]
    B -->|Session state| C[(SQLite - chat_history.db)]
    B --> D[LangGraph Pipeline - workflow/graph.py]

    subgraph LangGraph Pipeline
        D --> S1[Follow-up router]
        S1 --> S2[Intent classifier]
        S2 --> S3[Slot collector and validator]
        S3 --> S4[Entity resolution and read RBAC]
        S4 --> S5[Write RBAC gate]
        S5 --> S6[Preconditions: ERPNext permission, state, duplicates]
        S6 --> S7[Confirmation gate - Yes / No]
        S7 --> S8[Tool call]
        S8 --> S9[Result verification]
        S9 --> S10[Response formatting]
    end

    S8 --> T[mcp_erpnext tool layer]
    T --> G[Protected-resource guard in the ERPNext client]
    G -->|REST, as the signed-in user| E[ERPNext]
    D -->|audit events| L[(SQLite - audit_log.db)]
```

The tool layer (`mcp_erpnext/`) is shared. The chat agent calls it directly (`TOOL_BACKEND=direct`, the default) or through the MCP server (`TOOL_BACKEND=mcp`, reads only). External agents reach the same layer through the MCP server:

```mermaid
flowchart LR
    X[Claude, Gemini, other MCP clients] -->|HTTP + Bearer token, or STDIO| M[MCP server - mcp_erpnext/server.py]
    M --> P[Schema check and policy: read-only, doctype whitelist, roles]
    P --> T[mcp_erpnext tool layer]
    T --> G[Protected-resource guard] --> E[ERPNext]
    M -->|every call| L[(audit_log.db)]
```

---

## What the assistant can do

**Read skills (16):** customer, item, supplier, quotation, sales order and purchase order lookups; customer order history and outstanding balance; inventory check and low-stock report; delivery status; purchase receipt and sales order reports; stock movement analysis; sales analytics; supplier purchase analysis.

**Write skills (27).** Submit, cancel, every conversion, new customers, suppliers and items, changes to quantities or rates, and any change to a submitted document always ask for a Yes first. Creating an order or a quotation makes a Draft straight away and then offers to submit it, and a date-only change to a draft is made directly.

| Document | Create | Update | Convert from | Submit | Cancel |
|---|---|---|---|---|---|
| Sales Order | yes | quantities, rates, dates, PO reference | Quotation | Sales Manager | Sales Manager |
| Purchase Order | yes | quantities, rates, dates | | Purchase Manager | Purchase Manager |
| Quotation | yes | yes | | Sales Manager | Sales Manager |
| Customer, Supplier | yes | yes | | | |
| Item | yes | yes | | | |
| Delivery Note | | | Sales Order | Stock Manager | |
| Purchase Receipt | | | Purchase Order | Stock Manager | |
| Sales Invoice | | | Sales Order | Accounts Manager | |
| Purchase Invoice | | | Purchase Order | Accounts Manager | |

Create and update are open to the matching User and Manager roles (for example Sales User and Sales Manager for Sales Orders; Item Manager and Stock Manager for Items). System Manager and Administrator can do everything listed. The exact roles are in `mcp_erpnext/write_registry.py`.

How conversions work: ERPNext's own mapping method builds the draft, so quantities and prices come from the source document. A conversion always creates a **Draft**. The user may ask for only some items or fewer units, and the assistant can only reduce what ERPNext maps, never add or increase. Delivery Notes, Purchase Receipts and invoices cannot be created or edited any other way, and they cannot be cancelled from chat.

The submit roles for Delivery Notes, Purchase Receipts and invoices are a conservative default chosen for review, not a compliance ruling. Finance or compliance owners should confirm them. Payment Entry, Journal Entry and Stock Reconciliation are deliberately not available. There is no delete skill (see `skills/NOTICE.md`).

---

## Security model

Several layers apply to every write, so no single check carries the whole load.

1. **Skill role check.** Each skill lists the roles that may use it.
2. **Write registry.** Roles per document type and action, and the only fields that can be sent. Anything the model invents outside them is dropped.
3. **ERPNext permission check.** Before asking for confirmation, the assistant asks ERPNext whether the signed-in user may do this (`ERPNEXT_PERMISSION_PREFLIGHT`). ERPNext still enforces it on the write itself.
4. **Confirmation.** For the actions listed under Write skills, the user is shown exactly what will change and must reply Yes. Creating an order or quotation only makes a Draft, and nothing is posted until it is submitted, which always asks.
5. **Stale-document check.** If the document changed after the question was asked, nothing runs and the user is told.
6. **No automatic retries of writes**, so a timeout cannot create a duplicate.
7. **Result verification** after each write, and an **audit row** with the user and request id.
8. **Limits and a kill switch:** bulk actions are capped (`WRITE_BULK_MAX`, default 25) and `ERPNEXT_WRITES_DISABLED=true` stops every write at once.

**Protected ERPNext logic.** `mcp_erpnext/protected.py` is enforced in the ERPNext client, so every request from the chat agent, the direct tools, the `/api/tools` endpoints and the MCP server passes through it. Requests for Server Script, Client Script, Custom Field, Property Setter, DocType, Workflow, Report, Print Format, Notification, Webhook, Role, permission records, System Settings and similar doctypes are refused for every verb, reads included. Only `/api/resource/<doctype>` and a short list of approved methods are allowed; generic methods such as `frappe.client.set_value` are refused. The services refuse to start if the doctype whitelist or the write registry names a protected doctype. To add a new ERPNext method, it must be named in the write registry or in `FIXED_ALLOWED_METHODS`.

**Run the agent as a low-privilege ERPNext user**, not Administrator. Give it only the roles it needs (the Sales, Purchase, Stock, Accounts and Item roles) and never System Manager or Script Manager, so ERPNext itself also refuses script access if the code-level block ever failed. Also recommended for the ERPNext administrator: keep System Manager and Script Manager to a few named people, turn Server Scripts off in the site configuration if none are used, keep developer mode off in production, and alert on changes to scripts.

Details and live test results: [`docs/WRITE_ACCESS_PLAN.md`](docs/WRITE_ACCESS_PLAN.md).

---

## MCP server and other chat agents

The MCP server exposes six read tools: `get_list`, `get_document`, `search_document`, `get_count`, `aggregate` and `run_report`. External connections are **read-only**. The write tools are not listed, a direct call is refused with a message that tells the model to stop, and the conversion tool exists only inside the chat assistant. The Yes/No confirmation lives in the chat assistant and does not carry over to other agents; nothing needs it while they cannot write.

Start the server over HTTP (load `agent/.env` first so `JWT_SECRET` and `CREDENTIAL_ENC_KEY` match ERPNext):

```bash
python -m mcp_erpnext.server --transport http --host 127.0.0.1 --port 8010
```

### Signing in with OAuth (recommended)

Claude Code signs in through ERPNext in the browser: no token is copied by hand, access tokens refresh by themselves, and an administrator can revoke access from Desk. ERPNext's own OAuth provider is the authorization server; the MCP server is the protected resource. Every request runs as the signed-in ERPNext user with their own roles and permissions.

**One-time setup by an ERPNext administrator**

1. In Desk, create an **OAuth Client**: App Name `MCP (Claude Code)`, Scopes `mcp.read`, Grant Type `Authorization Code`, Response Type `Code`, Token Endpoint Auth Method `None`, and a Redirect URI such as `http://localhost:8765/callback` (several URIs are separated by a space). Save and copy the **Client ID**. Frappe matches redirect URIs exactly and has no loopback port wildcard, so the callback port is fixed. The app's guard tidies the scopes and redirect URIs when the client is saved (Frappe fails every token if the scopes field ends in a newline).
2. Set these on the MCP server (see `agent/.env.example`): `MCP_OAUTH_ALLOWED_CLIENT_IDS=<client id>`, `ERPNEXT_PUBLIC_BASE_URL=<the ERPNext address a browser uses>`, and for local development on plain http `MCP_ALLOW_INSECURE_DEV=1`. `MCP_AUTH_MODE` is `both` by default (OAuth and the older Desk token), `oauth` accepts only OAuth, `legacy` only the Desk token.
3. Make sure the `ai_assistant` app is installed on the bench and registered in `sites/apps.txt`, so its guard hooks load (`ai_assistant/hooks.py`, `ai_assistant/ai_assistant/oauth_guard.py`). The guard requires PKCE (S256), allows only the authorization code flow and loopback redirects, rotates refresh tokens, keeps open client registration off, and makes any token that carries `mcp.read` read-only at ERPNext itself.
4. ERPNext must see the browser's real host and port. If it runs behind nginx, pass `proxy_set_header Host $http_host;` (not `$host`, which drops the port). Without it Frappe advertises the wrong URLs and the post-login redirect goes to the wrong port.

**Connecting External Agents**

* **Claude Code**:
  ```bash
  claude mcp add --transport http erpnext http://localhost:8010/mcp --client-id <client id> --callback-port 8765
  ```
  Then start `claude`, run `/mcp`, choose `erpnext` and authenticate: the browser opens ERPNext, you sign in and approve, and Claude Code is connected. Frappe's dynamic client registration is not used (it refuses `http://localhost` redirects and is off by default), so `--client-id` and `--callback-port` are required.

* **Antigravity CLI (`agy`) / Antigravity IDE**:
  Add the server to `~/.gemini/config/mcp_config.json`:
  ```json
  {
    "mcpServers": {
      "erpnext": {
        "url": "http://127.0.0.1:8010/mcp"
      }
    }
  }
  ```
  Launch `agy` and start asking natural-language questions about ERPNext (e.g. *"How many Sales Orders are there in ERPNext?"*).

**Revoking access.** In Desk open the **OAuth Bearer Token** list and set the token's status to `Revoked` (or delete it). ERPNext refuses a revoked token on the next call; the MCP server keeps a validated token for at most 30 seconds and drops it as soon as ERPNext refuses it. Access tokens last one hour; refresh tokens work once and expire after 30 days (`mcp_oauth_refresh_max_age_days` in the site configuration).

**Check it end to end:** `OAUTH_CLIENT_ID=<client id> python scripts/mcp_oauth_e2e.py` runs discovery, sign-in with PKCE, a tool call, refresh, revoke and the guard checks against a running ERPNext and MCP server (the browser step is stood in for by an API key, so use a low-privilege user).

**Public HTTPS later (Claude Desktop, claude.ai).** Not built yet; design in [`docs/MCP_OAUTH_DESIGN.md`](docs/MCP_OAUTH_DESIGN.md). Checklist: serve the MCP server and ERPNext on public https hosts, set `MCP_PUBLIC_BASE_URL` and `ERPNEXT_PUBLIC_BASE_URL`, set `MCP_TRUST_PROXY=1` only behind a proxy you control and keep Frappe's `host_name` correct, register an OAuth Client whose redirect URI is `https://claude.ai/api/mcp/auth_callback` and list it in the site configuration key `mcp_oauth_extra_redirect_uris`, allow the token endpoint's origin through Frappe's OAuth Settings if a browser client needs CORS, and keep dynamic client registration off.

### Signing in with a Desk token (older route)

Sign in to Desk, open `/api/method/ai_assistant.ai_assistant.api.get_readonly_auth_token`, copy the `token`, and run:

```bash
claude mcp add --transport http erpnext http://127.0.0.1:8010/mcp --header "Authorization: Bearer <token>"
```

The token expires after 15 minutes by default (`READONLY_TOKEN_TTL_MINUTES`) and must be replaced by hand. Every call, on either route, is recorded in `audit_log.db` with the operation `mcp:<tool>`, the auth method (`oauth` or `legacy`) and the OAuth client id; sign-ins, rejections and rate limiting are recorded as `mcp:auth`. No token is ever written to a log or the audit table.

Limits: Claude Desktop and the claude.ai connector need the public HTTPS setup above. STDIO mode (`--transport stdio`) uses the shared service key and self-declared roles, so use it for local development only. Connection steps, what was fixed to stop agents looping, and what the chat assistant has that MCP does not are in [`docs/MCP_EXTERNAL_CLIENTS.md`](docs/MCP_EXTERNAL_CLIENTS.md).

---

## Tech Stack

* **Backend**: Python (`pyproject.toml` declares 3.13 or higher; the tests were also run on 3.11), FastAPI, LangGraph, LangChain Core, Pydantic v2
* **MCP**: the official `mcp` Python SDK (2.x), PyJWT, `cryptography` (Fernet-encrypted session credentials)
* **LLM providers**: Groq (default model `openai/gpt-oss-120b`, with `openai/gpt-oss-20b` and `qwen/qwen3.8-27b` as fallbacks) or xAI (`grok-2-latest`). Override the model with `GROQ_MODEL`. See `agent/llm.py`.
* **ERPNext integration**: REST API through `httpx`, with JWT bearer tokens that carry the signed-in user's encrypted ERPNext session
* **Frontend widget**: React, TypeScript, Vite, plain CSS
* **Frappe app**: `ai_assistant` (Desk hooks, bundled asset, token endpoints in `ai_assistant/ai_assistant/api.py`)
* **Persistence**: SQLite (`chat_history.db`, `audit_log.db`)

---

## Project Structure

```text
erpnext-ai-assistant/
├── agent/                         # FastAPI agent service (port 8000)
│   ├── main.py                    # Endpoints, JWT auth, startup checks
│   ├── chat_store.py              # SQLite sessions and chat history
│   ├── audit_logger.py            # Audit log for assistant writes
│   ├── llm.py                     # Groq / xAI integration
│   ├── requirements.txt
│   ├── tools/
│   │   ├── adapter.py             # Chooses the direct or MCP tool backend
│   │   ├── generic_tools.py       # Thin wrappers over mcp_erpnext
│   │   ├── mcp_client.py          # STDIO MCP client used when TOOL_BACKEND=mcp
│   │   └── erpnext_client.py
│   └── workflow/                  # LangGraph state machine (graph.py, state.py, followup_router.py)
├── mcp_erpnext/                   # Shared tool layer and MCP server (no imports from agent/)
│   ├── server.py                  # MCP server: STDIO and HTTP, bearer auth
│   ├── crud.py                    # Read, write and conversion operations
│   ├── write_registry.py          # Who may write what (roles, fields, conversions)
│   ├── protected.py               # Hard block on scripts, settings and unapproved methods
│   ├── permissions.py             # ERPNext permission check before a write
│   ├── policy.py, schemas.py      # Tool policy and input schemas
│   ├── audit.py                   # Audit trail for MCP calls
│   ├── auth.py, client.py         # Request context, tokens, ERPNext HTTP client
│   ├── reports.py, aggregation.py, defaults.py, errors.py
├── skills/                        # 43 skill specs (SKILL.md) and NOTICE.md
├── frontend/                      # React + TypeScript + Vite widget
├── ai_assistant/                  # Frappe app (hooks, built asset, token API)
├── tests/                         # Tests for mcp_erpnext and the MCP server
├── agent/tests/                   # Tests for the agent, skills and workflow
├── docs/                          # Plans and handover notes (see Documentation)
├── sync_frontend_to_docker.ps1    # Local helper: build the widget and copy it into a Frappe Docker setup
├── pyproject.toml
└── license.txt                    # MIT
```

---

## Installation

### Prerequisites

1. **Python**: 3.13 or higher is declared in `pyproject.toml`
2. **Node.js**: 18+ and `npm`
3. **ERPNext instance**: a running ERPNext / Frappe site with the `ai_assistant` app installed
4. **A dedicated ERPNext user for the agent** with limited roles (see [Security model](#security-model)) and an API key and secret for it

### 1. Install the Frappe app

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app https://github.com/Picture-Sque/erpnext-ai-assistant --branch mcp-integration
bench install-app ai_assistant
```

Set `jwt_secret` and `credential_enc_key` in the site configuration. They must equal `JWT_SECRET` and `CREDENTIAL_ENC_KEY` in `agent/.env`. Generate the key with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.

### 2. Configure environment variables

Copy `agent/.env.example` to `agent/.env` and fill it in. Minimum:

```ini
GROQ_API_KEY=your_groq_api_key

ERPNEXT_BASE_URL=http://localhost:8081
ERPNEXT_API_KEY=key_of_the_low_privilege_agent_user
ERPNEXT_API_SECRET=secret_of_the_low_privilege_agent_user

JWT_SECRET=your_jwt_shared_secret
CREDENTIAL_ENC_KEY=your_fernet_key
ERPNEXT_STRICT_IDENTITY=true
ALLOW_DEV_MOCK_AUTH=false
CORS_ALLOWED_ORIGINS=http://localhost:8081
```

All settings:

| Variable | Purpose | Default |
|---|---|---|
| `TOOL_BACKEND` | `direct` calls ERPNext from the agent; `mcp` sends reads through the MCP server. Writes are always direct. | `direct` |
| `ERPNEXT_STRICT_IDENTITY` | Refuse requests that have no signed-in user instead of falling back to the shared key. Keep it `true` outside local development. | off in the code; `agent/.env.example` sets `true` |
| `ALLOW_DEV_MOCK_AUTH` | Local development without ERPNext sessions. Never `true` in production. | `false` |
| `READONLY_TOKEN_TTL_MINUTES` | Lifetime of read-only tokens for external agents (set on the ERPNext side) | `15` |
| `DOCTYPE_WHITELIST` (or `ALLOWED_DOCTYPES`) | DocTypes the generic tools may read. Protected doctypes are always refused and stop startup if listed. | 20 built-in DocTypes (`DEFAULT_WHITELIST` in `crud.py`) |
| `ERPNEXT_WRITES_DISABLED` | `true` stops every write | `false` |
| `WRITE_BULK_MAX` | Most documents one confirmed bulk action may touch | `25` |
| `ERPNEXT_SEND_MODIFIED` | Send the document's modified time so ERPNext refuses a stale write | `true` |
| `ERPNEXT_PERMISSION_PREFLIGHT` | Ask ERPNext whether the user may write before asking them to confirm | `true` |
| `DEFAULT_COMPANY`, `DEFAULT_WAREHOUSE` | Needed in multi-company setups; resolved automatically with one company | unset |
| `SQLITE_DB_PATH`, `SQLITE_AUDIT_DB_PATH` | Chat history and audit databases | `chat_history.db`, `audit_log.db` |
| `MCP_AUDIT_DB_PATH` | Separate audit database for MCP calls | same as `SQLITE_AUDIT_DB_PATH` |
| `TOOLS_API_ALLOWED_ROLES` | Roles allowed on the `/api/tools/*` endpoints | `System Manager` |
| `CORS_ALLOWED_ORIGINS` | Browser origins allowed to call the agent | none |
| `MCP_TRANSPORT`, `MCP_HOST`, `MCP_PORT` | MCP server transport and address | `stdio`, `127.0.0.1`, `8000` |
| `MCP_READ_ONLY`, `MCP_USER_ID`, `MCP_USER_ROLES` | Default context for STDIO mode (development only) | read-only, `anonymous`, none |
| `MCP_ALLOWED_HOSTS` | Extra Host headers the MCP HTTP server accepts | localhost only |
| `MCP_AUTH_MODE` | `oauth`, `legacy` or `both`: which bearer tokens the MCP HTTP server accepts | `both` |
| `MCP_OAUTH_ALLOWED_CLIENT_IDS` | OAuth Client id(s) created for MCP; tokens from any other client are refused. OAuth stays off while it is empty | empty |
| `ERPNEXT_PUBLIC_BASE_URL` | The ERPNext address a browser uses; advertised as the authorization server | `ERPNEXT_BASE_URL` |
| `MCP_PUBLIC_BASE_URL` | This MCP server's public address (resource URL in the metadata) | built from the request |
| `MCP_TRUST_PROXY` | Honour `X-Forwarded-Proto` and `X-Forwarded-Host` when building the public address | off |
| `MCP_ALLOW_INSECURE_DEV` | Allow OAuth over plain http on loopback addresses only; never for other hosts | off |
| `MCP_OAUTH_SCOPE` | The single scope required | `mcp.read` |
| `MCP_OAUTH_CACHE_SECONDS` | How long a validated token is remembered (never more than 30, never past its expiry) | `30` |
| `MCP_OAUTH_RATE_LIMIT` | Failed token checks per client address per minute before answering 429 | `20` |
| `MCP_SERVER_COMMAND`, `MCP_TIMEOUT` | How the agent starts and waits for its own MCP server when `TOOL_BACKEND=mcp` | current Python, `30` seconds |
| `GROQ_MODEL`, `GROQ_API_KEY` | LLM provider settings | `openai/gpt-oss-120b` |

`AGENT_AUTH_TOKEN` is read by the code but is a legacy static-token option. `GEMINI_API_KEY` is not used.

### 3. Build the Desk widget

```bash
cd frontend
npm install
npm run build
```

The build writes `ai_assistant/public/desk/assistant.bundle.js`, which Frappe Desk loads. For a local Frappe Docker setup, `sync_frontend_to_docker.ps1` builds the widget and copies it into the containers.

### 4. Run the agent service

```bash
cd agent
pip install -r requirements.txt
PYTHONPATH=.. uvicorn main:app --host 127.0.0.1 --port 8000
```

`PYTHONPATH` must include the repository root so that `mcp_erpnext` can be imported. This repository does not include a Dockerfile or Compose file.

### 5. Run the MCP server (optional)

See [MCP server and other chat agents](#mcp-server-and-other-chat-agents). Use a different port from the agent (the examples use 8010).

---

## Usage

### Reading
* `"Show me sales order SAL-ORD-2026-00013"`, `"Show all orders for Acme Corp"`, `"Look up customer West View Software Ltd."`
* `"How much SKU001 do we have?"`, `"What items are running low?"`
* `"Who is our top customer by order value?"`, `"Total sales for August 2026"`

### Creating and changing
* `"Create a customer named Apex Cybernetics"`, `"Create a quotation for Acme Corp with 5 SKU001 at 100"`
* `"Create a sales order for Acme Corp with SKU001 qty 5"`, then `"Create a sales order for that customer with SKU001 qty 2"`
* `"Update sales order SAL-ORD-2026-00013, set SKU001 quantity to 4"`, `"Change the delivery date of SAL-ORD-2026-00013 to 2026-12-15"`

### Converting (always creates a Draft, always asks first)
* `"Create a sales order from quotation SAL-QTN-2026-00007"`
* `"Create a delivery note from sales order SAL-ORD-2026-00013"`, `"Deliver only 2 of SKU001 from sales order SAL-ORD-2026-00013"`
* `"Create a purchase receipt from purchase order PUR-ORD-2026-00013"`
* `"Create a sales invoice from sales order ..."`, `"Create a purchase invoice from purchase order ..."`

### Submitting and cancelling
* `"Submit sales order SAL-ORD-2026-00013"`, `"Submit delivery note ..."` (manager roles only, see the table above)
* `"Cancel quotation ..."`

---

## Testing

Run both suites from the repository root, with neutral values for the settings in `agent/.env` so that a real ERPNext is never touched:

```bash
export PYTHONPATH=agent:. ALLOW_DEV_MOCK_AUTH=false ERPNEXT_STRICT_IDENTITY=false TOOL_BACKEND=direct \
       DEFAULT_COMPANY= DEFAULT_WAREHOUSE= ERPNEXT_BASE_URL= ERPNEXT_API_KEY= ERPNEXT_API_SECRET=
pytest tests agent/tests
```

On Windows use `;` in `PYTHONPATH` (`agent;.`) and set the variables with `$env:NAME = "value"`. Last run (27 Nov 2026): `tests` 1280 passed and 1 failed, `agent/tests` 873 passed. The one failure is `test_static_scan_for_hardcoded_literals`, a code-style check that was already failing before the write-access work. Tests never write to the real audit database. Live checks against a running ERPNext were run by hand on throwaway records and are recorded in `docs/WRITE_ACCESS_PLAN.md`; a submitted stock or accounts document cannot be deleted afterwards, so repeat them only with that in mind.

### Testing OAuth 2.1 End-to-End (24 Checks)

To verify the full OAuth 2.1 flow (discovery, PKCE validation, consent, token exchange, MCP tool execution, refresh rotation, and revocation):

1. **Pre-requisite:** Create an **OAuth Client** in Desk (`http://localhost:8080`) with:
   * **App Name**: `MCP External Client`
   * **Client Type**: `Public`
   * **Redirect URIs**: `http://localhost:8765/callback http://127.0.0.1:8765/callback` *(separated by a single space, no trailing slash or newlines)*
   * **Scopes**: `mcp.read`
   * Copy the generated **Client ID**.

2. **Ensure hooks are active in Docker:**
   If running Frappe via Docker, verify `ai_assistant` is listed in `/home/frappe/frappe-bench/sites/apps.txt` so its `oauth_guard.py` hooks load:
   ```bash
   docker exec frappe_docker-backend-1 bash -c "grep -q ai_assistant /home/frappe/frappe-bench/sites/apps.txt || echo ai_assistant >> /home/frappe/frappe-bench/sites/apps.txt"
   docker exec frappe_docker-backend-1 bench --site frontend clear-cache
   ```

3. **Terminal 1 — Start the MCP Server:**
   ```powershell
   # Windows PowerShell:
   Get-Content agent\.env | ForEach-Object { if ($_ -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') { [System.Environment]::SetEnvironmentVariable($matches[1], $matches[2].Trim('"').Trim("'")) } }
   $env:PYTHONPATH = "."
   $env:MCP_AUTH_MODE = "both"
   $env:MCP_ALLOW_INSECURE_DEV = "1"
   python -m mcp_erpnext.server --transport http --host 127.0.0.1 --port 8010
   ```

4. **Terminal 2 — Run the Automated E2E Test:**
   ```powershell
   # Windows PowerShell:
   $env:ERPNEXT_PUBLIC_BASE_URL = "http://localhost:8080"
   $env:MCP_URL = "http://localhost:8010/mcp"
   $env:OAUTH_CLIENT_ID = "<YOUR_CLIENT_ID>"
   $env:OAUTH_REDIRECT_URI = "http://localhost:8765/callback"
   python scripts/mcp_oauth_e2e.py
   ```
   *(Expect `24 passed, 0 failed` covering discovery, PKCE, consent, token exchange, tool execution as user, and revocation).*

Still to be done by a person before release: the two-user chat test (a user who holds the role and one who does not) described in section 7 of the write-access plan, and a session with a real external agent as a restricted user.

---

## Documentation

* [`docs/WRITE_ACCESS_PLAN.md`](docs/WRITE_ACCESS_PLAN.md): the write-access design, every phase, live test results, risks and open decisions
* [`docs/MCP_EXTERNAL_CLIENTS.md`](docs/MCP_EXTERNAL_CLIENTS.md): connecting Claude and other agents, the audit trail, and gaps versus the chat assistant
* [`docs/MCP_MIGRATION_PLAN.md`](docs/MCP_MIGRATION_PLAN.md): how the tool layer and MCP server were built
* [`docs/MEMBER5_HANDOVER.md`](docs/MEMBER5_HANDOVER.md): authentication and per-user identity
* [`docs/PART3_CREDENTIAL_DESIGN_MEMO.md`](docs/PART3_CREDENTIAL_DESIGN_MEMO.md): credential design notes

---

## Known Limitations

1. **Compound requests.** A message with several requests runs as a chain of at most four steps (`MAX_CHAIN_STEPS` in `graph.py`); anything beyond that is not run.
2. **No delete via chat.** There is deliberately no delete skill, and Delivery Notes, Purchase Receipts and invoices cannot be cancelled from chat.
3. **External agents are read-only.** Writes through MCP are off by design. Opening them needs a server-side prepare and confirm step, an audit entry per call and a security review.
4. **OAuth works for Claude Code on localhost.** It needs a pre-registered OAuth Client, a fixed callback port, and ERPNext reached with its real host and port. Claude Desktop and the claude.ai connector need the public HTTPS setup, which is designed but not built.
5. **Roles in a token are fixed when it is minted.** A role removed in ERPNext still applies until the token or session is refreshed.
6. **Limited reference resolution.** "That customer" and the last created document are resolved, but references such as "that sales order" are not reliable across arbitrary later requests.
7. **Drawer UI only.** The chat renders as a sliding drawer inside Frappe Desk, not as a full page.
8. **Not verified live:** orders that are partly delivered, received or billed, conversion by a restricted user, and items that need batch or serial numbers.
9. **Audit logs have no retention or tamper protection.**

---

## Roadmap / Future Scope

* **Full-page chat mode** that expands the widget to the whole page.
* **Server-side confirmation for MCP writes**, if the business wants external agents to write: a prepare tool that returns what would change and a one-time confirmation id, and an execute tool that runs only with that id.
* **Guide for external models**: skill descriptions and example questions as an MCP resource, and a tool that lists the available reports.
* **Public HTTPS for the MCP server and ERPNext** so Claude Desktop and claude.ai can use the OAuth sign-in (the design is in `docs/MCP_OAUTH_DESIGN.md`).
* **Stronger conversation memory** so follow-ups like "that sales order" resolve to the right document.
* **Approval rules** for stock and accounting documents once finance and compliance have decided them.

---

## Contributing

This app uses `pre-commit` for formatting, linting and quality checks. [Install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
pre-commit install
```

Configured tools (see `.pre-commit-config.yaml`):

* **Python**: `ruff` (linting and import sorting), `ruff-format` (formatting)
* **JS / TS**: `eslint`, `prettier`
* **General checks**: `trailing-whitespace`, `check-merge-conflict`, `check-ast`, `check-json`, `check-toml`, `check-yaml`, `debug-statements`

When adding a writable document type, add it to `WRITE_REGISTRY` first, then the skills, then a live check on throwaway records. Keep new document type names out of `graph.py`.

---

## License

MIT. See [`license.txt`](license.txt) for details.
