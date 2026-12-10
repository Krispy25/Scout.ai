@echo off
REM Scout one-time setup for Windows: double-click init.bat
REM Installs what Scout uses, skipping what you have: Python 3.10+, Python
REM packages (.venv), Ollama + models, a browser for applications, config.yaml.
REM Safe to run again any time.
setlocal enabledelayedexpansion
cd /d "%~dp0"
echo Scout setup
echo.

echo [1/6] Python 3.10+
set PY=
for %%P in (py python) do (
  if not defined PY (
    %%P -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set PY=%%P
  )
)
if not defined PY (
  where winget >nul 2>&1 && (
    echo   installing Python 3.12 with winget...
    winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
    echo   Python installed. Close this window and run init.bat again.
    pause & exit /b 0
  )
  echo   Python 3.10 or newer is needed: https://www.python.org/downloads/
  pause & exit /b 1
)
echo   ok

echo [2/6] Python packages
if not exist .venv\Scripts\python.exe ( %PY% -m venv .venv || (pause & exit /b 1) )
.venv\Scripts\python -m pip install -q --upgrade pip
.venv\Scripts\python -m pip install -q -r requirements.txt || (pause & exit /b 1)
echo done> .venv\.installed
echo   ok

echo [3/6] Local AI (Ollama)
where ollama >nul 2>&1 || (
  where winget >nul 2>&1 && winget install -e --id Ollama.Ollama --accept-source-agreements --accept-package-agreements
)
where ollama >nul 2>&1 && (
  ollama list | findstr /C:"nomic-embed-text" >nul || ollama pull nomic-embed-text
  ollama list | findstr /C:"qwen2.5" >nul || (
    echo   downloading qwen2.5:7b, about 4.7 GB. On less than 16 GB RAM, use: ollama pull qwen2.5:3b
    ollama pull qwen2.5:7b
  )
  echo   ok
) || echo   skipped: get Ollama from https://ollama.com to turn on the AI parts

echo [4/6] Tectonic (PDFs)
where tectonic >nul 2>&1 && (echo   ok) || echo   not found: get it from https://tectonic-typesetting.github.io ^(you'll get .tex files until then^)

echo [5/6] Browser for filling applications
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" (
  echo   using your Google Chrome
) else if not exist .venv\.chromium (
  .venv\Scripts\python -m playwright install chromium && echo done> .venv\.chromium
)

echo [6/6] Settings
if not exist config.yaml (
  .venv\Scripts\python -m jobhunt init >nul
  echo   created config.yaml; the dashboard will ask for your resume
) else echo   config.yaml already exists

echo done> .venv\.init-done
echo.
echo All set. Start Scout with start.bat, and use start.bat every time after this too.
pause
