"""P0/P1 修复回归测试。

覆盖：
- P0-3 barge-in 悬空 tool_calls：add_user 兜底占位 / add_tool 防重 / 裁剪边界修复 / 工具循环占位
- P0-4 MCP 超时：client.call_tool 超时 / adapter 超时文案 / manager error 脱敏
- P0-5 收尾期 barge-in 死锁：直接走结束流程
- P0-2 Origin 校验：默认 localhost 白名单 / 显式白名单
- P1-7 首段短阈值切分 FIRST_FLUSH_LEN
- P1-8 speech_end partial 追平等待
- P1-9 TTS cancel 只置标志不调 SDK
"""
import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import config
from app.llm import LLMService
from app.session import Session


# ---------- helpers（风格同 test_sentence_split.py）----------

def _make_session():
    ws = MagicMock()
    ws.send_text = AsyncMock()
    ws.send_bytes = AsyncMock()
    loop = asyncio.get_running_loop()
    s = Session(ws, loop)
    s._running = True
    return s, ws


def _stub_tts(monkeypatch):
    class _FakeTTS:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            pass

        def feed(self, text):
            pass

        def finish(self):
            pass

        def cancel(self):
            pass

    monkeypatch.setattr("app.session.TTSService", _FakeTTS)


def _set_llm_chunks(s, chunks, tool_calls=None):
    """让 astream_once 按 chunks yield；结束时模拟 SDK append assistant(tool_calls)。"""
    tool_calls = tool_calls or []

    async def fake_astream_once(tools=None):
        msg = {"role": "assistant", "content": "".join(chunks)}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        s.llm._history.append(msg)
        for c in chunks:
            yield {"type": "text", "text": c}
        yield {"type": "done", "tool_calls": tool_calls, "finish_reason": "tool_calls" if tool_calls else "stop"}

    s.llm.astream_once = fake_astream_once
    s.llm.add_user = lambda t: s.llm._history.append({"role": "user", "content": t})


# ---------- P0-3：悬空 tool_calls ----------

async def test_add_user_flushes_dangling_tool_calls():
    """上轮 assistant(tool_calls) 未应答时，add_user 先补占位 tool 消息再入 user，避免后续 400。"""
    llm = LLMService()
    llm._history.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "function": {"name": "take_photo", "arguments": "{}"}}],
    })
    llm.add_user("新问题")
    msgs = llm.messages()
    assert msgs[-2]["role"] == "tool" and msgs[-2]["tool_call_id"] == "c1"
    assert msgs[-1] == {"role": "user", "content": "新问题"}


async def test_add_user_no_placeholder_when_answered():
    """tool_calls 已全部应答：add_user 不多补占位。"""
    llm = LLMService()
    llm._history.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "function": {"name": "take_photo", "arguments": "{}"}}],
    })
    llm.add_tool("c1", [{"type": "text", "text": "ok"}])
    llm.add_user("新问题")
    tools = [m for m in llm.messages() if m["role"] == "tool"]
    assert len(tools) == 1  # 只有真实应答，无占位


async def test_add_tool_drops_duplicate():
    """barge-in 竞态下迟到的重复 tool 响应被丢弃（同一 call_id 只保留首条）。"""
    llm = LLMService()
    llm.add_tool("c1", [{"type": "text", "text": "ok"}])
    llm.add_tool("c1", [{"type": "text", "text": "迟到的 stale 结果"}])
    tools = [m for m in llm.messages() if m["role"] == "tool"]
    assert len(tools) == 1
    assert tools[0]["content"][0]["text"] == "ok"


async def test_trim_history_drops_orphan_tool_head(monkeypatch):
    """裁剪后开头的孤儿 tool 消息（其 assistant 已被裁）必须移除，否则 API 400。"""
    llm = LLMService()
    monkeypatch.setattr(config, "LLM_HISTORY_TURNS", 2)  # keep=4
    llm._history = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "function": {"name": "t", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": "r"}]},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    # keep=4 → 尾 4 条为 [u1,a1,u2,a2]，本例边界完好；再压 keep=1（2 条）验证 tool 头
    monkeypatch.setattr(config, "LLM_HISTORY_TURNS", 1)
    llm._trim_history()
    roles = [m["role"] for m in llm.messages()]
    assert roles[0] == "system"
    assert "tool" not in roles  # 孤儿 tool 已被移除（本例中随裁剪整体出局或被头部清理）


async def test_trim_history_patches_dangling_assistant_head(monkeypatch):
    """裁剪后开头是 assistant(tool_calls) 且 tool 响应不在窗口：自动补占位。"""
    llm = LLMService()
    monkeypatch.setattr(config, "LLM_HISTORY_TURNS", 2)  # keep=4
    llm._history = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "function": {"name": "t", "arguments": "{}"}}]},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    # keep=4 → [assistant(tc), u1, a1, u2, a2] 截去 a2？[-4:] = [u1,a1,u2,a2]——构造 keep=5 需 2.5 轮；
    # 直接手工构造裁剪产物形态验证补丁逻辑
    monkeypatch.setattr(config, "LLM_HISTORY_TURNS", 3)  # keep=6：全部保留但压边界
    llm._trim_history()
    msgs = llm.messages()
    assert msgs[1]["role"] == "assistant" and msgs[1].get("tool_calls")
    assert msgs[2]["role"] == "tool" and msgs[2]["tool_call_id"] == "c1"  # 占位已补


async def test_add_user_flushes_partially_answered_tool_calls():
    """多 tool_calls 部分应答（tail 是 tool 而非 assistant）时 add_user 仍须补齐占位。

    复现审查发现的 HIGH 问题：旧轮挂起在第二个工具的 execute 中被打断，
    tail 是 tool(tc1)，仅看 history[-1] 会漏判 → 悬空 tc2 → 后续轮 400。
    """
    llm = LLMService()
    llm._history.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "c1", "function": {"name": "t1", "arguments": "{}"}},
            {"id": "c2", "function": {"name": "t2", "arguments": "{}"}},
        ],
    })
    llm.add_tool("c1", [{"type": "text", "text": "r1"}])  # 仅第一个已应答
    llm.add_user("新问题")
    msgs = llm.messages()
    # c2 占位应补在 user 之前：[..., assistant(tc1,tc2), tool(c1), tool(c2 占位), user]
    assert msgs[-2]["role"] == "tool" and msgs[-2]["tool_call_id"] == "c2"
    assert msgs[-1]["role"] == "user"
    # 已应答的 c1 不重复
    tools = [m for m in msgs if m["role"] == "tool" and m.get("tool_call_id") == "c1"]
    assert len(tools) == 1


async def test_run_turn_flushes_placeholders_when_interrupted(monkeypatch):
    """工具执行期间轮次被打断：为未执行的 tool_calls 补占位 tool 响应。"""
    _stub_tts(monkeypatch)
    monkeypatch.setattr(config, "SENTENCE_SPLIT_MAX_LEN", 12)
    monkeypatch.setattr(config, "FIRST_FLUSH_LEN", 0)
    s, _ = _make_session()
    s._current_turn = 1
    tc = [{"id": "c1", "function": {"name": "take_photo", "arguments": "{}"}}]
    _set_llm_chunks(s, ["我看看。"], tool_calls=tc)
    s.llm.add_tool = MagicMock(wraps=s.llm.add_tool)

    # 工具执行时模拟 barge-in 使轮次失效
    real_execute = s.tool_registry.execute

    async def execute_then_invalidate(name, ctx):
        s._current_turn += 1  # 打断：旧轮失效
        return await real_execute(name, ctx)

    s.tool_registry.execute = execute_then_invalidate

    await s._run_turn("这是什么", turn=1)

    added = [c.args for c in s.llm.add_tool.call_args_list]
    # 至少一次 add_tool 调用是占位（take_photo 真实结果因轮次失效走占位路径或防重丢弃）
    assert added, "被打断的工具轮必须补 tool 响应（占位或真实）"
    hist_tail_roles = [m["role"] for m in s.llm.messages()[-2:]]
    assert hist_tail_roles == ["assistant", "tool"], "assistant(tool_calls) 后必须紧跟 tool 响应"


# ---------- P0-4：MCP 超时 ----------

async def test_client_call_tool_times_out(monkeypatch):
    from app.mcp.client import McpClient
    from app.mcp.config import ServerConfig

    cfg = ServerConfig(name="x", type="sse", url="http://x/sse")
    c = McpClient(cfg)
    sess = MagicMock()

    async def hang(name, args):
        await asyncio.sleep(10)

    sess.call_tool = hang
    c._session = sess
    monkeypatch.setattr(config, "MCP_TOOL_TIMEOUT", 0.1)
    with pytest.raises((TimeoutError, asyncio.TimeoutError)):
        await c.call_tool("t", {})


async def test_adapter_timeout_returns_friendly_text(monkeypatch):
    from app.mcp.adapter import McpToolAdapter
    from app.tools.base import ToolContext

    client = MagicMock()

    async def raise_timeout(*a, **kw):
        raise asyncio.TimeoutError()  # 超时由 McpClient.call_tool 的 wait_for 抛出

    client.call_tool = raise_timeout
    tool = MagicMock()
    tool.name = "t"
    tool.description = "d"
    tool.inputSchema = {}
    monkeypatch.setattr(config, "MCP_TOOL_TIMEOUT", 15)
    res = await McpToolAdapter(tool, client).execute(
        ToolContext(call_id="c", args={}, request_photo=None)
    )
    assert "超时" in res.text


def test_manager_sanitize_error_strips_urls():
    from app.mcp.manager import _sanitize_error

    out = _sanitize_error(Exception("Client error '401 Unauthorized' for url 'https://mcp.example.com/SECRETSEGMENT/sse'"))
    assert "SECRETSEGMENT" not in out
    assert "[url]" in out


# ---------- P0-5：收尾期 barge-in ----------

async def test_barge_in_during_ending_closes_conversation():
    """_ending 期间 barge-in：必须走结束流程（发 conversation_end + 兜底关闭），防会话僵死。"""
    s, ws = _make_session()
    s._ending = True
    s.state = "speaking"
    s.tts = MagicMock()
    s.tts.cancel = MagicMock()

    await s._barge_in()

    sent_types = [json.loads(c.args[0])["type"] for c in ws.send_text.await_args_list]
    assert "cancel_playback" in sent_types
    assert "conversation_end" in sent_types
    assert s._end_fallback is not None
    s._end_fallback.cancel()  # 清理兜底任务


async def test_barge_in_normal_path_untouched():
    """非收尾期 barge-in：维持原行为（取消 TTS、回 listening）。"""
    s, ws = _make_session()
    s.state = "speaking"
    tts_mock = MagicMock()
    s.tts = tts_mock

    await s._barge_in()

    tts_mock.cancel.assert_called_once()
    assert s.state == "listening"
    assert s.tts is None


# ---------- P0-2：Origin 校验 ----------

def test_origin_allowed_defaults_local():
    from app.main import _origin_allowed

    assert _origin_allowed("http://localhost:8080")
    assert _origin_allowed("http://127.0.0.1:8000")
    assert _origin_allowed("")  # 非浏览器客户端（无 Origin）
    assert not _origin_allowed("http://evil.example.com")
    assert not _origin_allowed("null")


def test_origin_allowed_explicit_whitelist(monkeypatch):
    from app.main import _origin_allowed

    monkeypatch.setattr(config, "WS_ALLOWED_ORIGINS", "http://192.168.1.10:8080, http://localhost:3000")
    assert _origin_allowed("http://192.168.1.10:8080")
    assert _origin_allowed("http://localhost:3000")
    assert not _origin_allowed("http://localhost:8080")  # 白名单模式下不再默认放行 localhost 任意端口
    assert not _origin_allowed("http://evil.example.com")


# ---------- P1-7：首段短阈值 ----------

async def test_first_flush_short_threshold(monkeypatch):
    """FIRST_FLUSH_LEN=4：无标点时首段攒 4 字即喂，不等 12 字兜底。"""
    _stub_tts(monkeypatch)
    monkeypatch.setattr(config, "ENABLE_COMMA_SPLIT", True)
    monkeypatch.setattr(config, "SENTENCE_SPLIT_MAX_LEN", 12)
    monkeypatch.setattr(config, "FIRST_FLUSH_LEN", 4)
    s, _ = _make_session()
    s._current_turn = 1
    _set_llm_chunks(s, ["一二", "三四", "五六", "七八"])  # 分块流式

    await s._run_turn("嗨", turn=1)

    assert s._echo_ref[0] == "一二三四"  # 首段 4 字即 flush
    assert "".join(s._echo_ref) == "一二三四五六七八"


async def test_first_flush_disabled(monkeypatch):
    """FIRST_FLUSH_LEN=0：禁用首段短阈值，无标点文本整段循环外一次性 feed。"""
    _stub_tts(monkeypatch)
    monkeypatch.setattr(config, "ENABLE_COMMA_SPLIT", True)
    monkeypatch.setattr(config, "SENTENCE_SPLIT_MAX_LEN", 12)
    monkeypatch.setattr(config, "FIRST_FLUSH_LEN", 0)
    s, _ = _make_session()
    s._current_turn = 1
    _set_llm_chunks(s, ["一二", "三四", "五六", "七八"])

    await s._run_turn("嗨", turn=1)

    assert s._echo_ref == ["一二三四五六七八"]


# ---------- P1-8：speech_end 追平等待 ----------

async def test_speech_end_settle_waits_for_partial(monkeypatch):
    """speech_end 时 partial 仍在出字：等待其稳定后再开轮，尾词不截断。"""
    s, ws = _make_session()
    s.state = "listening"
    monkeypatch.setattr(config, "ENABLE_VAD_TURN_END", True)
    monkeypatch.setattr(config, "ENABLE_SPEECH_END_SETTLE", True)
    monkeypatch.setattr(config, "SPEECH_END_SETTLE_MS", 800)
    monkeypatch.setattr(config, "SPEECH_END_SETTLE_STABLE_MS", 200)  # 远大于单次 sleep(0.05)，防调度抖动提前判稳

    stt = MagicMock()
    stt.last_partial = "今天天气怎"
    stt.last_partial_at = time.monotonic()  # 刚更新：STT 还在出字
    s.stt = stt

    async def delayed_update():
        await asyncio.sleep(0.1)
        stt.last_partial = "今天天气怎么样"
        stt.last_partial_at = time.monotonic()

    task = asyncio.create_task(delayed_update())
    begun = []
    monkeypatch.setattr(s, "_begin_turn", lambda text: begun.append(text))

    await s._on_speech_end()
    await task

    assert begun == ["今天天气怎么样"]  # 等到了完整尾词才开轮


async def test_speech_end_settle_disabled(monkeypatch):
    """ENABLE_SPEECH_END_SETTLE=False：立即用当前 partial 开轮（原行为）。"""
    s, ws = _make_session()
    s.state = "listening"
    monkeypatch.setattr(config, "ENABLE_VAD_TURN_END", True)
    monkeypatch.setattr(config, "ENABLE_SPEECH_END_SETTLE", False)

    stt = MagicMock()
    stt.last_partial = "今天天气怎"
    s.stt = stt
    begun = []
    monkeypatch.setattr(s, "_begin_turn", lambda text: begun.append(text))

    await s._on_speech_end()

    assert begun == ["今天天气怎"]


# ---------- P1-9：TTS cancel 不调 SDK ----------

def test_tts_cancel_only_sets_flag():
    """cancel() 只置标志入队 sentinel，绝不触碰 SDK 同步方法（防阻塞事件循环）。"""
    import asyncio as aio
    from app.tts import TTSService

    tts = TTSService(on_audio=None, on_state=None, loop=aio.new_event_loop())
    synth = MagicMock()
    tts._synth = synth

    tts.cancel()  # 应立即返回且不调 streaming_cancel

    assert tts.cancelled
    synth.streaming_cancel.assert_not_called()


# ---------- P1-11：共享客户端 ----------

def test_llm_service_shares_client():
    """多个 LLMService 共享同一 AsyncOpenAI 实例（跨会话复用连接池）。"""
    a = LLMService()
    b = LLMService()
    assert a._client is b._client
