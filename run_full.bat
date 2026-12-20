@echo off
rem Example: full run on the AgentDVR media folder with a paid key in GEMINI_API_KEY_PAID. Edit the paths/options.
cd /d %~dp0
.venv\Scripts\python -u wildlife.py run --videos "C:\Program Files\Agent\Media\WebServerRoot\Media\video" --subfolders --out output --key-env GEMINI_API_KEY_PAID --rpm 30 --yes >> output\run.log 2>&1
