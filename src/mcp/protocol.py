"""Minimal stateless MCP (Streamable HTTP, JSON responses) for read-only tools."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from src.mcp.periods import ToolError
from src.mcp.tools import BREAKDOWNS, DEFAULT_ROWS, MAX_ROWS, NOTE, AdsTools

LOGGER = logging.getLogger(__name__)

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_RANGE = {
    "account": {"type": "string", "description": "帳號名稱或 ID，例如 list_accounts 回傳的名稱"},
    "start_date": {"type": "string", "description": "開始日期 YYYY-MM-DD（含）"},
    "end_date": {"type": "string", "description": "結束日期 YYYY-MM-DD（含）"},
}
_COMPARE = {
    "type": "boolean",
    "description": "是否附上前一期，預設 true。整月會比前一個月，其他期間比前面相同天數。",
}
_LIMIT = {
    "type": "integer",
    "minimum": 1,
    "maximum": MAX_ROWS,
    "description": f"最多幾列，預設 {DEFAULT_ROWS}",
}


def _tool(name: str, title: str, description: str, extra: dict[str, Any] | None) -> dict[str, Any]:
    """Build one tool definition; ``extra=None`` means the tool takes no input."""
    schema: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}
    if extra is not None:
        schema["properties"] = _RANGE | extra
        schema["required"] = list(_RANGE)
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": schema,
        "annotations": _READ_ONLY,
    }


TOOLS = [
    _tool(
        "list_accounts",
        "列出廣告帳號",
        "列出 OudSeed 已同步的 Google Ads 和 Meta 廣告帳號、幣別，以及資料到哪一天。",
        None,
    ),
    _tool(
        "get_performance",
        "查廣告成效",
        "查一個帳號在指定期間的花費、曝光、點擊、CPC、轉換、CPA，並和前一期比較。"
        "breakdown 可以拆成每天、廣告活動、廣告群組（廣告組合）或廣告。",
        {
            "compare": _COMPARE,
            "breakdown": {"type": "string", "enum": list(BREAKDOWNS)},
            "limit": _LIMIT,
        },
    ),
    _tool(
        "get_conversions",
        "查各項轉換",
        "查每一種轉換動作的次數和每次成本，例如 LINE 點擊、加入詢價車、加入購物車、購買。",
        {"compare": _COMPARE},
    ),
    _tool(
        "get_search_terms",
        "查關鍵字與搜尋字詞",
        "只適用 Google Ads。kind=keyword 是投放的關鍵字，kind=search_term 是使用者實際搜尋的字。",
        {
            "kind": {"type": "string", "enum": ["keyword", "search_term"]},
            "sort_by": {"type": "string", "enum": ["spend", "clicks", "conversions"]},
            "limit": _LIMIT,
        },
    ),
]
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


def handle_message(
    message: Any, tools: AdsTools, dumps: Callable[[Any], str]
) -> tuple[int, dict[str, Any] | None]:
    """Handle one JSON-RPC message and return ``(http_status, body)``."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return 400, _error(None, -32600, "Invalid request")
    method, message_id = message.get("method"), message.get("id")
    if message_id is None or not method:
        return 202, None  # Notifications and responses need no reply.
    params = message.get("params")
    params = params if isinstance(params, dict) else {}

    if method == "initialize":
        asked = params.get("protocolVersion")
        version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return 200, _result(
            message_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "oudseed-ads",
                    "title": "OudSeed 廣告數據",
                    "version": "1.0.0",
                },
                "instructions": NOTE,
            },
        )
    if method == "ping":
        return 200, _result(message_id, {})
    if method == "tools/list":
        return 200, _result(message_id, {"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        if name not in _SCHEMAS:
            return 200, _error(message_id, -32602, "Unknown tool")
        return 200, _result(message_id, _call(name, params.get("arguments"), tools, dumps))
    return 200, _error(message_id, -32601, "Method not found")


def _call(
    name: str, arguments: Any, tools: AdsTools, dumps: Callable[[Any], str]
) -> dict[str, Any]:
    try:
        checked = _check_arguments(name, {} if arguments is None else arguments)
        payload = getattr(tools, name)(**checked)
    except ToolError as exc:
        return _text(str(exc), is_error=True)
    except Exception as exc:  # noqa: BLE001 - never leak query text or ids to the client
        LOGGER.error("event=mcp_tool_failed tool=%s error_type=%s", name, type(exc).__name__)
        return _text("讀取失敗，請稍後再試。", is_error=True)
    return _text(dumps(payload))


def _check_arguments(name: str, arguments: Any) -> dict[str, Any]:
    """Reject unknown, missing or mistyped arguments with a readable message."""
    if not isinstance(arguments, dict):
        raise ToolError("arguments 格式錯誤。")
    properties = _SCHEMAS[name]["properties"]
    unknown = sorted(set(arguments) - set(properties))
    if unknown:
        raise ToolError(f"不支援的參數：{'、'.join(unknown)}")
    missing = [key for key in _SCHEMAS[name].get("required", []) if not arguments.get(key)]
    if missing:
        raise ToolError(f"缺少參數：{'、'.join(missing)}")
    if not isinstance(arguments.get("compare", True), bool):
        raise ToolError("compare 只能是 true 或 false。")
    return {key: value for key, value in arguments.items() if value is not None}


def _text(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _result(message_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _error(message_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}
