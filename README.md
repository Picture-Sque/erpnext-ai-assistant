# AI Assistant for ERPNext

An AI chat agent for **ERPNext / Frappe Desk** built with **FastAPI**, **LangGraph**, **React**, and LLMs served through **Groq** (or **xAI**). It also includes a read-only **Model Context Protocol (MCP) server** so external CLI agents (Antigravity CLI, Claude Code) can query ERPNext data through the same security layer.

> [!IMPORTANT]
> **Branch:** `mcp-integration`. Uses **ERPNext port `8080`** consistently (see [Changing the ERPNext port](#changing-the-erpnext-port) if yours differs).

---

## 1. What This Is

There are two ways to use the assistant:

```mermaid
flowchart LR
    U1[ERPNext Desk User] --> W[React Chat Widget in Desk]
    W -->|JWT + REST :8000| A[FastAPI + LangGraph Agent]
    A -->|Read & Write as signed-in user| E[(ERPNext :8080)]

    U2[CLI User] --> C[Antigravity CLI / Claude Code]
    C -->|OAuth 2.1 / Bearer :8010| M[MCP Server - 6 Read Tools Only]
    M -->|Read-only as signed-in user| E
```

1. **Chat widget inside ERPNext Desk (`:8000`):** Natural-language reads and guarded writes (create, update, convert, submit, cancel) with role checks, Yes/No confirmation, and SQLite audit logging.
2. **External CLI through MCP (`:8010`):** Read-only access (`get_list`, `get_document`, `search_document`, `get_count`, `aggregate`, `run_report`) authenticated per user via ERPNext OAuth 2.1 (or a short-lived Desk token).

---

## 2. What You Need Installed

- **Docker Desktop** (for running ERPNext via `frappe_docker`)
- **Python 3.13+** (3.11+ also runs the test suite)
- **Node.js 18+** and `npm` (for building the React Desk widget)
- **Git** and **PowerShell** (on Windows)

---

## 3. First-Time Setup from Zero

> [!NOTE]
> The helper commands below assume this repo is cloned to `%USERPROFILE%\ai-assistant-review` (PowerShell: `$env:USERPROFILE\ai-assistant-review`). If you cloned it elsewhere, replace that path.

### Step 1: Start ERPNext in Docker (`:8080`)
In **PowerShell**, from your `frappe_docker` folder:
```powershell
docker compose -f pwd.yml up -d
```
- **What you should see:** Containers starting, and `http://localhost:8080/api/method/ping` returning `{"message":"pong"}`.
- **If it fails:** Check `docker ps -a` and Docker Desktop logs.

### Step 2: Apply the Permanent Nginx `Host $http_host` Fix
By default, `frappe_docker`'s `frontend` container generates `/etc/nginx/conf.d/frappe.conf` on every start with `proxy_set_header Host $host;`, which strips `:8080` from OAuth URLs. Fix this permanently with a Compose override so it survives restarts and recreates.

In **PowerShell**, from your `frappe_docker` folder:

1. Copy the template out of the running container (use `docker cp` so Windows PowerShell does not strip line breaks or add a UTF-8 BOM):
   ```powershell
   mkdir nginx -Force | Out-Null
   docker cp frappe_docker-frontend-1:/templates/nginx/frappe.conf.template nginx\frappe.conf.template
   ```
2. Edit `nginx\frappe.conf.template` (keep **LF** line endings): inside `location @webserver { ... }`, change **only**:
   ```nginx
   proxy_set_header Host $host;
   ```
   to:
   ```nginx
   proxy_set_header Host $http_host;
   ```
   Before recreating, check that **only** that `Host` line changed.
3. Create `pwd.override.yml` in the `frappe_docker` folder:
   ```yaml
   services:
     frontend:
       volumes:
         - ./nginx/frappe.conf.template:/templates/nginx/frappe.conf.template:ro
   ```
4. Dry-run to confirm **only `frontend`** will be recreated:
   ```powershell
   docker compose -f pwd.yml -f pwd.override.yml --dry-run up -d --no-deps frontend
   ```
   - **What you should see:** Only `frappe_docker-frontend-1` listed as `Recreate` / `Starting`.
5. Recreate **only** `frontend`:
   ```powershell
   docker compose -f pwd.yml -f pwd.override.yml up -d --no-deps frontend
   ```
   - **What you should see:** `http://localhost:8080/.well-known/oauth-authorization-server` returns JSON whose `issuer`, `authorization_endpoint`, and `token_endpoint` all start with `http://localhost:8080`.
   - **Important:** Recreating `frontend` wipes `/home/frappe/frappe-bench/sites/assets/ai_assistant` (returning 404 on the widget bundles). Restore it in Step 6 below.

### Step 3: Install the `ai_assistant` App in ERPNext *(from-zero install not tested)*
In **PowerShell** (with `frappe_docker-backend-1` running):
```powershell
docker exec frappe_docker-backend-1 bench get-app https://github.com/Picture-Sque/erpnext-ai-assistant --branch mcp-integration
docker exec frappe_docker-backend-1 bench --site frontend install-app ai_assistant
docker exec frappe_docker-backend-1 bash -c "grep -q ai_assistant /home/frappe/frappe-bench/sites/apps.txt || echo ai_assistant >> /home/frappe/frappe-bench/sites/apps.txt"
docker exec frappe_docker-backend-1 bench --site frontend clear-cache
```
- **What you should see:** `ai_assistant` listed in `bench --site frontend list-apps` *(from-zero install not tested; verified on existing container)*.
- **If it fails:** Ensure `frappe_docker-backend-1` is healthy (`docker ps`). Note: `ai_assistant` lives only in `backend-1`'s container layer — if `backend-1` is recreated, you must re-run this step *(not tested)*.

### Step 4: Configure `agent/.env`
1. Copy `agent\.env.example` to `agent\.env`:
   ```powershell
   Copy-Item agent\.env.example agent\.env
   ```
2. Generate your Fernet encryption key (in **PowerShell**):
   ```powershell
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
3. Edit `agent\.env` and fill in at minimum:
   - `JWT_SECRET=<strong-random-secret>`
   - `CREDENTIAL_ENC_KEY=<fernet-key-from-above>`
   - `CORS_ALLOWED_ORIGINS=http://localhost:8080`
   - `ERPNEXT_BASE_URL=http://localhost:8080`
   - `ERPNEXT_PUBLIC_BASE_URL=http://localhost:8080`
   - `ERPNEXT_API_KEY=<low-privilege-agent-user-key>`
   - `ERPNEXT_API_SECRET=<low-privilege-agent-user-secret>`
   - `GROQ_API_KEY=<your-groq-api-key>`
   - `MCP_AUTH_MODE=both`
   - `MCP_OAUTH_ALLOWED_CLIENT_IDS=<client-id-from-erpnext-oauth-client>` (see Section 6)
   - `MCP_ALLOW_INSECURE_DEV=1` (local `http://localhost` only; keep `0` in production)

### Step 5: Add Matching Keys to ERPNext `site_config.json` *(not tested from scratch)*
In **PowerShell**, set the matching keys and allowed redirect URI in `/home/frappe/frappe-bench/sites/frontend/site_config.json` inside `frappe_docker-backend-1`:
```powershell
docker exec frappe_docker-backend-1 bench --site frontend set-config jwt_secret "<YOUR_JWT_SECRET>"
docker exec frappe_docker-backend-1 bench --site frontend set-config credential_enc_key "<YOUR_FERNET_KEY>"
docker exec frappe_docker-backend-1 bench --site frontend set-config mcp_oauth_extra_redirect_uris https://antigravity.google/oauth-callback
docker exec frappe_docker-backend-1 bench --site frontend clear-cache
```

### Step 6: Build & Copy the Desk Widget *(from-zero install not tested)*
In **PowerShell**, from the repo root (first install Node dependencies, create the target assets folder in `frontend-1`, then run `sync_frontend_to_docker.ps1` which runs `npm run build` and copies the bundles):
```powershell
cd frontend
npm install
cd ..
docker exec -u 0 frappe_docker-frontend-1 mkdir -p /home/frappe/frappe-bench/sites/assets/ai_assistant/desk
powershell -ExecutionPolicy Bypass -File .\sync_frontend_to_docker.ps1
```
- **What you should see:** `http://localhost:8080/assets/ai_assistant/desk/assistant.bundle.js` and `assistant.bundle.css` both return `200`.
- **If `frontend` was recreated later:** Recreating `frontend` removes the widget files. Restore them without rebuilding:
  ```powershell
  docker exec -u 0 frappe_docker-frontend-1 mkdir -p /home/frappe/frappe-bench/sites/assets/ai_assistant/desk
  docker cp "$env:USERPROFILE\ai-assistant-review\ai_assistant\public\desk\assistant.bundle.js" frappe_docker-frontend-1:/home/frappe/frappe-bench/sites/assets/ai_assistant/desk/assistant.bundle.js
  docker cp "$env:USERPROFILE\ai-assistant-review\ai_assistant\public\desk\assistant.bundle.css" frappe_docker-frontend-1:/home/frappe/frappe-bench/sites/assets/ai_assistant/desk/assistant.bundle.css
  docker exec -u 0 frappe_docker-frontend-1 chmod -R 755 /home/frappe/frappe-bench/sites/assets/ai_assistant
  docker exec frappe_docker-backend-1 bench --site frontend clear-cache
  ```

### Step 7: Install Agent Dependencies & Start the Chat Agent (`:8000`)
In **PowerShell**, from the repo root:
```powershell
pip install -r agent\requirements.txt
cd agent
$env:PYTHONPATH = ".."
uvicorn main:app --host 127.0.0.1 --port 8000
```
- **What you should see:** `Uvicorn running on http://127.0.0.1:8000`.
- **If it fails:** Ensure `PYTHONPATH` includes the repo root (`..`) so `mcp_erpnext` can be imported.

### Changing the ERPNext Port
If your ERPNext runs on a port other than `8080` (for example `8081`):
1. Update `ports:` for `frontend` in `frappe_docker\pwd.yml`.
2. Update `ERPNEXT_BASE_URL`, `ERPNEXT_PUBLIC_BASE_URL`, and `CORS_ALLOWED_ORIGINS` in `agent\.env`.
3. Update `Redirect URIs` on your OAuth Client in ERPNext Desk if using a loopback callback.

---

## 4. Daily Startup (After a PC Restart)

> [!CAUTION]
> **Never** run plain `docker compose up -d` or `docker compose down` in `frappe_docker` during daily use:
> - `docker compose up -d` can recreate containers and wipe `ai_assistant` (in `backend-1`) or the widget bundles (in `frontend-1`).
> - `docker compose down` removes containers (and `down -v` deletes all database and site volumes).

1. **Start existing ERPNext containers** (in **PowerShell**, from `frappe_docker`):
   ```powershell
   docker compose -f pwd.yml -f pwd.override.yml start backend db frontend queue-long queue-short redis-queue redis-cache scheduler websocket
   ```
   *(Names only the 9 long-running services, skipping one-off `configurator` and `create-site`.)*
2. **Start the Chat Agent (`:8000`)** in a dedicated **PowerShell** window:
   ```powershell
   cd "$env:USERPROFILE\ai-assistant-review\agent"
   $env:PYTHONPATH = ".."
   uvicorn main:app --host 127.0.0.1 --port 8000
   ```
3. **Start the MCP Server (`:8010`)** in a **separate** window (keeps `agent/.env` keys out of your own terminal session):
   - **Command Prompt:**
     ```bat
     powershell -ExecutionPolicy Bypass -File "%USERPROFILE%\ai-assistant-review\scripts\start_mcp.ps1"
     ```
   - **PowerShell:**
     ```powershell
     powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\ai-assistant-review\scripts\start_mcp.ps1"
     ```
4. **Verify everything is healthy:**
   - **Command Prompt:**
     ```bat
     powershell -ExecutionPolicy Bypass -File "%USERPROFILE%\ai-assistant-review\scripts\check_setup.ps1"
     ```
   - **PowerShell:**
     ```powershell
     powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\ai-assistant-review\scripts\check_setup.ps1"
     ```
   - **What you should see:** All 7 checks print `[PASS]` (`ERPNext`, `ERPNext OAuth URLs`, `MCP /health`, `MCP OAuth metadata`, `Chat agent (8000)`, `Widget (assistant.bundle.js)`, `Widget (assistant.bundle.css)`). If any check prints `[FAIL]`, run the `Fix:` command shown underneath it.

---

## 5. Using the Chat Widget

Open `http://localhost:8080` in your browser, sign in to Desk, and click the **AI** button to open the chat dialog.

- **Reading:** `"Show me sales order SAL-ORD-2026-00013"`, `"How much SKU001 do we have?"`, `"Total sales for August 2026"`
- **Creating:** `"Create a customer named Apex Cybernetics"`, `"Create a sales order for Acme Corp with SKU001 qty 5"` (creates a Draft and offers to submit if your role allows it)
- **Updating:** `"Update sales order SAL-ORD-2026-00013, set SKU001 quantity to 4"`, `"Change the delivery date of SAL-ORD-2026-00013 to 2026-12-15"`
- **Converting (creates a Draft, always asks first):** `"Create a sales order from quotation SAL-QTN-2026-00007"`, `"Deliver only 2 of SKU001 from sales order SAL-ORD-2026-00013"`
- **Submitting & Cancelling:** `"Submit sales order SAL-ORD-2026-00013"`, `"Cancel quotation SAL-QTN-2026-00007"`
- **How Yes/No confirmation works:** Destructive or consequential actions pause and show exactly what will change. Reply `Yes` to execute (only the user who requested it can confirm) or `No` to cancel.

### Role Matrix (`mcp_erpnext/write_registry.py`)

| Document | Create | Update | Convert from | Submit | Cancel |
|---|---|---|---|---|---|
| Sales Order | `Sales User`, `Sales Manager` | `Sales User`, `Sales Manager` (quantities, rates, dates, PO reference) | Quotation (`Sales User`, `Sales Manager`) | `Sales Manager` | `Sales Manager` |
| Purchase Order | `Purchase User`, `Purchase Manager` | `Purchase User`, `Purchase Manager` (quantities, rates, dates) | | `Purchase Manager` | `Purchase Manager` |
| Quotation | `Sales User`, `Sales Manager` | `Sales User`, `Sales Manager` | | `Sales Manager` | `Sales Manager` |
| Customer | `Sales User`, `Sales Manager` | `Sales User`, `Sales Manager` | | | |
| Supplier | `Purchase User`, `Purchase Manager` | `Purchase User`, `Purchase Manager` | | | |
| Item | `Stock Manager`, `Item Manager` | `Stock Manager`, `Item Manager` | | | |
| Delivery Note | | | Sales Order (`Stock User`, `Stock Manager`, `Sales User`) | `Stock Manager` | |
| Purchase Receipt | | | Purchase Order (`Stock User`, `Stock Manager`, `Purchase User`) | `Stock Manager` | |
| Sales Invoice | | | Sales Order (`Accounts User`, `Accounts Manager`, `Sales User`) | `Accounts Manager` | |
| Purchase Invoice | | | Purchase Order (`Accounts User`, `Accounts Manager`, `Purchase User`) | `Accounts Manager` | |

`System Manager` and `Administrator` can perform all listed actions. Delete is not available in chat.

- The submit roles for Delivery Notes, Purchase Receipts, and invoices are a conservative default that finance or compliance owners should confirm.
- Payment Entry, Journal Entry, and Stock Reconciliation are deliberately not available.
- Delivery Notes, Purchase Receipts, and invoices cannot be cancelled from chat.

---

## 6. Using It from a CLI Through MCP

### What External Agents Can and Cannot Do
- **Allowed (6 read tools):** `get_list`, `get_document`, `search_document`, `get_count`, `aggregate`, `run_report`.
- **Blocked:** All creates, updates, converts, submits, cancels, deletes, and all ERPNext scripts/settings/workflows. Write tools are hidden from `list_tools` in read-only mode and refused if called directly.

### Step 1: Create the OAuth Client in ERPNext Desk
Sign in to `http://localhost:8080` as Administrator, open **OAuth Client** -> **New**, and fill in the form fields:
- **App Name (Client Name):** `MCP External Client`
- **Scopes:** `mcp.read`
- **Redirect URIs:** `https://antigravity.google/oauth-callback http://localhost:8765/callback` *(space-separated; include `https://antigravity.google/oauth-callback` for Antigravity CLI and `http://localhost:8765/callback` for Claude Code)*
- **Default Redirect URI:** `https://antigravity.google/oauth-callback`
- **Grant Type:** `Authorization Code`
- **Response Type:** `Code`
- **Token Endpoint Auth Method:** `None`

Save and copy the generated **Client ID** into `MCP_OAUTH_ALLOWED_CLIENT_IDS` in `agent\.env`, then restart `start_mcp.ps1`.

### Step 2: Allow the Redirect URI in `site_config.json`
Add `"mcp_oauth_extra_redirect_uris": ["https://antigravity.google/oauth-callback"]` to `/home/frappe/frappe-bench/sites/frontend/site_config.json` in `frappe_docker-backend-1` and run `bench --site frontend clear-cache`.

### Step 3: Connect Antigravity CLI (`agy`)
1. Add the server to `~/.gemini/config/mcp_config.json` (on Windows: `%USERPROFILE%\.gemini\config\mcp_config.json`):
   ```json
   {
     "mcpServers": {
       "erpnext": {
         "url": "http://127.0.0.1:8010/mcp",
         "oauth": {
           "clientId": "<YOUR_OAUTH_CLIENT_ID>"
         }
       }
     }
   }
   ```
2. Open a **new terminal** (different window from `start_mcp.ps1`) in an **empty folder** (so the CLI cannot inspect local repo files or bypass MCP with shell/`curl` commands).
3. Run `agy`, run `/mcp`, choose `erpnext` -> **Authenticate**, sign in to ERPNext in your browser, approve, and paste the authorization code if prompted.

### Step 4: Connect Claude Code (Alternative)
```bash
claude mcp add --transport http erpnext http://localhost:8010/mcp --client-id <YOUR_OAUTH_CLIENT_ID> --callback-port 8765
```
Start `claude`, run `/mcp`, select `erpnext`, and complete the browser sign-in.

### Fallback: Desk Token (15-Minute Expiry)
Sign in to Desk (`http://localhost:8080`), open `/api/method/ai_assistant.ai_assistant.api.get_readonly_auth_token`, copy `<TOKEN>`, and connect (expires in 15 minutes by default via `READONLY_TOKEN_TTL_MINUTES`):
- **Antigravity CLI *(not tested)*:**
  ```bash
  agy mcp add --type http -H "Authorization: Bearer <TOKEN>" erpnext http://127.0.0.1:8010/mcp
  ```
- **Claude Code:**
  ```bash
  claude mcp add --transport http erpnext http://127.0.0.1:8010/mcp --header "Authorization: Bearer <TOKEN>"
  ```

### Example Questions & Confirming Answers Came from MCP
- Ask: *"How many Sales Orders are there in ERPNext?"* or *"Show the top 5 customers by Sales Order value."*
- **Confirm it used MCP:** The CLI must show an **`erpnext` MCP tool call** (such as `get_count` or `aggregate`), **not** a shell command or `curl` to `/api/resource/...`. Running from an empty folder helps prevent the agent from reading local `.env`/code to call REST directly.

### Switching User in Antigravity
1. In Antigravity CLI, run `/mcp`, select `erpnext`, and choose **Sign Out**.
2. In your browser, log out of ERPNext and log in as the other ERPNext user.
3. In Antigravity CLI, run `/mcp`, select `erpnext`, and choose **Authenticate**.

### Revoking Access in ERPNext
Open **OAuth Bearer Token** in Desk and set the token's status to `Revoked` (or delete it). ERPNext refuses a revoked token immediately, and the MCP server drops it on the next call (cache max 30s).

### Live Verification Status
- **Confirmed live:** Antigravity CLI signed in with OAuth as Administrator, saw only the 6 read tools, and `get_count` on `Sales Order` returned the correct count.
- **Not yet tested:** Running the same live CLI OAuth flow as a **restricted, non-admin user**.

---

## 7. Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `401` on `/mcp` and `404` on `/.well-known/oauth-protected-resource/mcp` | `python -m mcp_erpnext.server` does not load `agent/.env` by itself, so OAuth was silently disabled | Start the server using `scripts/start_mcp.ps1` |
| OAuth worked in one terminal, failed after closing/reopening | Env vars were only set in that terminal session | Put settings in `agent/.env` and always launch via `scripts/start_mcp.ps1` |
| OAuth links go to `http://localhost` (missing `:8080`) | `frappe_docker` nginx overwrites `frappe.conf` with `Host $host` on start | Apply the `pwd.override.yml` + `nginx/frappe.conf.template` (`Host $http_host`) fix in Section 3 Step 2 |
| `redirect_uri is not allowed` during OAuth | `https://antigravity.google/oauth-callback` missing from OAuth Client or `site_config.json` | Add it to **both** the OAuth Client's Redirect URIs and `mcp_oauth_extra_redirect_uris` in `site_config.json` |
| CLI fails to start OAuth flow | `clientId` missing in `~/.gemini/config/mcp_config.json` | Add `"oauth": { "clientId": "<YOUR_OAUTH_CLIENT_ID>" }` to the `erpnext` entry |
| Connection refused on `8081` | Docs previously mixed `8080` and `8081` | Use `8080` everywhere (or update all URLs together if you changed `pwd.yml`) |
| CLI answered without calling MCP | CLI ran a shell/`curl` REST call against ERPNext instead of MCP | Run the CLI from an **empty folder** and verify it invokes an `erpnext` MCP tool |
| Widget returns `404` after recreating `frontend` | `sites/assets/ai_assistant` was wiped on `frontend` recreate | Run the `docker cp` restore commands printed by `scripts/check_setup.ps1` |

---

## 8. Architecture, Security, Settings, Tests, & Known Limitations

### Architecture & Project Structure

- **LangGraph pipeline (`agent/workflow/graph.py`):** Follow-up router -> Intent classifier -> Slot collector & validator -> Entity resolution & read RBAC -> Write RBAC gate -> Preconditions -> Yes/No confirmation gate -> Tool call -> Result verification -> Response formatting.
- **Shared tool layer (`mcp_erpnext/`):** Used directly by the chat agent (`TOOL_BACKEND=direct`, default) or via `InMemoryMCPClient` for reads (`TOOL_BACKEND=mcp`), and exposed to external CLI agents via `mcp_erpnext/server.py` (6 read tools only).
- **Tech stack:** Python 3.13+ (3.11+ runs tests), FastAPI, LangGraph, Pydantic v2, official `mcp` 2.x SDK, PyJWT, `cryptography` (Fernet), Groq (`openai/gpt-oss-120b` default) / xAI, React + TypeScript + Vite, SQLite (`chat_history.db`, `audit_log.db`).

```text
erpnext-ai-assistant/
├── agent/                  # FastAPI service (:8000), SQLite stores, LangGraph workflow, tool adapter
├── mcp_erpnext/            # Shared tool layer, MCP server (:8010), policy, write_registry, protected, oauth
├── skills/                 # 43 declarative skills (SKILL.md)
├── frontend/               # React + TypeScript + Vite Desk widget
├── ai_assistant/           # Frappe app (hooks, built Desk bundle, token API, oauth_guard.py)
├── scripts/                # start_mcp.ps1, check_setup.ps1, mcp_oauth_e2e.py
├── tests/ & agent/tests/   # Unit and integration test suites
└── docs/                   # Design, migration, write-access, and handover docs
```

### Security Model

Several independent layers protect every operation:

1. **Skill role check:** Each of the 43 skills declares `allowed_roles`.
2. **Write registry (`mcp_erpnext/write_registry.py`):** Single source of truth for allowed DocTypes, operations, roles, and fields. Undeclared fields are dropped.
3. **ERPNext permission preflight (`ERPNEXT_PERMISSION_PREFLIGHT`):** Asks ERPNext whether the signed-in user may perform the write before asking for confirmation; ERPNext still enforces permissions on the write itself.
4. **Yes/No confirmation:** Submit, cancel, conversions, master data, quantity/rate edits, and edits to submitted documents always ask first. Only the requesting user (`sub`) may confirm.
5. **Stale-document check (`ERPNEXT_SEND_MODIFIED`):** Sends `modified` on update, submit, and cancel so concurrent edits are refused.
6. **No automatic retries on writes:** Prevents duplicate creation on timeouts.
7. **Result verification & audit log:** Re-fetches the document after writes and records an audit row in `audit_log.db` with user and request id.
8. **Limits & kill switch:** `WRITE_BULK_MAX` (default `25`) caps bulk actions; `ERPNEXT_WRITES_DISABLED=true` stops all writes immediately.
9. **Protected ERPNext logic (`mcp_erpnext/protected.py`):** Refuses reads and writes on Server Script, Client Script, Custom Field, Property Setter, DocType, Workflow, Report, Print Format, Notification, Webhook, Role, permission records, System Settings, etc., and restricts server methods to `FIXED_ALLOWED_METHODS`. Both `agent` and `mcp_erpnext` refuse to start if `DOCTYPE_WHITELIST` or `WRITE_REGISTRY` names a protected doctype.
10. **OAuth guard (Frappe side, `ai_assistant/ai_assistant/oauth_guard.py`):** Requires PKCE (`S256`), allows only `authorization_code` and `refresh_token` grants, restricts redirects to loopback or `mcp_oauth_extra_redirect_uris`, rotates refresh tokens, keeps open client registration off (`mcp_oauth_allow_dcr`), makes `mcp.read` tokens read-only at ERPNext itself, and normalizes OAuth Client scopes/redirect URIs on save.
11. **Service user recommendation:** Run the agent's `ERPNEXT_API_KEY` as a dedicated low-privilege ERPNext user (never `System Manager` or `Script Manager`), disable Server Scripts and developer mode in production, and alert on script changes.

### All Settings (`agent/.env`)

| Variable | Purpose | Default |
|---|---|---|
| `TOOL_BACKEND` | `direct` calls ERPNext from the agent; `mcp` sends reads through the MCP server. Writes are always direct. | `direct` |
| `ERPNEXT_STRICT_IDENTITY` | Refuse requests without a signed-in user instead of falling back to the shared key. Keep `true` outside local dev. | off in code; `true` in `.env.example` |
| `ALLOW_DEV_MOCK_AUTH` | Local dev without ERPNext sessions. Never `true` in production. | `false` |
| `READONLY_TOKEN_TTL_MINUTES` | Lifetime of Desk-minted read-only tokens (set on the ERPNext side) | `15` |
| `DOCTYPE_WHITELIST` (or `ALLOWED_DOCTYPES`) | DocTypes generic tools may read. Protected doctypes are always refused and stop startup if listed. | 20 built-in DocTypes (`DEFAULT_WHITELIST` in `crud.py`) |
| `ERPNEXT_WRITES_DISABLED` | `true` stops every write | `false` |
| `WRITE_BULK_MAX` | Max documents one confirmed bulk action may touch | `25` |
| `ERPNEXT_SEND_MODIFIED` | Send `modified` so ERPNext refuses stale writes | `true` |
| `ERPNEXT_PERMISSION_PREFLIGHT` | Ask ERPNext whether the user may write before asking to confirm | `true` |
| `DEFAULT_COMPANY`, `DEFAULT_WAREHOUSE` | Needed in multi-company setups; resolved dynamically with one company | unset |
| `SQLITE_DB_PATH`, `SQLITE_AUDIT_DB_PATH` | Chat history and audit databases | `chat_history.db`, `audit_log.db` |
| `MCP_AUDIT_DB_PATH` | Separate audit database for MCP calls | same as `SQLITE_AUDIT_DB_PATH` |
| `TOOLS_API_ALLOWED_ROLES` | Roles allowed on `/api/tools/*` endpoints | `System Manager` |
| `CORS_ALLOWED_ORIGINS` | Browser origins allowed to call the agent | none (`http://localhost:8080` in `.env.example`) |
| `MCP_TRANSPORT`, `MCP_HOST`, `MCP_PORT` | MCP server transport and address (`start_mcp.ps1` passes `http`, `127.0.0.1`, `8010`) | `stdio`, `127.0.0.1`, `8000` |
| `MCP_READ_ONLY`, `MCP_USER_ID`, `MCP_USER_ROLES` | Default context for STDIO mode (dev only) | read-only, `anonymous`, none |
| `MCP_ALLOWED_HOSTS` | Extra `Host` headers accepted by MCP HTTP server | localhost only |
| `MCP_AUTH_MODE` | `oauth`, `legacy`, or `both` | `both` |
| `MCP_OAUTH_ALLOWED_CLIENT_IDS` | OAuth Client ID(s) created in Desk for MCP; OAuth stays off while empty | empty |
| `ERPNEXT_PUBLIC_BASE_URL` | Browser-facing ERPNext URL advertised as the authorization server | `ERPNEXT_BASE_URL` |
| `MCP_PUBLIC_BASE_URL` | MCP server's public URL in OAuth metadata | built from request |
| `MCP_TRUST_PROXY` | Honour `X-Forwarded-Proto` and `X-Forwarded-Host` behind a trusted proxy | `0` |
| `MCP_ALLOW_INSECURE_DEV` | Allow OAuth over plain `http` on loopback addresses only; keep `0` in production | `0` |
| `MCP_OAUTH_SCOPE` | Required OAuth scope | `mcp.read` |
| `MCP_OAUTH_CACHE_SECONDS` | Validated token cache TTL (max 30s, never past token expiry) | `30` |
| `MCP_OAUTH_RATE_LIMIT` | Failed token checks per client IP per minute before 429 | `20` |
| `MCP_SERVER_COMMAND`, `MCP_TIMEOUT` | Command and timeout (seconds) when `TOOL_BACKEND=mcp` | current Python, `30` |
| `GROQ_MODEL`, `GROQ_API_KEY` | LLM provider settings | `openai/gpt-oss-120b` |

`AGENT_AUTH_TOKEN` is a legacy static-token option. `GEMINI_API_KEY` is not used.

### Tests

Run both unit suites from the repository root with neutral env vars so a live ERPNext is never touched. On Windows PowerShell, `$env:NAME = ""` unsets the variable and lets `load_dotenv()` read your real `agent/.env`, so set `ERPNEXT_BASE_URL`, `ERPNEXT_API_KEY`, and `ERPNEXT_API_SECRET` to dummy non-empty values:

- **PowerShell:**
  ```powershell
  $env:PYTHONPATH = "agent;."; $env:ALLOW_DEV_MOCK_AUTH = "false"; $env:ERPNEXT_STRICT_IDENTITY = "false"; $env:TOOL_BACKEND = "direct"
  $env:DEFAULT_COMPANY = ""; $env:DEFAULT_WAREHOUSE = ""
  $env:ERPNEXT_BASE_URL = "http://127.0.0.1:9"; $env:ERPNEXT_API_KEY = "dummy"; $env:ERPNEXT_API_SECRET = "dummy"
  python -m pytest tests -q
  python -m pytest agent/tests -q
  ```
- **Bash:**
  ```bash
  export PYTHONPATH=agent:. ALLOW_DEV_MOCK_AUTH=false ERPNEXT_STRICT_IDENTITY=false TOOL_BACKEND=direct \
         DEFAULT_COMPANY= DEFAULT_WAREHOUSE= ERPNEXT_BASE_URL=http://127.0.0.1:9 ERPNEXT_API_KEY=dummy ERPNEXT_API_SECRET=dummy
  python -m pytest tests agent/tests -q
  ```
- **OAuth 2.1 E2E (against running ERPNext & MCP server):** `OAUTH_CLIENT_ID=<YOUR_CLIENT_ID> python scripts/mcp_oauth_e2e.py` (use a low-privilege user; live write checks in `docs/WRITE_ACCESS_PLAN.md` were run on throwaway records because submitted stock/accounts documents cannot be deleted afterwards).

### Known Limitations

1. **Container persistence (`frappe_docker`):** `ai_assistant` lives only in `frappe_docker-backend-1`'s container layer (recreating `backend` removes it), and the widget bundles live in `frappe_docker-frontend-1` (recreating `frontend` removes them). Permanent options (not applied here): (A) bind-mount `ai_assistant/` in `pwd.override.yml`, or (B) build a custom Docker image from `frappe/erpnext:v16.25.0`.
2. **Compound requests:** Capped at 4 steps (`MAX_CHAIN_STEPS` in `graph.py`).
3. **No delete via chat; external MCP clients are read-only.**
4. **OAuth on localhost vs public HTTPS:** Works on localhost with a pre-registered OAuth Client; public HTTPS (Claude Desktop / claude.ai) is designed in `docs/MCP_OAUTH_DESIGN.md` but not built.
5. **Desk-minted tokens vs OAuth tokens:** Desk-minted tokens fix roles at mint time and are not limited to reads at ERPNext itself; OAuth tokens re-read roles within 30 seconds. Set `MCP_AUTH_MODE=oauth` once moved to OAuth.
6. **Limited reference resolution:** `"that customer"` and the last created document resolve, but `"that sales order"` is not reliable across arbitrary later turns.
7. **Not verified live:** Orders that are partly delivered/received/billed, conversion by a restricted user, items needing batch/serial numbers, and OAuth CLI sign-in by a **restricted, non-admin user**.
8. **Audit logs:** Have no retention policy or tamper protection.

### Contributing & Documentation

- Pre-commit hooks (`.pre-commit-config.yaml`): `pre-commit install` (`ruff`, `ruff-format`, `eslint`, `prettier`, whitespace/AST/JSON/TOML/YAML checks). Keep new DocType names out of `graph.py`.
- **More Docs:** [`docs/MCP_EXTERNAL_CLIENTS.md`](docs/MCP_EXTERNAL_CLIENTS.md), [`docs/MCP_OAUTH_DESIGN.md`](docs/MCP_OAUTH_DESIGN.md), [`docs/WRITE_ACCESS_PLAN.md`](docs/WRITE_ACCESS_PLAN.md), [`docs/MCP_MIGRATION_PLAN.md`](docs/MCP_MIGRATION_PLAN.md), [`docs/MEMBER5_HANDOVER.md`](docs/MEMBER5_HANDOVER.md), [`docs/PART3_CREDENTIAL_DESIGN_MEMO.md`](docs/PART3_CREDENTIAL_DESIGN_MEMO.md).
- **License:** MIT ([`license.txt`](license.txt)).
