@echo off
rem 在集成开发环境或智能体沙盒之外启动本地助手的网页界面。
cd /d "%~dp0"
".venv\Scripts\python.exe" -m chat_agent.web %*
pause
