"""発話中の先読み ([llm].prefill / swa_full、2026-12-19)。"""
import asyncio
import json
import threading

import pytest
from mocks import FakeClock, mock_asr_send
from mocks_browser import MockBrowser

from idle_talk.clients import PREFILL_MARK, AsrClient, LlmClient
from idle_talk.config import LlmLaunch, load_llm_launch
from idle_talk.director import IdleTalkDirector
from idle_talk.llm_supervisor import build_llama_argv
from idle_talk.pipeline import CONTROL_NOTE
from idle_talk.store import Store
from idle_talk.vad import EnergyVad
from idle_talk.web_search import with_search_rule

TEMPLATE = "<|turn>system\n{s}<turn|>\n{h}<|turn>user\n{u}<turn|>\n<|turn>model\n"


def test_swa_full_and_prefill_config(tmp_path):
    f = tmp_path / "s.toml"
    f.write_text('[llm]\nmodel = "m.gguf"\nswa_full = true\nprefill = true\n', encoding="utf-8")
    launch = load_llm_launch(f)
    assert launch.swa_full is True and launch.prefill is True
    assert "--swa-full" in build_llama_argv(launch, 8091)
    assert "--swa-full" not in build_llama_argv(LlmLaunch(model="m.gguf"), 8091)
    assert "--cache-ram" not in build_llama_argv(launch, 8091)  # -1 (既定) なら llama-server の既定に任せる
    f.write_text('[llm]\nmodel = "m.gguf"\ncache_ram = 6144\n', encoding="utf-8")
    argv = build_llama_argv(load_llm_launch(f), 8091)
    assert argv[argv.index("--cache-ram") + 1] == "6144"
    f.write_text('[llm]\ncache_ram = -2\n', encoding="utf-8")
    with pytest.raises(ValueError, match="cache_ram"):
        load_llm_launch(f)
    f.write_text('[llm]\nprefill = 1\n', encoding="utf-8")
    with pytest.raises(ValueError, match="boolean"):
        load_llm_launch(f)


def test_client_prefill_cuts_at_open_user_turn():
    sent = []

    def post(url, body, timeout):
        req = json.loads(body)
        sent.append((url, req))
        if url.endswith("/apply-template"):
            m = req["messages"]
            return json.dumps({"prompt": TEMPLATE.format(s=m[0]["content"], h="", u=m[-1]["content"])}).encode()
        return json.dumps({"content": "", "timings": {"prompt_n": 12}}).encode()

    c = LlmClient("http://x", post=post)
    c.lora_scale = lambda messages: 1.0
    assert c.prefill([{"role": "system", "content": "S"}]) == 12
    (u1, t), (u2, comp) = sent
    assert u1 == "http://x/apply-template" and t["messages"][-1] == {"role": "user", "content": PREFILL_MARK}
    assert u2 == "http://x/completion"
    assert comp["prompt"] == "<|turn>system\nS<turn|>\n<|turn>user\n"  # 利用者発話は開いたまま
    assert comp["n_predict"] == 0 and comp["cache_prompt"] is True
    assert comp["lora"] == [{"id": 0, "scale": 1.0}]  # 本番の要求と同じ LoRA の強さ


def _director(tmp_path, gate=None):
    clock = FakeClock()
    store = Store(tmp_path / "t.db", db_backup=False)
    finals = []

    def llm(messages):
        finals.append(messages)
        yield "そうなんだ。"

    d = IdleTalkDirector(store, llm, lambda text: b"RIFF....WAVE", lambda: None, EnergyVad(),
                         AsrClient(mock_asr_send(clock)), clock=clock, now_ms=lambda: 1000)
    pre = []

    def prefill(messages):
        if gate is not None:
            gate.wait(5)
        pre.append(messages)
        return 10
    d.llm_prefill = prefill
    b = MockBrowser(auto_playback=True)
    b.attach(d.core)
    return d, b, store, pre, finals


async def until(pred, timeout=5.0):
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        assert asyncio.get_running_loop().time() < end, "timeout"
        await asyncio.sleep(0.01)


def _prefix_of(pre: list[dict], final: list[dict]) -> bool:
    """先読みの messages が、本番の要求の「最後の利用者発話の前」まで一致する (KV を使い回せる)。"""
    return pre == final[:-1]


def test_prefill_matches_final_prefix(tmp_path):
    async def run():
        d, b, store, pre, finals = _director(tmp_path)
        d.web_search = object()  # 検索の指示も system に足される
        try:
            for _ in range(6):  # 履歴の窓 (N_TURNS) がずれるまで話す
                b.speak()
                await until(lambda: d.fsm.ctx.state.value == "idle" and len(finals) == len(pre) and finals)
            assert len(pre) == len(finals) == 6
            for p, f in zip(pre, finals):
                assert _prefix_of(p, f), (p, f)
            assert pre[-1][0]["content"].endswith(with_search_rule([])[0]["content"])  # 検索の指示まで入れる
        finally:
            store.close()
    asyncio.run(run())


def test_prefill_includes_control_note(tmp_path):
    async def run():
        d, b, store, pre, finals = _director(tmp_path)
        class Remo:  # 操作しなかった発話: 家電操作の注意が system に付く
            signals = ("light:on",)

            def __call__(self, text, llm, current):
                return None
        d.remo = Remo()
        try:
            b.speak()
            await until(lambda: d.fsm.ctx.state.value == "idle" and finals)
            assert pre[0][0]["content"].endswith(CONTROL_NOTE)
            assert _prefix_of(pre[0], finals[0])
        finally:
            store.close()
    asyncio.run(run())


def test_final_waits_for_running_prefill(tmp_path):
    async def run():
        gate = threading.Event()
        d, b, store, pre, finals = _director(tmp_path, gate=gate)
        try:
            b.speak()
            await until(lambda: d.fsm.ctx.state.value == "preparing")
            await asyncio.sleep(0.2)
            assert not finals  # 先読みが終わるまで本番を投げない (PREFILL_WAIT_S まで)
            gate.set()
            await until(lambda: d.fsm.ctx.state.value == "idle" and finals)
            assert pre
        finally:
            gate.set()
            store.close()
    asyncio.run(run())


def test_prefill_failure_does_not_block(tmp_path):
    async def run():
        d, b, store, _pre, finals = _director(tmp_path)

        def broken(messages):
            raise OSError("connection refused")
        d.llm_prefill = broken
        try:
            b.speak()
            await until(lambda: d.fsm.ctx.state.value == "idle" and finals)
        finally:
            store.close()
    asyncio.run(run())


def test_no_prefill_in_transcribe_mode(tmp_path):
    async def run():
        d, _b, store, pre, _finals = _director(tmp_path)
        d.transcribe_on = True
        try:
            d._start_prefill()
            await asyncio.sleep(0.05)
            assert not pre
        finally:
            store.close()
    asyncio.run(run())
