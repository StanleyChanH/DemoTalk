"""MCP 配置：读取 mcp.json，解析为 ServerConfig 列表。

配置错误（JSON 语法 / 结构 / 必填字段缺失 / type 非法）抛 McpConfigError，由调用方
（main.lifespan）捕获并禁用 MCP——既不静默吞掉，也不让主服务启动失败（MCP 是可选增强）。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("demotalk.mcp")


@dataclass
class ServerConfig:
    name: str
    type: str  # "sse" | "stdio"
    url: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict | None = None


class McpConfigError(ValueError):
    """mcp.json 配置错误（语法 / 结构 / 必填字段缺失 / type 非法）。"""


def load_mcp_config(path: str) -> list[ServerConfig]:
    """读 mcp.json。

    - 文件不存在：log.warning 指明绝对路径，返回 []（既可能是路径写错，也可能确实没配 server）。
    - 配置错误抛 McpConfigError，由调用方决定处理方式（main.lifespan 捕获后禁用 MCP，
      但不崩主服务）。校验项：JSON 语法、mcpServers 为对象、单 server 配置为对象、
      type ∈ {sse, stdio}、sse 必有 url、stdio 必有 command。
    """
    p = Path(path)
    if not p.exists():
        log.warning(
            "MCP 配置文件不存在：%s（MCP_CONFIG_FILE 指向），将不加载任何 MCP server",
            p.resolve(),
        )
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        raise McpConfigError(f"mcp.json 解析失败（{p}）：{e}") from e

    raw = data.get("mcpServers", {}) or {}
    if not isinstance(raw, dict):
        raise McpConfigError(
            f"mcp.json 的 mcpServers 必须是对象，当前是 {type(raw).__name__}"
        )

    servers: list[ServerConfig] = []
    for name, cfg in raw.items():
        cfg = cfg or {}
        if not isinstance(cfg, dict):
            raise McpConfigError(
                f"MCP server '{name}' 的配置必须是对象，当前是 {type(cfg).__name__}"
            )
        t = cfg.get("type", "sse")
        if t not in ("sse", "streamable_http", "stdio"):
            raise McpConfigError(
                f"MCP server '{name}' 的 type 非法：{t!r}（仅支持 'sse' / 'streamable_http' / 'stdio'）"
            )
        if t in ("sse", "streamable_http") and not cfg.get("url"):
            raise McpConfigError(f"MCP server '{name}'（{t}）缺少必填字段 url")
        if t == "stdio" and not cfg.get("command"):
            raise McpConfigError(f"MCP server '{name}'（stdio）缺少必填字段 command")
        servers.append(ServerConfig(
            name=name,
            type=t,
            url=cfg.get("url"),
            command=cfg.get("command"),
            args=cfg.get("args"),
            env=cfg.get("env"),
        ))
    return servers
