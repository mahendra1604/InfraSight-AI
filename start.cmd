@echo off
rem InfraSight AI: double-click to start (runs start.ps1 without changing the PowerShell execution policy).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
if errorlevel 1 pause
