@echo off
rem Functional probe round 3 (View export, diagram and label codes, Table report, job info). Report: live_test\function_probe3_2025.md
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\api_function_probe3.py > live_test\api_function_probe3_console.txt 2>&1
echo exit code %errorlevel% >> live_test\api_function_probe3_console.txt
