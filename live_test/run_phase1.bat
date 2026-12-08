@echo off
rem Phase 1 exit gate + regression. Logs: phase1_setup_log.txt, phase1_log.txt,
rem benchmarks.md, live_test_log.txt
setlocal
cd /d "%~dp0.."
set LOG=live_test\phase1_setup_log.txt
echo started %date% %time% > "%LOG%"
powershell -NoProfile -Command "Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '*Staad MCP\.venv\*' } | ForEach-Object { 'stopping previous run, pid ' + $_.Id; Stop-Process -Id $_.Id -Force }" >> "%LOG%" 2>&1
echo --- offline tests --- >> "%LOG%"
".venv\Scripts\python.exe" -m pytest -q tests >> "%LOG%" 2>&1
echo --- phase 1 live test --- >> "%LOG%"
".venv\Scripts\python.exe" live_test\phase1_test.py > live_test\phase1_console.txt 2>&1
echo phase 1 exit code %errorlevel% >> "%LOG%"
echo --- regression: original live test --- >> "%LOG%"
".venv\Scripts\python.exe" live_test\live_test.py > live_test\live_test_console.txt 2>&1
echo regression exit code %errorlevel% >> "%LOG%"
echo FINISHED %date% %time% >> "%LOG%"
endlocal
