@echo off
cd /d "%~dp0.."
".venv\Scripts\python.exe" live_test\diag.py > live_test\diag_console.txt 2>&1
