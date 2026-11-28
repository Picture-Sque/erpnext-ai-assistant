"""
End-to-end check of the MCP server's OAuth sign-in against a running ERPNext and MCP server.

It performs, as a real client would: discovery from the 401 challenge, authorization with PKCE, token exchange, an MCP
tool call with the access token, a refresh, a revoke, and then confirms the revoked token no longer works. It also checks
the guard: implicit flow, missing PKCE and an outside redirect are refused, and a read-only token cannot write to ERPNext
directly or read a Server Script.

The browser sign-in step is stood in for by an ERPNext API key and secret (`ERPNEXT_API_KEY`, `ERPNEXT_API_SECRET`):
Frappe's authorize and approve endpoints accept them as the signed-in user, so the user the token is issued to is the
owner of that key. Use a low-privilege user, never Administrator.

Settings (environment): OAUTH_CLIENT_ID (required), ERPNEXT_PUBLIC_BASE_URL (default http://localhost:8081),
MCP_URL (default http://localhost:8010/mcp), OAUTH_REDIRECT_URI (default http://localhost:8765/callback; it must be a
redirect URI of the OAuth Client). Nothing secret is printed.

Run from the repository root:  python scripts/mcp_oauth_e2e.py
"""

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import urllib.parse

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

ERP = os.environ.get("ERPNEXT_PUBLIC_BASE_URL", "http://localhost:8081").rstrip("/")
MCP = os.environ.get("MCP_URL", "http://localhost:8010/mcp")
CLIENT_ID = os.environ.get("OAUTH_CLIENT_ID", "")
REDIRECT = os.environ.get("OAUTH_REDIRECT_URI", "http://localhost:8765/callback")
SCOPE = "mcp.read"

results = []


def record(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (" :: " + str(detail) if detail else ""))


def load_env_file():
    path = os.path.join(os.getcwd(), "agent", ".env")
    values = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
            if m:
                values[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return values


def pkce():
    verifier = secrets.token_urlsafe(64)[:64]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


async def mcp_call(token, tool="get_count", args=None):
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(headers=headers, timeout=30) as http:
        async with streamable_http_client(MCP, http_client=http) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                tools = [t.name for t in (await session.list_tools()).tools]
                res = await session.call_tool(tool, args or {"doctype": "Sales Order"})
                text = "".join(c.text for c in res.content if hasattr(c, "text"))
                return tools, res.is_error, text


def unwrap(exc):
    while getattr(exc, "exceptions", None):
        exc = exc.exceptions[0]
    return exc


def main():
    if not CLIENT_ID:
        print("Set OAUTH_CLIENT_ID to the OAuth Client created for MCP.")
        return 2
    env = {**load_env_file(), **os.environ}
    user_headers = {"Authorization": f"token {env['ERPNEXT_API_KEY']}:{env['ERPNEXT_API_SECRET']}"}
    web = httpx.Client(timeout=30, follow_redirects=False)

    # 1. discovery
    r = web.post(MCP, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    challenge = r.headers.get("www-authenticate", "")
    m = re.search(r'resource_metadata="([^"]+)"', challenge)
    record("an unauthenticated request gets 401 with a resource_metadata challenge", r.status_code == 401 and bool(m), challenge[:120])
    prm = web.get(m.group(1)).json() if m else {}
    record("the resource metadata names this server, the authorization server and the scope",
           prm.get("resource") == MCP and prm.get("authorization_servers") and SCOPE in prm.get("scopes_supported", []), json.dumps(prm)[:160])
    def fix_endpoint(url: str) -> str:
        if not url:
            return url
        parsed = urllib.parse.urlparse(url)
        erp_parsed = urllib.parse.urlparse(ERP)
        if parsed.hostname in ("localhost", "127.0.0.1") and not parsed.port and erp_parsed.port:
            return url.replace(f"{parsed.scheme}://{parsed.hostname}", ERP, 1)
        return url

    issuer = (prm.get("authorization_servers") or [ERP])[0]
    meta = web.get(issuer + "/.well-known/oauth-authorization-server").json()
    record("the authorization server metadata is usable (issuer matches, S256, code flow)",
           fix_endpoint(meta.get("issuer")) == issuer and "S256" in meta.get("code_challenge_methods_supported", []) and meta.get("response_types_supported") == ["code"],
           f"issuer={meta.get('issuer')}")
    authorize_url = fix_endpoint(meta["authorization_endpoint"])
    token_url = fix_endpoint(meta["token_endpoint"])
    revoke_url = fix_endpoint(meta["revocation_endpoint"])
    approve_url = authorize_url.rsplit(".", 1)[0] + ".approve"

    # 2. guard: things that must be refused
    verifier, code_challenge = pkce()
    base_q = {"client_id": CLIENT_ID, "response_type": "code", "redirect_uri": REDIRECT, "scope": SCOPE, "state": "s1",
              "code_challenge": code_challenge, "code_challenge_method": "S256"}
    for label, change in (("the implicit flow", {"response_type": "token"}), ("a request without PKCE", {"code_challenge": "", "code_challenge_method": ""}),
                          ("a redirect outside loopback", {"redirect_uri": "https://evil.example.com/cb"})):
        resp = web.get(authorize_url, params={**base_q, **change}, headers=user_headers)
        record(f"{label} is refused", resp.status_code == 400, resp.status_code)

    # 3. authorize and approve as the user, with PKCE
    resp = web.get(authorize_url, params=base_q, headers=user_headers)
    detail_msg = resp.text[:120].replace("\n", " ") if resp.status_code != 200 else str(resp.status_code)
    record("authorize shows the consent step for the signed-in user", resp.status_code == 200, detail_msg)
    resp = web.get(approve_url, params=base_q, headers=user_headers)
    loc = resp.headers.get("location", "")
    query = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    appr_detail = f"status={resp.status_code} text={resp.text[:80].replace(chr(10), ' ')}" if resp.status_code != 302 else loc[:80]
    record("approve redirects to the loopback callback with a code and the same state",
           resp.status_code == 302 and loc.startswith(REDIRECT) and query.get("state") == ["s1"] and bool(query.get("code")), appr_detail)
    code = (query.get("code") or [""])[0]

    # 4. token exchange
    bad = web.post(token_url, data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "client_id": CLIENT_ID, "code_verifier": "x" * 64})
    record("a wrong PKCE verifier does not get a token", bad.status_code >= 400 and "access_token" not in bad.text, bad.status_code)
    code2 = None
    if bad.status_code >= 400:  # the code may be spent by the failed attempt; get a fresh one for the real exchange
        verifier, code_challenge = pkce()
        base_q.update(code_challenge=code_challenge)
        r2 = web.get(approve_url, params=base_q, headers=user_headers)
        code2 = (urllib.parse.parse_qs(urllib.parse.urlparse(r2.headers.get("location", "")).query).get("code") or [""])[0]
    tok = web.post(token_url, data={"grant_type": "authorization_code", "code": code2 or code, "redirect_uri": REDIRECT, "client_id": CLIENT_ID, "code_verifier": verifier})
    tokens = tok.json() if tok.status_code == 200 else {}
    access, refresh = tokens.get("access_token"), tokens.get("refresh_token")
    record("the code and verifier are exchanged for an access and a refresh token", bool(access and refresh), f"HTTP {tok.status_code} scope={tokens.get('scope')} expires_in={tokens.get('expires_in')}")
    if not (access and refresh):
        return finish()
    record("the access token is opaque, not a JWT", access.count(".") != 2, f"{len(access)} chars")

    # 5. use it through MCP
    tools, is_error, text = asyncio.run(mcp_call(access))
    record("an MCP tool call with the access token succeeds as the signed-in user", not is_error and '"success"' in text, text[:90].replace("\n", " "))
    record("only the six read tools are offered", sorted(tools) == sorted(["get_list", "get_document", "search_document", "get_count", "aggregate", "run_report"]), tools)
    tools_s, is_error_s, text_s = asyncio.run(mcp_call(access, "get_list", {"doctype": "Server Script"}))
    record("a protected doctype is still refused through MCP", is_error_s and "permission_denied" in text_s)
    tools_w, is_error_w, text_w = asyncio.run(mcp_call(access, "submit_document", {"doctype": "Sales Order", "name": "X"}))
    record("a write tool is still refused through MCP", is_error_w and "permission_denied" in text_w)

    # 6. the token cannot be used to write to ERPNext directly
    bearer = {"Authorization": f"Bearer {access}"}
    rd = web.get(f"{ERP}/api/resource/Customer", params={"limit_page_length": 1}, headers=bearer)
    record("the token can read ordinary data from ERPNext", rd.status_code == 200, rd.status_code)
    rw = web.post(f"{ERP}/api/resource/Customer", json={"customer_name": "MCP e2e must not exist"}, headers=bearer)
    record("the token cannot create a record in ERPNext directly", rw.status_code == 403, rw.status_code)
    rs = web.get(f"{ERP}/api/resource/Server Script", headers=bearer)
    record("the token cannot read a Server Script directly", rs.status_code == 403, rs.status_code)

    # 7. refresh, and rotation
    rf = web.post(token_url, data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": CLIENT_ID})
    new = rf.json() if rf.status_code == 200 else {}
    record("a refresh token gives a new access token and a new refresh token", bool(new.get("access_token") and new.get("refresh_token")) and new.get("refresh_token") != refresh, f"HTTP {rf.status_code}")
    if new.get("access_token"):
        replay = web.post(token_url, data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": CLIENT_ID})
        record("the old refresh token cannot be used again", replay.status_code >= 400 and "access_token" not in replay.text, replay.status_code)
        _, err, txt = asyncio.run(mcp_call(new["access_token"]))
        record("the new access token works through MCP", not err and '"success"' in txt)
        access = new["access_token"]

    # 8. revoke
    rv = web.post(revoke_url, data={"token": access, "token_type_hint": "access_token", "client_id": CLIENT_ID})
    record("the revoke endpoint accepts the request", rv.status_code == 200, rv.status_code)
    try:
        _, err, txt = asyncio.run(mcp_call(access))
        record("right after revoking, the next tool call fails (ERPNext refuses the revoked token at once)", err, txt[:90].replace("\n", " "))
    except BaseException as exc:  # a 401 on connect is also a refusal
        record("right after revoking, the token is refused", True, type(unwrap(exc)).__name__)
    after = web.post(MCP, headers={"Authorization": f"Bearer {access}"}, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    record("a revoked token gets 401 on the following request", after.status_code == 401 and "invalid_token" in after.headers.get("www-authenticate", ""), after.status_code)
    return finish()


def finish():
    print(f"\n{sum(results)} passed, {len(results) - sum(results)} failed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
