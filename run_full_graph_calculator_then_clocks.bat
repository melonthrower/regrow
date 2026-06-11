@echo off
setlocal

cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0run_full_graph_calculator_then_clocks.ps1"

exit /b %ERRORLEVEL%
