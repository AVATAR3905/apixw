# One collection run on this PC. Started hourly by the "APIx Local Collection"
# scheduled task (see setup_local_collection.ps1), and safe to start by hand:
# pairs already collected in the current 6-hour slot are skipped.

$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv-collector\Scripts\python.exe'
$logDir = Join-Path $repo 'logs'
$log = Join-Path $logDir ("local_collection_{0:yyyy-MM-dd}.log" -f (Get-Date))

New-Item -ItemType Directory -Force $logDir | Out-Null
Get-ChildItem $logDir -Filter 'local_collection_*.log' |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -Confirm:$false

Set-Location $repo
$env:SCRAPE_MODE = 'live'
$env:PYTHONIOENCODING = 'utf-8'
Add-Content $log "`n==== $(Get-Date -Format o) ====" -Encoding utf8
# cmd does the redirect: Windows PowerShell 5.1 turns a program's stderr into errors.
cmd /c "`"$python`" -u scripts\collect_full_real_coverage.py >> `"$log`" 2>&1"
$code = $LASTEXITCODE
Add-Content $log "==== exit code $code ====" -Encoding utf8
exit $code
