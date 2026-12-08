@echo off
rem One-time check of the 0.6.0 port on this PC: migrate, setup, offline tests, single-tool gate on server.py,
rem package build, single-tool gate on the built exe. Summary: port_check_log.txt
setlocal EnableDelayedExpansion
cd /d "%~dp0"
set "LOG=%~dp0port_check_log.txt"
echo port check started %DATE% %TIME% > "%LOG%"
call migrate_layout.bat >> "%LOG%" 2>&1
echo migrate exit %errorlevel% >> "%LOG%"
call setup_server.bat /nopause >> "%LOG%" 2>&1
echo setup exit %errorlevel% >> "%LOG%"
"server\.venv\Scripts\python.exe" -m pip install pyinstaller >> "%LOG%" 2>&1
"server\.venv\Scripts\python.exe" -m pytest -q tests -p no:cacheprovider > port_check_pytest.txt 2>&1
echo pytest exit %errorlevel% >> "%LOG%"
"server\.venv\Scripts\python.exe" live_test\mcp_tool_test.py > live_test\mcp_tool_console.txt 2>&1
echo mcp tool gate (server.py) exit %errorlevel% >> "%LOG%"
call build_package.bat >> "%LOG%" 2>&1
echo build exit %errorlevel% >> "%LOG%"
if exist "build\bin\staad-mcp-server.exe" (
  "server\.venv\Scripts\python.exe" live_test\mcp_tool_test.py "%~dp0build\bin\staad-mcp-server.exe" > live_test\mcp_tool_exe_console.txt 2>&1
  echo mcp tool gate ^(exe^) exit !errorlevel! >> "%LOG%"
)
echo FINISHED %DATE% %TIME% >> "%LOG%"
endlocal
