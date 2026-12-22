@echo off
chcp 65001 >nul
setlocal
set "ROOT_DIR=%~dp0"
if exist "%ROOT_DIR%app\server.py" (
  set "APP_DIR=%ROOT_DIR%app"
) else (
  set "APP_DIR=%ROOT_DIR%"
)
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
cd /d "%APP_DIR%"
set "PORT=8088"

echo ==========================================
echo       台灣彩券開獎看板 正在啟動...
echo ==========================================

set "PY_CMD="
if exist "%APP_DIR%\runtime\python-win\python.exe" (
  set "PY_CMD=%APP_DIR%\runtime\python-win\python.exe"
) else if exist "%ROOT_DIR%runtime\python-win\python.exe" (
  set "PY_CMD=%ROOT_DIR%runtime\python-win\python.exe"
) else (
  where py >nul 2>nul
  if %errorlevel%==0 (
    set "PY_CMD=py -3"
  ) else (
    where python >nul 2>nul
    if %errorlevel%==0 (
      set "PY_CMD=python"
    )
  )
)

if "%PY_CMD%"=="" (
  echo.
  echo 找不到內建或系統 Python，無法啟動看板。
  echo 請確認資料夾內的 app\runtime\python-win 是否完整，
  echo 或聯絡管理員重新取得完整安裝包。
  echo.
  pause
  exit /b 1
)

"%PY_CMD%" "%APP_DIR%\sync_lottery.py"

echo.
echo 看板已啟動！請保留此視窗，縮小即可。
echo 前台看板：127.0.0.1:%PORT%
echo 管理後台：127.0.0.1:%PORT%/admin.html
echo ==========================================
start "" "http://127.0.0.1:%PORT%/"
"%PY_CMD%" "%APP_DIR%\server.py"
echo.
echo 看板已停止。
pause
