@echo off
rem Builds the distributables in dist\ (log: package_build.txt), the same method as the CSI MCP:
rem   StaadMcp.zip        staad-mcp-server.exe (no Python needed), install.bat / uninstall.bat, INSTALL.txt,
rem                       ACTIONS.md, README.md, CHANGELOG.md, LICENSE.md
rem   StaadMcp-source.zip clean source tree (no .venv, dist, results, logs)
rem Needs on THIS machine only: server\.venv (run setup_server.bat once).
setlocal
cd /d "%~dp0"
set "LOG=%~dp0package_build.txt"
echo STAAD MCP package build  %DATE% %TIME% > "%LOG%"
if not exist "server\.venv\Scripts\python.exe" (echo server\.venv missing: run setup_server.bat first >> "%LOG%" & goto fail)
set "OUT=build\bin"
if not exist "%OUT%" mkdir "%OUT%"

rem The locked versions go in first: the tests must run on the libraries the exe is built from.
echo [1/3] locked libraries, then the offline tests >> "%LOG%"
server\.venv\Scripts\python -m pip install -r server\requirements.lock >> "%LOG%" 2>&1 || goto fail
server\.venv\Scripts\python -m pytest tests -q -p no:cacheprovider >> "%LOG%" 2>&1 || goto fail

echo [2/3] server exe >> "%LOG%"
server\.venv\Scripts\python -m PyInstaller --onefile --noconfirm --name staad-mcp-server --collect-all mcp --paths server ^
  --hidden-import actions --hidden-import catalog --hidden-import tools_impl --hidden-import staad_bridge ^
  --hidden-import std_file --hidden-import anl_reader --hidden-import safety --hidden-import client_config ^
  --hidden-import stdio_transport --hidden-import windows_lock --hidden-import tomlkit --collect-submodules comtypes ^
  --distpath "%OUT%" --workpath build\work --specpath build\work server\server.py >> "%LOG%" 2>&1 || goto fail
if not exist "%OUT%\staad-mcp-server.exe" goto fail

echo [3/3] package and source archive >> "%LOG%"
server\.venv\Scripts\python tools\gen_docs.py >> "%LOG%" 2>&1 || goto fail
server\.venv\Scripts\python tools\package.py "%OUT%\staad-mcp-server.exe" >> "%LOG%" 2>&1 || goto fail

echo RESULT=OK >> "%LOG%"
echo Package built: dist\StaadMcp.zip  (see package_build.txt)
exit /b 0
:fail
echo RESULT=FAILED >> "%LOG%"
echo Package build failed: see package_build.txt
exit /b 1
