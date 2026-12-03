@echo off
setlocal EnableExtensions
title Stock Alert Widget Launcher

rem ---------------------------------------------------------------------------
rem 1. Resolve application directory (works beside or inside stock_alert_widget)
rem ---------------------------------------------------------------------------
set "APP=%~dp0"
if "%APP:~-1%"=="\" set "APP=%APP:~0,-1%"
if exist "%APP%\main.py" goto :app_found
if exist "%APP%\stock_alert_widget\main.py" goto :app_sub_found
echo [ERROR] Could not find "main.py" in "%~dp0" or "%~dp0stock_alert_widget".
echo Keep this .bat file either inside or right next to the stock_alert_widget folder.
pause
exit /b 1

:app_sub_found
set "APP=%APP%\stock_alert_widget"

:app_found
cd /d "%APP%"
if errorlevel 1 goto :cd_failed
goto :cd_ok

:cd_failed
echo [ERROR] Could not change directory to "%APP%".
pause
exit /b 1

:cd_ok

rem ---------------------------------------------------------------------------
rem 2. Parse subcommands and flags (safe with paths containing ")" and %10+)
rem ---------------------------------------------------------------------------
set "CMD=%~1"
set "FORCE_UPDATE=0"
set "IS_DEMO=0"
set "CLI_DATA_DIR="
call :scan_args %*

if /i "%CMD%"=="help" goto :show_help
if /i "%CMD%"=="--help" goto :show_help
if /i "%CMD%"=="-h" goto :show_help
if /i "%CMD%"=="/?" goto :show_help
if /i "%CMD%"=="logs" goto :open_logs
if /i "%CMD%"=="data" goto :open_logs
if /i "%CMD%"=="update" set "FORCE_UPDATE=1"

rem ---------------------------------------------------------------------------
rem 3. Ensure virtual environment exists and is healthy
rem ---------------------------------------------------------------------------
if not exist ".venv\Scripts\python.exe" goto :create_venv
if not exist ".venv\Scripts\pythonw.exe" goto :create_venv
goto :venv_ready

:create_venv
if exist ".venv" (
  echo Cleaning up incomplete virtual environment...
  rmdir /s /q ".venv" >nul 2>&1
)
echo Creating virtual environment (first run only)...
for %%V in ("-3.12" "-3.13" "-3.14" "-3.11" "-3") do (
  if not exist ".venv\Scripts\pythonw.exe" (
    py %%~V -m venv .venv >nul 2>&1
  )
)
if not exist ".venv\Scripts\pythonw.exe" (
  python -m venv .venv >nul 2>&1
)
if not exist ".venv\Scripts\pythonw.exe" (
  echo [ERROR] Could not create the virtual environment.
  echo Install 64-bit Python 3.12+ from https://www.python.org/ and ensure the Python Launcher ^(py^) is enabled.
  pause
  exit /b 1
)
set "FORCE_UPDATE=1"

:venv_ready

rem ---------------------------------------------------------------------------
rem 4. Install or update dependencies only when needed
rem ---------------------------------------------------------------------------
if exist "requirements.txt" goto :reqs_found
echo [ERROR] Could not find "%APP%\requirements.txt".
pause
exit /b 1

:reqs_found
set "NEED_PIP=%FORCE_UPDATE%"
if not exist ".venv\.installed_reqs" (
  set "NEED_PIP=1"
) else (
  fc /b "requirements.txt" ".venv\.installed_reqs" >nul 2>&1
  if errorlevel 1 set "NEED_PIP=1"
)

if "%NEED_PIP%"=="1" (
  echo Installing/updating packages from requirements.txt...
  ".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (
    echo [ERROR] Package install failed. Check your internet connection and try again.
    pause
    exit /b 1
  )
  copy /y "requirements.txt" ".venv\.installed_reqs" >nul 2>&1
)

if /i "%CMD%"=="update" (
  echo Packages are up to date.
  pause
  exit /b 0
)

rem ---------------------------------------------------------------------------
rem 5. Route tool subcommands (test, startup)
rem ---------------------------------------------------------------------------
if /i "%CMD%"=="test" goto :run_test
if /i "%CMD%"=="startup" goto :run_startup

rem ---------------------------------------------------------------------------
rem 6. Verify Finnhub API key (live mode only; env, User Registry, or config.json)
rem ---------------------------------------------------------------------------
set "HAS_API_KEY=0"
for %%K in (FINNHUB_API_KEY FINNHUB_API_KEYS FINNHUB_API_KEY_1 FINNHUB_API_KEY_2 FINNHUB_API_KEY_3 FINNHUB_API_KEY_4 FINNHUB_API_KEY_5 FINNHUB_API_KEY_6 FINNHUB_API_KEY_7 FINNHUB_API_KEY_8 FINNHUB_API_KEY_9 FINNHUB_API_KEY_10) do (
  if defined %%K set "HAS_API_KEY=1"
)

if "%IS_DEMO%"=="0" if "%HAS_API_KEY%"=="0" call :check_reg_keys
if "%IS_DEMO%"=="0" if "%HAS_API_KEY%"=="0" call :check_config_key

if "%IS_DEMO%"=="0" if "%HAS_API_KEY%"=="0" (
  echo [WARNING] No Finnhub API key was found in environment variables or config.json.
  echo The widget will start but will not fetch live prices.
  echo Set it once in PowerShell:  setx FINNHUB_API_KEY "your-api-key"
  echo Or run demo mode instead:   %~nx0 demo
  pause
)

rem ---------------------------------------------------------------------------
rem 7. Launch widget (demo, console/debug, or background pythonw)
rem ---------------------------------------------------------------------------
if /i "%CMD%"=="demo" goto :run_demo
if /i "%CMD%"=="debug" goto :run_console
if /i "%CMD%"=="console" goto :run_console

start "" ".venv\Scripts\pythonw.exe" "main.py" %*
exit /b 0

:run_test
".venv\Scripts\python.exe" -c "import pytest" >nul 2>&1
if not errorlevel 1 goto :run_test_have_pytest
echo Installing dev/test dependencies from requirements-dev.txt...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements-dev.txt
if errorlevel 1 goto :run_test_pip_err
:run_test_have_pytest
if "%~2"=="" goto :run_test_default
echo Running test suite with custom arguments...
shift
set "TAIL_ARGS="
:test_tail_loop
if "%~1"=="" goto :test_tail_done
set TAIL_ARGS=%TAIL_ARGS% %1
shift
goto :test_tail_loop
:test_tail_done
".venv\Scripts\python.exe" -m pytest %TAIL_ARGS%
set "TEST_EXIT=%ERRORLEVEL%"
pause
exit /b %TEST_EXIT%

:run_test_default
echo Running test suite...
".venv\Scripts\python.exe" -m pytest -q
set "TEST_EXIT=%ERRORLEVEL%"
pause
exit /b %TEST_EXIT%

:run_test_pip_err
echo [ERROR] Could not install pytest from requirements-dev.txt.
pause
exit /b 1

:run_startup
if "%~2"=="" goto :run_startup_default
shift
set "TAIL_ARGS="
:startup_tail_loop
if "%~1"=="" goto :startup_tail_done
set TAIL_ARGS=%TAIL_ARGS% %1
shift
goto :startup_tail_loop
:startup_tail_done
".venv\Scripts\python.exe" "tools\startup_shortcut.py" %TAIL_ARGS%
set "STARTUP_EXIT=%ERRORLEVEL%"
pause
exit /b %STARTUP_EXIT%

:run_startup_default
".venv\Scripts\python.exe" "tools\startup_shortcut.py" status
set "STARTUP_EXIT=%ERRORLEVEL%"
pause
exit /b %STARTUP_EXIT%

:run_demo
set "DEMO_ARG2=%~2"
if "%DEMO_ARG2%"=="" goto :run_demo_all_args
if "%DEMO_ARG2:~0,1%"=="-" goto :run_demo_all_args
set "MOCK_SPEED=%DEMO_ARG2%"
shift
shift
set "TAIL_ARGS="
:demo_tail_loop
if "%~1"=="" goto :demo_tail_done
set TAIL_ARGS=%TAIL_ARGS% %1
shift
goto :demo_tail_loop
:demo_tail_done
start "" ".venv\Scripts\pythonw.exe" "main.py" --mock %TAIL_ARGS%
exit /b 0

:run_demo_all_args
shift
set "TAIL_ARGS="
:demo_all_tail_loop
if "%~1"=="" goto :demo_all_tail_done
set TAIL_ARGS=%TAIL_ARGS% %1
shift
goto :demo_all_tail_loop
:demo_all_tail_done
start "" ".venv\Scripts\pythonw.exe" "main.py" --mock %TAIL_ARGS%
exit /b 0

:run_console
shift
set "TAIL_ARGS="
:console_tail_loop
if "%~1"=="" goto :console_tail_done
set TAIL_ARGS=%TAIL_ARGS% %1
shift
goto :console_tail_loop
:console_tail_done
echo Starting Stock Alert Widget in console mode ^(close window or press Ctrl+Alt+Shift+Q to quit^)...
".venv\Scripts\python.exe" "main.py" %TAIL_ARGS%
set "APP_EXIT=%ERRORLEVEL%"
if not "%APP_EXIT%"=="0" (
  echo [ERROR] Widget exited with code %APP_EXIT%.
  pause
)
exit /b %APP_EXIT%

:open_logs
set "DATA_DIR=%APPDATA%\StockAlertWidget"
if /i "%~2"=="demo" set "DATA_DIR=%APPDATA%\StockAlertWidget_demo"
if not "%CLI_DATA_DIR%"=="" set "DATA_DIR=%CLI_DATA_DIR%"
if not exist "%DATA_DIR%" mkdir "%DATA_DIR%" >nul 2>&1
echo Opening "%DATA_DIR%"...
start "" explorer.exe "%DATA_DIR%"
exit /b 0

:scan_args
:scan_args_loop
if "%~1"=="" goto :eof
set "SCAN_ARG=%~1"
if /i "%SCAN_ARG%"=="demo" set "IS_DEMO=1"
if /i "%SCAN_ARG%"=="--mock" set "IS_DEMO=1"
if /i "%SCAN_ARG%"=="--data-dir" goto :scan_data_dir_next
if /i "%SCAN_ARG:~0,11%"=="--data-dir=" set "CLI_DATA_DIR=%SCAN_ARG:~11%"
shift
goto :scan_args_loop

:scan_data_dir_next
if not "%~2"=="" set "CLI_DATA_DIR=%~2"
shift
shift
goto :scan_args_loop

:check_reg_keys
for %%K in (FINNHUB_API_KEY FINNHUB_API_KEYS FINNHUB_API_KEY_1 FINNHUB_API_KEY_2 FINNHUB_API_KEY_3 FINNHUB_API_KEY_4 FINNHUB_API_KEY_5 FINNHUB_API_KEY_6 FINNHUB_API_KEY_7 FINNHUB_API_KEY_8 FINNHUB_API_KEY_9 FINNHUB_API_KEY_10) do (
  for /f "tokens=2,*" %%A in ('reg query "HKCU\Environment" /v %%K 2^>nul ^| findstr /i "%%K"') do (
    if not "%%~B"=="" (
      set "%%K=%%B"
      set "HAS_API_KEY=1"
    )
  )
)
goto :eof

:check_config_key
set "CFG_DIR=%APPDATA%\StockAlertWidget"
if not "%CLI_DATA_DIR%"=="" set "CFG_DIR=%CLI_DATA_DIR%"
set "CFG_FILE=%CFG_DIR%\config.json"
if not exist "%CFG_FILE%" goto :eof
".venv\Scripts\python.exe" -c "import json, os, sys; d = json.load(open(os.environ['CFG_FILE'], encoding='utf-8')); sys.exit(0 if d.get('api_keys') else 1)" >nul 2>&1
if not errorlevel 1 set "HAS_API_KEY=1"
goto :eof

:show_help
echo Stock Alert Widget Launcher
echo.
echo Usage:
echo   %~nx0                         Start the widget in background (live mode)
echo   %~nx0 demo                    Start in demo mode (--mock, scripted prices, safe demo folder)
echo   %~nx0 debug [args]            Start in foreground console mode to view errors/tracebacks
echo   %~nx0 console [args]          Alias for debug
echo   %~nx0 test [pytest-args]      Run the pytest suite (defaults to -q)
echo   %~nx0 startup [status^|create^|remove]
echo                                 Manage the Windows Startup login shortcut
echo   %~nx0 logs [demo]             Open %%APPDATA%%\StockAlertWidget in File Explorer
echo   %~nx0 data [demo]             Alias for logs
echo   %~nx0 update                  Force re-check/install packages from requirements.txt
echo   %~nx0 --data-dir PATH         Pass custom flags directly to main.py
echo   %~nx0 help                    Show this help message
exit /b 0
