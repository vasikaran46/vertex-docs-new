@echo off
title Vertex Docs Launcher
rem Starts Ollama, IndicTrans2 (WSL), the backend and the frontend. First time: run setup.bat.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start.ps1"
pause
