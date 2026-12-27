@echo off
setlocal
set "BRIEFME_GEMINI_ONLY=1"
call "%~dp0run.bat" --lite --max-requests 4
