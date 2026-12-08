@echo off
rem Functional probe round 4 (ExportView pictures). Report: live_test\function_probe4_2025.md
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\api_function_probe4.py > live_test\api_function_probe4_console.txt 2>&1
echo exit code %errorlevel% >> live_test\api_function_probe4_console.txt
