@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

if not exist "core\pyproject.toml" (
	if exist ".git" (
		echo Fetching core submodule...
		git submodule update --init --recursive
		if errorlevel 1 goto :error
	) else (
		echo Error: core submodule not found.
		echo ZIP downloads do not include core. Clone with Git or place MoguTune-Core in the core folder.
		echo   git clone --recurse-submodules https://github.com/Ezolys/MoguTune.git
		echo   or extract https://github.com/Ezolys/MoguTune-Core into the core folder.
		goto :error
	)
)
if not exist "core\pyproject.toml" (
	echo Error: failed to fetch core submodule.
	goto :error
)

rem Keep in sync with UV_VERSION in tools/launch.py
set "UV_VERSION=0.13.5"
set "RUNTIME_DIR=%~dp0runtime"
set "UV_DIR=%RUNTIME_DIR%\uv"
set "UV_EXE=%UV_DIR%\uv.exe"
set "UV_ZIP_NAME=uv-x86_64-pc-windows-msvc.zip"
set "UV_ZIP_URL=https://github.com/astral-sh/uv/releases/download/%UV_VERSION%/%UV_ZIP_NAME%"
set "UV_CACHE_DIR=%RUNTIME_DIR%\uv-cache"
set "UV_PYTHON_INSTALL_DIR=%RUNTIME_DIR%\python"

if not exist "%UV_EXE%" (
	echo Fetching uv %UV_VERSION%...
	if not exist "%RUNTIME_DIR%\downloads" mkdir "%RUNTIME_DIR%\downloads"
	curl.exe -L --fail --retry 3 -o "%RUNTIME_DIR%\downloads\%UV_ZIP_NAME%" "%UV_ZIP_URL%"
	if errorlevel 1 goto :error
	powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -LiteralPath '%RUNTIME_DIR%\downloads\%UV_ZIP_NAME%' -DestinationPath '%UV_DIR%' -Force"
	if errorlevel 1 goto :error
)

echo Preparing Python 3.13 and dependencies...
"%UV_EXE%" sync
if errorlevel 1 goto :error

".venv\Scripts\python.exe" "tools\launch.py"
if errorlevel 1 goto :error
exit /b 0

:error
echo.
echo Failed to start. Check the message above.
pause
exit /b 1
