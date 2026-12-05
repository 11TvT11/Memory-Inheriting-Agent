@echo off
rem Start the local Agent web UI outside any IDE/agent sandbox.
cd /d "%~dp0"
".venv\Scripts\python.exe" -m chat_agent.web %*
pause
