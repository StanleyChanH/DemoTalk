"""McpManager：进程级管理多个 MCP server 连接，把 tools 注册进 ToolRegistry。

除注册工具外，记录每个 server 的连接结果（ServerStatus），供 /mcp/status 端点透出，
让「哪个 server 挂了 / 为什么 / 注册了哪些工具」可观测。
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field

from .. import config
from ..tools.registry import ToolRegistry
from .adapter import McpToolAdapter
from .client import McpClient
from .config import ServerConfig, ServerConfigError

log = logging.getLogger("demotalk.mcp")

# /mcp/status 的 error 字段脱敏：剥离 URL（SSE/streamable_http 的连接异常常嵌完整 URL，
# 而部分部署的 URL 路径段即访问凭证，不能经无鉴权端点回显）
_URL_RE = re.compile(r"https?://\S+")


def _sanitize_text(s: str) -> str:
    """统一脱敏：剥 URL + 截断（连接失败与配置错误共用，行为一致）。"""
    return _URL_RE.sub("[url]", s)[:300]


def _sanitize_error(e: BaseException) -> str:
    return _sanitize_text(str(e))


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

    async def load_all(
        self,
        configs: list[ServerConfig],
        config_errors: list[ServerConfigError] | None = None,
    ) -> None:
        """并行连所有 server；单个失败/超时跳过（记为 failed），不影响其他。

        每 server 整体限时 MCP_CONNECT_TIMEOUT（连接+initialize+枚举工具），
        避免单个不回包的 server 卡死服务启动。
        配置解析阶段的单 server 错误（config_errors）同样并入 statuses 透出，
        让 /mcp/status 能区分「没配 server」与「配错了」。
        """
        self._statuses = [
            ServerStatus(e.name, "config", "failed", error=_sanitize_text(e.error))
            for e in (config_errors or [])
        ]
        results = await asyncio.gather(
            *(self._load_one(cfg) for cfg in configs),
            return_exceptions=False,
        )
        for clients_adapters_status in results:
            clients, adapters, status = clients_adapters_status
            if status.status == "connected":
                self._clients.extend(clients)
                self._adapters.extend(adapters)
            self._statuses.append(status)

    async def _load_one(
        self, cfg: ServerConfig
    ) -> tuple[list[McpClient], list[McpToolAdapter], "ServerStatus"]:
        """连接单个 server（带整体超时）。失败返回空连接列表 + failed 状态。"""
        client = self._make_client(cfg)
        try:
            clients, adapters, tools = await asyncio.wait_for(
                self._connect_one(client, cfg), timeout=config.MCP_CONNECT_TIMEOUT
            )
            return clients, adapters, ServerStatus(cfg.name, cfg.type, "connected", tools=tools)
        except (asyncio.TimeoutError, TimeoutError):
            log.warning("MCP server %s 连接超时（>%ss），跳过", cfg.name, config.MCP_CONNECT_TIMEOUT)
            await self._safe_close(client)
            return [], [], ServerStatus(
                cfg.name, cfg.type, "failed",
                error=f"连接超时（>{config.MCP_CONNECT_TIMEOUT}s）",
            )
        except Exception as e:
            log.warning("MCP server %s 连接失败，跳过：%s", cfg.name, _sanitize_error(e))
            await self._safe_close(client)
            return [], [], ServerStatus(cfg.name, cfg.type, "failed", error=_sanitize_error(e))

    async def _connect_one(
        self, client: McpClient, cfg: ServerConfig
    ) -> tuple[list[McpClient], list[McpToolAdapter], list[str]]:
        await client.connect()
        tools = await client.list_tools()
        tool_names = [t.name for t in tools]
        adapters = [McpToolAdapter(t, client) for t in tools]
        log.info("MCP server %s 注册了 %d 个工具", cfg.name, len(tools))
        return [client], adapters, tool_names

    @staticmethod
    async def _safe_close(client: McpClient) -> None:
        try:
            await client.close()
        except Exception:
            log.debug("MCP client 关闭异常", exc_info=True)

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
