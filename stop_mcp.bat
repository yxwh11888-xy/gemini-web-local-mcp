@echo off
chcp 65001 >nul
echo Stopping Gemini MCP server and Cloudflare Tunnel...

taskkill /FI "WINDOWTITLE eq Gemini-MCP-Server*" /T /F >nul 2>&1
taskkill /FI "WINDOWTITLE eq Gemini-MCP-Tunnel*" /T /F >nul 2>&1

rem Processes started hidden or detached have no matching window title,
rem so also match by command line. This is the reliable path.
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*local_gemini_mcp.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1

taskkill /IM cloudflared.exe /F >nul 2>&1

echo Done. Public entry is closed.
pause
