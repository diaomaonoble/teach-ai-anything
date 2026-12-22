@echo off
chcp 65001 >nul
cd /d "%~dp0src"
python launch_app.py
if errorlevel 1 pause
