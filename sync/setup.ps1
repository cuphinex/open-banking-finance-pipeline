# One-time Windows setup: virtualenv, dependencies and a .env from the template.
Set-Location $PSScriptRoot
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item ..\.env.example .env; Write-Host "Created .env - fill in EB_APP_ID / EB_KEY_PATH / EB_REDIRECT_URL" }
Write-Host "Next: .\.venv\Scripts\python eb_sync.py banks --country PT --search <bank>"
