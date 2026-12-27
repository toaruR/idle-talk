"""日本の現在時刻 (now_note)。"""
import asyncio
import datetime as dt

import pytest

from idle_talk.now_note import now_text, with_now_note
from idle_talk.pipeline import ResponsePipeline


def ms(*a) -> int:
    return int(dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp() * 1000)


NOW = ms(2026, 12, 27, 11, 2)


def _msgs(text):
    return [{"role": "system", "content": "S"}, {"role": "user", "content": text}]


@pytest.mark.parametrize("now,text", [
    (NOW, "2026年12月27日 日曜日 午後8時2分"),
    (ms(2026, 12, 31, 15, 0), "2027年1月1日 金曜日 午前0時0分"),  # UTC ではまだ前日
    (ms(2026, 12, 27, 3, 5), "2026年12月27日 日曜日 午後0時5分"),
    (ms(2026, 12, 27, 2, 59), "2026年12月27日 日曜日 午前11時59分"),
])
def test_now_text_is_japan_time(now, text):
    assert now_text(now) == text


@pytest.mark.parametrize("said", ["今何時？", "いまなんじ", "なん時だべ", "何時何分？", "時間教えて", "今の時刻は",
                                  "今日何日だっけ", "今日は何曜日？", "今日って平日？", "今日の日付は"])
def test_time_questions_get_now(said):
    msgs = _msgs(said)
    out = with_now_note(msgs, NOW)
    assert out[0] == msgs[0]  # system は変えない (KV キャッシュ)
    assert out[1]["content"].startswith(said) and "午後8時2分" in out[1]["content"]
    assert msgs[1]["content"] == said  # 元は変えない


@pytest.mark.parametrize("said", ["おはよう", "明日の天気は？", "いつもありがとう", "今日は寒いね"])
def test_other_talk_unchanged(said):
    msgs = _msgs(said)
    assert with_now_note(msgs, NOW) == msgs


def test_non_text_or_empty_unchanged():
    image = [{"role": "user", "content": [{"type": "text", "text": "今何時？"}]}]
    assert with_now_note(image, NOW) == image
    assert with_now_note([], NOW) == []


def _respond(answers, search=None, **kw):
    sent = []
    it = iter(answers)

    def llm(messages):
        sent.append(messages)
        yield next(it)

    p = ResponsePipeline(llm, lambda t: b"w", lambda: None, lambda *a: None, lambda m: None, now_ms=lambda: NOW)
    asyncio.run(p.respond(_msgs("今何時？"), search=search, **kw))
    return sent


def test_normal_response_gets_now():
    sent = _respond(["午後8時2分だよ。"], length_hint=True)
    assert "午後8時2分" in sent[0][-1]["content"] and sent[0][0]["content"] == "S"


def test_spontaneous_has_no_now():
    assert _respond(["やあ。"])[0][-1]["content"] == "今何時？"


def test_answer_after_search_gets_now():
    sent = _respond(["検索: 現在時刻", "午後8時2分だよ。"], search=lambda q: [], length_hint=True)
    assert len(sent) == 2 and "午後8時2分" in sent[1][-1]["content"]
