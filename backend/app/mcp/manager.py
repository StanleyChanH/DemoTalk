"""McpManager：进程级管理多个 MCP server 连接，把 tools 注册进 ToolRegistry。

除注册工具外，记录每个 server 的连接结果（ServerStatus），供 /mcp/status 端点透出，
让「哪个 server 挂了 / 为什么 / 注册了哪些工具」可观测。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ..tools.registry import ToolRegistry
from .adapter import McpToolAdapter
from .client import McpClient
from .config import ServerConfig

log = logging.getLogger("demotalk.mcp")


@dataclass
class ServerStatus:
    """单个 MCP server 的连接结果（供 /mcp/status）。"""

    name: str
    type: str
    status: str  # "connected" | "failed"
    tools: list[str] = field(default_factory=list)  # 已注册工具名（connected 时）
    error: str | None = None  # 失败原因（failed 时）


class McpManager:
    def __init__(self) -> None:
        self._clients: list[McpClient] = []
        self._adapters: list[McpToolAdapter] = []
        self._statuses: list[ServerStatus] = []

    def _make_client(self, cfg: ServerConfig) -> McpClient:
        """工厂方法（便于测试覆盖）。"""
        return McpClient(cfg)

    async def load_all(self, configs: list[ServerConfig]) -> None:
        """连所有 server；单个失败跳过（记为 failed），不影响其他。"""
        self._statuses = []
        for cfg in configs:
            client = self._make_client(cfg)
            try:
                await client.connect()
                tools = await client.list_tools()
            except Exception as e:
                log.warning("MCP server %s 连接失败，跳过：%s", cfg.name, e)
                self._statuses.append(
                    ServerStatus(cfg.name, cfg.type, "failed", error=str(e))
                )
                try:
                    await client.close()
                except Exception:
                    pass
                continue
            tool_names = [t.name for t in tools]
            self._clients.append(client)
            for t in tools:
                self._adapters.append(McpToolAdapter(t, client))
            self._statuses.append(
                ServerStatus(cfg.name, cfg.type, "connected", tools=tool_names)
            )
            log.info("MCP server %s 注册了 %d 个工具", cfg.name, len(tools))

    def register_into(self, registry: ToolRegistry) -> None:
        """把所有 adapter 注册进给定 registry（每 session 调一次），标记来源 mcp。

        命名：MCP tool 用其原始 name（通常已带 server 前缀，如 mcp_howtocook_*），
        调用方需保证跨 server / 与 take_photo 唯一；本方法不做冲突降级。
        """
        for a in self._adapters:
            registry.register(a, source="mcp")

    def has_tools(self) -> bool:
        """是否加载到了可用 MCP 工具（供下发 mcp_available）。"""
        return len(self._adapters) > 0

    def statuses(self) -> list[dict]:
        """每 server 的连接状态（JSON 友好），供 /mcp/status。"""
        return [
            {
                "name": s.name,
                "type": s.type,
                "status": s.status,
                "tools": s.tools,
                "error": s.error,
            }
            for s in self._statuses
        ]

    async def close_all(self) -> None:
        for c in self._clients:
            try:
                await c.close()
            except Exception:
                log.debug("MCP client 关闭异常", exc_info=True)
        self._clients = []
        self._adapters = []
        self._statuses = []


# 进程级单例
mcp_manager = McpManager()
