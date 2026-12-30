"""割り込み判定 (設計書 5.1)。純粋関数のみ。"""
from __future__ import annotations

import re
import unicodedata

from .config import Config

# 相槌 (聞いている合図・短い感想・笑い声・咳払い)。_reading で揃えた文字列が、これの繰り返しだけなら相槌とみなす。
# 用件・返事になりうる語 (いいよ・分かった・ありがとう・いや・えっと 等) は入れない: 入れると止めたいのに止まらない
_BACKCHANNEL = re.compile(
    "(?:"
    "うん|ふん|ほう|ほ(?!ん)|へえ*|ええ|はい|ああ|おお|うわあ*|わあ|あら"
    "|なるほど?(?:ね|な|ですね)?"
    "|そう(?:です|っす|なん(?:だ|や|です))?(?:よ?ね|か|な)?|そうだ(?:よ?ね|な)?|そうなの(?:か|ね)?|そ[うっ]*か"
    "|(?:確か|たしか)に(?:ね|な)?"
    "|(?:本当|ほんと|ほんとう)(?:に|だ|です|か)?(?:ね|か)?|まじ(?:か|で|かよ|っすか|ですか)?"
    "|すご(?:い|いです)?(?:よ?ね|な)?|すげえ(?:な|ね)?|さすが(?:だね|ですね)?|やば(?:い|いね|いな)?"
    "|いい(?:です)?(?:ね|なあ*)|(?:分か|わか)る|(?:です|だ)よ?ね|大変(?:だ|です)よ?ね|おもしろい(?:です)?ね?|面白い(?:です)?ね?"
    "|[うあえ]?[はひふへ]{2,}+|くすっ?|ぐすっ?|くすり|こくっ|こくり|ごほっ|こほっ|こほん|ごほん"
    ")+")

BACKCHANNEL_MAX_CHARS = 30  # これより長い発話は相槌とみなさない
_STRIP = " 　、。,.!！"
_SMALL = str.maketrans("ぁぃぅぇぉァィゥェォ", "あいうえおアイウエオ")


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().strip(_STRIP)


def is_stop_word(text: str, cfg: Config | None = None) -> bool:
    cfg = cfg or Config()
    t = normalize(text)
    return any(w == t or (w in t and len(t) <= len(w) + 2) for w in cfg.STOP_WORDS)


def initial_action(text: str, cfg: Config | None = None) -> str:
    """AI再生中の VAD/ASR 語に対する即時動作。停止語は duck を経由せず cancel。"""
    return "cancel" if is_stop_word(text, cfg) else "duck"


def _reading(text: str) -> str:
    """カタカナをひらがなに、小書きの母音を大きい字に揃え、記号・空白・長音を除く (「ふーん」「フフフ。」「へぇ〜」)。"""
    t = unicodedata.normalize("NFKC", text).translate(_SMALL)
    t = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in t)
    return "".join(c for c in t if c.isalnum() and c != "ー").translate(_SMALL)


def is_backchannel(text: str) -> bool:
    """AI の話の途中に挟んだ相槌か。文字だけで決め、かかった時間は見ない (認識は必ず発話が終わった後に届く)。
    疑問形 (うん？) は聞き返しなので相槌にしない。"""
    raw = unicodedata.normalize("NFKC", text).strip().rstrip(_STRIP)
    if raw.endswith("?"):
        return False
    t = re.sub(r"(.)\1{2,}", r"\1\1", _reading(raw))  # 長い並びは照合が膨らむので縮める
    if len(t) > BACKCHANNEL_MAX_CHARS:
        return False
    # 「あなるほど」「えっすごい」の頭の 1 字は飛ばす。小さい「っ」は語尾に付くことがある (はいっ・へえっ)
    return any(_BACKCHANNEL.fullmatch(x) for x in (t, t.rstrip("っ"), re.sub("^[あえお]っ?", "", t)) if x)


def is_question(text: str) -> bool:
    """AI の節が問いかけで終わっているか (直後の「はい」「そうですね」は相槌ではなく返事)。"""
    raw = unicodedata.normalize("NFKC", text).strip().rstrip("」』)")
    return raw.endswith("?") or raw.rstrip("。").endswith(("ますか", "ですか", "ませんか"))


def is_strong_utt(user_volume: float, ai_avg_volume: float, continues_to_window_end: bool,
                  cfg: Config | None = None) -> bool:
    cfg = cfg or Config()
    if continues_to_window_end:
        return True
    if ai_avg_volume <= 0:
        return user_volume > 0
    return user_volume + 1e-9 >= ai_avg_volume * cfg.STRONG_UTT.volume_ratio
