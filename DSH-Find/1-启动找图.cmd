@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0"
"%~dp0app\python\python.exe" -B -X utf8 "%~dp0app\engine\launch.py" "%~1"
if errorlevel 1 pause
popd
