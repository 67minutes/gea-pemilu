@echo off
rem Load the committee's NIM/password spreadsheet into the live database and create committee
rem accounts admin1-admin20 (their passwords are saved next to the spreadsheet).
rem Double-click, or drag the .xlsx onto this file. Asks for the Render database URL; nothing is saved
rem until you type YES after the dry run.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\import_voters.ps1" %1
echo.
pause
