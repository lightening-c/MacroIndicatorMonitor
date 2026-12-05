@echo off
cd /d "%~dp0"
echo ============================================
echo   Indicator Monitor - Starting Server
echo   http://localhost:4321
echo   Close this window to stop the server
echo ============================================
echo.
python "%~dp0server.py"
pause
