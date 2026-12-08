@echo off
rem Phases 3 and 4 and the original regression (about 20 minutes; the 0.25 m tank alone takes about 12).
rem Summary in run_phase34_log.txt; details in phase3_log.txt, phase4_log.txt, live_test_log.txt, benchmarks.md.
setlocal EnableDelayedExpansion
cd /d "%~dp0.."
set LOG=live_test\run_phase34_log.txt
echo started %date% %time% > "%LOG%"
powershell -NoProfile -Command "Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '*Staad MCP\server\.venv\*' } | ForEach-Object { 'stopping previous run, pid ' + $_.Id; Stop-Process -Id $_.Id -Force }" >> "%LOG%" 2>&1
for %%P in (phase3 phase4) do (
  echo --- %%P live test --- >> "%LOG%"
  "server\.venv\Scripts\python.exe" live_test\%%P_test.py > live_test\%%P_console.txt 2>&1
  echo %%P exit code !errorlevel! >> "%LOG%"
)
echo --- regression: original live test --- >> "%LOG%"
"server\.venv\Scripts\python.exe" live_test\live_test.py > live_test\live_test_console.txt 2>&1
echo regression exit code !errorlevel! >> "%LOG%"
echo FINISHED %date% %time% >> "%LOG%"
endlocal
