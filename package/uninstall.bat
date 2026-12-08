@echo off
rem Removes the "staad" server and its entry in Claude Desktop, Codex, Gemini CLI and Antigravity (other servers and
rem settings are kept; each file is backed up first).
setlocal
cd /d "%~dp0"
set "EXE_NAME="
for %%F in (*-mcp-server.exe) do set "EXE_NAME=%%F"
if not defined EXE_NAME (echo The server exe is missing next to uninstall.bat. & pause & exit /b 1)
set "NAME=%EXE_NAME:-mcp-server.exe=%"
set "SRV=%LOCALAPPDATA%\StaadMcp\%NAME%"
set "TOOL=%SRV%\%EXE_NAME%"
if not exist "%TOOL%" set "TOOL=%~dp0%EXE_NAME%"
"%TOOL%" --remove-clients
del /q "%SRV%\%EXE_NAME%" "%SRV%\claude_desktop_config_snippet.json" "%SRV%\gemini_mcp_config_snippet.json" "%SRV%\configure_clients_result.txt" 2>nul
rmdir "%SRV%" 2>nul
echo.
echo Uninstalled the %NAME% server. Restart Claude Desktop, Codex, Gemini CLI or Antigravity.
echo.
echo This window closes in 10 seconds (press any key to close it now).
timeout /t 10 >nul
