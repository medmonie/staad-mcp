@echo off
rem Roadmap PHASE3B exit gate against the running STAAD.Pro (needs the Phase 1 frame in live_test\work:
rem run_all.bat or run_phase1 first). Log: live_test\phase3b_log.txt
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\phase3b_test.py > live_test\phase3b_console.txt 2>&1
echo exit code %errorlevel% >> live_test\phase3b_console.txt
