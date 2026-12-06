@echo off
rem Turn the committee's NIM/password spreadsheet into a block to paste into the Render Shell of
rem gea-voting. Pasting it saves the voters and creates committee accounts admin1-admin20 (their
rem passwords are saved next to the spreadsheet). Double-click, or drag the .xlsx onto this file.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\import_voters.ps1" %1
echo.
pause
