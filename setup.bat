@echo off
title Vertex Docs Setup
rem One-time setup. Add -WithIndicTrans2 -WithOcrLanguages -WithSpeech for the optional parts, e.g.
rem   setup.bat -WithIndicTrans2 -WithOcrLanguages
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\setup.ps1" %*
pause
