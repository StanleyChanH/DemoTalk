"""MCP 配置：读取 mcp.json，解析为 ServerConfig 列表（单 server 配错跳过并收集错误）。

错误分两级：
- 全局错误（文件不可读 / JSON 语法错 / mcpServers 结构错）抛 McpConfigError，由调用方
  （main.lifespan）捕获并禁用 MCP——既不静默吞掉，也不让主服务启动失败（MCP 是可选增强）。
- 单 server 错误（type 非法 / 必填字段缺失）跳过该 server 并收集进返回的 errors 列表，
  不拖累其他配置正确的 server（与连接失败「单 server 跳过」的策略对齐），经
  /mcp/status 透出供排障。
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
    type: str  # "sse" | "streamable_http" | "stdio"
    url: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict | None = None


@dataclass
class ServerConfigError:
    """单个 server 的配置解析错误（供 /mcp/status 透出）。"""

    name: str
    error: str


class McpConfigError(ValueError):
    """mcp.json 全局配置错误（文件 / JSON 语法 / mcpServers 结构）。"""


def _parse_one(name: str, cfg: dict) -> ServerConfig:
    """校验并解析单个 server 配置；字段错误抛 ValueError（由调用方转为 ServerConfigError，
    与全局性的 McpConfigError 区分语义）。"""
    t = cfg.get("type", "sse")
    if t not in ("sse", "streamable_http", "stdio"):
        raise ValueError(
            f"MCP server '{name}' 的 type 非法：{t!r}（仅支持 'sse' / 'streamable_http' / 'stdio'）"
        )
    if t in ("sse", "streamable_http"):
        url = cfg.get("url")
        if not url:
            raise ValueError(f"MCP server '{name}'（{t}）缺少必填字段 url")
        if not isinstance(url, str):
            raise ValueError(f"MCP server '{name}' 的 url 必须是字符串")
    if t == "stdio":
        command = cfg.get("command")
        if not command:
            raise ValueError(f"MCP server '{name}'（stdio）缺少必填字段 command")
        if not isinstance(command, str):
            raise ValueError(f"MCP server '{name}' 的 command 必须是字符串")
    args = cfg.get("args")
    if args is not None:
        # args 元素非 str 会让 stdio 启动期抛底层 TypeError，错误信息难定位——前置校验
        if not isinstance(args, list) or not all(isinstance(x, str) for x in args):
            raise ValueError(f"MCP server '{name}' 的 args 必须是字符串数组")
    env = cfg.get("env")
    if env is not None:
        if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
            raise ValueError(f"MCP server '{name}' 的 env 必须是字符串到字符串的对象")
    return ServerConfig(
        name=name,
        type=t,
        url=cfg.get("url"),
        command=cfg.get("command"),
        args=args,
        env=env,
    )


def load_mcp_config(path: str) -> tuple[list[ServerConfig], list[ServerConfigError]]:
    """读 mcp.json，返回 (可用 servers, 单 server 配置错误列表)。

    - 文件不存在：log.warning 指明绝对路径，返回 ([], [])（既可能是路径写错，也可能确实没配 server）。
    - 全局错误（JSON 语法 / mcpServers 非对象）抛 McpConfigError。
    - 单 server 配置非对象 / type 非法 / 必填字段缺失：跳过该 server，错误进列表，
      其余 server 照常解析——一个 typo 不再让所有 server 一起失效。
    """
    p = Path(path)
    if not p.exists():
        log.warning(
            "MCP 配置文件不存在：%s（MCP_CONFIG_FILE 指向），将不加载任何 MCP server",
            p.resolve(),
        )
        return [], []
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
    errors: list[ServerConfigError] = []
    for name, cfg in raw.items():
        if cfg is None:
            errors.append(ServerConfigError(name, "配置为 null，请填写对象（含 type/url 等）"))
            continue
        if not isinstance(cfg, dict):
            errors.append(ServerConfigError(
                name, f"配置必须是对象，当前是 {type(cfg).__name__}"))
            continue
        try:
            servers.append(_parse_one(name, cfg))
        except ValueError as e:
            errors.append(ServerConfigError(name, str(e)))
    if errors:
        names = ", ".join(e.name for e in errors)
        log.warning("MCP 配置错误（跳过 %d 个 server，其余照常加载）：%s", len(errors), names)
    return servers, errors
