@echo off
rem Avvia il bot col supervisore. Lo usa anche l'avvio automatico.
cd /d "%~dp0.."
".venv\Scripts\python.exe" -m ops.supervisor %*
