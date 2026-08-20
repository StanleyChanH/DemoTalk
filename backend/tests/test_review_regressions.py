"""独立审查发现的回归测试（双开轮竞态 / TTS 零文本 / STT fatal）。"""
import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

from app import config
from app.session import Session


# ---------- helpers（同 test_p0_p1_fixes.py）----------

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


# ---------- 回归：settle 竞态 / TTS 零文本 / STT fatal ----------

async def test_speech_end_no_double_turn_when_final_won(monkeypatch):
    """settle 等待期间 STT final 先到开轮：speech_end 返回后不得再开一轮。

    回归防护：settle 内多次 sleep 让出事件循环，若返回后不复查 _endpoint_done，
    旧 partial 残留会导致双 user_final + 双开轮（顶掉进行中的轮）。
    """
    s, _ = _make_session()
    s.state = "listening"
    monkeypatch.setattr(config, "ENABLE_VAD_TURN_END", True)
    monkeypatch.setattr(config, "ENABLE_SPEECH_END_SETTLE", True)
    monkeypatch.setattr(config, "SPEECH_END_SETTLE_MS", 800)
    monkeypatch.setattr(config, "SPEECH_END_SETTLE_STABLE_MS", 200)

    stt = MagicMock()
    stt.last_partial = "今天天气怎么样"
    stt.last_partial_at = time.monotonic()  # 刚更新 → settle 会等待
    s.stt = stt

    begun = []

    def fake_begin(text):
        begun.append(text)
        # 模拟 _begin_turn 的闸门副作用
        s._endpoint_done = True
        s._t_turn_start = time.monotonic()
        s._turn_user_text = text

    monkeypatch.setattr(s, "_begin_turn", fake_begin)

    async def final_wins():
        await asyncio.sleep(0.05)  # settle 第一个 sleep 期间，final 先到开轮
        fake_begin("今天天气怎么样")

    task = asyncio.create_task(final_wins())
    await s._on_speech_end()
    await task

    assert len(begun) == 1  # speech_end 未重复开轮


async def test_tts_zero_text_finish_emits_tts_end_and_closes_preconnect_ws(monkeypatch):
    """零文本 finish：worker 投递 tts_end（防状态机卡死）且关闭预连接的 ws（防泄漏）。"""
    import app.tts as tts_mod

    events = []

    async def on_state(ev, src):
        events.append(ev)

    tts = tts_mod.TTSService(
        on_audio=None, on_state=on_state,
        loop=asyncio.get_running_loop(), preconnect=True,
    )
    fake_ws = MagicMock()
    fake_synth = MagicMock()
    fake_synth.ws = fake_ws
    monkeypatch.setattr(tts_mod, "SpeechSynthesizer", lambda **kw: fake_synth)

    tts.start()
    tts.finish()  # 不 feed 任何文本
    tts._thread.join(timeout=2)
    await asyncio.sleep(0.01)  # 让 run_coroutine_threadsafe 投递的回调在事件循环上执行

    assert "tts_end" in events
    fake_ws.close.assert_called_once()  # 预连接的 ws 被关闭


async def test_stt_fatal_idempotent_and_reports_once():
    """session._on_stt_fatal：on_error 与 on_close 先后触发时仅向用户上报一次。"""
    s, ws = _make_session()
    s.state = "listening"

    await s._on_stt_fatal("识别服务出错")
    await s._on_stt_fatal("识别连接已断开")

    errors = [
        json.loads(c.args[0]) for c in ws.send_text.await_args_list
        if json.loads(c.args[0]).get("type") == "error"
    ]
    assert len(errors) == 1
    assert "语音识别" in errors[0]["message"]


async def test_stt_notify_fatal_parks_dead_rec_for_stop():
    """stt._notify_fatal：置空当前实例（feed 静默）+ 暂存 dead_rec，stop() 仍优雅收尾。"""
    from app.stt import STTService

    stt = STTService(on_partial=None, on_final=None, loop=asyncio.get_running_loop())
    rec = MagicMock()
    stt._recognition = rec

    stt._notify_fatal("识别连接已断开")

    assert stt._recognition is None  # feed 静默丢弃
    assert stt._dead_rec is rec

    stt.stop()
    rec.stop.assert_called_once()  # dead_rec 也被优雅 stop
