# Load the committee's NIM/password spreadsheet into the live (Render) database.
# Run through import_voters.bat. Nothing is saved until you confirm after the dry run.
param([string]$File)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

Write-Host ""
Write-Host "GEA voter import: NIM + password spreadsheet -> live database" -ForegroundColor Yellow
Write-Host "Before this, in Render: gea-postgres > Networking > add your IP to Access Control."
Write-Host ""

if (-not $File) { $File = Read-Host "Drag the spreadsheet (.xlsx) into this window and press Enter" }
$File = $File.Trim().Trim('"').Trim("'")
if (-not (Test-Path -LiteralPath $File -PathType Leaf)) { throw "File not found: $File" }

$url = $env:GEA_LIVE_DATABASE_URL
if (-not $url) {
    $secure = Read-Host "Paste the External Database URL from Render (gea-postgres > Connect > External)" -AsSecureString
    $url = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
}
$url = $url.Trim()
if ($url -notmatch '^postgres(ql)?://') { throw "That does not look like a postgresql:// URL." }
$env:DATABASE_URL = $url

try {
    Write-Host "`nChecking the file (dry run, nothing is saved)..." -ForegroundColor Cyan
    uv run python manage.py import_voter_passwords $File --dry-run
    if ($LASTEXITCODE -ne 0) { throw "Dry run failed; nothing was saved." }

    $answer = Read-Host "`nSave these credentials to the LIVE database? Type YES to continue"
    if ($answer -cne "YES") { Write-Host "Cancelled. Nothing was saved."; return }

    uv run python manage.py import_voter_passwords $File
    if ($LASTEXITCODE -ne 0) { throw "Import failed; nothing was saved." }
    Write-Host "`nDone. Now remove your IP from gea-postgres Access Control in Render." -ForegroundColor Green
}
finally {
    Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
}
