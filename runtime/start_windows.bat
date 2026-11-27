@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  set PY=py -3
) else (
  set PY=python
)
%PY% -c "import sys,PIL,imageio_ffmpeg; assert sys.version_info >= (3,10); p=tuple(int(x) for x in PIL.__version__.split('.')[:2]); assert p >= (12,3); assert tuple(int(x) for x in imageio_ffmpeg.__version__.split('.')[:2]) >= (0,6)" >nul 2>nul
if not %errorlevel%==0 (
  echo Installing/updating media dependencies once for this tool...
  %PY% -m pip install --upgrade -r requirements.txt || goto :error
)
%PY% app.py serve
exit /b 0
:error
echo.
echo Could not start. Make sure Python 3.10+ is installed from python.org with 'Add Python to PATH' enabled.
pause
exit /b 1
