@echo off
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -STA -File "%~dp0installer\Install-LiveDebug.ps1" -SourceDir "%~dp0"
