#!/bin/sh
# Ask an off-the-shelf MCP client (Claude Code) about the incidents, using only Meko's tools.
# The Meko token goes into a private temp file and is deleted afterwards; nothing is written to the repo.
set -eu
Q="${1:-In the Meko datapack named incident-trail: for incident INC-106 on shipping-api, why did the agents not roll back the deploy, which team lesson did they reject and why, and who approved the fix? Cite Meko message or memory ids. At most 6 short lines.}"
CFG=$(mktemp)
trap 'rm -f "$CFG"' EXIT
chmod 600 "$CFG"
TOKEN=$(meko token --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
printf '{"mcpServers":{"meko":{"type":"http","url":"%s","headers":{"Authorization":"Bearer %s"}}}}' \
  "${MEKO_MCP_URL:-http://127.0.0.1:7777/mcp}" "$TOKEN" > "$CFG"
claude -p "$Q" --mcp-config "$CFG" --strict-mcp-config --allowedTools "mcp__meko__*"
