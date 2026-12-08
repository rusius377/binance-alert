@echo off
chcp 65001 >nul
cd /d "%~dp0"
python binance_alert.py
pause
