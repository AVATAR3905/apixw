# Sets this PC up as the main fare collector.
#
#   .\scripts\setup_local_collection.ps1 -PrepareOnly   # install and test sources only
#   .\scripts\setup_local_collection.ps1                # also schedule hourly runs
#
# Scheduling needs DATABASE_URL (the Neon connection string) in a .env file in
# the project folder. That file is ignored by git.
# To undo: Unregister-ScheduledTask -TaskName 'APIx Local Collection'

param([switch]$PrepareOnly)

$ErrorActionPreference = 'Stop'
$taskName = 'APIx Local Collection'
$repo = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $repo '.venv-collector'
$python = Join-Path $venv 'Scripts\python.exe'
Set-Location $repo

function Invoke-Step([string]$Name, [scriptblock]$Command) {
    Write-Host "== $Name"
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "$Name failed (exit code $LASTEXITCODE)" }
}

if (-not $PrepareOnly) {
    $envFile = Join-Path $repo '.env'
    if (-not (Test-Path $envFile) -or
        -not (Select-String -Path $envFile -Pattern '^\s*DATABASE_URL\s*=\s*["'']?postgres' -Quiet)) {
        throw "Add DATABASE_URL=<your Neon connection string> to $envFile, then run this again."
    }
}

if (-not (Test-Path $python)) { Invoke-Step 'Create Python environment' { python -m venv $venv } }
Invoke-Step 'Install packages' { & $python -m pip install -q --disable-pip-version-check -r requirements-collector.txt }
Invoke-Step 'Install browser' { & $python -m playwright install chromium }
Invoke-Step 'Test sources' { & $python scripts\probe_sources.py }

if ($PrepareOnly) { Write-Host 'Ready. Nothing was scheduled.'; exit 0 }

$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument (
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f
    (Join-Path $PSScriptRoot 'run_local_collection.ps1'))
# Hourly, 20 minutes past, so it follows GitHub's run and fills what that missed.
# Runs with nothing left to collect in the current slot finish in about a minute.
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date -Hour 0 -Minute 20 -Second 0) `
    -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Description 'Collects real airfares for APIx' -Force | Out-Null
Write-Host "Scheduled '$taskName' hourly. Logs: $repo\logs"
