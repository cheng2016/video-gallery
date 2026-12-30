@echo off
setlocal EnableExtensions
cd /d "%~dp0"

REM Build Windows onedir package (no Python needed for end users)

set "PY="
if exist ".venv\Scripts\python.exe" (
  set "PY=.venv\Scripts\python.exe"
) else (
  where py >nul 2>&1
  if %ERRORLEVEL%==0 set "PY=py -3"
  if not defined PY (
    where python >nul 2>&1
    if %ERRORLEVEL%==0 set "PY=python"
  )
)

if not defined PY (
  echo [ERROR] Python not found. Install Python 3.10+ first.
  pause
  exit /b 1
)

REM PyInstaller wipes dist\VideoGallery, so cache/settings/logs are moved aside first.
set "APPDIR=dist\VideoGallery"
set "KEEP=dist\_keep_userdata"

echo [1/3] Ensure build deps ...
%PY% -m pip install -q -r requirements-dev.txt
if errorlevel 1 (
  echo [ERROR] pip install failed
  pause
  exit /b 1
)

call :stash preview_cache
if errorlevel 1 goto keep_failed
call :stash logs
if errorlevel 1 goto keep_failed

echo [2/3] PyInstaller onedir ...
%PY% -m PyInstaller --noconfirm --clean video_gallery.spec
set "BUILD_RC=%errorlevel%"
call :restore preview_cache
call :restore logs
rmdir "%KEEP%" >nul 2>&1
if not "%BUILD_RC%"=="0" (
  echo [ERROR] PyInstaller failed
  pause
  exit /b 1
)

echo [3/3] Copy launcher ...
copy /Y "Start-VideoGallery.bat" "dist\VideoGallery\Start-VideoGallery.bat" >nul

echo.
echo Done: dist\VideoGallery\
echo.
echo IMPORTANT: keep VideoGallery.exe and _internal\ together.
echo Prefer: double-click Start-VideoGallery.bat  (not only the exe)
echo If exe flashes and closes, usually port 12345 is already in use -
echo close the other black window, then try again.
echo ffmpeg is NOT bundled - recommend: winget install ffmpeg
echo.
pause
exit /b 0

:keep_failed
call :restore preview_cache
call :restore logs
rmdir "%KEEP%" >nul 2>&1
echo [ERROR] Could not move user data aside. Close VideoGallery.exe and retry.
pause
exit /b 1

:stash
if not exist "%APPDIR%\%~1" exit /b 0
if exist "%KEEP%\%~1" goto stash_conflict
if not exist "%KEEP%" mkdir "%KEEP%"
move "%APPDIR%\%~1" "%KEEP%\%~1" >nul
if errorlevel 1 exit /b 1
exit /b 0

:stash_conflict
echo [ERROR] %KEEP%\%~1 is left over from an earlier build. Move it away first.
exit /b 1

:restore
if not exist "%KEEP%\%~1" exit /b 0
if exist "%APPDIR%\%~1" goto restore_conflict
if not exist "%APPDIR%" mkdir "%APPDIR%"
move "%KEEP%\%~1" "%APPDIR%\%~1" >nul
if errorlevel 1 goto restore_conflict
exit /b 0

:restore_conflict
echo [WARN] Could not restore %~1. It is kept in %KEEP%\%~1
exit /b 1
