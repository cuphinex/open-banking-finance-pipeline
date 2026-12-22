# Daily sync for Windows Task Scheduler: appends the output to data\sync.log.
# cmd does the redirect so Python's UTF-8 output lands in the log unchanged
# (PowerShell 5's own >> would re-encode it as UTF-16).
Set-Location $PSScriptRoot
New-Item -ItemType Directory data -Force | Out-Null
$stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
cmd /c "echo ==== $stamp ==== >> data\sync.log & .venv\Scripts\python.exe eb_sync.py sync >> data\sync.log 2>&1"
exit $LASTEXITCODE
