@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Public-Access.ps1" -Action start
pause
