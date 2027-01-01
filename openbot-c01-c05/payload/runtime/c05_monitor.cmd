@echo off
setlocal
set "PYTHONUTF8=1"
REM Single-instance lock is enforced inside c05_worker.py (`run` command):
REM   exit code 0  = clean shutdown
REM   exit code 10 = another worker instance already holds the lock (do NOT restart-loop)
REM For unattended operation, prefer per-user Windows Scheduled Task supervision via register_c05_windows_task.ps1 (survives OpenBot turn exits/reloads).
REM Tiered Binance WebSocket streaming is ON by default whenever --enable-public-network is passed (pass --disable-ws to opt out).
REM Restart backoff on unexpected non-zero exit should skip exit code 10.
where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python 3.10+ interpreter not found on PATH. Install via install_release.py to bind an exact interpreter path. 1>&2
  exit /b 9009
)
python "%~dp0c05_worker.py" %*
exit /b %ERRORLEVEL%
