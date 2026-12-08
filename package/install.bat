@echo off
rem STAAD.Pro MCP installer (the same method as the CSI MCP packages). Installs the server (a single exe, no Python
rem needed) and adds "staad" to Claude Desktop, Codex, Gemini CLI and Antigravity. STAAD.Pro needs nothing installed:
rem the server talks to OpenSTAAD directly. Installing removes the old "staad-pro" entry (0.5.x and earlier), which
rem "staad" replaces.
setlocal
cd /d "%~dp0"
set "LOG=%~dp0install_result.txt"
echo STAAD MCP install  %DATE% %TIME% > "%LOG%"
set "CLAUDE_OPEN="
for %%A in (%*) do if /i "%%~A"=="/claude_open" set "CLAUDE_OPEN=1"

set "EXE_NAME="
for %%F in (*-mcp-server.exe) do set "EXE_NAME=%%F"
if not defined EXE_NAME (
  echo The server exe ^(staad-mcp-server.exe^) is missing next to install.bat. Unzip the whole package first.
  echo RESULT=FAILED: server exe missing >> "%LOG%"
  pause
  exit /b 1
)
set "NAME=%EXE_NAME:-mcp-server.exe=%"

rem Claude Desktop keeps its settings in memory and can write them back over the entry added here; it also holds the
rem server exe open. Quit it first (tray icon > Quit), then start it again after installing.
if not defined CLAUDE_OPEN tasklist /fi "imagename eq claude.exe" | find /i "claude.exe" >nul && (
  echo Claude is running. Quit Claude Desktop completely ^(tray icon ^> Quit^), then run install.bat again.
  echo ^(install.bat /claude_open installs anyway.^)
  echo RESULT=STOPPED: Claude Desktop running >> "%LOG%"
  pause
  exit /b 1
)
echo Installing the %NAME% server for %USERDOMAIN%\%USERNAME%  (%USERPROFILE%)
echo ACCOUNT %USERDOMAIN%\%USERNAME%  SERVER %NAME% >> "%LOG%"
rem The folder goes to PowerShell through an environment variable, so a name with an apostrophe cannot break the command.
set "STAADMCP_PKG=%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-ChildItem -LiteralPath $env:STAADMCP_PKG -Recurse -File | Unblock-File" >> "%LOG%" 2>&1

set "SRV=%LOCALAPPDATA%\StaadMcp\%NAME%"
if not exist "%SRV%" mkdir "%SRV%"
copy /y "%EXE_NAME%" "%SRV%\" >> "%LOG%" 2>&1 || (
  echo Could not copy the server to %SRV%. If an MCP client is running it, quit the client and try again.
  echo RESULT=FAILED: server copy >> "%LOG%"
  pause
  exit /b 1
)
set "EXE=%SRV%\%EXE_NAME%"
echo SERVER %EXE% >> "%LOG%"
> "%SRV%\claude_desktop_config_snippet.json" echo { "mcpServers": { "%NAME%": { "command": "%EXE:\=\\%" } } }
> "%SRV%\gemini_mcp_config_snippet.json" echo { "mcpServers": { "%NAME%": { "command": "%EXE:\=\\%", "env": { "STAAD_MCP_SPLIT": "1" } } } }

echo.
echo Connecting MCP clients:
set "CLIENTS=%SRV%\configure_clients_result.txt"
"%EXE%" --configure-clients "%EXE%" > "%CLIENTS%" 2>&1
set "CRC=%ERRORLEVEL%"
type "%CLIENTS%"
type "%CLIENTS%" >> "%LOG%"
echo CLIENTS exit %CRC% >> "%LOG%"
rem No labels or blocks below: this file has LF line ends (cmd can miss a label then) and the paths may hold brackets.
if "%CRC%"=="0" echo RESULT=OK >> "%LOG%"
if not "%CRC%"=="0" echo RESULT=PARTIAL: server installed, client settings not changed >> "%LOG%"
echo.
echo Installed:  %EXE%
if not "%CRC%"=="0" echo Some client settings could not be changed (see the lines above).
if not "%CRC%"=="0" echo Add the %NAME% entry by hand: %SRV%\claude_desktop_config_snippet.json
if not "%CRC%"=="0" echo   Claude Desktop - Settings - Developer - Edit Config, inside "mcpServers".
if not "%CRC%"=="0" echo   Gemini CLI and Antigravity: %SRV%\gemini_mcp_config_snippet.json, inside "mcpServers" of
if not "%CRC%"=="0" echo   %USERPROFILE%\.gemini\settings.json or %USERPROFILE%\.gemini\config\mcp_config.json.
if not "%CRC%"=="0" echo.
if not "%CRC%"=="0" pause
if not "%CRC%"=="0" exit /b 2
echo Next:
echo   1. Start the client again. Claude Desktop shows the "%NAME%" server; Codex, Gemini CLI and Antigravity
echo      show its two tools, %NAME%_read and %NAME%_edit.
echo   2. Open STAAD.Pro with a model and ask: "Check the STAAD model status."
echo.
echo This window closes in 10 seconds (press any key to close it now).
timeout /t 10 >nul
exit /b 0
