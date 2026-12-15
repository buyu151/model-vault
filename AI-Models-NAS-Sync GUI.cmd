@echo off
rem Opens the AI Models NAS Sync window. Keep this file next to the two .ps1 files.
start "" powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -WindowStyle Hidden -File "%~dp0AI-Models-NAS-Sync-GUI.ps1"
