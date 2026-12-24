@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem tools/launch.py の UV_VERSION と合わせる
set "UV_VERSION=0.13.5"
set "RUNTIME_DIR=%~dp0runtime"
set "UV_DIR=%RUNTIME_DIR%\uv"
set "UV_EXE=%UV_DIR%\uv.exe"
set "UV_ZIP_NAME=uv-x86_64-pc-windows-msvc.zip"
set "UV_ZIP_URL=https://github.com/astral-sh/uv/releases/download/%UV_VERSION%/%UV_ZIP_NAME%"
set "UV_CACHE_DIR=%RUNTIME_DIR%\uv-cache"
set "UV_PYTHON_INSTALL_DIR=%RUNTIME_DIR%\python"

if not exist "%UV_EXE%" (
	echo uv %UV_VERSION% を取得しています...
	if not exist "%RUNTIME_DIR%\downloads" mkdir "%RUNTIME_DIR%\downloads"
	curl.exe -L --fail --retry 3 -o "%RUNTIME_DIR%\downloads\%UV_ZIP_NAME%" "%UV_ZIP_URL%"
	if errorlevel 1 goto :error
	powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -LiteralPath '%RUNTIME_DIR%\downloads\%UV_ZIP_NAME%' -DestinationPath '%UV_DIR%' -Force"
	if errorlevel 1 goto :error
)

rem shortcut: .venv が存在する場合は uv sync をスキップする (git pull 後など依存更新時は手動で uv sync)
if not exist ".venv\Scripts\python.exe" (
	echo Python 3.13 と依存関係を準備しています...
	"%UV_EXE%" sync
	if errorlevel 1 goto :error
)

".venv\Scripts\python.exe" "tools\launch.py"
if errorlevel 1 goto :error
exit /b 0

:error
echo.
echo 起動に失敗しました。上のメッセージを確認してください。
pause
exit /b 1
