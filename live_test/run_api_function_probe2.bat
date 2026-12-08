@echo off
rem Functional probe round 2 (corner forces, line resultants as points, design brief). Report: live_test\function_probe2_2025.md
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\api_function_probe2.py > live_test\api_function_probe2_console.txt 2>&1
echo exit code %errorlevel% >> live_test\api_function_probe2_console.txt
