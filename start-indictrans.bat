@echo off
rem Starts the local IndicTrans2 translation service in WSL (see README).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start.ps1" -Only indictrans
