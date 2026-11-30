#!/bin/zsh
cd "$(dirname "$0")"

if [ ! -f "workspaces.json" ]; then
  echo "[ERROR] workspaces.json not found. Copy workspaces.example.json to workspaces.json first."
  exit 1
fi

echo "[1/2] Starting local MCP server..."
python3 local_gemini_mcp.py --config workspaces.json --port 8787 > mcp_server.log 2>&1 &
echo $! > .mcp_server.pid
sleep 2

echo "[2/2] Starting Cloudflare Tunnel..."
cloudflared tunnel --url http://127.0.0.1:8787 > mcp_tunnel.log 2>&1 &
echo $! > .mcp_tunnel.pid
sleep 4

echo "============================================================"
grep "PIN" mcp_server.log || cat mcp_server.log
TUNNEL_URL=$(grep -oE "https://[a-zA-Z0-9-]+\.trycloudflare\.com" mcp_tunnel.log | head -n 1)
echo "  MCP endpoint : ${TUNNEL_URL}/mcp"
echo "============================================================"
echo "Run stop_mcp.command to shut everything down."
