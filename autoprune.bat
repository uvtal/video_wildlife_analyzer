@echo off
cd /d %~dp0
.venv\Scripts\python -u autoprune.py >> output\autoprune.log 2>&1
