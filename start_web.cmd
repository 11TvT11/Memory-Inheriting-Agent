@echo off
setlocal
cd /d "%~dp0"
rem 使用虚拟环境对应的基础解释器，优先加载本项目安装的依赖。
set "AGENT_PYTHON="
for /f "tokens=1,2,*" %%A in (.venv\pyvenv.cfg) do if /i "%%A"=="home" set "AGENT_PYTHON=%%C\python.exe"
if not exist "%AGENT_PYTHON%" set "AGENT_PYTHON=.venv\Scripts\python.exe"
set "PYTHONPATH=%CD%\.venv\Lib\site-packages"
"%AGENT_PYTHON%" -B -m chat_agent.web %*
if not defined AGENT_BACKGROUND pause
