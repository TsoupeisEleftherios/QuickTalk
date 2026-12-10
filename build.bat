@echo off
rem Builds dist\Dolmetscher\Dolmetscher.exe and a zip to share. Needs Python 3.12 (python.org).
cd /d "%~dp0"
set PY=py -3.12
%PY% -V >nul 2>nul || set PY=python
if not exist ".venv-build\Scripts\python.exe" (%PY% -m venv .venv-build || (echo Could not create .venv-build & pause & exit /b 1))
".venv-build\Scripts\python.exe" -m pip install --disable-pip-version-check -q "pip>=24,<26.2"
".venv-build\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt -r requirements-dev.txt || (echo Install failed & pause & exit /b 1)
".venv-build\Scripts\python.exe" -m pytest -q tests || (echo Tests failed, not building. & pause & exit /b 1)
".venv-build\Scripts\python.exe" -m PyInstaller --noconfirm --clean packaging\dolmetscher.spec || (echo Build failed & pause & exit /b 1)
"dist\Dolmetscher\Dolmetscher.exe" selftest || (echo The exe is missing something, see above. & pause & exit /b 1)
for /f %%v in ('".venv-build\Scripts\python.exe" -c "import dolmetscher;print(dolmetscher.__version__)"') do set VER=%%v
powershell.exe -NoProfile -Command "Compress-Archive -Path 'dist\Dolmetscher' -DestinationPath 'dist\Dolmetscher-%VER%-windows.zip' -Force"
echo.
echo Done: dist\Dolmetscher\Dolmetscher.exe  and  dist\Dolmetscher-%VER%-windows.zip
pause
