@echo off
cd /d %~dp0
.venv\Scripts\python -u session.py >> output\session.log 2>&1
