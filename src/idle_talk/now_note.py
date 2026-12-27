"""日本の現在時刻 (2026-12-27)。

LLM は時計を持たないので、時刻や日付を聞かれた発話にだけ、日本時間の今を添えて答えさせる。
system に入れると毎分変わって履歴までの KV キャッシュが無効になるので、最後の利用者発話の末尾に足す。
"""
from __future__ import annotations

import datetime as dt
import re

JST = dt.timezone(dt.timedelta(hours=9))  # 夏時間は無い。Windows の zoneinfo は tzdata が要るので固定の差で持つ
# 時刻・日付の話。関係ない発話に当たっても、聞かれていなければ触れないよう NOTE で指示する
TIME_WORDS = re.compile(r"(?:何|なん)(?:時|じ|分|日|にち|月|がつ|年|曜)|時刻|時間|日付|日にち|曜日|何の日|"
                        r"(?:今日|きょう|今|いま)(?:って|は|が)?(?:いつ|平日|休日)")
_NOTE = ("\n\n(日本の現在時刻: {now}。今の時刻や日付を聞かれていたら、調べたり推測したりせず、この時刻で答えてください。"
         "前の会話に出た時刻は古いので使わないでください。聞かれていなければ触れないでください)")


def now_text(now_ms: int) -> str:
    """「2026年12月27日 日曜日 午後8時2分」。PC の時間帯の設定によらず日本時間。"""
    t = dt.datetime.fromtimestamp(now_ms / 1000, JST)
    return (f"{t.year}年{t.month}月{t.day}日 {'月火水木金土日'[t.weekday()]}曜日 "
            f"{'午前' if t.hour < 12 else '午後'}{t.hour % 12}時{t.minute}分")


def with_now_note(messages: list[dict], now_ms: int) -> list[dict]:
    """最後の利用者発話が時刻・日付の話なら、その複製に日本の現在時刻を足す。それ以外はそのまま返す。"""
    last = messages[-1] if messages else None
    if (last is None or last["role"] != "user" or not isinstance(last["content"], str)
            or not TIME_WORDS.search(last["content"])):
        return messages
    return messages[:-1] + [{**last, "content": last["content"] + _NOTE.format(now=now_text(now_ms))}]
