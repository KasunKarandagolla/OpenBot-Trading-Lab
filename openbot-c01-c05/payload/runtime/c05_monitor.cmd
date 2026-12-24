@echo off
setlocal
set "PYTHONUTF8=1"
where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python 3.10+ interpreter not found on PATH. Install via install_release.py to bind an exact interpreter path. 1>&2
  exit /b 9009
)
python "%~dp0c05_worker.py" %*
exit /b %ERRORLEVEL%
