@echo off
rem Full check before a release: offline tests, the single-tool gate on server.py, the package build, the
rem gate on the built exe, then every live gate (live_test\run_all.bat, about 25 minutes).
rem Summary: release_check_log.txt
setlocal EnableDelayedExpansion
cd /d "%~dp0"
set "LOG=%~dp0release_check_log.txt"
echo release check started %DATE% %TIME% > "%LOG%"
"server\.venv\Scripts\python.exe" -m pip install -q -r server\requirements.txt >> "%LOG%" 2>&1
"server\.venv\Scripts\python.exe" -m pytest -q tests -p no:cacheprovider > release_check_pytest.txt 2>&1
echo pytest exit !errorlevel! >> "%LOG%"
"server\.venv\Scripts\python.exe" live_test\mcp_tool_test.py > live_test\mcp_tool_console.txt 2>&1
echo mcp tool gate (server.py) exit !errorlevel! >> "%LOG%"
copy /y live_test\mcp_tool_log.txt live_test\mcp_tool_log_server.txt >nul
call build_package.bat >> "%LOG%" 2>&1
echo build exit !errorlevel! >> "%LOG%"
if exist "build\bin\staad-mcp-server.exe" (
  "server\.venv\Scripts\python.exe" live_test\mcp_tool_test.py "%~dp0build\bin\staad-mcp-server.exe" > live_test\mcp_tool_exe_console.txt 2>&1
  echo mcp tool gate ^(exe^) exit !errorlevel! >> "%LOG%"
)
call live_test\run_all.bat
echo run_all finished, see live_test\run_all_log.txt >> "%LOG%"
echo FINISHED %DATE% %TIME% >> "%LOG%"
endlocal
