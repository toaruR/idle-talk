"""AI の声の最中の短い相槌: 発話として始まらない声を拾い、次の発話で LLM に伝える (設計書 5.1)。"""
import asyncio

import pytest
from mocks_browser import LOUD, QUIET
from test_integration_interrupt import make, state, until

from idle_talk.soft_voice import SOFT_LEAD_MS, SOFT_MAX_MS, SoftVoice
from idle_talk.vad import FRAME_MS, EnergyVad

F = b"\1\0" * 320


def feed(sv, loud, quiet, playing=True):
    out = [sv.feed(F, True, playing) for _ in range(loud)] + [sv.feed(F, False, playing) for _ in range(quiet)]
    return [x for x in out if x]


def test_soft_voice_returns_short_voice_with_lead():
    sv = SoftVoice()
    assert feed(sv, 0, 30) == []
    got = feed(sv, 8, 12)
    assert len(got) == 1 and len(got[0]) == len(F) * (SOFT_LEAD_MS // FRAME_MS + 8 + 10)
    assert not sv.active


def test_soft_voice_ignores_click_long_sound_and_silence_of_ai():
    sv = SoftVoice()
    assert feed(sv, 4, 12) == []  # 80ms の物音
    assert feed(sv, SOFT_MAX_MS // FRAME_MS + 20, 12) == []  # 相槌には長すぎる
    assert feed(sv, 8, 12, playing=False) == []
    assert len(feed(sv, 8, 12)) == 1  # 捨てた後も続けて使える


def build(tmp_path, words):
    d, b, store = make(tmp_path, texts=["こんにちは", *words], auto_playback=False)
    d.ingress.vad = EnergyVad(onset_frames=10)
    d.ingress._onset_head = 9
    return d, b, store


def murmur(b, frames=8):
    for f in [LOUD] * frames + [QUIET] * 12:
        b.send_frame(f)


def bc_events(store):
    return store.query("SELECT id FROM events WHERE kind='user_backchannel'")


async def playing(d, b):
    b.speak()
    await until(lambda: state(d) == "ai_playing" and d._gen_done and b.chunks)
    ep, utt, cid, _ = b.chunks[0]
    b.playback(ep, utt, cid, "started")


@pytest.mark.parametrize("word", ["うん", "へえ。", "なるほど"])
def test_soft_backchannel_is_noted_without_ducking(tmp_path, word):
    async def run():
        d, b, store = build(tmp_path, [word])
        try:
            await playing(d, b)
            murmur(b)
            await until(lambda: not d._soft_busy)
            assert len(bc_events(store)) == 1 and state(d) == "ai_playing"
            assert b.of("duck") == [] and b.of("cancel") == []
            assert word in [m["text"] for m in b.of("transcript")]
            assert "相槌を打って" in d._chat_messages()[0]["content"]
            assert store.query("SELECT text FROM turns WHERE role='user'")[0]["text"] == "こんにちは"
            assert d.ingress.shm_count == 0
        finally:
            store.close()
    asyncio.run(run())


def test_soft_noise_and_echo_leave_playback_alone(tmp_path):
    async def run():
        d, b, store = build(tmp_path, ["相席", "待って", "、。"])
        try:
            await playing(d, b)
            for _ in range(3):
                murmur(b)
                await until(lambda: not d._soft_busy)
            assert bc_events(store) == [] and state(d) == "ai_playing" and b.of("duck") == b.of("cancel") == []
            d._ai_text = "うん、いい天気です"
            d.texts_q.append("うん")
            murmur(b)
            await until(lambda: not d._soft_busy)
            assert bc_events(store) == []
        finally:
            store.close()
    asyncio.run(run())


def test_note_reaches_only_the_next_utterance(tmp_path):
    async def run():
        d, b, store = build(tmp_path, ["うん"])
        try:
            await playing(d, b)
            murmur(b)
            await until(lambda: not d._soft_busy)
            for ep, utt, cid, _ in b.chunks:
                b.playback(ep, utt, cid, "started")
                b.playback(ep, utt, cid, "finished")
            await until(lambda: state(d) == "idle")
            assert "「うん」" in d._chat_messages()[0]["content"]
            d._cur = {"epoch": 0, "utt": 99, "chunks": set(), "finished": set(), "asks": set()}
            d._finalize_utterance("spontaneous", interrupted=False)
            assert "相槌を打って" not in d._chat_messages()[0]["content"]
        finally:
            store.close()
    asyncio.run(run())
