@echo off
rem Creates a daily 07:00 task (runs only while the user is logged on; a disconnected RDP session counts).
rem Run once from the project folder:  schedule_task.bat
schtasks /create /tn WildlifeDaily /sc daily /st 07:00 /f /tr "\"%~dp0task_start.bat\""
