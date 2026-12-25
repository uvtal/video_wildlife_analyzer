@echo off
rem Called by Task Scheduler: starts session.bat as a detached process (see launch.ps1).
set P=%~dp0
powershell -NoProfile -ExecutionPolicy Bypass -File "%P%launch.ps1" -bat "%P%session.bat" -out "%P%output\session_launch.log"
