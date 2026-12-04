@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "ROOT=%~dp0"
set "PYTHON="
set "PYTHON_ARGS="

if exist "%ROOT%.venv\Scripts\python.exe" (
    set "PYTHON=%ROOT%.venv\Scripts\python.exe"
) else (
    where py >nul 2>nul
    if not errorlevel 1 (
        set "PYTHON=py"
        set "PYTHON_ARGS=-3"
    ) else (
        where python >nul 2>nul
        if not errorlevel 1 set "PYTHON=python"
    )
)

if not defined PYTHON (
    echo Python was not found. Install Python 3.10 or newer and add it to PATH.
    goto failed
)

echo Checking Node.js...
where node.exe >nul 2>nul
if errorlevel 1 (
    echo Node.js is required. Install Node.js 18 or newer.
    goto failed
)
where npm.cmd >nul 2>nul
if errorlevel 1 (
    echo npm is required. Reinstall Node.js with npm included.
    goto failed
)
node.exe -e "if (Number(process.versions.node.split('.')[0]) < 18) process.exit(1)"
if errorlevel 1 (
    echo Node.js 18 or newer is required.
    goto failed
)

if not exist "%ROOT%frontend\node_modules\vite\bin\vite.js" (
    echo Installing frontend packages...
    call npm.cmd --prefix "%ROOT%frontend" install
    if errorlevel 1 goto failed
)

echo.
echo Starting Quiz Master:
echo   Frontend: http://127.0.0.1:5173/
echo   Admin:    http://127.0.0.1:8000/admin/
echo.

echo Starting Quiz Master backend at http://127.0.0.1:8000
if defined PYTHON_ARGS (
    start "Quiz Master Backend" /D "%ROOT%" cmd /k "py -3 -m daphne -b 127.0.0.1 -p 8000 backend.asgi:application"
) else (
    start "Quiz Master Backend" /D "%ROOT%" cmd /k ""%PYTHON%" -m daphne -b 127.0.0.1 -p 8000 backend.asgi:application"
)
if errorlevel 1 goto failed

echo Starting Quiz Master frontend at http://127.0.0.1:5173
start "Quiz Master Frontend" /D "%ROOT%frontend" cmd /k "npm.cmd run dev"
if errorlevel 1 goto failed

start "" "http://127.0.0.1:5173/"
exit /b 0

:run_python
if defined PYTHON_ARGS (
    "%PYTHON%" %PYTHON_ARGS% %*
) else (
    "%PYTHON%" %*
)
exit /b %errorlevel%

:failed
echo.
echo Startup stopped because a check failed. Review the error above.
exit /b 1
