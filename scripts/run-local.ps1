# Run FoundryProxy without Docker on Windows, from PowerShell.
# Only calls scripts\run_local.py, which does the work; see there for the options:
#   scripts\run-local.ps1            set up on first use, then start the proxy
#   scripts\run-local.ps1 --check    (or --doctor, --fetch-certs, --test, --setup)
# Any Python 3 can start it; run_local.py then finds Python 3.12 for the proxy itself.
# If PowerShell refuses to run scripts, use scripts\run-local.cmd, or run once:
#   Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
$script = Join-Path $PSScriptRoot "run_local.py"
if (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 $script @args
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    & python $script @args
} else {
    Write-Error "Python is not installed. Install Python 3.12 from https://www.python.org/downloads/ and try again."
    exit 2
}
exit $LASTEXITCODE
