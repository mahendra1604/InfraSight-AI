@echo off
rem InfraSight AI reader: reads the hosted server's uploads with the local Ollama models.
rem Settings in .env: INFRASIGHT_SERVER, WORKER_KEY. Close this window to stop it.
title InfraSight AI reader
cd /d "%~dp0backend"
"%~dp0.venv\Scripts\python.exe" -m app.worker
if errorlevel 1 pause
