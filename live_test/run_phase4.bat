@echo off
rem Phase 4 exit gate: offline tests, then the live Phase 4 test.
setlocal
cd /d "%~dp0.."
set LOG=live_test\phase4_setup_log.txt
echo started %date% %time% > "%LOG%"
powershell -NoProfile -Command "Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '*Staad MCP\server\.venv\*' } | ForEach-Object { 'stopping previous run, pid ' + $_.Id; Stop-Process -Id $_.Id -Force }" >> "%LOG%" 2>&1
echo --- offline tests --- >> "%LOG%"
"server\.venv\Scripts\python.exe" -m pytest -q tests >> "%LOG%" 2>&1
echo --- phase 4 live test --- >> "%LOG%"
"server\.venv\Scripts\python.exe" live_test\phase4_test.py > live_test\phase4_console.txt 2>&1
echo phase 4 exit code %errorlevel% >> "%LOG%"
echo FINISHED %date% %time% >> "%LOG%"
endlocal
