@echo off
rem Roadmap PHASE5 exit gate against the running STAAD.Pro (builds its own model). Log: live_test\phase5_log.txt
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\phase5_test.py > live_test\phase5_console.txt 2>&1
echo exit code %errorlevel% >> live_test\phase5_console.txt
