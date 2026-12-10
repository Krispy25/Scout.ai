@echo off
REM Start Scout on Windows. Use this every time: double-click start.bat
REM   start.bat --on-boot   also start Scout when you log in
REM   start.bat --no-boot   stop starting it at login
REM The first run calls init.bat to install everything. After that it skips the
REM installs, makes sure the local AI (Ollama) is running, and starts Scout.
setlocal
cd /d "%~dp0"
if "%SCOUT_PORT%"=="" set SCOUT_PORT=%JOBHUNT_PORT%
if "%SCOUT_PORT%"=="" set SCOUT_PORT=8765
set URL=http://localhost:%SCOUT_PORT%

if "%1"=="--no-boot" (
  schtasks /Delete /TN jobhunt /F >nul 2>&1
  echo Scout won't start at login anymore.
  exit /b 0
)

REM already running? just open it
curl -s -m 2 %URL%/status 2>nul | findstr /c:"running" >nul
if not errorlevel 1 (
  echo Scout is already running at %URL%
  start "" %URL%
  exit /b 0
)

if not exist .venv\.init-done (
  echo First run: installing everything with init.bat
  call init.bat
)

REM make sure the local AI is up, if you have it
where ollama >nul 2>&1
if not errorlevel 1 (
  curl -s -m 2 http://localhost:11434/api/tags >nul 2>&1
  if errorlevel 1 (
    echo Starting the local AI ^(Ollama^)...
    start "" /b ollama serve >nul 2>&1
    timeout /t 4 /nobreak >nul
  )
)

if "%1"=="--on-boot" (
  schtasks /Create /TN jobhunt /SC ONLOGON /RL LIMITED /F /TR "cmd /c cd /d \"%CD%\" && .venv\Scripts\pythonw.exe -m jobhunt serve --no-browser --port %SCOUT_PORT%" >nul
  echo Scout now starts when you log in. Undo: start.bat --no-boot
)

.venv\Scripts\python -m jobhunt serve --port %SCOUT_PORT%
