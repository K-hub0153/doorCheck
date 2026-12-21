@echo off
setlocal
cd /d "%~dp0..\.."
set "CACHE=%CD%\.build-envs\windows-wheels"
set "ENV=%CD%\.build-envs\windows-offline"
if /i "%~1"=="prepare" (
    python -m pip wheel --wheel-dir "%CACHE%" -r requirements.txt
    exit /b
)
if not exist "%CACHE%\*.whl" (
    echo Copy the prepared Windows wheels to "%CACHE%" before the offline build.
    exit /b 1
)
python -m venv "%ENV%" || exit /b 1
"%ENV%\Scripts\python.exe" -m pip --disable-pip-version-check install --no-index --find-links "%CACHE%" -r requirements.txt || exit /b 1
"%ENV%\Scripts\python.exe" build.py
