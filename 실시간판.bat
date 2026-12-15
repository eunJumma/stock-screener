@echo off
chcp 65001 >nul
title 실시간판 - 이 창을 닫으면 멈춰요
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
python live_server.py
if errorlevel 1 pause
