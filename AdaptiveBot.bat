@echo off
rem Apre l'app. Chiudere la finestra non ferma il bot.
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" -m app %*
