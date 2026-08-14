"""McpToolAdapter：把单个 MCP tool 包装成 Tool 协议，复用 tool-calling 循环。"""
from __future__ import annotations

import asyncio

from .. import config
from ..tools.base import Tool, ToolContext, ToolResult


class McpToolAdapter:
    """实现 Tool 协议。schema 取自 MCP tool；execute 转发给共享的 McpClient。"""

    def __init__(self, mcp_tool, client) -> None:
        self._tool = mcp_tool
        self._client = client

    @property
    def schema(self) -> dict:
        return {
            "name": self._tool.name,
            "description": self._tool.description or f"MCP tool {self._tool.name}",
            "parameters": self._tool.inputSchema or {"type": "object", "properties": {}},
        }

    async def execute(self, ctx: ToolContext) -> ToolResult:
        try:
            text = await self._client.call_tool(self._tool.name, ctx.args)
        except (TimeoutError, asyncio.TimeoutError):
            # MCP_TOOL_TIMEOUT 超时：返回明确文案而非异常堆栈，让模型知道可稍后重试
            # （3.11+ 两者同义；3.10 中 asyncio.TimeoutError 独立，需并列捕获）
            return ToolResult(
                text=f"工具执行超时（>{config.MCP_TOOL_TIMEOUT}s），本次调用已放弃，请直接回答或稍后再试。"
            )
        return ToolResult(text=text)
