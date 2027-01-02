"""AI の声の最中の短い声 (相槌) を拾う (設計書 5.1)。

発話の開始には [vad].onset_ms (実機 200ms) の連続した音が要るが、「うん」「はい」「へえ」は声の部分が 200ms ほどしかなく、
AI に向かって打った相槌が発話として始まらずに消えていた (実機 2026-12-31)。onset_ms を下げると物音・回り込みのたびに
AI の音量が下がるので、発話の経路とは別に短い音を集め、音量も再生も変えずに認識だけして相槌かを見る。
"""
from __future__ import annotations

from collections import deque

from .vad import FRAME_MS

SOFT_ONSET_MS = 100     # この長さ閾値以上が続いたら短い声の候補にする
SOFT_HANGOVER_MS = 200  # 閾値未満がこの長さ続いたら終わり (EnergyVad の hangover と同じ)
SOFT_MAX_MS = 1500      # これより長く続く音は相槌ではない (回り込み・雑音)
SOFT_LEAD_MS = 300      # 候補の前の音も認識に渡す長さ (ingress.PRE_ROLL_MS と同じ)


class SoftVoice:
    def __init__(self) -> None:
        self._lead: deque[bytes] = deque(maxlen=(SOFT_LEAD_MS + SOFT_ONSET_MS) // FRAME_MS)
        self.reset()

    def reset(self) -> None:
        self._lead.clear()
        self._buf: list[bytes] | None = None
        self._loud = self._quiet = 0
        self._too_long = False

    @property
    def active(self) -> bool:
        return self._buf is not None

    def feed(self, frame: bytes, loud: bool, playing: bool) -> bytes | None:
        """1 フレームを受け、短い声が終わったらその音 (前後の音を含む) を返す。始まりは AI の再生中 (playing) に限る。"""
        if self._buf is None:
            self._lead.append(frame)
            self._loud = self._loud + 1 if loud and playing else 0
            if self._loud * FRAME_MS >= SOFT_ONSET_MS:
                self._buf, self._quiet, self._too_long = list(self._lead), 0, False
            return None
        if not self._too_long:
            self._buf.append(frame)
            self._too_long = len(self._buf) * FRAME_MS > SOFT_LEAD_MS + SOFT_MAX_MS
        self._quiet = 0 if loud else self._quiet + 1
        if self._quiet * FRAME_MS < SOFT_HANGOVER_MS:
            return None
        pcm = None if self._too_long else b"".join(self._buf)
        self.reset()
        return pcm
