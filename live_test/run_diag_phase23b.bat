@echo off
cd /d "%~dp0.."
".venv\Scripts\python.exe" live_test\diag_phase23b.py > live_test\diag_phase23b_console.txt 2>&1
