# Read-only health and configuration check for ERPNext, OAuth metadata, MCP server (8010), and Chat Agent (8000).
# Safe to run from any directory. Never prints secret values or modifies anything.

$ErrorActionPreference = "Continue"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $RepoRoot "agent\.env"

$erpBase = "http://localhost:8080"
$erpPublic = "http://localhost:8080"

if (Test-Path $EnvFile) {
    Get-Content $EnvFile | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#")) { return }
        $idx = $line.IndexOf("=")
        if ($idx -lt 1) { return }
        $key = $line.Substring(0, $idx).Trim()
        $val = $line.Substring($idx + 1).Trim()
        if ($val.Length -ge 2) {
            if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
                $val = $val.Substring(1, $val.Length - 2)
            }
        }
        if ($key -eq "ERPNEXT_BASE_URL" -and $val) { $erpBase = $val.TrimEnd("/") }
        if ($key -eq "ERPNEXT_PUBLIC_BASE_URL" -and $val) { $erpPublic = $val.TrimEnd("/") }
    }
    if ($erpPublic -eq "http://localhost:8080" -and $erpBase -ne "http://localhost:8080") {
        $erpPublic = $erpBase
    }
}

$allPassed = $true

function Report-Check {
    param([string]$Name, [bool]$Ok, [string]$Detail, [string]$Fix = "")
    if ($Ok) {
        Write-Host "[PASS] $Name - $Detail" -ForegroundColor Green
    } else {
        $script:allPassed = $false
        Write-Host "[FAIL] $Name - $Detail" -ForegroundColor Red
        if ($Fix) {
            Write-Host "       Fix: $Fix" -ForegroundColor Yellow
        }
    }
}

# 1. ERPNext reachable
try {
    $r = Invoke-WebRequest -Uri "$erpBase/api/method/ping" -UseBasicParsing -TimeoutSec 5
    Report-Check "ERPNext" ($r.StatusCode -eq 200) "$erpBase responded $($r.StatusCode)"
} catch {
    Report-Check "ERPNext" $false "Cannot reach $erpBase/api/method/ping" "Start your frappe_docker containers."
}

# 2. ERPNext OAuth URLs include expected host & port
try {
    $r = Invoke-WebRequest -Uri "$erpBase/.well-known/oauth-authorization-server" -UseBasicParsing -TimeoutSec 5
    $meta = $r.Content | ConvertFrom-Json
    $expected = ([System.Uri]$erpPublic)
    $expectedPrefix = "$($expected.Scheme)://$($expected.Authority)"
    $ok = ($meta.issuer -and $meta.issuer.StartsWith($expectedPrefix)) -and
          ($meta.authorization_endpoint -and $meta.authorization_endpoint.StartsWith($expectedPrefix)) -and
          ($meta.token_endpoint -and $meta.token_endpoint.StartsWith($expectedPrefix))
    Report-Check "ERPNext OAuth URLs" $ok "issuer=$($meta.issuer), auth=$($meta.authorization_endpoint)" `
        "Configure frappe_docker nginx with 'proxy_set_header Host `$http_host;' in pwd.override.yml and recreate frontend."
} catch {
    Report-Check "ERPNext OAuth URLs" $false "Could not fetch $erpBase/.well-known/oauth-authorization-server" `
        "Ensure ERPNext is running and reachable at $erpBase."
}

# 3. MCP /health
try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:8010/health" -UseBasicParsing -TimeoutSec 5
    $ok = ($r.StatusCode -eq 200) -and ($r.Content -match '"healthy"')
    Report-Check "MCP /health" $ok "$($r.StatusCode) $($r.Content)"
} catch {
    Report-Check "MCP /health" $false "MCP server not reachable on http://127.0.0.1:8010/health" `
        "Run: powershell -ExecutionPolicy Bypass -File `"$RepoRoot\scripts\start_mcp.ps1`""
}

# 4. MCP OAuth protected-resource metadata
try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:8010/.well-known/oauth-protected-resource/mcp" -UseBasicParsing -TimeoutSec 5
    Report-Check "MCP OAuth metadata" ($r.StatusCode -eq 200) "$($r.StatusCode) $($r.Content)"
} catch {
    Report-Check "MCP OAuth metadata" $false "OAuth metadata missing or disabled (expected 200 at /.well-known/oauth-protected-resource/mcp)" `
        "Set MCP_OAUTH_ALLOWED_CLIENT_IDS and MCP_ALLOW_INSECURE_DEV=1 in agent/.env and run: powershell -ExecutionPolicy Bypass -File `"$RepoRoot\scripts\start_mcp.ps1`""
}

# 5. Chat agent on port 8000
try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:8000/openapi.json" -UseBasicParsing -TimeoutSec 5
    Report-Check "Chat agent (8000)" ($r.StatusCode -eq 200) "FastAPI agent responded $($r.StatusCode) on port 8000"
} catch {
    Report-Check "Chat agent (8000)" $false "Chat agent not reachable on http://127.0.0.1:8000" `
        "From agent\, run: `$env:PYTHONPATH='..'; uvicorn main:app --host 127.0.0.1 --port 8000"
}

# 6. Desk widget bundles served by ERPNext frontend
$jsSrc = Join-Path $RepoRoot "ai_assistant\public\desk\assistant.bundle.js"
$cssSrc = Join-Path $RepoRoot "ai_assistant\public\desk\assistant.bundle.css"
$widgetFix = "docker exec -u 0 frappe_docker-frontend-1 mkdir -p /home/frappe/frappe-bench/sites/assets/ai_assistant/desk; docker cp `"$jsSrc`" frappe_docker-frontend-1:/home/frappe/frappe-bench/sites/assets/ai_assistant/desk/assistant.bundle.js; docker cp `"$cssSrc`" frappe_docker-frontend-1:/home/frappe/frappe-bench/sites/assets/ai_assistant/desk/assistant.bundle.css; docker exec -u 0 frappe_docker-frontend-1 chmod -R 755 /home/frappe/frappe-bench/sites/assets/ai_assistant; docker exec frappe_docker-backend-1 bench --site frontend clear-cache"
foreach ($bundle in @("assistant.bundle.js", "assistant.bundle.css")) {
    $url = "$erpBase/assets/ai_assistant/desk/$bundle"
    try {
        $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5
        Report-Check "Widget ($bundle)" ($r.StatusCode -eq 200) "$url responded $($r.StatusCode) ($($r.RawContentLength) bytes)"
    } catch {
        Report-Check "Widget ($bundle)" $false "$url not returning 200" $widgetFix
    }
}

if (-not $allPassed) {
    exit 1
}
