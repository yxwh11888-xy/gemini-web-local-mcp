@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist "workspaces.json" (
  echo [ERROR] workspaces.json not found. Copy workspaces.example.json to workspaces.json first.
  pause
  exit /b 1
)

echo [1/2] Starting local MCP server...
start "Gemini-MCP-Server" cmd /k python local_gemini_mcp.py --config workspaces.json --port 8787
timeout /t 2 /nobreak >nul

echo [2/2] Starting Cloudflare Tunnel...
start "Gemini-MCP-Tunnel" cmd /k cloudflared tunnel --url http://127.0.0.1:8787

echo.
echo Two windows opened:
echo   - Gemini-MCP-Server : shows your 6-digit PIN
echo   - Gemini-MCP-Tunnel : shows https://xxx.trycloudflare.com  (append /mcp)
echo.
echo Double-click stop_mcp.bat to shut everything down.
pause
