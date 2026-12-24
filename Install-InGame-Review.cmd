@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "SPIRE_REVIEW_INSTALL_SOURCE=manual"
set "SR_STAGE=trace"
if defined LOCALAPPDATA (
    if not exist "%LOCALAPPDATA%\SpireReview\diagnostics" mkdir "%LOCALAPPDATA%\SpireReview\diagnostics" 2>nul
    >"%LOCALAPPDATA%\SpireReview\diagnostics\install.txt" echo begin^|running^|^|manual^|
)
if not exist "%~dp0install.py" (
    set "REVIEW_EXIT=1"
    set "SR_STAGE=missing"
    goto finish
)
if defined SPIRE_REVIEW_PYTHON goto configured
py -3.11 -c "pass" >nul 2>&1
if not errorlevel 1 goto launcher
python -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1
if not errorlevel 1 goto path
echo 没找到可用的 Python 3.11 或更新版本。请把自检图片发给作者。
set "REVIEW_EXIT=1"
set "SR_STAGE=python"
goto finish

:configured
"%SPIRE_REVIEW_PYTHON%" -B "%~dp0install.py"
goto result

:launcher
py -3.11 -B "%~dp0install.py"
goto result

:path
python -B "%~dp0install.py"

:result
set "REVIEW_EXIT=%ERRORLEVEL%"

:finish
if defined LOCALAPPDATA if not "%SR_STAGE%"=="trace" >"%LOCALAPPDATA%\SpireReview\diagnostics\install.txt" echo %SR_STAGE%^|failed^|^|manual^|
if not "%REVIEW_EXIT%"=="0" if exist "%~dp0尖塔复盘自检.exe" start "" "%~dp0尖塔复盘自检.exe" --from manual %SR_STAGE%
pause
exit /b %REVIEW_EXIT%
