@echo off
cd /d "%~dp0.."
".venv\Scripts\python.exe" live_test\diag_phase23.py > live_test\diag_phase23_console.txt 2>&1
