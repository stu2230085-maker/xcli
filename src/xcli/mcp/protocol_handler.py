"""MCP Streamable HTTP (JSON-RPC 2.0) プロトコルディスパッチャ & セッション管理"""

from __future__ import annotations

import json
import secrets
import threading
import time
from typing import Any

from xcli import __version__
from xcli.mcp.tools import McpToolRegistry

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SESSION_TTL_SEC = 24 * 3600
MAX_SESSIONS = 256


class McpProtocolDispatcher:
    """単一プロセス内で MCP JSON-RPC メッセージを解釈し McpToolRegistry へディスパッチする"""

    def __init__(self, tools: McpToolRegistry) -> None:
        self.tools = tools
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}

    def create_session(self) -> str:
        sid = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self._lock:
            self._purge_sessions(now)
            if len(self._sessions) >= MAX_SESSIONS:
                oldest = min(self._sessions, key=self._sessions.get)  # type: ignore[arg-type]
                del self._sessions[oldest]
            self._sessions[sid] = now + SESSION_TTL_SEC
        return sid

    def touch_session(self, sid: str | None) -> bool:
        if not sid:
            return False
        now = time.monotonic()
        with self._lock:
            self._purge_sessions(now)
            if sid in self._sessions:
                self._sessions[sid] = now + SESSION_TTL_SEC
                return True
        return False

    def delete_session(self, sid: str | None) -> bool:
        if not sid:
            return False
        with self._lock:
            return self._sessions.pop(sid, None) is not None

    def _purge_sessions(self, now: float) -> None:
        expired = [k for k, exp in self._sessions.items() if exp < now]
        for k in expired:
            del self._sessions[k]

    def handle_post_jsonrpc(
        self,
        raw_body: bytes,
        session_id: str | None,
    ) -> tuple[int, dict[str, str], bytes]:
        """POST /mcp の JSON-RPC 2.0 ボディを処理し (status_code, extra_headers, response_bytes) を返す"""
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            err = self._rpc_error(None, -32700, "Parse error")
            return 400, {}, json.dumps(err).encode("utf-8")

        extra_headers: dict[str, str] = {}

        if isinstance(payload, list):
            if not payload:
                err = self._rpc_error(None, -32600, "Invalid Request: empty batch")
                return 400, {}, json.dumps(err).encode("utf-8")
            responses: list[dict[str, Any]] = []
            new_sid = session_id
            for item in payload:
                resp_obj, created_sid = self._handle_single_message(item, new_sid)
                if created_sid:
                    new_sid = created_sid
                if resp_obj is not None:
                    responses.append(resp_obj)
            if new_sid:
                extra_headers["Mcp-Session-Id"] = new_sid
            if not responses:
                return 202, extra_headers, b""
            return 200, extra_headers, json.dumps(responses, ensure_ascii=False).encode("utf-8")

        if isinstance(payload, dict):
            resp_obj, created_sid = self._handle_single_message(payload, session_id)
            active_sid = created_sid or session_id
            if active_sid:
                extra_headers["Mcp-Session-Id"] = active_sid
            if resp_obj is None:
                return 202, extra_headers, b""
            return 200, extra_headers, json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")

        err = self._rpc_error(None, -32600, "Invalid Request")
        return 400, {}, json.dumps(err).encode("utf-8")

    def _handle_single_message(
        self,
        msg: Any,
        session_id: str | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            msg_id = msg.get("id") if isinstance(msg, dict) else None
            return self._rpc_error(msg_id, -32600, "Invalid JSON-RPC 2.0 message"), None

        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if not isinstance(method, str) or not method:
            if not has_id:
                return None, None
            return self._rpc_error(req_id, -32600, "Missing method"), None

        # Notification (id を持たない通知メッセージ: notifications/initialized 等)
        if not has_id:
            self.touch_session(session_id)
            return None, None

        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
            negotiated_ver = (
                client_ver
                if client_ver in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            new_sid = self.create_session()
            result = {
                "protocolVersion": negotiated_ver,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": "xcli-mcp",
                    "version": __version__,
                },
                "instructions": (
                    f"xcli MCP server running in '{self.tools.mode}' mode. "
                    "Use x_list_posts / x_list_user_posts / x_list_bookmarks / x_get_post_stats to inspect X posts, and "
                    "x_create_post / x_save_draft to draft or publish posts."
                ),
            }
            return self._rpc_result(req_id, result), new_sid

        self.touch_session(session_id)

        if method == "ping":
            return self._rpc_result(req_id, {}), None

        if method == "tools/list":
            return self._rpc_result(req_id, {"tools": self.tools.list_tools()}), None

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments")
            if not tool_name:
                return self._rpc_error(req_id, -32602, "Missing tool name"), None
            if tool_args is not None and not isinstance(tool_args, dict):
                return self._rpc_error(req_id, -32602, "Tool arguments must be an object"), None
            call_res = self.tools.call_tool(tool_name, tool_args)
            return self._rpc_result(req_id, call_res), None

        if method == "resources/list":
            return self._rpc_result(req_id, {"resources": []}), None

        if method == "resources/templates/list":
            return self._rpc_result(req_id, {"resourceTemplates": []}), None

        if method == "prompts/list":
            return self._rpc_result(req_id, {"prompts": []}), None

        return self._rpc_error(req_id, -32601, f"Method not found: {method}"), None

    @staticmethod
    def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }
