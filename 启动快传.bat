@echo off
title QuickTransfer
cd /d "%~dp0"
python quicktransfer.py
if errorlevel 1 pause
