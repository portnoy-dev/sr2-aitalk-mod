@echo off
rem Starts the AITalk agent (localhost HTTP for the game mod).
rem Uses any Python 3 on PATH; falls back to the portable build if none is found.

setlocal
cd /d "%~dp0"

where py >nul 2>nul && (
    py -3 sr_ai_agent.py %*
    goto :done
)

where python >nul 2>nul && (
    python sr_ai_agent.py %*
    goto :done
)

if exist "C:\Users\asus\AppData\Local\Temp\opencode\py312\python.exe" (
    "C:\Users\asus\AppData\Local\Temp\opencode\py312\python.exe" sr_ai_agent.py %*
    goto :done
)

echo Python 3 not found. Install Python or edit this file with the full path.
pause

:done
endlocal
