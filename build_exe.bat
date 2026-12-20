@echo off
rem Builds "GTA 6 Radio Swap.exe" into dist\  (needs Python 3.12, pyinstaller, soundcard, numpy and ffmpeg on PATH)
cd /d "%~dp0"
for /f "delims=" %%F in ('where ffmpeg 2^>nul') do set FFMPEG=%%F
if not defined FFMPEG (
    echo ffmpeg.exe not found on PATH. Install it with:  winget install Gyan.FFmpeg
    pause
    exit /b 1
)
python -m PyInstaller --noconfirm --onefile --windowed --name "GTA 6 Radio Swap" ^
  --icon engine\icon.ico --add-data "engine\icon.ico;." --add-data "engine\known_slots.json;." ^
  --paths engine --hidden-import awc_patch --hidden-import awc_index --hidden-import awc_extract ^
  --hidden-import radioswap --hidden-import listen --hidden-import soundcard --hidden-import numpy ^
  --collect-data soundcard --add-binary "%FFMPEG%;." --distpath dist --workpath build\work --specpath build engine\gui.py
echo.
echo Done: dist\GTA 6 Radio Swap.exe
pause
