@echo off
rem Functional probe of the OpenSTAAD functions Phases 3B and 4B use (throwaway copies in live_test\work;
rem needs the Phase 1 and Phase 4 gate models there). Report: live_test\function_probe_2025.md
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\api_function_probe.py > live_test\api_function_probe_console.txt 2>&1
echo exit code %errorlevel% >> live_test\api_function_probe_console.txt
