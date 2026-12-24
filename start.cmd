@echo off
rem One-click start: agent window + the game.
rem Keep the agent window open while playing; close it to stop AI lines.

setlocal
cd /d "%~dp0"

start "AITalk agent" cmd /k "%~dp0agent\run_agent.cmd"

rem Give the agent a moment to bind the port before the game talks to it.
timeout /t 2 /nobreak >nul

if exist "C:\GOG Games\Space Rangers HD A War Apart\Rangers.exe" (
    start "" "C:\GOG Games\Space Rangers HD A War Apart\Rangers.exe"
) else (
    echo Game exe not found - edit the path in this file.
    pause
)

endlocal
