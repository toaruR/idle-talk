import logging

import pytest

from idle_talk.config import Config
from idle_talk.history import PlaybackHistory, history_window
from idle_talk.interrupt import (
    initial_action,
    is_backchannel,
    is_question,
    is_strong_utt,
)
from idle_talk.store import Store

CFG = Config()


@pytest.mark.parametrize("w", ["待って", "違う", "ちょっと", "ストップ"])
def test_stop_words_cancel(w):
    assert initial_action(w) == "cancel"


def test_other_word_duck():
    assert initial_action("今日は") == "duck"


@pytest.mark.parametrize("w", [
    "うん", "うんうん。", "へえ", "へぇ〜", "ふーん", "はいっ", "ああ、はい", "なるほどね", "あ、なるほど", "そうなんだ。",
    "そうなんですか", "そうですね", "うん、そうだね", "確かに", "マジか", "すごい!", "いいね", "フフフ。", "アハハハ", "ハ" * 200, "コホンッ!"])
def test_backchannel(w):
    assert is_backchannel(w)


@pytest.mark.parametrize("w", [
    "うん？", "そうなんですか?", "は" * 200 + "x", "はへ" * 14 + "x", "へふ" * 14 + "x", "うん" * 20, "いや", "待って", "ちょっと", "ストップ", "違う", "", "。", "むにゃ", "えっと", "いいよ", "分かった",
    "ありがとう", "はい、ストップ", "うん、それでさ", "そうですけど", "すごいのはどっち", "なるほど、じゃあ明日は", "ほんまの地形"])
def test_not_backchannel(w):
    assert not is_backchannel(w)


def test_question_clause():
    assert all(is_question(t) for t in ("好き？", "「見た？」", "どう思いますか。"))
    assert not any(is_question(t) for t in ("好きだよ。", "静かな朝だね。", ""))


def test_strong_utt():
    assert is_strong_utt(0.2, 0.1, False)
    assert not is_strong_utt(0.19, 0.1, False)
    assert is_strong_utt(0.01, 0.1, True)


def _pb(c, state, pos=0, e=1, u=1):
    return {"t": "playback", "epoch": e, "utterance_id": u, "chunk_id": c, "position_ms": pos, "state": state}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "t.db", db_backup=False)
    yield s
    s.close()


def test_history_only_finished(store):
    h = PlaybackHistory(store)
    for i, t in enumerate(["A。", "B。", "C。"]):
        h.register_chunk(1, 1, i, t)
    h.on_playback(_pb(0, "finished", 500))
    h.on_playback(_pb(1, "started", 100))
    h.on_playback(_pb(2, "dropped", 0))
    h.commit(1, 1, 10)
    rows = store.query("SELECT text, completed FROM turns")
    assert [(r[0], r[1]) for r in rows] == [("A。", 1)]


def test_history_sent_not_played_zero(store):
    h = PlaybackHistory(store)
    h.register_chunk(1, 1, 0, "X")
    h.on_playback(_pb(0, "started"))
    h.commit(1, 1, 10)
    assert store.query("SELECT COUNT(*) FROM turns WHERE completed=1")[0][0] == 0


def test_history_interrupted_stop_position(store):
    h = PlaybackHistory(store)
    h.register_chunk(1, 1, 0, "A。")
    h.register_chunk(1, 1, 1, "BBB。")
    h.on_playback(_pb(0, "finished", 500))
    h.on_playback(_pb(1, "started", 230))
    h.commit(1, 1, 10, interrupted=True)
    r = store.query("SELECT text, completed, stop_position_ms FROM turns")[0]
    assert (r[0], r[1], r[2]) == ("A。", 0, 230)
    assert "BBB" not in r[0]


def test_history_window_limit_and_log(store, caplog):
    for i in range(1000):
        store.add_turn(i, "user", f"t{i}", 1)
    with caplog.at_level(logging.INFO, logger="idle_talk.history"):
        w = history_window(store)
    assert len(w) <= CFG.N_TURNS == 8
    assert w[-1]["text"] == "t999"
    assert len([r for r in caplog.records if r.name == "idle_talk.history"]) == 1


def test_talk_log_records_played_text(store, tmp_path):
    from idle_talk.history import talk_log
    from idle_talk.main import open_talk_log
    path = tmp_path / "talk.log"
    handler = open_talk_log(path)
    try:
        h = PlaybackHistory(store)
        h.register_chunk(1, 1, 0, "こんにちは。")
        h.register_chunk(1, 1, 1, "未再生。")
        h.on_playback(_pb(0, "finished", 500))
        h.commit(1, 1, 10)
        h.register_chunk(1, 2, 0, "途中。")
        h.register_chunk(1, 2, 1, "続き。")
        h.on_playback(_pb(0, "finished", 300, u=2))
        h.on_playback(_pb(1, "started", 100, u=2))
        h.commit(1, 3, 30, interrupted=True)  # 再生済みが無い中断は記録しない
        h.commit(1, 2, 20, interrupted=True)
    finally:
        talk_log.removeHandler(handler)
        handler.close()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [ln.split(" ", 2)[2] for ln in lines] == ["AI: こんにちは。", "AI(中断): 途中。"]
