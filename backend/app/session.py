"""Session：每条 WebSocket 连接的会话编排器（状态机 + 三服务联动）。

状态：listening → thinking → speaking → listening ...
- STT 增量/句末 → 转发前端 / 触发一轮 LLM
- LLM 流式 delta → 前端打字机 + 按句喂 TTS
- TTS 流式 PCM → 前端播放
- barge-in：speaking 时收到新的句末文本 → 取消当前 TTS、停前端播放、开新一轮

跨线程：STT/TTS 回调在 SDK 线程，用 asyncio.run_coroutine_threadsafe 投递。
"""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
import time

from fastapi import WebSocket

from . import config
from .llm import LLMService
from .mcp.manager import mcp_manager
from .stt import STTService
from .tts import TTSService
from .tools.builtin.end_conversation import EndConversationTool

log = logging.getLogger("demotalk.session")

# 句子切分：把 LLM 增量切成可立即喂 TTS 的小段。
# _STRICT 仅句末标点（保守，韵序最自然）；_FULL 额外含逗号/顿号/冒号（子句级，更早出首包）。
# 由 config.ENABLE_COMMA_SPLIT 运行时选择。
_SENTENCE_END_STRICT = re.compile(r"[。！？!?；;\n]")
_SENTENCE_END_FULL = re.compile(r"[。！？!?；;\n、，,：:]")


def _sentence_end_re() -> re.Pattern[str]:
    """根据 ENABLE_COMMA_SPLIT 选择切句正则。"""
    return _SENTENCE_END_FULL if config.ENABLE_COMMA_SPLIT else _SENTENCE_END_STRICT

# 回声检测：文本归一化（去标点/空格/符号，转小写；保留中文与字母数字）
_ECHO_STRIP = re.compile(r"\W+", re.UNICODE)


def _echo_normalize(s: str) -> str:
    r"""归一化用于回声比对：去掉标点/空格/符号，转小写。Python3 默认 re.UNICODE 下
    \W = 非字母数字下划线（含中英文标点、空格），中文字符属于 \w 故保留。"""
    return _ECHO_STRIP.sub("", s).lower()


def _echo_similarity(a: str, b: str) -> float:
    """两个已归一化字符串的相似度（difflib 最长连续匹配比例，0-1）。"""
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


class Session:
    def __init__(self, ws: WebSocket, loop: asyncio.AbstractEventLoop) -> None:
        self.ws = ws
        self.loop = loop
        self.stt = STTService(
            on_partial=self._on_partial,
            on_final=self._on_final,
            on_fatal=self._on_stt_fatal,
            loop=loop,
        )
        self.llm = LLMService()
        self.tts: TTSService | None = None

        from .tools.registry import ToolRegistry
        from .tools.builtin.take_photo import TakePhotoTool

        self.tool_registry = ToolRegistry()
        if config.ENABLE_VISION:
            self.tool_registry.register(TakePhotoTool())
        if config.ENABLE_END_BY_VOICE:
            self.tool_registry.register(EndConversationTool())
        if config.ENABLE_MCP:
            mcp_manager.register_into(self.tool_registry)
        # 待回传的拍照请求：call_id -> Future
        self._pending_photos: dict[str, asyncio.Future] = {}

        self.state = "idle"
        # turn 计数：barge-in 时自增，使进行中的旧轮失效
        self._current_turn = 0
        self._running = True
        # barge-in：会话级开关（默认取 .env，前端 set_flags 可动态覆盖）
        self.barge_in_enabled = config.ENABLE_BARGE_IN
        # 当前回合的 asyncio.Task，便于 shutdown 时取消/回收
        self._turn_task: asyncio.Task | None = None
        # 语义结束：end_conversation 工具触发后置 True，待 TTS 播完再断连
        self._ending = False
        # 兜底强制关闭 WS 的延时任务
        self._end_fallback: asyncio.Task | None = None
        # 回声检测：最近一轮喂给 TTS 的句子（比对参考）；speaking 结束时刻（hangover 窗口）
        self._echo_ref: list[str] = []
        self._speaking_ended_at: float = 0.0
        # STT 连接已异常断开（fatal 已上报）：幂等标志，防 on_error+on_close 重复发消息
        self._stt_dead = False
        # 空闲超时：是否启用（会话级，前端 set_flags 可动态覆盖）；最近一次会话活动时刻；watchdog 任务
        self.idle_timeout_enabled = config.ENABLE_IDLE_TIMEOUT
        self._last_activity: float = 0.0
        self._idle_task: asyncio.Task | None = None

        # 低延迟：turn-end 去重（前端 VAD speech_end 与 STT final 先到先触发，后到丢弃）
        self._endpoint_done: bool = False
        # 本轮的用户输入文本（speech_end 用 partial 开轮时的 partial）：供去重判定比对
        self._turn_user_text: str = ""
        # 延迟埋点：本轮起算时刻、LLM 首字时刻、是否已发首包指标
        self._t_turn_start: float = 0.0
        self._t_llm_first: float | None = None
        self._tts_metric_sent: bool = False

    # ---------- 生命周期 ----------

    async def start(self) -> None:
        # 通知前端音频格式，便于解码播放
        await self._send(
            {
                "type": "tts_format",
                "sample_rate": config.TTS_SAMPLE_RATE,
                "encoding": "s16",
                "channels": 1,
            }
        )
        if config.ENABLE_VISION:
            await self._send(
                {
                    "type": "vision_config",
                    "photo_max_size": config.PHOTO_MAX_SIZE,
                    "photo_quality": config.PHOTO_QUALITY,
                }
            )
        # 下发三开关的 .env 默认值 + MCP 可用性，供前端初始化 toggle
        await self._send(
            {
                "type": "config_defaults",
                "barge_in": config.ENABLE_BARGE_IN,
                "mcp": config.ENABLE_MCP,
                "end_by_voice": config.ENABLE_END_BY_VOICE,
                "mcp_available": mcp_manager.has_tools(),
                "vad_sensitivity": config.VAD_SENSITIVITY,
                "idle_timeout": config.ENABLE_IDLE_TIMEOUT,
                "local_barge_in": config.ENABLE_LOCAL_BARGE_IN,
            }
        )
        await self._set_state("listening")
        # 在事件循环线程里启动 SDK（其内部会开 WS 线程）
        self.stt.start()
        # 空闲超时看门狗：listening 期间无活动达 IDLE_TIMEOUT 则播报提示并断开
        self._last_activity = time.monotonic()
        self._idle_task = asyncio.create_task(self._idle_loop())

    async def shutdown(self) -> None:
        self._running = False
        # 先取消进行中的回合任务，避免它继续操作已关闭的 ws / 触发 TTS
        task = self._turn_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception:
                log.debug("shutdown 取消回合任务异常", exc_info=True)
        # 取消语义结束的兜底关闭任务（若已调度），避免孤儿 task 持有 Session 延迟 GC
        fb = self._end_fallback
        if fb is not None and not fb.done():
            fb.cancel()
            try:
                await asyncio.wait_for(fb, timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception:
                log.debug("shutdown 取消兜底任务异常", exc_info=True)
        # 取消空闲超时看门狗
        it = self._idle_task
        if it is not None and not it.done():
            it.cancel()
            try:
                await asyncio.wait_for(it, timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception:
                log.debug("shutdown 取消空闲看门狗异常", exc_info=True)
        # STT.stop 可能阻塞等待 task-finished，放到线程池避免卡事件循环
        try:
            await self.loop.run_in_executor(None, self.stt.stop)
        except Exception:
            log.exception("STT stop 异常")
        if self.tts is not None:
            try:
                self.tts.cancel()
            except Exception:
                pass
            self.tts = None

    # ---------- 来自 WS 的输入 ----------

    async def feed_mic(self, pcm: bytes) -> None:
        self.stt.feed(pcm)

    async def handle_control(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "cancel":
            await self._barge_in()
        elif t == "speech_end":
            # 前端 VAD 检测到用户说完：用 partial 提前结束回合（不等 STT final）
            await self._on_speech_end()
        # stop 由 WS 层处理（断开）

    async def set_flags(self, msg: dict) -> None:
        """前端 set_flags：动态应用 barge_in / mcp / end_by_voice 三个开关。

        - barge_in：改会话属性，下一句句末生效
        - mcp：会话级屏蔽/恢复 MCP 工具（连接保持），下一轮 LLM 调用生效
        - end_by_voice：增删 end_conversation 工具，下一轮 LLM 调用生效
        每个字段用 `if key in msg` 守卫，部分/重复均幂等。
        """
        if "barge_in" in msg:
            self.barge_in_enabled = bool(msg["barge_in"])

        if "idle_timeout" in msg:
            # 空闲超时开关：改会话属性，watchdog 下一次循环即生效
            self.idle_timeout_enabled = bool(msg["idle_timeout"])

        if "end_by_voice" in msg:
            want = bool(msg["end_by_voice"])
            has = self.tool_registry.get("end_conversation") is not None
            if want and not has:
                self.tool_registry.register(EndConversationTool())
            elif not want and has:
                self.tool_registry.unregister("end_conversation")

        if "mcp" in msg:
            want = bool(msg["mcp"])
            has_mcp = any(src == "mcp" for src in self.tool_registry.sources().values())
            if want and not has_mcp:
                # 依赖进程级 adapter 列表；若 mcp_manager 已 close_all 则注册 0 个工具（不可恢复）
                mcp_manager.register_into(self.tool_registry)
            elif not want and has_mcp:
                self.tool_registry.clear_by_source("mcp")

    # ---------- STT 回调（在 SDK 线程投递过来的协程里执行）----------

    async def _on_partial(self, text: str) -> None:
        if not self._running:
            return
        # partial 到达即用户在说话：刷新空闲计时。长段陈述无句末停顿时 final 迟迟不来，
        # 不刷新会被空闲看门狗误判「不需要我了」而在说话中途强行断开
        self._last_activity = time.monotonic()
        await self._send({"type": "partial", "text": text})

    async def _on_stt_fatal(self, reason: str) -> None:
        """STT 连接异常断开（网络闪断 / 上游踢线）：明确告知用户并给出恢复路径。

        不自动重建（当前版本）：识别通道已死，用户对着失聪的会话继续说话只会更困惑；
        重开会话即可恢复。置 _stt_dead 幂等（on_error 与 on_close 可能先后都触发）。
        """
        if not self._running or self._stt_dead:
            return
        self._stt_dead = True
        log.error("STT 连接异常断开：%s", reason)
        await self._send({"type": "error", "message": "语音识别连接中断，请点击「结束对话」后重新开始"})

    async def _on_final(self, text: str) -> None:
        if not self._running:
            return
        if self._ending:
            # 收尾期间忽略新输入，避免打断告别语 / 破坏结束流程
            return
        text = text.strip()
        if not text:
            return

        # 回声检测：speaking 期间或 hangover 内，疑似助手播报的回声则丢弃，
        # 不发 user_final、不 barge-in、不开新一轮（真用户声内容不同会通过）
        if self._is_echo(text):
            log.info("回声检测：丢弃疑似回声输入「%s」", text)
            return

        # turn-end 去重：若前端 VAD speech_end 已用 partial 提前开过本轮，此处 STT final
        # 是同源延迟副本（约晚 800ms）则丢弃。仅限开轮后的短时间窗内且文本相似——
        # 窗口外/内容不同的 final 是新用户输入，thinking 期开新轮（自然打断旧轮，
        # 覆盖 MCP 工具执行期说话被静默忽略的黑洞）、speaking 期走 barge-in。
        if self._endpoint_done and self._is_turn_dup(text):
            log.debug("turn-end 去重：丢弃延迟到达的 STT final「%s」", text)
            return

        # 真实用户输入：刷新空闲计时（回声不刷新）
        self._last_activity = time.monotonic()
        await self._send({"type": "user_final", "text": text})

        if self.state == "speaking":
            if self.barge_in_enabled:
                await self._barge_in()
            else:
                # 不打断：忽略说话期间的输入
                return

        self._begin_turn(text)

    def _begin_turn(self, text: str) -> None:
        """开新一轮的公共前置：标记 endpoint、记起算时刻、自增 turn、调度 _run_turn。

        speech_end（partial）与 STT final 两条触发路径共用；先到者置 _endpoint_done=True，
        后到者经 _is_turn_dup 判定：开轮后短时间窗内且文本相似的 final 是同源延迟副本
        （丢弃），窗口外/内容不同的是新输入（正常放行，见 _on_final）。
        """
        self._endpoint_done = True
        self._turn_user_text = text
        self._t_turn_start = time.monotonic()
        self._t_llm_first = None
        self._tts_metric_sent = False
        self._current_turn += 1
        turn = self._current_turn
        self._turn_task = asyncio.create_task(self._run_turn(text, turn))

    async def _on_speech_end(self) -> None:
        """前端 VAD 检测到用户说完（speech_end 信号）→ 用缓存 partial 提前结束回合。

        借鉴 speech-to-speech 的 VAD 驱动 turn-taking：把回合结束判定从 STT 语义层
        （fun-asr 句末静音 ~800ms）上移到前端 VAD 声学层（~150-250ms），大幅缩短首响。
        """
        if not self._running:
            return
        if not config.ENABLE_VAD_TURN_END:
            return  # 关闭：完全回退纯 STT final 路径
        if self._ending:
            return
        if self.state != "listening":
            # thinking/speaking 期不处理：避免回声误触 / 干扰进行中的轮
            return
        if self._endpoint_done:
            return  # 本轮已 endpoint（final 先到了）
        text = await self._settle_partial()
        if not text:
            return  # 暂无 partial：等 STT final 兜底
        # settle 等待期间（多次 sleep 让出事件循环）状态可能已变：final 先到开轮 /
        # 前端重复 speech_end 已开轮 / 已进入收尾——不复查会双开轮（重复 user_final、
        # 顶掉进行中的轮、双倍 LLM 调用）
        if not self._running or self._ending or self._endpoint_done or self.state != "listening":
            return
        if self._is_echo(text):
            log.info("回声检测（speech_end）：丢弃疑似回声「%s」", text)
            return
        log.info("VAD turn-end：用 partial 提前触发「%s」（不等 STT final）", text)
        self._last_activity = time.monotonic()
        await self._send({"type": "user_final", "text": text})
        self._begin_turn(text)

    async def _settle_partial(self) -> str:
        """取 last_partial，必要时等待其稳定（speech_end 快路径的追平等待）。

        VAD 判停（~160ms 静音）早于 STT 出字完成，此刻 last_partial 可能缺尾词；
        若距最近一次 partial 更新不足 STABLE_MS（仍在出字），小睡等待直到稳定，
        总等待不超过 SETTLE_MS。ENABLE_SPEECH_END_SETTLE=false 时立即返回。
        """
        text = (self.stt.last_partial or "").strip()
        if not config.ENABLE_SPEECH_END_SETTLE:
            return text
        deadline = time.monotonic() + config.SPEECH_END_SETTLE_MS / 1000.0
        while time.monotonic() < deadline:
            last_at = self.stt.last_partial_at
            if last_at <= 0 or (time.monotonic() - last_at) * 1000.0 >= config.SPEECH_END_SETTLE_STABLE_MS:
                break  # partial 已稳定（或从未出字）
            await asyncio.sleep(0.05)
            text = (self.stt.last_partial or "").strip()
        return text

    def _is_turn_dup(self, text: str) -> bool:
        """speech_end 已用 partial 开过本轮时，判断 STT final 是否为其同源延迟副本。

        副本特征：开轮后 TURN_END_DEDUP_WINDOW_MS 窗口内到达，且开轮文本（partial）
        是 final 的子串（final 是 partial 的完整版；partial 截半词也是子串）。
        用包含性而非相似度阈值——0.6 级阈值会把「打开客厅的灯→打开卧室的灯」这类
        快改口误判为副本静默吞掉。窗口外一律视为新输入。
        """
        elapsed_ms = (time.monotonic() - self._t_turn_start) * 1000.0
        if elapsed_ms >= config.TURN_END_DEDUP_WINDOW_MS:
            return False
        a = _echo_normalize(text)
        b = _echo_normalize(self._turn_user_text)
        if not a or not b:
            return False
        return b in a or _echo_similarity(a, b) >= 0.9

    # ---------- 一轮对话 ----------

    async def _run_turn(self, user_text: str, turn: int) -> None:
        tts: TTSService | None = None
        try:
            await self._set_state("thinking")
            self._echo_ref = []  # 本轮重建回声参考
            tts = TTSService(
                on_audio=self._on_tts_audio,
                on_state=self._on_tts_state,
                loop=self.loop,
                preconnect=config.ENABLE_TTS_PRECONNECT,
            )
            self.tts = tts
            tts.start()

            def active() -> bool:
                return turn == self._current_turn and self._running

            self.llm.add_user(user_text)
            tools = self.tool_registry.schemas() or None

            fed_any = False  # 本轮是否喂过 TTS 文本（决定是否会有 tts_end）
            for _ in range(config.MAX_TOOL_CALLS_PER_TURN):
                buffer = ""
                tool_calls: list[dict] = []
                async for event in self.llm.astream_once(tools=tools):
                    if not active():
                        tts.cancel()
                        return
                    if event["type"] == "text":
                        delta = event["text"]
                        # 延迟埋点：首个文本 token 时刻（LLM TTFT）
                        if self._t_llm_first is None:
                            self._t_llm_first = time.monotonic()
                        await self._send({"type": "delta", "text": delta})
                        buffer += delta
                        end_re = _sentence_end_re()
                        while True:
                            m = end_re.search(buffer)
                            if m:
                                sentence = buffer[: m.end()]
                                buffer = buffer[m.end():]
                            else:
                                # 长度兜底：无标点但攒够长度也强制 flush 一段。
                                # 首段用更短阈值（FIRST_FLUSH_LEN>0 时）抢首包，之后用 MAX_LEN
                                max_len = (
                                    config.FIRST_FLUSH_LEN
                                    if not fed_any and config.FIRST_FLUSH_LEN > 0
                                    else config.SENTENCE_SPLIT_MAX_LEN
                                )
                                if max_len > 0 and len(buffer) >= max_len:
                                    sentence = buffer
                                    buffer = ""
                                else:
                                    break
                            if active() and sentence.strip():
                                tts.feed(sentence)
                                self._echo_ref.append(sentence)
                                fed_any = True
                    elif event["type"] == "error":
                        # LLM 调用失败：转发友好文案（异常细节已在 llm.py 落日志）
                        await self._send({"type": "error", "message": event.get("message", "模型调用失败")})
                    elif event["type"] == "done":
                        tool_calls = event.get("tool_calls", [])
                if not active():
                    self._flush_tool_placeholders(tool_calls, set())
                    tts.cancel()
                    return
                if buffer.strip() and active():
                    tts.feed(buffer)
                    self._echo_ref.append(buffer)
                    fed_any = True
                if not tool_calls:
                    if active():
                        tts.finish()
                    break  # finish_reason=stop
                # 执行本轮所有 tool_calls。answered 记录已应答的 call_id；
                # 被打断（not active）提前返回时必须为未应答项补占位，否则悬空
                # tool_calls 会让后续轮次的 LLM 调用连续 400（详见 LLMService.add_user 兜底）。
                answered: set[str] = set()
                for tc in tool_calls:
                    if not active():
                        self._flush_tool_placeholders(tool_calls, answered)
                        tts.cancel()
                        return
                    call_id = tc.get("id", "")
                    name = tc.get("function", {}).get("name", "")
                    try:
                        args = json.loads(tc.get("function", {}).get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    from .tools.base import ToolContext
                    ctx = ToolContext(
                        call_id=call_id,
                        args=args,
                        request_photo=self.request_photo,
                        request_end_conversation=self.request_end_conversation,
                    )
                    await self._send({"type": "tool_running", "tool": name})
                    result = await self.tool_registry.execute(name, ctx)
                    # 始终补上 tool result：astream_once 已 append assistant(tool_calls)，
                    # 必须紧跟 tool 响应，否则下次 API 调用会因 tool_calls 无响应报错。
                    self.llm.add_tool(call_id, result.to_message_content())
                    answered.add(call_id)
                    if not active():
                        self._flush_tool_placeholders(tool_calls, answered)
                        tts.cancel()
                        return
                # end_conversation 已请求结束：不再调 LLM，让告别语 TTS 自然播完
                if self._ending:
                    if active():
                        tts.finish()
                        if not fed_any:
                            # 无告别语音频：TTS 不会触发 tts_end，直接同步收尾，避免死锁
                            await self._send({"type": "tts_end"})
                            await self._end_conversation_close()
                    break
                # 带 tool 结果进入下一轮 astream_once
            else:
                # 达到 MAX_TOOL_CALLS_PER_TURN，强制收尾
                if active():
                    if not fed_any:
                        # 预算耗尽且全程零文本：喂兜底话术，让用户听到失败反馈
                        # 而非无声结束（feed 后 TTS 正常走完 → tts_end → 回 listening）
                        tts.feed("抱歉，这个操作我没能完成。")
                        self._echo_ref.append("抱歉，这个操作我没能完成。")  # 回声检测参考
                    tts.finish()
        except Exception:
            log.exception("_run_turn 异常")
            await self._send({"type": "error", "message": "本轮对话失败"})
            if tts is not None:
                try:
                    tts.cancel()
                except Exception:
                    pass
            await self._set_state("listening")

    def _flush_tool_placeholders(self, tool_calls: list[dict], answered: set[str]) -> None:
        """为被打断时尚未应答的 tool_calls 补占位 tool 响应。

        astream_once 已把 assistant(tool_calls) 追加进 LLM 历史，每项都必须紧跟 tool
        响应，否则下次 LLM 请求 400；占位文案让模型知道该工具被用户打断未执行。
        （LLMService.add_user 另有兜底 flush + add_tool 去重，覆盖慢工具迟到结果的竞态。）
        """
        for tc in tool_calls:
            cid = tc.get("id", "")
            if cid and cid not in answered:
                self.llm.add_tool(cid, [{"type": "text", "text": "(本轮被用户打断，工具未完成执行)"}])

    async def _barge_in(self) -> None:
        if self._ending:
            # 收尾期打断：告别语 TTS 已被取消，其 tts_end 回调不会再触发（source 判定
            # 丢弃），conversation_end 将永不发出；而 _ending 会阻断后续所有输入与空闲
            # 看门狗——不处理会话会永久僵死。直接跳到结束流程收尾。
            log.info("barge-in（收尾期）：跳过告别语，直接结束会话")
            if self.tts is not None:
                self.tts.cancel()
                self.tts = None
            await self._send({"type": "cancel_playback"})
            await self._end_conversation_close()
            return
        log.info("barge-in：打断当前 TTS")
        self._current_turn += 1  # 使正在进行的轮次失效
        self._last_activity = time.monotonic()  # 打断也算用户活动，刷新空闲计时
        if self.tts is not None:
            self.tts.cancel()
            self.tts = None
        await self._send({"type": "cancel_playback"})
        await self._set_state("listening")

    # ---------- 空闲超时（watchdog）----------

    async def _idle_loop(self) -> None:
        """每秒复查：listening 期间无活动达 IDLE_TIMEOUT 则触发提示并断开。触发后退出（幂等）。"""
        try:
            while self._running:
                await asyncio.sleep(1)
                if not self._running:
                    break
                if (
                    self.idle_timeout_enabled
                    and self.state == "listening"
                    and not self._ending
                    and self._last_activity > 0
                    and (time.monotonic() - self._last_activity) >= config.IDLE_TIMEOUT
                ):
                    await self._idle_timeout_react()
                    return
        except asyncio.CancelledError:
            return
        except Exception:
            log.exception("空闲看门狗异常")

    async def _idle_timeout_react(self) -> None:
        """空闲超时动作：播一句固定提示语，复用语义结束收尾路径自动断开。

        置 _ending=True → 起 TTS 播提示语 → tts_end 回调检测 _ending
        → _end_conversation_close（发 conversation_end + 兜底关闭）。前端零改动。
        """
        if self._ending or not self._running:
            return
        # 复查 race：sleep 期间用户可能已开口
        if (time.monotonic() - self._last_activity) < config.IDLE_TIMEOUT:
            return
        log.info("空闲超时：%ss 无活动，播报提示后断开", config.IDLE_TIMEOUT)
        self._ending = True  # 复用语义结束收尾
        await self._set_state("thinking")  # UI 反馈；tts_start 会切 speaking
        prompt = config.IDLE_PROMPT
        await self._send({"type": "delta", "text": prompt})  # 前端打字机气泡
        tts = TTSService(
            on_audio=self._on_tts_audio,
            on_state=self._on_tts_state,
            loop=self.loop,
            preconnect=config.ENABLE_TTS_PRECONNECT,
        )
        self.tts = tts  # _on_tts_audio 的 source is self.tts 判定需要
        tts.start()
        tts.feed(prompt)
        tts.finish()
        # 之后由 TTS 回调推进：tts_start→speaking，tts_end（_ending）→_end_conversation_close

    # ---------- 语义结束（end_conversation）----------

    async def request_end_conversation(self) -> None:
        """由 end_conversation 工具调用：标记会话即将结束。
        不立即关闭——等当前 TTS（告别语）播完后由 _on_tts_state 触发。"""
        self._ending = True

    async def _end_conversation_close(self) -> None:
        """语义结束的实际关闭动作：通知前端 + 兜底强制关闭。
        由 tts_end（有告别语）、_run_turn 同步分支（零文本兜底）或收尾期 barge-in 触发。
        多个来源可能先后到达（如零文本时同步收尾先跑、TTS worker 迟到的 tts_end 再到），
        以 _end_fallback 已建为幂等标志，防 conversation_end 双发与双兜底任务。"""
        if self._end_fallback is not None:
            return
        await self._send({"type": "conversation_end"})
        self._end_fallback = asyncio.create_task(self._force_close_after(30.0))

    async def _force_close_after(self, delay: float) -> None:
        """兜底：delay 秒后若会话仍存活，主动关闭 WS（防前端未关）。"""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self._running:
            log.info("结束对话兜底：主动关闭 WS（%ss 内前端未关）", delay)
            # main.py ws_endpoint 的 finally 会再 ws.close() 一次，幂等，无副作用
            try:
                await self.ws.close()
            except Exception:
                log.debug("兜底关闭 WS 失败", exc_info=True)

    # ---------- 拍照（tool 交互）----------

    async def request_photo(self, call_id: str) -> str | None:
        """发 take_photo 请求，等待前端回传；超时返回 None。"""
        fut = self.loop.create_future()
        self._pending_photos[call_id] = fut
        await self._send({"type": "take_photo", "call_id": call_id})
        try:
            return await asyncio.wait_for(fut, timeout=config.TAKE_PHOTO_TIMEOUT)
        except asyncio.TimeoutError:
            return None
        finally:
            self._pending_photos.pop(call_id, None)

    async def resolve_photo(self, call_id: str, data: str | None) -> None:
        fut = self._pending_photos.get(call_id)
        if fut is not None and not fut.done():
            fut.set_result(data)

    async def handle_photo(self, call_id: str, data) -> None:
        await self.resolve_photo(call_id, data)

    async def handle_photo_error(self, call_id: str) -> None:
        await self.resolve_photo(call_id, None)

    # ---------- TTS 回调（在 SDK 线程投递过来的协程里执行）----------

    async def _on_tts_audio(self, data: bytes, source: TTSService) -> None:
        # 仅接收当前轮的音频（barge-in 后旧实例的音频丢弃）
        if source is not self.tts or not self._running:
            return
        # 延迟埋点：首个音频包 = 端到端首响时刻（仅本轮发一次）
        if config.ENABLE_LATENCY_METRIC and not self._tts_metric_sent:
            self._tts_metric_sent = True
            now = time.monotonic()
            total_ms = (now - self._t_turn_start) * 1000.0
            llm_ttft_ms = (self._t_llm_first - self._t_turn_start) * 1000.0 if self._t_llm_first else None
            await self._send({
                "type": "latency_metric",
                "total_ms": round(total_ms, 1),
                "tts_first_ms": round(total_ms, 1),
                "llm_ttft_ms": None if llm_ttft_ms is None else round(llm_ttft_ms, 1),
            })
        try:
            await self.ws.send_bytes(data)
        except Exception:
            log.exception("下发 TTS 音频失败")

    async def _on_tts_state(self, event: str, source: TTSService) -> None:
        if source is not self.tts or not self._running:
            return
        if event == "tts_start":
            await self._send({"type": "tts_start"})
            await self._set_state("speaking")
        elif event == "tts_end":
            await self._send({"type": "tts_end"})
            if self._ending:
                await self._end_conversation_close()
            else:
                # 助手说完回到 listening：刷新空闲计时，给用户完整回应窗口
                self._last_activity = time.monotonic()
                await self._set_state("listening")
        elif event == "tts_error":
            await self._send({"type": "error", "message": "语音合成失败"})
            await self._send({"type": "tts_end"})  # 通知前端收尾（flush 打字机）
            if self._ending:
                await self._end_conversation_close()
            else:
                await self._set_state("listening")

    # ---------- 辅助 ----------

    async def _set_state(self, state: str) -> None:
        if self.state == "speaking" and state != "speaking":
            # 离开 speaking：记录时刻，供回声检测 hangover 窗口使用
            self._speaking_ended_at = time.monotonic()
        if state == "listening":
            # 回到 listening：重置 turn-end 去重标志，准备接收下一轮 speech_end / final
            self._endpoint_done = False
        self.state = state
        await self._send({"type": "state", "state": state})

    def _in_echo_hangover(self) -> bool:
        """speaking 结束后是否仍处于回声 hangover 窗口内（覆盖扬声器尾音/混响产生的回声 final）。"""
        if self._speaking_ended_at == 0.0:
            return False
        return (time.monotonic() - self._speaking_ended_at) * 1000 < config.ECHO_HANGOVER_MS

    def _is_echo(self, text: str) -> bool:
        """判断 STT final 是否为助手播报的回声：仅在 speaking 或 hangover 窗口内，
        且与最近一轮 TTS 参考文本（逐句 + 整体拼接）相似度超阈值时为 True。"""
        if not config.ENABLE_ECHO_DETECT:
            return False
        if self.state != "speaking" and not self._in_echo_hangover():
            return False
        if not self._echo_ref:
            return False
        norm = _echo_normalize(text)
        if not norm:
            return False
        # 逐句 + 整体拼接都比对，覆盖「回声把多句连成一段转写」
        refs = list(self._echo_ref) + ["".join(self._echo_ref)]
        for r in refs:
            rn = _echo_normalize(r)
            if rn and _echo_similarity(norm, rn) >= config.ECHO_SIMILARITY_THRESHOLD:
                return True
        return False

    async def _send(self, obj: dict) -> None:
        if not self._running:
            return
        try:
            await self.ws.send_text(json.dumps(obj, ensure_ascii=False))
        except Exception:
            log.debug("下发消息失败（连接可能已关闭）", exc_info=True)
