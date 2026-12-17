"""A small Meko MCP client using only the standard library.

Meko serves its tools over MCP Streamable HTTP. Local Meko answers every POST
with JSON; Meko Cloud may answer with an event stream. Both are handled here.

Configuration:
  MEKO_MCP_URL   default http://127.0.0.1:7777/mcp (local `meko start`)
                 Meko Cloud: https://mcp.mekodata.ai/mcp
  MEKO_API_KEY   bearer token. For local Meko it is read from `meko token --json`
                 when unset.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

DEFAULT_URL = "http://127.0.0.1:7777/mcp"
PROTOCOL = "2025-06-18"


class MekoError(RuntimeError):
    pass


def _local_token() -> str:
    exe = shutil.which("meko") or os.path.expanduser("~/.local/bin/meko")
    try:
        out = subprocess.check_output([exe, "token", "--json"], stderr=subprocess.DEVNULL, timeout=20)
        return json.loads(out)["token"]
    except Exception as exc:  # noqa: BLE001
        raise MekoError(
            "No MEKO_API_KEY and `meko token --json` failed. Start local Meko with "
            "`meko start`, or set MEKO_MCP_URL and MEKO_API_KEY for Meko Cloud."
        ) from exc


class Meko:
    """Calls Meko MCP tools and returns the parsed JSON reply."""

    def __init__(self, url: str | None = None, token: str | None = None, timeout: float = 120):
        self.url = url or os.environ.get("MEKO_MCP_URL", DEFAULT_URL)
        self.token = token or os.environ.get("MEKO_API_KEY") or _local_token()
        self.timeout = timeout
        self._id = 0
        self.calls: list[str] = []  # tool names called, for the audit footer

    # -- transport -------------------------------------------------------
    def _post(self, method: str, params: dict) -> dict:
        self._id += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}).encode()
        req = urllib.request.Request(
            self.url,
            data=body,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": PROTOCOL,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raise MekoError(f"Meko HTTP {exc.code}: {exc.read()[:300]!r}") from exc
        except urllib.error.URLError as exc:
            raise MekoError(f"Cannot reach Meko at {self.url}: {exc.reason}") from exc
        if "text/event-stream" in ctype:
            data_lines = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
            msgs = [json.loads(d) for d in data_lines if d]
            msg = next((m for m in msgs if m.get("id") == self._id), msgs[-1] if msgs else {})
        else:
            msg = json.loads(raw)
        if "error" in msg:
            raise MekoError(f"{method}: {msg['error']}")
        return msg.get("result", {})

    def call(self, tool: str, **args: Any) -> Any:
        args = {k: v for k, v in args.items() if v is not None}
        self.calls.append(tool)
        result = self._post("tools/call", {"name": tool, "arguments": args})
        text = "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        try:
            data = json.loads(text) if text else {}
        except json.JSONDecodeError:
            data = {"text": text}
        if result.get("isError") or (isinstance(data, dict) and data.get("error")):
            raise MekoError(f"{tool}: {text[:400]}")
        return data

    def memory_history(self, memory_id: str, datapack_id: str) -> list[dict]:
        """Every version of a memory (ADD, then each UPDATE), from Meko's REST API. No MCP tool lists it yet."""
        base = self.url.rsplit("/mcp", 1)[0] + "/api/v1"
        req = urllib.request.Request(f"{base}/memories/{memory_id}/history?datapack_id={datapack_id}",
                                     headers={"Authorization": f"Bearer {self.token}"})
        self.calls.append("memory_history (REST)")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return (json.loads(resp.read()).get("data") or {}).get("history") or []
        except (urllib.error.URLError, ValueError) as exc:  # say so: a missing track record must be visible
            print(f"[meko] memory history for {memory_id[:8]} unavailable: {exc}", file=sys.stderr)
            return []

    def tools(self) -> list[str]:
        return [t["name"] for t in self._post("tools/list", {}).get("tools", [])]

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def put_artifact(self, conversation_id: str, filename: str, data: bytes, content_type: str, **kw) -> dict:
        return self.call(
            "artifact_put",
            conversation_id=conversation_id,
            filename=filename,
            content_type=content_type,
            content_base64=base64.b64encode(data).decode(),
            **kw,
        )

    def get_artifact(self, conversation_id: str, content_hash: str, **kw) -> bytes:
        rep = self.call("artifact_get", conversation_id=conversation_id, content_hash=content_hash, **kw)
        return base64.b64decode(rep["content_base64"])
