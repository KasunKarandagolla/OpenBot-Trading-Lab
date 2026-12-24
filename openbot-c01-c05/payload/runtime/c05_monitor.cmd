@echo off
python "%~dp0c05_worker.py" %*
exit /b %ERRORLEVEL%
