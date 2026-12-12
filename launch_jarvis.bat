@echo off
cd /d "%~dp0"
set OPENBLAS_NUM_THREADS=1
set OMP_NUM_THREADS=1
if not exist ".venv\Scripts\python.exe" (
    echo JARVIS Python environment is missing from this folder.
    pause
    exit /b 1
)
echo Starting JARVIS with Administrator access. Approve the Windows UAC prompt.
".venv\Scripts\python.exe" main.py %*
if errorlevel 1 (
    echo JARVIS could not start. Check jarvis.log for details.
    pause
    exit /b 1
)
