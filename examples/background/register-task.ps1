# Run FoundryProxy in the background on Windows, without Docker.
# Registers a Task Scheduler task that starts the proxy when you log in. No admin needed.
#
# 1. Run it once by hand first, so .venv is set up:   scripts\run-local --check
# 2. From this projects folder, in PowerShell:
#        powershell -ExecutionPolicy Bypass -File examples\background\register-task.ps1
# 3. Start it now:  Start-ScheduledTask -TaskName FoundryProxy
#    Stop it:       Stop-ScheduledTask -TaskName FoundryProxy
#    Remove it:     Unregister-ScheduledTask -TaskName FoundryProxy -Confirm:$false
#    Logs:          foundryproxy.log in the project folder
#
# az login: the task runs as you, with your own %USERPROFILE%\.azure.
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { Write-Error "Run scripts\run-local --check first, to set up .venv."; exit 2 }
$log = Join-Path $root "foundryproxy.log"
$envFile = Join-Path $root ".env"
$cmd = "/c `"`"$python`" -m foundryproxy --env-file `"$envFile`" >> `"$log`" 2>&1`""
$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $cmd -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "FoundryProxy" -Action $action -Trigger $trigger -Settings $settings -Description "FoundryProxy (Anthropic/OpenAI API proxy for Azure AI Foundry)" -Force | Out-Null
Write-Host "Registered the FoundryProxy task. Start it now with: Start-ScheduledTask -TaskName FoundryProxy"
