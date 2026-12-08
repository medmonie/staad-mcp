@echo off
rem Every exit gate (Phases 1-4, the 0.6.0 single-tool gate) and the original regression, in one run (about 25 minutes;
rem the 0.25 m tank alone takes about 12). Summary in run_all_log.txt; details in
rem phase1_log.txt ... phase4_log.txt, live_test_log.txt and benchmarks.md.
setlocal EnableDelayedExpansion
cd /d "%~dp0.."
set LOG=live_test\run_all_log.txt
echo started %date% %time% > "%LOG%"
powershell -NoProfile -Command "Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '*Staad MCP\server\.venv\*' } | ForEach-Object { 'stopping previous run, pid ' + $_.Id; Stop-Process -Id $_.Id -Force }" >> "%LOG%" 2>&1
echo --- offline tests --- >> "%LOG%"
"server\.venv\Scripts\python.exe" -m pytest -q tests >> "%LOG%" 2>&1
for %%P in (phase1 phase2 phase3 phase4 phase3b phase4b phase5 mcp_tool) do (
  echo --- %%P live test --- >> "%LOG%"
  "server\.venv\Scripts\python.exe" live_test\%%P_test.py > live_test\%%P_console.txt 2>&1
  echo %%P exit code !errorlevel! >> "%LOG%"
)
echo --- regression: original live test --- >> "%LOG%"
"server\.venv\Scripts\python.exe" live_test\live_test.py > live_test\live_test_console.txt 2>&1
echo regression exit code %errorlevel% >> "%LOG%"
echo FINISHED %date% %time% >> "%LOG%"
endlocal
