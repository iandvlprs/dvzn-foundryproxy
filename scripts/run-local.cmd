@echo off
rem Run FoundryProxy without Docker on Windows, from cmd or a double-click.
rem Only calls scripts\run_local.py, which does the work; see there for the options:
rem   scripts\run-local            set up on first use, then start the proxy
rem   scripts\run-local --check    (or --doctor, --fetch-certs, --test, --setup)
rem Any Python 3 can start it; run_local.py then finds Python 3.12 for the proxy itself.
setlocal
where py >nul 2>nul
if %ERRORLEVEL%==0 (
  py -3 "%~dp0run_local.py" %*
  exit /b %ERRORLEVEL%
)
where python >nul 2>nul
if %ERRORLEVEL%==0 (
  python "%~dp0run_local.py" %*
  exit /b %ERRORLEVEL%
)
echo run-local: Python is not installed. Install Python 3.12 from https://www.python.org/downloads/ and try again. 1>&2
exit /b 2
