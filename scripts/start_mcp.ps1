# Start the ERPNext MCP server over HTTP on 127.0.0.1:8010.
# Safe to run from any working directory. Never prints secret values or kills processes.

param(
    [string]$EnvFile = ""
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($EnvFile)) {
    $EnvFile = Join-Path $RepoRoot "agent\.env"
}

if (-not (Test-Path $EnvFile)) {
    Write-Error "Missing $EnvFile. Copy agent\.env.example to agent\.env and fill in your settings."
    exit 1
}

# Load env file (handles blank lines, # comments, and single/double quotes) without printing values.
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
    [System.Environment]::SetEnvironmentVariable($key, $val, "Process")
}

# Validate required variables without printing their values.
$required = @("ERPNEXT_BASE_URL", "JWT_SECRET", "CREDENTIAL_ENC_KEY")
$missing = @()
foreach ($var in $required) {
    $v = [System.Environment]::GetEnvironmentVariable($var, "Process")
    if ([string]::IsNullOrWhiteSpace($v)) {
        $missing += $var
    }
}
if ($missing.Count -gt 0) {
    Write-Error ("Missing required variable(s) in env file: " + ($missing -join ", "))
    exit 1
}

$authMode = [System.Environment]::GetEnvironmentVariable("MCP_AUTH_MODE", "Process")
if ([string]::IsNullOrWhiteSpace($authMode)) { $authMode = "both" }

if ($authMode.ToLower() -ne "legacy") {
    $clientIds = [System.Environment]::GetEnvironmentVariable("MCP_OAUTH_ALLOWED_CLIENT_IDS", "Process")
    $isPlaceholder = $false
    if (-not [string]::IsNullOrWhiteSpace($clientIds)) {
        $trimmedIds = $clientIds.Trim()
        if ($trimmedIds -match "^(your_|<|changeme|placeholder|example)" -or $trimmedIds -match "your_oauth_client_id") {
            $isPlaceholder = $true
        }
    }
    if ([string]::IsNullOrWhiteSpace($clientIds) -or $isPlaceholder) {
        Write-Error "MCP_OAUTH_ALLOWED_CLIENT_IDS is empty or still a placeholder. Set it to your Client ID from ERPNext Desk -> OAuth Client list (or set MCP_AUTH_MODE=legacy)."
        exit 1
    }
}

$erpBase = ([System.Environment]::GetEnvironmentVariable("ERPNEXT_BASE_URL", "Process")).TrimEnd("/")
$erpPublic = [System.Environment]::GetEnvironmentVariable("ERPNEXT_PUBLIC_BASE_URL", "Process")
if ([string]::IsNullOrWhiteSpace($erpPublic)) {
    $erpPublic = $erpBase
} else {
    $erpPublic = $erpPublic.TrimEnd("/")
}

if ($authMode.ToLower() -ne "legacy") {
    $pubUri = [System.Uri]$erpPublic
    $isLocalHttp = ($pubUri.Scheme -eq "http") -and ($pubUri.Host -in @("localhost", "127.0.0.1", "::1"))
    $insecureDev = [System.Environment]::GetEnvironmentVariable("MCP_ALLOW_INSECURE_DEV", "Process")
    if ($isLocalHttp -and $insecureDev -ne "1") {
        Write-Error "ERPNEXT_PUBLIC_BASE_URL is plain http on $($pubUri.Host), so MCP_ALLOW_INSECURE_DEV=1 is required in agent/.env for local OAuth."
        exit 1
    }
}

# Check ERPNext reachability.
try {
    $ping = Invoke-WebRequest -Uri "$erpBase/api/method/ping" -UseBasicParsing -TimeoutSec 5
    if ($ping.StatusCode -ne 200) {
        Write-Error "ERPNext returned HTTP $($ping.StatusCode) at $erpBase/api/method/ping. Start ERPNext first."
        exit 1
    }
} catch {
    Write-Error "Cannot reach ERPNext at $erpBase/api/method/ping. Start your Docker containers first."
    exit 1
}

# Check ERPNext OAuth authorization-server metadata URLs match ERPNEXT_PUBLIC_BASE_URL (port check).
if ($authMode.ToLower() -ne "legacy") {
    try {
        $metaResp = Invoke-WebRequest -Uri "$erpBase/.well-known/oauth-authorization-server" -UseBasicParsing -TimeoutSec 5
        $meta = $metaResp.Content | ConvertFrom-Json
        $expectedUri = [System.Uri]$erpPublic
        $expectedPrefix = "$($expectedUri.Scheme)://$($expectedUri.Authority)"
        $urlsToCheck = @($meta.issuer, $meta.authorization_endpoint, $meta.token_endpoint) | Where-Object { $_ }
        $mismatch = $urlsToCheck | Where-Object { -not $_.StartsWith($expectedPrefix) }
        if ($mismatch.Count -gt 0) {
            Write-Host "WARNING: ERPNext OAuth metadata URLs do not match $expectedPrefix (found: $($mismatch -join ', '))." -ForegroundColor Yellow
            Write-Host "Fix: ensure frappe_docker nginx uses 'proxy_set_header Host `$http_host;' (via pwd.override.yml + nginx/frappe.conf.template) so the port is not dropped." -ForegroundColor Yellow
            exit 1
        }
    } catch {
        Write-Error "Failed to read $erpBase/.well-known/oauth-authorization-server. Verify ERPNext is running."
        exit 1
    }
}

# Check port 8010 is free (never kill an existing process automatically).
$inUse = $false
try {
    $tcp = New-Object System.Net.Sockets.TcpClient
    $iar = $tcp.BeginConnect("127.0.0.1", 8010, $null, $null)
    if ($iar.AsyncWaitHandle.WaitOne(300, $false) -and $tcp.Connected) {
        $inUse = $true
    }
    $tcp.Close()
} catch {
    $inUse = $false
}

if ($inUse) {
    Write-Error "Port 8010 is already in use on 127.0.0.1. Stop the existing process manually before starting a new MCP server."
    exit 1
}

$env:PYTHONPATH = $RepoRoot
Write-Host "Starting ERPNext MCP server on http://127.0.0.1:8010/mcp (ERPNext: $erpPublic, auth mode: $authMode)..." -ForegroundColor Cyan
Set-Location $RepoRoot
python -m mcp_erpnext.server --transport http --host 127.0.0.1 --port 8010
