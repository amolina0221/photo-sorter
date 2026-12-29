@echo off
REM Double-click this file to start Photo Sorter.
cd /d "%~dp0"

REM One-time: install the optional photo-preview libraries if they're missing.
REM (Only runs pip when the import fails, so normal startups stay instant.)
python -c "import pillow_heif, rawpy" 1>nul 2>nul
if errorlevel 1 (
  echo Installing photo preview support ^(pillow-heif, rawpy^)... one-time setup.
  python -m pip install --quiet pillow-heif rawpy
)

python photo_sorter.py
if errorlevel 1 (
  echo.
  echo Could not start. Make sure Python is installed and on your PATH.
  pause
)
