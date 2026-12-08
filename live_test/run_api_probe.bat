@echo off
rem Read-only: looks up every published OpenSTAAD function name on the running STAAD.Pro (nothing is called).
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\api_probe.py > live_test\api_probe_console.txt 2>&1
