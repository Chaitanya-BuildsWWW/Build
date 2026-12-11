@echo off
title EDI Project 24/7 Service (Windows + GitHub)
cd /d "C:\edi-project"

if not exist "logs" mkdir "logs"

:loop
echo [%date% %time%] Checking GitHub for updates... >> "logs\runner.log"
git pull origin main >> "logs\runner.log" 2>&1

REM Uncomment the line below matching your stack if dependencies change on GitHub:
REM call npm install >> "logs\runner.log" 2>&1
REM pip install -r requirements.txt >> "logs\runner.log" 2>&1

echo [%date% %time%] Starting EDI project... >> "logs\runner.log"

REM Replace the line below with your actual start command:
REM Node.js: call npm start >> "logs\app.log" 2>&1
REM Python:  python main.py >> "logs\app.log" 2>&1
REM Java:    java -jar edi-app.jar >> "logs\app.log" 2>&1
python main.py >> "logs\app.log" 2>&1

echo [%date% %time%] Process exited with code %errorlevel%. Restarting in 10s... >> "logs\runner.log"
timeout /t 10 /nobreak >nul
goto loop