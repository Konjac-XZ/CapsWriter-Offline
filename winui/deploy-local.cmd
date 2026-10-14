@echo off
if exist "%~dp0..\.venv\Scripts\python.exe" (
    "%~dp0..\.venv\Scripts\python.exe" "%~dp0..\scripts\provision_silero_vad.py"
    if errorlevel 1 echo WARNING: Silence preprocessing is unavailable until the model is provisioned.
)
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy-local.ps1" %*
