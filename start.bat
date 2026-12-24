@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem curl.exe and tar.exe ship with Windows 10 (build 1803+) / 11.
where curl.exe >nul 2>&1
if errorlevel 1 (
	echo Error: curl.exe not found. Windows 10 build 1803+ or 11 is required.
	goto :error
)
where tar.exe >nul 2>&1
if errorlevel 1 (
	echo Error: tar.exe not found. Windows 10 build 1803+ or 11 is required.
	goto :error
)

rem Update the core submodule on every launch: pulling the parent repo changes the
rem recorded commit, and stale core breaks runtime (missing locales / logic).
if exist ".git" (
	echo Updating core submodule...
	git submodule update --init --recursive
	if errorlevel 1 goto :error
)
if not exist "core\pyproject.toml" (
	echo Error: core submodule not found.
	echo ZIP downloads do not include core. Clone with Git or place MoguTune-Core in the core folder.
	echo   git clone --recurse-submodules https://github.com/Ezolys/MoguTune.git
	echo   or extract https://github.com/Ezolys/MoguTune-Core into the core folder.
	goto :error
)

rem Keep in sync with UV_VERSION in tools/launch.py
set "UV_VERSION=0.13.5"
set "RUNTIME_DIR=%~dp0runtime"
set "UV_DIR=%RUNTIME_DIR%\uv"
set "UV_EXE=%UV_DIR%\uv.exe"
set "UV_ZIP_NAME=uv-x86_64-pc-windows-msvc.zip"
set "UV_ZIP_URL=https://github.com/astral-sh/uv/releases/download/%UV_VERSION%/%UV_ZIP_NAME%"
set "UV_ZIP=%RUNTIME_DIR%\downloads\%UV_ZIP_NAME%"
set "UV_CACHE_DIR=%RUNTIME_DIR%\uv-cache"
set "UV_PYTHON_INSTALL_DIR=%RUNTIME_DIR%\python"

rem Extract with tar.exe instead of Expand-Archive: the PowerShell Archive module
rem can break depending on the environment (PSModulePath pollution, PS7 bugs).
rem If uv.exe exists, make sure it actually runs before trusting it.
:ensure_uv
if exist "%UV_EXE%" (
	"%UV_EXE%" --version >nul 2>&1
	if not errorlevel 1 goto :uv_ready
	echo Broken uv.exe found. Cleaning up and re-fetching...
	rmdir /s /q "%UV_DIR%"
)
echo Fetching uv %UV_VERSION%...
if not exist "%RUNTIME_DIR%\downloads" mkdir "%RUNTIME_DIR%\downloads"
curl.exe -L --fail --retry 3 -o "%UV_ZIP%" "%UV_ZIP_URL%"
if errorlevel 1 goto :error
if not exist "%UV_DIR%" mkdir "%UV_DIR%"
%SystemRoot%\System32\tar.exe -xf "%UV_ZIP%" -C "%UV_DIR%"
if errorlevel 1 goto :error
"%UV_EXE%" --version >nul 2>&1
if errorlevel 1 (
	rmdir /s /q "%UV_DIR%"
	echo Error: uv.exe does not work after extraction. Antivirus software may have blocked it. Run start.bat again.
	goto :error
)

:uv_ready
echo Preparing Python 3.13 and dependencies...
"%UV_EXE%" sync
if errorlevel 1 goto :error

".venv\Scripts\python.exe" "tools\launch.py"
if errorlevel 1 goto :error
exit /b 0

:error
echo.
echo Something went wrong. Check the message above.
pause
exit /b 1
