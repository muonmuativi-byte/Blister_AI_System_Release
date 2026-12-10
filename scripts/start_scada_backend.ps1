# Start the existing FastAPI server in the foreground. No service is auto-started.
param(
    [ValidateSet('Local', 'Tunnel')]
    [string]$Mode = 'Local',
    [string]$Origin,
    [switch]$ValidateOnly
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot 'venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Project Python executable not found in venv\Scripts\python.exe.'
}

if ($Mode -eq 'Local' -and -not $PSBoundParameters.ContainsKey('Origin')) {
    $Origin = 'http://127.0.0.1:8000'
}
if ([string]::IsNullOrWhiteSpace($Origin)) {
    throw 'Origin is required. Tunnel mode needs an HTTPS public origin.'
}

# Validate the literal input before Uri canonicalization can erase a bad path.
if ($Origin -notmatch '\Ahttps?://[^/?#]+/?\z' -or
    $Origin -match '[\s\\@?#]' -or
    $Origin -match '[\x00-\x1f\x7f]') {
    throw 'Invalid origin: use an absolute HTTP(S) origin without credentials, path, query or fragment.'
}
$parsedOrigin = $null
if (-not [System.Uri]::TryCreate($Origin, [System.UriKind]::Absolute, [ref]$parsedOrigin) -or
    $parsedOrigin.HostNameType -eq [System.UriHostNameType]::Unknown -or
    $parsedOrigin.UserInfo -or
    $parsedOrigin.AbsolutePath -ne '/' -or
    $parsedOrigin.Query -or
    $parsedOrigin.Fragment) {
    throw 'Invalid origin: use an absolute HTTP(S) origin without credentials, path, query or fragment.'
}
$configuredOrigin = $parsedOrigin.GetLeftPart([System.UriPartial]::Authority)
if ($Mode -eq 'Local') {
    if ($configuredOrigin -ne 'http://127.0.0.1:8000') {
        throw 'Local mode requires http://127.0.0.1:8000.'
    }
} elseif ($parsedOrigin.Scheme -ne 'https' -or
          $parsedOrigin.Host -in @('127.0.0.1', 'localhost', '::1')) {
    throw 'Tunnel mode requires an HTTPS public origin.'
}

Write-Host ('Mode: ' + $Mode)
Write-Host ('Configured BLISTER_WEB_ORIGIN: ' + $configuredOrigin)
Write-Host 'Backend listen: 127.0.0.1:8000'
Write-Host ('Dashboard URL: ' + $configuredOrigin + '/dashboard/')
if ($ValidateOnly) { return }

$previousOrigin = [Environment]::GetEnvironmentVariable('BLISTER_WEB_ORIGIN', 'Process')
try {
    [Environment]::SetEnvironmentVariable('BLISTER_WEB_ORIGIN', $configuredOrigin, 'Process')
    Push-Location -LiteralPath $projectRoot
    try {
        & $python -B -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips 127.0.0.1
    } finally {
        Pop-Location
    }
} finally {
    [Environment]::SetEnvironmentVariable('BLISTER_WEB_ORIGIN', $previousOrigin, 'Process')
}
