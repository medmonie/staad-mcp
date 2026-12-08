@echo off
cd /d "%~dp0.."
".venv\Scripts\python.exe" live_test\diag_phase4b.py > live_test\diag_phase4b_console.txt 2>&1
