#!/bin/zsh
cd "$(dirname "$0")"

for f in .mcp_server.pid .mcp_tunnel.pid; do
  if [ -f "$f" ]; then
    kill "$(cat "$f")" 2>/dev/null || true
    rm -f "$f"
  fi
done

pkill -f "local_gemini_mcp.py" 2>/dev/null || true
pkill -f "cloudflared tunnel" 2>/dev/null || true

echo "Gemini MCP server and Cloudflare Tunnel stopped."
