"""AI 自身の機能の一覧 (2026-12-05)。

通常応答の system に「今使える機能」と「今は使えない機能」を足し、聞かれたらこの一覧から答えさせる。
ドラマモード中に「ライトを暗くして」と言われ、家電操作が外れていたのに LLM が「一段暗ぐしてみっぺ」と
操作したふりをした (実機 2026-12-05)。一覧に無いことはできないと答えさせる。
"""
from __future__ import annotations

from typing import NamedTuple

HEADER = "\n\n# あなた (このアプリ) の機能\n今使えること:\n"
RULE = ("\nこの一覧に無いこと・今は使えないことは、できないと正直に答え、やったふりや「やってみる」と言わない。"
        "家電の操作・検索・ページを読むのは別の仕組みが行い、あなたの返事では実行されない。"
        "機能やできることを聞かれたら、この一覧から答える。")

# 家電の登録名 (remo-signals.json) を話し言葉に
_SIGNAL_WORDS = {"light:on": "照明をつける", "light:off": "照明を消す", "light:up": "照明を一段明るく",
                 "light:down": "照明を一段暗く", "ac:on": "エアコンをつける", "ac:off": "エアコンを消す"}


class Capabilities(NamedTuple):
    search: bool = False  # Web 検索
    realtime: bool = False  # X の投稿も調べる
    page: bool = False  # 見ているページを読む
    signals: tuple[str, ...] = ()  # 家電の登録名。空なら家電操作なし
    control_off: str = ""  # 家電操作を今使えない理由 (モード名)。空なら使える
    wake: tuple[str, ...] = ()  # ChatGPT を呼ぶ呼びかけ。空なら無し
    voice_id: bool = False  # 声で相手を見分ける
    vision: bool = False  # 画像を読める (画面・カメラ・ドラマの画面)
    topics: bool = False  # ニュースの話題カード
    weather: bool = False  # 天気


def appliance_words(signals: tuple[str, ...]) -> str:
    """登録名を「照明をつける・照明を消す・照明を 100%」のように並べる。"""
    words: list[str] = []
    for key in signals:
        if key in _SIGNAL_WORDS:
            words.append(_SIGNAL_WORDS[key])
        elif key.startswith("light:level:"):
            words.append(f"照明を {key.rsplit(':', 1)[1]}%")
        elif key.startswith(("ac:cool:", "ac:heat:")):
            _, mode, deg = key.split(":")
            words.append(f"{'冷房' if mode == 'cool' else '暖房'} {deg} 度")
    return "・".join(dict.fromkeys(words))


def capability_note(c: Capabilities) -> str:
    """通常応答の system に足す機能の一覧。"""
    can = ["- 声で雑談し、話した内容 (名前・好み・予定) を覚える", "- 日本の今の時刻と日付を答える"]
    off: list[str] = []
    if c.voice_id:
        can.append("- 声で相手を見分け、名前で呼ぶ")
    if c.search:
        can.append("- 分からないことを Web で調べて答える" + ("。X (旧 Twitter) の投稿も見る" if c.realtime else ""))
    if c.page:
        can.append("- 「このページどう思う？」で、ブラウザで見ているページを読んで答える。要約は ChatGPT で開く")
    if c.signals:
        line = f"家電を赤外線で操作する (登録済み: {appliance_words(c.signals)})。登録していない操作はできない"
        if c.control_off:
            off.append(f"- {line}。今は{c.control_off}中なので使えない (モードを止めれば使える)")
        else:
            can.append("- " + line)
    if c.wake:
        can.append(f"- 「{c.wake[0]}」と呼ぶと ChatGPT の音声会話に引き継ぐ")
    if c.topics or c.weather:
        can.append("- " + "・".join(w for w, on in (("ニュース", c.topics), ("天気", c.weather)) if on)
                   + "の話題を自分から話す (自発発話をオンにしたとき)")
    modes = ["ドラマを一緒に見る (音で台詞を聞く)", "文字起こし"]
    if c.vision:
        modes[0] = "ドラマを一緒に見る (台詞と画面)"
        modes += ["画面を一緒に見る", "カメラで見る"]
    can.append(f"- 画面のボタンで切り替えるモード: {'・'.join(modes)}。声では切り替えられない")
    note = HEADER + "\n".join(can)
    if off:
        note += "\n今は使えないこと:\n" + "\n".join(off)
    return note + RULE
