@echo off
cd /d "%~dp0.."
".venv\Scripts\python.exe" live_test\diag_phase1c.py > live_test\diag_phase1c_console.txt 2>&1
