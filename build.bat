@echo off
rem Builds dist\QuickTalk\QuickTalk.exe and a zip to share. Needs Python 3.12 (python.org).
cd /d "%~dp0"
set PY=py -3.12
%PY% -V >nul 2>nul || set PY=python
if not exist ".venv-build\Scripts\python.exe" (%PY% -m venv .venv-build || (echo Could not create .venv-build & pause & exit /b 1))
".venv-build\Scripts\python.exe" -m pip install --disable-pip-version-check -q "pip>=24,<26.2"
".venv-build\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt -r requirements-dev.txt || (echo Install failed & pause & exit /b 1)
rem AMD / Intel graphics cards: the same onnxruntime, built with DirectML
".venv-build\Scripts\python.exe" -m pip uninstall -y -q onnxruntime
".venv-build\Scripts\python.exe" -m pip install --disable-pip-version-check -q "onnxruntime-directml==1.24.4" || (echo DirectML install failed & pause & exit /b 1)
".venv-build\Scripts\python.exe" -m pytest -q tests || (echo Tests failed, not building. & pause & exit /b 1)
".venv-build\Scripts\python.exe" -m PyInstaller --noconfirm --clean packaging\quicktalk.spec || (echo Build failed & pause & exit /b 1)
"dist\QuickTalk\QuickTalk.exe" selftest || (echo The exe is missing something, see above. & pause & exit /b 1)
for /f %%v in ('".venv-build\Scripts\python.exe" -c "import quicktalk;print(quicktalk.__version__)"') do set VER=%%v
powershell.exe -NoProfile -Command "Compress-Archive -Path 'dist\QuickTalk' -DestinationPath 'dist\QuickTalk-%VER%-windows.zip' -Force"
echo.
echo Done: dist\QuickTalk\QuickTalk.exe  and  dist\QuickTalk-%VER%-windows.zip
pause
