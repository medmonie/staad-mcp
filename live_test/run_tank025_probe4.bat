@echo off
rem Phase 3 gate on the 0.25 m tank, then the Phase 4 API probe.
setlocal
cd /d "%~dp0.."
set LOG=live_test\tank025_probe4_setup_log.txt
echo started %date% %time% > "%LOG%"
powershell -NoProfile -Command "Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '*Staad MCP\.venv\*' } | ForEach-Object { 'stopping previous run, pid ' + $_.Id; Stop-Process -Id $_.Id -Force }" >> "%LOG%" 2>&1
echo --- phase 3 fine tank --- >> "%LOG%"
".venv\Scripts\python.exe" live_test\phase3_test.py --fine-tank-only > live_test\phase3_fine_console.txt 2>&1
echo fine tank exit code %errorlevel% >> "%LOG%"
echo --- phase 4 probe --- >> "%LOG%"
".venv\Scripts\python.exe" live_test\diag_phase4.py > live_test\diag_phase4_console.txt 2>&1
echo probe exit code %errorlevel% >> "%LOG%"
echo FINISHED %date% %time% >> "%LOG%"
endlocal
