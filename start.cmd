@echo off
setlocal
pushd "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -B -X utf8 start.py %*
) else (
  where python.exe >nul 2>nul
  if errorlevel 1 (
    py -3 -B -X utf8 start.py %*
  ) else (
    python -B -X utf8 start.py %*
  )
)
set "result=%errorlevel%"
if not "%result%"=="0" (
  echo.
  echo Please see README.md for setup. For an offline replay, open demo\index.html.
  pause
)
popd
exit /b %result%
