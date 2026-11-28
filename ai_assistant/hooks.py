app_name = "ai_assistant"
app_title = "Ai Assistant"
app_publisher = "Lorem Internship Team"
app_description = "AI Assistant for ERPNext"
app_email = "krishnadasps2004@gmail.com"
app_license = "mit"

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
app_include_css = [
	"/assets/ai_assistant/desk/assistant.bundle.css"
]
app_include_js = [
	"/assets/ai_assistant/desk/assistant.bundle.js"
]

# Explicit Desk includes for maximum compatibility across Frappe v14/v15/v16
desk_include_css = [
	"/assets/ai_assistant/desk/assistant.bundle.css"
]
desk_include_js = [
	"/assets/ai_assistant/desk/assistant.bundle.js"
]

# OAuth guard for the MCP server's sign-in (see docs/MCP_OAUTH_DESIGN.md)
# -------------------------------------------------------------------------
# Runs before every request: only the authorization code flow with PKCE and loopback redirects, and read-only tokens
# (scope mcp.read) may only read. Frappe and ERPNext are not modified.
before_request = ["ai_assistant.ai_assistant.oauth_guard.before_request"]

# One use per refresh token: issuing a token from a refresh grant revokes the record that held the old refresh token.
doc_events = {
	"OAuth Client": {
		"validate": "ai_assistant.ai_assistant.oauth_guard.normalize_oauth_client",
	},
	"OAuth Bearer Token": {
		"after_insert": "ai_assistant.ai_assistant.oauth_guard.revoke_previous_refresh_token",
	}
}
