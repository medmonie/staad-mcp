@echo off
rem Functional probe round 5 (diagram scales). Report: live_test\function_probe5_2025.md
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\api_function_probe5.py > live_test\api_function_probe5_console.txt 2>&1
echo exit code %errorlevel% >> live_test\api_function_probe5_console.txt
