@echo off
rem The 0.6.0 single-tool gate on the packaged exe (dist\StaadMcp\staad-mcp-server.exe from build_package.bat).
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\mcp_tool_test.py "dist\StaadMcp\staad-mcp-server.exe" > live_test\mcp_tool_exe_console.txt 2>&1
echo exit code %errorlevel% >> live_test\mcp_tool_exe_console.txt
