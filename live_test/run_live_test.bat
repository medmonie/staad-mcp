@echo off
rem The original end-to-end test against STAAD.Pro (needs server\.venv: run setup_server.bat once).
setlocal
cd /d "%~dp0.."
set LOG=live_test\setup_log.txt
echo started %date% %time% > "%LOG%"
if not exist "server\.venv\Scripts\python.exe" (echo server\.venv missing: run setup_server.bat first >> "%LOG%" & goto done)
powershell -NoProfile -Command "Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '*Staad MCP\server\.venv\*' } | ForEach-Object { 'stopping previous run, pid ' + $_.Id; Stop-Process -Id $_.Id -Force }" >> "%LOG%" 2>&1
echo --- offline tests --- >> "%LOG%"
"server\.venv\Scripts\python.exe" -m pytest -q tests >> "%LOG%" 2>&1
echo --- live test --- >> "%LOG%"
"server\.venv\Scripts\python.exe" live_test\live_test.py > live_test\live_test_console.txt 2>&1
echo live test exit code %errorlevel% >> "%LOG%"
:done
echo FINISHED %date% %time% >> "%LOG%"
endlocal
