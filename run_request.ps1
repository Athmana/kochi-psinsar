# Stages SLCs, precise orbits and DEM for any run request (AOI, dates, optional track).
# Keep this file next to stage_s1.py. Needs Python 3.9 or newer.
#   .\run_request.ps1 -Request .\run_request.json
#   .\run_request.ps1 -Request .\run_request.json -Track 5 -MaxScenes 3
param(
    [Parameter(Mandatory)][string]$Request,
    [string]$Root = "D:\PSI_Kochi",   # holds the Python venv; data goes where the request's dest says
    [int]$Track = 0,                  # optional override of the request
    [int]$MaxScenes = 0,              # optional override: sample run
    [string]$Source = "auto"          # auto | cdse | asf
)
$ErrorActionPreference = "Stop"
function Check($step) { if ($LASTEXITCODE -ne 0) { throw "$step failed" } }
function Read-Secret($prompt) {
    $s = Read-Host $prompt -AsSecureString
    [System.Net.NetworkCredential]::new("", $s).Password
}

$Request = (Resolve-Path $Request).Path
$drive = Split-Path $Root -Qualifier
if (-not (Test-Path "$drive\")) { throw "Drive $drive not found" }
New-Item -ItemType Directory -Force "$Root" | Out-Null

$py = "$Root\venv\Scripts\python.exe"
if (-not (Test-Path $py)) { python -m venv "$Root\venv"; Check "Creating the Python environment" }
& $py -m pip install --quiet requests boto3 shapely fsspec asf_search; Check "Installing packages"

# Create the folders named in the request
$req = Get-Content $Request -Raw | ConvertFrom-Json
foreach ($p in @($req.dest, $req.workdir)) {
    if ($p -and $p -notmatch '^\w+://') { New-Item -ItemType Directory -Force $p | Out-Null }
}

$run = @("$PSScriptRoot\stage_s1.py", "--request", $Request, "--source", $Source)
if ($Track -gt 0)     { $run += "--track", $Track }
if ($MaxScenes -gt 0) { $run += "--max-scenes", $MaxScenes }

# Search first (no login needed) so you can check the list before downloading
& $py @run --dry-run; Check "Search"
if ((Read-Host "Download these scenes? (y/n)") -ne "y") { return }

if ($Source -eq "cdse") {
    Write-Host "NOTE: -Source cdse means Copernicus only. ASF is NOT used as a fallback." -ForegroundColor Yellow
}
if ($Source -ne "asf") {
    if (-not $env:CDSE_USER)     { $env:CDSE_USER = Read-Host "Copernicus Data Space email" }
    if (-not $env:CDSE_PASSWORD) { $env:CDSE_PASSWORD = Read-Secret "Copernicus password" }
}
if ($Source -ne "cdse") {
    # Copernicus is tried first; ASF takes over for a scene after 60 failed Copernicus tries.
    if (-not $env:EARTHDATA_USER) {
        $env:EARTHDATA_USER = Read-Host "Earthdata (ASF fallback) username - press Enter to skip"
    }
    if ($env:EARTHDATA_USER -and -not $env:EARTHDATA_PASSWORD) {
        $env:EARTHDATA_PASSWORD = Read-Secret "Earthdata password"
    }
}

& $py @run; Check "Staging"
Write-Host "Done. Files and manifest are in $($req.dest)"
