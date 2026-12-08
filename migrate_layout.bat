@echo off
rem One-time move from the 0.5.x flat layout (server files and .venv in the folder root) to the 0.6.0 layout
rem (server\, tests\, live_test\, package\, tools\). Nothing is deleted: the old root files go to _old_layout\.
setlocal
cd /d "%~dp0"
set "LOG=%~dp0migrate_result.txt"
echo STAAD MCP layout migration  %DATE% %TIME% > "%LOG%"
if not exist "server\server.py" (echo server\server.py missing: copy the 0.6.0 files first >> "%LOG%" & exit /b 1)
if not exist "_old_layout" mkdir "_old_layout"
for %%F in (staad_bridge.py server.py std_file.py anl_reader.py smoke_check.py pyproject.toml requirements.txt run_server.bat claude_desktop_config_snippet.json) do (
  if exist "%%F" move /y "%%F" "_old_layout\" >> "%LOG%" 2>&1
)
if exist ".venv" move /y ".venv" "_old_layout\.venv" >> "%LOG%" 2>&1
if exist "__pycache__" rmdir /s /q "__pycache__" >> "%LOG%" 2>&1
dir /b "_old_layout" >> "%LOG%"
echo RESULT=OK >> "%LOG%"
echo Old layout moved to _old_layout\. Next: setup_server.bat
exit /b 0
