@echo off
rem One-time setup of the STAAD.Pro MCP server for development and the live tests: creates server\.venv and installs
rem the packages (same method as the CSI MCP). Log: setup_result.txt. Needs 64-bit Python 3.10+ and internet.
rem Run it again after pulling a new version. The normal way to install for Claude is the package (build_package.bat
rem -> dist\StaadMcp.zip -> install.bat).
setlocal
cd /d "%~dp0"
set "LOG=%~dp0setup_result.txt"
echo STAAD MCP server setup  %DATE% %TIME% > "%LOG%"

if exist "server\.venv\Scripts\python.exe" goto :install
py -3 -m venv "server\.venv" >> "%LOG%" 2>&1
if exist "server\.venv\Scripts\python.exe" goto :install
python -m venv "server\.venv" >> "%LOG%" 2>&1
if exist "server\.venv\Scripts\python.exe" goto :install
for /d %%P in ("%LOCALAPPDATA%\Python\pythoncore-*") do if not exist "server\.venv\Scripts\python.exe" "%%P\python.exe" -m venv "server\.venv" >> "%LOG%" 2>&1
if exist "server\.venv\Scripts\python.exe" goto :install
echo RESULT=FAILED: Python was not found >> "%LOG%"
echo Python was not found. Install 64-bit Python 3.10 or later, then run this again.
if /i not "%~1"=="/nopause" pause
exit /b 1

:install
"server\.venv\Scripts\python.exe" -c "import struct,sys; print('python', sys.version); sys.exit(0 if struct.calcsize('P')==8 else 1)" >> "%LOG%" 2>&1
if errorlevel 1 (
  echo RESULT=FAILED: 32-bit Python - STAAD.Pro needs 64-bit >> "%LOG%"
  echo server\.venv uses 32-bit Python. Delete server\.venv, install 64-bit Python, run this again.
  if /i not "%~1"=="/nopause" pause
  exit /b 1
)
"server\.venv\Scripts\python.exe" -m pip install --upgrade pip >> "%LOG%" 2>&1
"server\.venv\Scripts\python.exe" -m pip install -r "server\requirements.txt" pytest >> "%LOG%" 2>&1
if errorlevel 1 (
  echo RESULT=FAILED: pip install >> "%LOG%"
  echo pip install failed, see setup_result.txt
  if /i not "%~1"=="/nopause" pause
  exit /b 1
)
"server\.venv\Scripts\python.exe" -c "import comtypes, mcp, pandas, pydantic; print('imports ok')" >> "%LOG%" 2>&1 || (echo RESULT=FAILED: imports >> "%LOG%" & exit /b 1)
echo RESULT=OK >> "%LOG%"
echo.
echo Server ready (development). To let Claude use this checkout directly:
echo   server\.venv\Scripts\python server\server.py --configure-clients
echo The package (build_package.bat, then dist\StaadMcp\install.bat) is the normal way to install.
if /i not "%~1"=="/nopause" timeout /t 20
exit /b 0
