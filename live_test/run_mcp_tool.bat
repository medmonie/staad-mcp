@echo off
rem 0.6.0 gate: drives STAAD.Pro through the single "staad" tool over stdio, like Claude Desktop does.
rem   run_mcp_tool.bat                       server\server.py with server\.venv
rem   run_mcp_tool.bat path\to\staad-mcp-server.exe   the packaged exe
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\mcp_tool_test.py %1 > live_test\mcp_tool_console.txt 2>&1
echo exit code %errorlevel% >> live_test\mcp_tool_console.txt
