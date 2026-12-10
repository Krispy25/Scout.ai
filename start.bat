@echo off
REM One-click start for Windows: double-click start.bat
REM   start.bat --on-boot   also start jobhunt when you log in
REM   start.bat --no-boot   stop starting it at login
setlocal
cd /d "%~dp0"
if "%JOBHUNT_PORT%"=="" set JOBHUNT_PORT=8765

if "%1"=="--no-boot" (
  schtasks /Delete /TN jobhunt /F >nul 2>&1
  echo jobhunt won't start at login anymore.
  exit /b 0
)

where python >nul 2>&1 || (echo Python 3.10+ is needed: https://www.python.org/downloads/ & pause & exit /b 1)
if not exist .venv (
  echo Setting up, first run only...
  python -m venv .venv || (pause & exit /b 1)
)
if not exist .venv\.installed (
  .venv\Scripts\python -m pip install -q --upgrade pip
  .venv\Scripts\pip install -q -r requirements.txt || (pause & exit /b 1)
  echo done> .venv\.installed
)

where ollama >nul 2>&1
if %errorlevel%==0 (
  ollama list | findstr /C:"nomic-embed-text" >nul || ollama pull nomic-embed-text
  ollama list | findstr /C:"qwen2.5" >nul || (
    echo Downloading qwen2.5:7b for deep scores and tailoring, one time, a few GB...
    echo On a laptop with less than 16 GB RAM, use qwen2.5:3b instead: ollama pull qwen2.5:3b
    ollama pull qwen2.5:7b
  )
) else (
  echo Tip: install Ollama from https://ollama.com for better matching and resume rewording.
)
where tectonic >nul 2>&1 || echo Tip: install Tectonic for tailored PDFs: https://tectonic-typesetting.github.io

if "%1"=="--on-boot" (
  schtasks /Create /TN jobhunt /SC ONLOGON /RL LIMITED /F /TR "cmd /c cd /d \"%CD%\" && .venv\Scripts\pythonw.exe -m jobhunt serve --no-browser --port %JOBHUNT_PORT%" >nul
  echo jobhunt now starts when you log in. Undo: start.bat --no-boot
)

.venv\Scripts\python -m jobhunt serve --port %JOBHUNT_PORT%
