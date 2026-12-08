@echo off
cd /d "%~dp0.."
".venv\Scripts\python.exe" live_test\diag_phase1.py > live_test\diag_phase1_console.txt 2>&1
