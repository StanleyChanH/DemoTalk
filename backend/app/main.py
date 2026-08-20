"""FastAPI 后端入口：纯 WebSocket 实时语音助手 API（/ws + /healthz + /mcp/status）。

前后端分离架构：前端由独立的 nginx 容器提供静态资源，浏览器**直连**本服务 /ws
（前端通过 DEMOTALK_BACKEND_URL 配置后端地址）。本服务不再托管静态前端。
"""
from __future__ import annotations

import asyncio
import json
import logging

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from contextlib import asynccontextmanager

from . import config
from .mcp.config import (
    McpConfigError,
    ServerConfig,
    ServerConfigError,
    load_mcp_config as _load_mcp_config,
)
from .mcp.manager import mcp_manager
from .session import Session

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)
log = logging.getLogger("demotalk")


def _origin_allowed(origin: str) -> bool:
    """/ws 的浏览器 Origin 校验。

    - WS_ALLOWED_ORIGINS 非空：精确匹配白名单（逗号分隔）。
    - 留空（默认）：放行 localhost / 127.0.0.1 / [::1] 任意端口的本地前端来源。
    非浏览器客户端（无 Origin 头）不经此校验（selftest / 脚本直连仍可用）。
    """
    if not origin:
        return True
    allowed = [o.strip() for o in config.WS_ALLOWED_ORIGINS.split(",") if o.strip()]
    if allowed:
        return origin in allowed
    # 默认白名单：本地来源（任意端口）。host 部分已由浏览器小写化。
    try:
        from urllib.parse import urlparse

        host = (urlparse(origin).hostname or "").lower()
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1")

@asynccontextmanager
async def lifespan(app):
    if config.ENABLE_MCP:
        servers: list[ServerConfig] = []
        cfg_errors: list[ServerConfigError] = []
        try:
            servers, cfg_errors = _load_mcp_config(config.MCP_CONFIG_FILE)
        except McpConfigError as e:
            # 全局配置错误（JSON 语法 / 结构）：禁用 MCP 但不崩主服务（MCP 是可选增强）；
            # 也并入 config_errors 透出到 /mcp/status，与「没配 server」区分开
            log.error("MCP 配置错误，已禁用 MCP（主服务不受影响）：%s", e)
            cfg_errors.append(ServerConfigError("mcp.json", str(e)))
        await mcp_manager.load_all(servers, config_errors=cfg_errors)
    yield
    await mcp_manager.close_all()


app = FastAPI(title="DemoTalk", version="0.1.0", lifespan=lifespan)


@app.get("/")
async def root():
    """服务信息。前后端分离后根路径不再返回前端页面（前端在独立容器）。"""
    return JSONResponse({"service": "demotalk-backend", "ws": "/ws", "health": "/healthz"})


@app.get("/healthz")
async def healthz():
    return JSONResponse(
        {
            "ok": bool(config.DASHSCOPE_API_KEY),
            "models": {
                "stt": config.STT_MODEL,
                "llm": config.LLM_MODEL,
                "tts": config.TTS_MODEL,
                "voice": config.TTS_VOICE,
            },
            "tts_sample_rate": config.TTS_SAMPLE_RATE,
            "barge_in": config.ENABLE_BARGE_IN,
            "mcp": config.ENABLE_MCP,
            "end_by_voice": config.ENABLE_END_BY_VOICE,
        }
    )


@app.get("/mcp/status")
async def mcp_status():
    """MCP 接入状态：每 server 的连接结果（connected/failed）+ 工具名 + 失败原因。"""
    return JSONResponse(
        {
            "enabled": config.ENABLE_MCP,
            "has_tools": mcp_manager.has_tools(),
            "servers": mcp_manager.statuses(),
        }
    )


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    # Origin 校验：拦截跨站页面发起的 WS 连接（CORS 不约束 WebSocket，必须显式校验）。
    # 无 Origin 的非浏览器客户端（selftest 等）不受限。
    origin = ws.headers.get("origin")
    if origin and not _origin_allowed(origin):
        log.warning("拒绝来自 %s 的 WebSocket 连接（Origin 不在白名单）", origin)
        await ws.close(code=1008)  # policy violation
        return
    await ws.accept()
    loop = asyncio.get_running_loop()
    session = Session(ws, loop)

    if not config.DASHSCOPE_API_KEY:
        await ws.send_text(
            json.dumps(
                {"type": "error", "message": "未配置 DASHSCOPE_API_KEY，请在 .env 中设置后重启。"},
                ensure_ascii=False,
            )
        )
        await ws.close()
        return

    try:
        try:
            await session.start()
        except Exception:
            # STT 建连失败（网络不通 / Key 无效）等：告知用户原因，
            # 并经下方 finally 走完整 shutdown 链路（否则孤儿看门狗任务空转、资源泄漏）
            log.exception("会话启动失败")
            try:
                await ws.send_text(json.dumps(
                    {"type": "error", "message": "语音识别服务连接失败，请检查网络后重试"},
                    ensure_ascii=False,
                ))
            except Exception:
                pass
            raise
        log.info("新会话已建立")
        while True:
            msg = await ws.receive()
            mtype = msg.get("type")
            if mtype == "websocket.disconnect":
                break
            data_bytes = msg.get("bytes")
            data_text = msg.get("text")
            if data_bytes is not None:
                # 浏览器麦克风 16kHz/16bit/单声道 PCM
                await session.feed_mic(data_bytes)
            elif data_text is not None:
                try:
                    obj = json.loads(data_text)
                except json.JSONDecodeError:
                    continue
                t = obj.get("type")
                if t == "stop":
                    break
                elif t == "photo":
                    await session.handle_photo(obj.get("call_id", ""), obj.get("data"))
                elif t == "photo_error":
                    await session.handle_photo_error(obj.get("call_id", ""))
                elif t == "set_flags":
                    await session.set_flags(obj)
                else:
                    await session.handle_control(obj)
    except WebSocketDisconnect:
        log.info("客户端断开")
    except Exception:
        log.exception("WebSocket 处理异常")
    finally:
        await session.shutdown()
        try:
            await ws.close()
        except Exception:
            pass
        log.info("会话已结束")


def run() -> None:
    """供 `uv run demotalk` 调用。"""
    uvicorn.run(
        "app.main:app",
        host=config.HOST,
        port=config.PORT,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    run()
