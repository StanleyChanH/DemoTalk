"""LLM：封装阿里云百炼 qwen3.7-plus 流式对话（OpenAI 兼容接口）。

- astream_once(): 单次流式，yield 事件（text / done）。done 携带 tool_calls。
- add_user/add_tool(): 维护多模态 + tool 消息历史。
- astream(): 旧的纯文本流式接口，保留供 selftest Phase 1。

qwen3.7-plus 默认开思考模式，必须 extra_body={"enable_thinking": False} 关闭。
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from openai import AsyncOpenAI

from . import config

log = logging.getLogger("demotalk.llm")

# 进程级共享客户端：httpx 连接池跨会话复用，避免每条 WS 连接的首轮 LLM 请求
# 多付一次 TCP+TLS 握手（单 uvicorn 进程单事件循环下共享是官方推荐用法）。
_shared_client: AsyncOpenAI | None = None


def shared_client() -> AsyncOpenAI:
    global _shared_client
    if _shared_client is None:
        _shared_client = AsyncOpenAI(
            api_key=config.DASHSCOPE_API_KEY,
            base_url=config.LLM_BASE_URL,
            # 显式超时：SDK 默认 600s，上游 hang 时用户会卡「思考中」最长 10 分钟
            timeout=30.0,
            max_retries=1,
        )
    return _shared_client


class LLMService:
    def __init__(self) -> None:
        self._client = shared_client()
        self._history: list[dict] = [
            {"role": "system", "content": config.LLM_SYSTEM_PROMPT}
        ]

    # ---- 历史管理 ----
    def messages(self) -> list[dict]:
        return self._history

    def add_user(self, text: str) -> None:
        self._flush_dangling_tool_calls()
        self._history.append({"role": "user", "content": text})

    def add_tool(self, call_id: str, content: list[dict]) -> None:
        """追加 tool 响应。同一 call_id 已有响应时丢弃（barge-in 竞态下，
        被打断旧轮的迟到结果会插到新轮 user 消息之后，必须防重）。"""
        if any(
            m.get("role") == "tool" and m.get("tool_call_id") == call_id
            for m in self._history
        ):
            log.debug("丢弃迟到的重复 tool 响应（call_id=%s，barge-in 竞态）", call_id)
            return
        self._history.append({"role": "tool", "tool_call_id": call_id, "content": content})

    def _flush_dangling_tool_calls(self) -> None:
        """最后一个 assistant(tool_calls) 存在未应答项（轮次被打断）时补占位 tool 消息。

        OpenAI 兼容接口要求 tool_calls 后必须紧跟 tool 响应，否则整次请求 400；
        不补会导致被打断后的连续多轮全部失败（直到历史裁剪滚出该消息）。

        扫描时倒序跳过尾部已应答的 tool 消息再找 assistant：多 tool_calls 部分
        应答（tail 是 tool(tc1)、tc2 仍在执行）而旧轮挂起在工具 await 中被打断时，
        仅看 history[-1] 会漏判——此时新轮 add_user 已入列，悬空无法再被补上。
        """
        if not self._history:
            return
        last_assistant: dict | None = None
        for msg in reversed(self._history):
            if msg.get("role") != "assistant":
                continue  # 跳过尾部的 tool / user / system 消息
            last_assistant = msg
            break
        if last_assistant is None or not last_assistant.get("tool_calls"):
            return
        answered = {
            m.get("tool_call_id") for m in self._history if m.get("role") == "tool"
        }
        for tc in last_assistant["tool_calls"]:
            cid = tc.get("id", "")
            if cid and cid not in answered:
                log.info("补占位 tool 响应（call_id=%s，上轮被打断）", cid)
                self._history.append({
                    "role": "tool",
                    "tool_call_id": cid,
                    "content": [{"type": "text", "text": "(上一轮被用户打断，工具未完成执行)"}],
                })

    def reset(self) -> None:
        self._history = [{"role": "system", "content": config.LLM_SYSTEM_PROMPT}]

    # ---- 单次流式（带 tool 检测）----
    async def astream_once(self, tools: list[dict] | None = None) -> AsyncIterator[dict]:
        """基于当前 _history 做一次流式调用。

        yield {"type":"text","text":str} 文本增量，
        最后 yield {"type":"done","tool_calls":list,"finish_reason":str}。
        并把 assistant 消息（含 tool_calls）追加到 _history。
        """
        texts: list[str] = []
        tc_map: dict[int, dict] = {}
        finish: str | None = None
        try:
            stream = await self._client.chat.completions.create(
                model=config.LLM_MODEL,
                messages=self._history,
                stream=True,
                tools=tools,
                temperature=config.LLM_TEMPERATURE,
                stream_options={"include_usage": True},
                extra_body={"enable_thinking": False},
            )
            async for chunk in stream:
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                delta = choice.delta
                content = getattr(delta, "content", None) or ""
                if content:
                    texts.append(content)
                    yield {"type": "text", "text": content}
                if getattr(delta, "tool_calls", None):
                    for tc in delta.tool_calls:
                        i = tc.index
                        slot = tc_map.setdefault(i, {"id": "", "function": {"name": "", "arguments": ""}})
                        if tc.id:
                            slot["id"] = tc.id
                        if tc.function:
                            if tc.function.name:
                                slot["function"]["name"] += tc.function.name
                            if tc.function.arguments:
                                slot["function"]["arguments"] += tc.function.arguments
                if getattr(choice, "finish_reason", None):
                    finish = choice.finish_reason
        except Exception:
            log.exception("LLM 流式调用失败")
            # 异常细节只进日志；yield 友好文案事件（不进 TTS 正文——否则会被切句
            # 朗读英文异常串，既难听又向终端用户泄露内部地址/状态码）
            yield {"type": "error", "message": "模型暂时没有响应，请再说一遍"}
            yield {"type": "done", "tool_calls": [], "finish_reason": "error"}
            return

        tool_calls = list(tc_map.values()) if finish == "tool_calls" else []
        assistant_msg: dict = {"role": "assistant", "content": "".join(texts)}
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls
        self._history.append(assistant_msg)
        self._trim_history()
        yield {"type": "done", "tool_calls": tool_calls, "finish_reason": finish or "stop"}

    def _trim_history(self) -> None:
        """保留 system + 最近 N 轮（user+assistant）。tool 消息随其 assistant 保留。"""
        sys_msgs = [m for m in self._history if m["role"] == "system"]
        convo = [m for m in self._history if m["role"] != "system"]
        keep = config.LLM_HISTORY_TURNS * 2
        convo = convo[-keep:]
        # 裁剪边界修复：不能把 assistant(tool_calls) 与其 tool 响应切开，否则 API 400。
        while convo and convo[0].get("role") == "tool":
            convo.pop(0)  # 孤儿 tool 响应（其 assistant 已被裁掉）
        if convo and convo[0].get("role") == "assistant" and convo[0].get("tool_calls"):
            answered = {m.get("tool_call_id") for m in convo if m.get("role") == "tool"}
            patches = [
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "content": [{"type": "text", "text": "(历史裁剪，工具结果已省略)"}],
                }
                for tc in convo[0]["tool_calls"]
                if tc.get("id", "") not in answered
            ]
            convo = [convo[0], *patches, *convo[1:]]
        self._history = sys_msgs + convo

    # ---- 旧接口（selftest Phase 1 用）----
    async def astream(self, user_text: str) -> AsyncIterator[str]:
        self.add_user(user_text)
        async for event in self.astream_once(tools=None):
            if event["type"] == "text":
                yield event["text"]
