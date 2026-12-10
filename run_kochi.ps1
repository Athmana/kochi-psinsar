# Stages the Kochi PS-InSAR inputs (SLCs, precise orbits, DEM) to D:\PSI_Kochi
# Keep this file in the same folder as stage_s1.py. Needs Python 3.9 or newer.
param(
    [string]$Root = "D:\PSI_Kochi",
    [string]$Start = "2019-12-02",
    [string]$End = "2020-05-30",
    [string]$Reference = "",   # e.g. 2020-02-12 (the original study); empty = automatic
    [string[]]$Exclude = @()   # e.g. -Exclude 2020-01-07 (use -Command, not -File, for several)
)
$ErrorActionPreference = "Stop"

function Check($step) { if ($LASTEXITCODE -ne 0) { throw "$step failed" } }
function Read-Secret($prompt) {
    $s = Read-Host $prompt -AsSecureString
    [System.Net.NetworkCredential]::new("", $s).Password
}

$drive = Split-Path $Root -Qualifier
if (-not (Test-Path "$drive\")) { throw "Drive $drive not found" }
New-Item -ItemType Directory -Force "$Root\staged", "$Root\tmp" | Out-Null

# One-time setup of a private Python environment on the same drive
$py = "$Root\venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    python -m venv "$Root\venv"; Check "Creating the Python environment"
}
& $py -m pip install --quiet requests boto3 shapely fsspec asf_search; Check "Installing packages"

$run = @(
    "$PSScriptRoot\stage_s1.py",
    "--bbox", "75.85", "9.80", "76.45", "10.20",
    "--start", $Start, "--end", $End,
    "--mission", "S1A",   # the original study used Sentinel-1A only
    "--dest", "$Root\staged",
    "--workdir", "$Root\tmp"
)
if ($Reference) { $run += "--reference", $Reference }
foreach ($d in $Exclude) { $run += "--exclude-date", $d }
if (Test-Path "$PSScriptRoot\date.txt") { $run += "--expect", "$PSScriptRoot\date.txt" }

# Search first (no login needed), so you can check the list before downloading
& $py @run --dry-run; Check "Search"

$free = [math]::Round((Get-PSDrive $drive.TrimEnd(":")).Free / 1GB)
Write-Host "`nFree space on ${drive} $free GB (allow about 130 GB for a first run)"
if ((Read-Host "Download these scenes? (y/n)") -ne "y") { return }

if (-not $env:CDSE_USER) { $env:CDSE_USER = Read-Host "Copernicus Data Space email" }
if (-not $env:CDSE_PASSWORD) { $env:CDSE_PASSWORD = Read-Secret "Copernicus password" }
if (-not $env:EARTHDATA_USER) {
    $env:EARTHDATA_USER = Read-Host "Earthdata username for ASF fallback (Enter to skip)"
}
if ($env:EARTHDATA_USER -and -not $env:EARTHDATA_PASSWORD) {
    $env:EARTHDATA_PASSWORD = Read-Secret "Earthdata password"
}

& $py @run; Check "Staging"
Write-Host "Done. Files and manifest are in $Root\staged"
