# Einmalige Einrichtung des Cloudflare Workers (fragt das Token verdeckt ab, speichert es nur bei Cloudflare).
# Voraussetzung: fine-grained PAT nur fuer flugwetter-ednh-data mit "Actions: Read and write" (siehe README.md).
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
npx wrangler login
$sec = Read-Host "GitHub-Token (fine-grained PAT)" -AsSecureString
$tok = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
$tok | npx wrangler secret put GITHUB_TOKEN
Remove-Variable tok, sec
npx wrangler deploy
Write-Host "Fertig. Kontrolle: npx wrangler tail   bzw.   gh run list --workflow update.yml --limit 10"
