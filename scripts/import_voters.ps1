# Turn the committee's NIM/password spreadsheet into one block to paste into the Render Shell.
# Run through import_voters.bat. Needs no database access: the server applies the block.
param([string]$File)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

Write-Host ""
Write-Host "GEA voter import: spreadsheet -> block for the Render Shell" -ForegroundColor Yellow
Write-Host ""

if (-not $File) { $File = Read-Host "Drag the spreadsheet (.xlsx) into this window and press Enter" }
$File = $File.Trim().Trim('"').Trim("'")
if (-not (Test-Path -LiteralPath $File -PathType Leaf)) { throw "File not found: $File" }

# Only reads the file and hashes passwords; the local database is never touched.
$env:DATABASE_URL = "sqlite:///:memory:"
try {
    $output = uv run python manage.py import_voter_passwords $File --make-bundle 2>&1 | ForEach-Object { "$_" }
    $code = $LASTEXITCODE
}
finally {
    Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
}
$output | Where-Object { $_ -notlike "PASTE_FILE=*" } | ForEach-Object { Write-Host $_ }
if ($code -ne 0) { throw "Stopped; nothing was written." }

$paste = ($output | Where-Object { $_ -like "PASTE_FILE=*" } | Select-Object -Last 1) -replace '^PASTE_FILE=', ''
Get-Content -LiteralPath $paste -Raw | Set-Clipboard

Write-Host ""
Write-Host "The block is now on your clipboard. Next:" -ForegroundColor Green
Write-Host "  1. Render dashboard > gea-voting > Shell (wait for the prompt)."
Write-Host "  2. Right-click > Paste (or Ctrl+Shift+V), then press Enter if it has not started."
Write-Host "  3. Wait for 'Saved credentials for ... voters'."
Write-Host ""
Write-Host "If the clipboard was lost, open this file, copy all of it and paste again:"
Write-Host "  $paste"
Write-Host "The block holds password hashes only. Delete it after use."
