"""Director 結線 (設計書 2 / 4.3 / 4.4)。状態機械 + WS サーバ + 入出力 + ストアを単一イベントループで繋ぐ。

fsm.Director を継承した StateDirector が遷移ごとに state メッセージを 1 件送出する。
通常応答の再生は ResponsePipeline.play_utterance、キャンセルは ResponsePipeline.cancel を唯一の入口とし、
履歴確定は _finalize_utterance に一本化する (不変条件 3 / 4)。
"""
from __future__ import annotations

import asyncio
import base64
import difflib
import json
import logging
import random
import re
import socket
import subprocess
import threading
import time
from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from .backchannel import Backchannel, event_payload
from .capabilities import Capabilities, capability_note
from .camera import CameraCycle, Cameras, Source
from .chatgpt_voice import OK_RESULTS, ChatgptVoice
from .camera import describe as describe_camera
from .camera import grab as grab_camera
from .config import Config, Drama, Screen, Transcribe
from .drama import LEVEL_VOICE_RATIO, BleedMeter, DramaListener, is_ai_voice
from .echo_chain import CANCEL_KIND
from .epoch import Epoch
from .errors import ERR_OUT_OF_RANGE
from .fsm import Action, Ctx, Ev, Event, State, transition
from .fsm import Director as FsmDirector
from .history import PlaybackHistory, history_window, talk_log
from .ingress import Ingress
from .interrupt import is_backchannel, is_question, is_stop_word
from .memory import MIN_UTTERANCE_CHARS, extract_messages, memory_prompt, memory_snapshot, remember_extracted
from .metrics import MetricsRecorder
from .monitor import MicCapture, Monitor
from .persona import PersonaBook
from .pipeline import ResponsePipeline
from .protocol import is_drama, pack_down_chunk
from .screen import ScreenWatcher, decode_thumb
from .server import WsCore
from .spontaneous import Spontaneous
from .store import Store
from .topics import PICK_MAX, QuestionRatio, mark_used, parse_pick, pick_messages, select_cards
from .silero_vad import SPEECH_ON as SILERO_ON
from .silero_vad import SileroVad
from .soft_voice import SoftVoice
from .speaker_track import WINDOW_MS, ChangeDetector, SpeakerTrack
from .vad import FRAME_MS, EnergyVad, Vad, rms
from .voice_id import (ASK_MAX, ASK_PROMPT, ASK_QUESTION, ASKED_PROMPT, MIN_VOICE_MS, UNNAMED_PROMPT, VoiceBook,
                       name_messages, parse_name, parse_name_correction, speaker_prompt, voice_word)
from .web_search import X_TREND, link_items
from .weather import WEATHER_PROMPT, Forecast, WeatherTopics, residence
from .residence import ASK_NOTE, REPLY_WINDOW_MS, ResidenceQuestions

log = logging.getLogger("idle_talk.director")

# 自発発話で振る話題の種。毎回ランダムに 1 つ渡して、同じ話題の繰り返しを避ける。
SPONT_TOPICS = ("最近の天気や季節", "食べ物や料理", "休日の過ごし方", "最近気になっていること", "子どもの頃の思い出",
                "好きな音楽や映画", "旅行してみたい場所", "ちょっとした豆知識", "動物や生き物", "今日あったこと",
                "趣味や習い事", "仕事や勉強の息抜き", "もしもの話", "身近な道具や家電")
RADIO_PROMPT = ("(利用者は聞いているだけで返事はしません。ラジオのパーソナリティとして独り語りを続けてください。"
                "直前の話の続きでも、例えば{topic}のような新しい話題でも構いません。"
                "自分の感想やちょっとした体験談を交えて 3〜5 文で話し、質問や呼びかけで返事を求めないでください)")
# 話題カード (RSS) があれば SPONT_TOPICS より優先して 1 枚使う。概要は長すぎるとプロンプトを圧迫するので切り詰める
CARD_FACTS_MAX = 200
# カードで話すときに渡す直近の履歴ターン数。長いと独り語りの情景や言い回し (「雨の音」等) を引きずって繰り返す
CARD_TURNS = 2
CARD_RULES = "前の話の情景や言い回し (天気や音など) は繰り返さず、ニュースの内容を中心に話し、概要に無い事実は付け足さないでください。"
RADIO_CARD_PROMPT = ("(利用者は聞いているだけで返事はしません。ラジオのパーソナリティとして{topic}を紹介してください。"
                     + CARD_RULES + "自分の感想を交えて 3〜5 文で話し、質問や呼びかけで返事を求めないでください)")
CARD_PROMPT = ("(利用者は黙っています。{topic}を話題に話しかけてください。"
               + CARD_RULES + "最初は見出しの要点を短く伝え、自分の感想を一言添えて 1〜2 文で話してください。"
               "詳しい中身は利用者が興味を示してから話してください。"
               "感想で終える回と、話の流れで気になることを自然に一つ尋ねる回を織り交ぜてください)")
# 自発発話の頼み方の末尾に添える。「体験談」「感想」を求めると、人物設定の年齢 (200 歳) を「200年生きてるけど」と持ち出す。
# 出身などまで止めると宇宙人らしさも消えるので年齢だけに絞る (docs/research/2026-12-30-persona-age.md)
SPONT_AGE_NOTE = "\n(自分の年齢や、何年生きてきたかは口にしないでください)"
FRAME_BYTES = 640  # 20ms @ 16kHz s16le
# ブラウザ (web/player.js MAX_LOOKAHEAD) が再生中チャンクの後ろに保持する数。超えて送ると dropped で捨てられる
DOWN_LOOKAHEAD = 1
MEM_BATCH = 4  # 記憶抽出に 1 回で渡す利用者発話の上限
ECHO_SUPPRESSED_KIND = "echo_suppressed"  # AI 再生中に拾った自声の認識結果を捨てた 1 回 = 1 行
HANDOFF_KIND = "handoff"  # ChatGPT の音声会話への引き渡しの開始と終了 (設計書 6.11)
HANDOFF_TAIL_S = 2.0  # 引き渡しから戻った直後に上りの音を捨て続ける秒数
PC_ECHO_KIND = "pc_echo_suppressed"  # ブラウザ補正なしモードで AI の声の最中に始まった発話を捨てた 1 回 = 1 行
# ドラマモード (設計書 6.5)
DRAMA_ECHO_KIND = "drama_echo_suppressed"  # マイクが拾ったドラマの台詞を捨てた 1 回 = 1 行
DRAMA_VOICE_MIN = 0.45  # ドラマの音と重なった発話は、名前の分かった相手の声とこれ未満の類似度なら回り込み (暫定。本人 0.50〜0.56、ドラマ 0.15〜0.43)
DRAMA_SELF_KIND = "drama_self_suppressed"  # 共有した音に入った AI の声をドラマの台詞から捨てた 1 回 = 1 行
DRAMA_CONTEXT_PROMPT = "\n利用者と一緒にドラマを見ています。直近の台詞 (音声認識なので誤りを含みます):\n{lines}\n"
# 「なし」の代わりに「聞こえなくて分からない」と言うことがある (実機 2026-10-14)。言っても楽しくないので黙る
DRAMA_UNHEARD = re.compile(r"聞こえ(な|ず)|聞き取れ|分から(な|ず)|わから(な|ず)")
SOFT_UID_BASE = 1 << 31  # 短い声 (soft_voice) の認識要求の番号。Ingress の utterance_id と重ねない
BC_NOTE_MAX = 3  # LLM に伝える相槌の数 (新しい方から)
BC_NOTE = ("\n\nあなたが直前に話している間、相手は {words} と相槌を打って聞いていました。"
           "相手が関心を持って聞いていたつもりで、今の話に合うときだけ軽くふれて話してください (相槌をそのまま引用しない)。")
USER_BC_KIND = "user_backchannel"  # AI の話の途中の相槌を聞き流して話し続けた 1 回 = 1 行
QUESTION_REPLY_S = 1.5  # AI の問いかけを言い終えてからこの秒数以内に話し始めた「はい」「そうですね」は返事とみなす
SHORT_KIND = "short_discarded"  # 文脈の無い短い認識結果 (物音の聞き違い) を捨てた 1 回 = 1 行
TRANSCRIBE_SPLIT_MS = 8000  # 文字起こしモードで区間を切って確定する長さ (直近 2 秒の一番静かな所で切る)
PREFILL_WAIT_S = 0.5  # 終話時に先読みがまだ終わっていなければ待つ上限 (待たずに投げると別の slot で頭から処理される)
PARTIAL_MS = 1000  # 文字起こしモードで溜めている区間を認識し直して仮の文字を出す間隔
LEVEL_LOG_S = 5  # 文字起こしモードで閾値と音量をログに出す間隔
# 確定の文字が同じ区間の最後の仮の文字のこの割合より短ければ、確定の認識が崩れたとみなして仮の文字を使う。何人もの声が
# 混ざると、仮の文字 (区間の頭) は読めていたのに確定 (区間全体) では「最高っすね」だけになった (実機 2026-10-28)
PARTIAL_KEEP_RATIO = 0.9  # 灰色で見えていた文字が確定で消えた (2026-10-28)。仮の文字は区間の頭なので確定はそれ以上が普通
PARTIAL_COVER = 0.6  # 確定の文字のこの割合以上が仮の文字に (順に) 含まれれば、確定は仮の文字の一部を読み直しただけとみなす


def merge_final(partial: str, final: str) -> str:
    """文字起こしの確定の文字を、同じ区間の最後の仮の文字 (区間の頭の部分) と合わせる。

    区間に「質問 → 短い返事」等の話者の交代があると、ReazonSpeech は区間全体では前の部分を落とした (仮「じゃ一瞬しか
    見れないってことですか」→ 確定「そうよ」、仮「一年に一回しか咲かないからね」→ 確定「一回しか」。実機 2026-10-28)。
    確定が仮より PARTIAL_KEEP_RATIO 以上長ければ確定。短く、その大半が仮に含まれれば仮。含まれなければ、仮の後ろで
    話された言葉とみなして仮 + 確定。"""
    p, f = _alnum(partial), _alnum(final)
    if not p or len(f) >= PARTIAL_KEEP_RATIO * len(p):
        return final
    if not f:
        return partial
    matched = sum(b.size for b in difflib.SequenceMatcher(None, p, f, autojunk=False).get_matching_blocks())
    return partial if matched >= PARTIAL_COVER * len(f) else f"{partial} {final}"
UNKNOWN_SPEAKER = "不明"  # 文字起こしで話者が分からない (話者識別なし・最初の発話が短い) ときのラベル
HEARD_SPEAKER = "あなた"  # 会話中に聞き取った発話のラベル (名前が分からないとき)
DRAMA_SPEAKER = "ドラマ"  # ドラマモードで共有したタブの台詞のラベル
DRAMA_HOLD_S = 8.0  # 一言の生成中に台詞が再開したら、次の切れ目をこれだけ待つ (来なければ古くなったので黙る)
# 一言には会話履歴も前の一言も渡さず、前の一言以降の台詞 (今の場面) だけを見せる。
# 履歴や 3 分ぶんの台詞を渡すと、4B は前の一言や古い台詞の目立つ語 (「噛み詰め」等) を毎回繰り返した (実機 2026-10-14)
DRAMA_PROMPT = ("一緒にドラマを見ています。今の場面の台詞 (音声認識なので誤りを含みます):\n{scene}\n\n"
                "場面が切れました。一緒に見ている友人として、今の場面への感想を一言 (25 字以内、1 文) で"
                "つぶやいてください。驚き・ツッコミ・心配・笑いなど、気持ちを素直に。"
                "台詞の繰り返しや説明はせず、質問もしないでください。"
                "台詞が聞き取れず意味が分からないときだけ『なし』とだけ出力してください。")
# window_s を過ぎた台詞は捨てるので、長い無音での感想に備えて裏で少しずつ要約しておく (人物設定は使わない)
DIGEST_PROMPT = ("次はドラマの台詞の音声認識結果です (誤りを含みます):\n{lines}\n\n"
                 "この場面で起きた出来事を 60 字以内の 1〜2 文で要約してください。台詞に無いことは補わないでください。"
                 "意味が分からなければ『なし』とだけ出力してください。")
DRAMA_VISION_NOTE = "\n\n今の画面の画像も添えます。映っている様子 (人物・表情・場所) も踏まえてください。"
SNAP_TIMEOUT_S = 2.0  # 画面の返事を待つ上限。来なければ画像なしで言う (待ちすぎると場面がずれる)
DRAMA_FINALE_PROMPT = ("一緒にドラマを見ていて、台詞がしばらく途切れました (見終わったか一時停止したところです)。\n"
                       "ここまでのあらすじメモ (自動要約なので誤りを含みます):\n{notes}\n\n"
                       "最後のあたりの台詞 (音声認識なので誤りを含みます):\n{rest}\n\n"
                       "一緒に見ていた友人として、ここまでの総合的な感想を 2〜4 文で話してください。"
                       "印象に残った場面や登場人物への気持ちを素直に。あらすじの説明や台詞の繰り返しはしないでください。"
                       "感想で終える回と、利用者の感想を自然に一つ尋ねる回を織り交ぜてください。")
# 画面モード (設計書 6.7)。一言と同じく会話履歴は渡さない (前の一言の語を繰り返すため)
SCREEN_PROMPT = ("利用者のパソコンの画面を横で一緒に見ています。添えた画像が今の画面です。\n"
                 "友人として、画面に映っているものへの感想を一言 (40 字以内、1〜2 文) で話しかけてください。"
                 "画面の説明や文字の読み上げはせず、気になったこと・思ったことを素直に。"
                 "何が映っているのか分からないときだけ『なし』とだけ出力してください。")
SCREEN_TITLE_NOTE = "\nウィンドウのタイトル: {title}"  # 画像の文字は小さくて読めないことが多いので、何の画面かの手がかりにする
# カメラモード (設計書 6.9): 画面モードと同じ経路で、ブラウザの Web カメラの 1 コマを見る
CAMERA_PROMPT = ("利用者の Web カメラの映像を横で見ています。添えた画像が今のカメラの映像です。\n"
                 "友人として、映っている様子 (利用者のしていること・持っている物・部屋の様子など) に一言 (40 字以内、1〜2 文) で話しかけてください。"
                 "映像の説明や容姿の評価はせず、気になったこと・思ったことを素直に。"
                 "誰も映っていない・暗くて分からないときだけ『なし』とだけ出力してください。")
CAMERA_LABEL_NOTE = "\nこのカメラ: {label}"  # cameras.toml の label。どこを映したカメラかを伝える
# 通常応答の system に今のモードを添える。無いと「画面見えてる？」に「見えない」と答え、自分の一言の出どころも分からなかった
MODE_SCREEN_PROMPT = ("\n今は「画面を一緒に見る」モードです。利用者のパソコンの画面をときどき見て、あなたから一言話しかけています。"
                      "この返答には画面の画像は添えていないので、画面について聞かれたら前に見たときの様子として答えてください。")
MODE_SCREEN_TITLE_NOTE = "前に見た画面のウィンドウ: {title}\n"
MODE_CAMERA_PROMPT = ("\n今は「カメラで見てもらう」モードです。カメラ ({labels}) の映像をときどき見て、あなたから一言話しかけています。"
                      "この返答には映像は添えていないので、映像について聞かれたら前に見たときの様子として答えてください。\n")
MODE_DRAMA_PROMPT = "\n今は「ドラマを一緒に見る」モードです。利用者と一緒にドラマ (動画) を見ています。\n"
MODE_PC_PROMPT = ("\n今は「ブラウザ補正なし」モードです。話しかけてくる声には、利用者だけでなく"
                  "パソコンで動く別の音声 AI の声も含まれます。\n")
# 質問率 RATIO_Q (設計書 §8.1)。style_rules の「織り交ぜて」だけでは毎回質問で締めた (カメラモードの実機 2026-10-27)
NO_QUESTION_NOTE = ("\n\n最近の発話で質問したので、今回は質問や問いかけ (『？』『教えて』『聞かせて』) で終えず、"
                    "自分の感想・共感・連想で言い切ってください。")


def _alnum(text: str) -> str:
    return "".join(ch for ch in text if ch.isalnum())


def wav_to_pcm(wav: bytes) -> bytes:
    """WAV の data チャンク本体を返す。data チャンクが無ければそのまま返す。"""
    if wav[:4] == b"RIFF" and wav[8:12] == b"WAVE":
        i = 12
        while i + 8 <= len(wav):
            cid, size = wav[i:i + 4], int.from_bytes(wav[i + 4:i + 8], "little")
            if cid == b"data":
                return wav[i + 8:i + 8 + size]
            i += 8 + size + (size & 1)
    return wav


class StateDirector(FsmDirector):
    """遷移ごとに on_state(ctx) を呼ぶ。ctx.epoch は共有 Epoch に追従させる。"""

    def __init__(self, cfg: Config | None = None, epoch: Epoch | None = None,
                 on_actions: Callable[[tuple[Action, ...]], None] | None = None,
                 on_state: Callable[[Ctx], None] | None = None) -> None:
        super().__init__(cfg, None, on_actions)
        self.shared_epoch = epoch
        self.on_state = on_state

    def pump(self) -> list[Action]:
        out: list[Action] = []
        while self._q:
            if self.shared_epoch is not None and self.ctx.epoch != self.shared_epoch.current:
                self.ctx = replace(self.ctx, epoch=self.shared_epoch.current)  # 再接続等による bump に追従
            before = self.ctx.state
            self.ctx, acts = transition(self.ctx, self._q.popleft(), self.cfg)
            if self.ctx.state is not before and self.on_state:
                self.on_state(self.ctx)
            if acts:
                out.extend(acts)
                if self._on_actions:
                    self._on_actions(acts)
        return out


class IdleTalkDirector:
    def __init__(self, store: Store, llm_stream: Callable[[list[dict]], object],
                 synthesize: Callable[[str], bytes], cancel_tts: Callable[[], None],
                 vad: Vad, asr=None, cfg: Config | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
                 metrics: MetricsRecorder | None = None, app_commit: str = "unknown",
                 gpu1_load: Callable[[], bool] = lambda: False) -> None:
        self.cfg = cfg or Config()
        self.metrics = metrics  # M1 計測 (設計書 11.1)。None なら記録しない
        self.app_commit = app_commit or "unknown"
        self._gpu1_load = gpu1_load
        self._m_turn = 0
        self._m_marked: set[str] = set()
        self._m_started_at = now_ms()
        self._m_closed = False
        self.store = store
        self.epoch = Epoch()
        self.now_ms = now_ms
        self.clock = clock
        self._speech_at = 0.0  # 現在の利用者発話の開始時刻 (clock 基準)
        self._asked_at: float | None = None  # AI が問いかけの節を最後に言い終えた時刻 (clock 基準)
        self.path_calls: list[tuple[str, str]] = []  # (route, 関数名): 不変条件 3 の記録
        self.core = WsCore(self.cfg, self.epoch, clock, on_audio=self._on_up_audio,
                           on_playback=self._on_playback, on_ui=self._on_ui, on_hello=self._on_hello,
                           on_snap=self._on_snap, on_disconnect=self._on_disconnect)
        self._audio_session = 0
        self.fsm = StateDirector(self.cfg, self.epoch, on_actions=self._run_actions, on_state=self._send_state)
        self.history = PlaybackHistory(store, self.cfg)
        self._llm = llm_stream
        self._synthesize = synthesize
        self._bc_wavs: dict[str, bytes] = {}
        self._bc_active: str | None = None
        self._bc_utts: set[int] = set()
        self._down_q: deque[tuple[int, int, int, bytes]] = deque()  # 送出待ちの下りチャンク (ep, utt, chunk, pcm)
        self._down_sent: set[tuple[int, int, int]] = set()  # 送出済みで finished/dropped 未報告
        self._ai_text = ""  # 直近の AI 発話 (相槌除く) の送出済み本文。自声の認識結果を捨てる判定に使う
        self._ai_prev = ""  # その 1 つ前の AI 発話。ドラマの区間は認識が遅れて次の発話と重なるので両方と比べる
        self._speech_in_ai = False  # 現在の利用者発話が AI 再生中 (自発発話を含む) に始まったか
        self.soft = SoftVoice()  # AI の再生中の、発話として始まらない短い声 (相槌)
        self._soft_n = 0
        self._soft_busy = False
        self._bc_notes: list[tuple[int, str]] = []  # 利用者の相槌 (打たれた AI 発話の utterance_id, 語)。次の発話の LLM に伝える
        self._spont_hold = False  # 自発発話の再生中に音を拾い、取消を認識結果まで保留している (duck 中)
        self.backchannel: Backchannel | None = None
        self._bc_silence_ms = 0
        self._bc_speaking = False
        self.pipeline = ResponsePipeline(llm_stream, self._synth_or_clip, cancel_tts, self._on_chunk,
                                         self._emit, self.epoch, now_ms=self.now_ms)
        # ASR は単一ワーカーで順に実行し、WS の受信処理 (イベントループ) を止めない
        self._asr_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr")
        self.ingress = Ingress(self.fsm, vad, asr, on_transcript=self._on_transcript,
                               on_error=lambda c, m: self._emit({"t": "error", "code": c, "message": m}),
                               clock=clock, on_speech_end=lambda: self._m_mark("eot_wait"),
                               offload=self._offload_asr)
        self._text = ""
        self._task: asyncio.Task | None = None
        self._cancels: set[asyncio.Task] = set()
        self._gen_done = False
        self._cur: dict | None = None
        self.spontaneous = Spontaneous(self.cfg, record=self._bc_record)  # 既定オフ (設計書 6.1 / 8.1)
        self._spont_task: asyncio.Task | None = None
        self._last_op = clock()  # 最後の利用者操作時刻 (IDLE_TIMEOUT 判定)
        self._idle_since: float | None = clock()  # IDLE になった時刻 (自発発話の沈黙計測)。IDLE 以外は None
        self._mem_pending: list[tuple[int, str, int | None]] = []  # 記憶抽出待ち (utterance_id, text, speaker_id)
        self._mem_task: asyncio.Task | None = None
        self._mem_stop = threading.Event()  # 取消時に抽出スレッドの LLM 受信を打ち切る (llama-server を応答に譲る)
        self.set_speaker: Callable[[int], None] | None = None  # 画面で選んだ話者 ID を TTS へ (main が結線)
        self.personas = PersonaBook()  # ペルソナ (設計書 6.6)。main が personas.toml を読んだものに差し替える
        self.pipeline.fallback = lambda spoke: self.personas.fallback(spoke)  # 差し替え後も今のペルソナで選ぶ
        self.topic_worker = None  # TopicWorker。状態変化を伝えて休止中は取得を止める (設計書 7)
        self.web_search: Callable[[str], list[dict]] | None = None  # 利用者への返答で調べものをする (main が結線)
        self.weather: WeatherTopics | None = None  # 居住地の天気を自発発話に混ぜる ([search].on のとき main が結線)
        self.remo = None  # RemoControl。利用者への通常応答だけで家電操作する (main が結線)
        # [llm].prefill: 利用者が話し始めたら system + 履歴を KV キャッシュへ先に入れる (messages -> 処理トークン数。main が結線)
        self.llm_prefill: Callable[[list[dict]], int] | None = None
        self._prefill_task: asyncio.Task | None = None
        self.page_reader: Callable[[], dict | None] | None = None  # 「このページどう思う？」で見ているページを読む (main が結線)
        self.page_capture: Callable[[], object] | None = None  # 本文が読めないとき代わりに撮る前面のウィンドウ (wincap.WindowCapture.grab)
        # 話者識別 (設計書 6.4)。enable_voice_id で有効にする
        self.voices: VoiceBook | None = None
        self._voice: tuple[int, object] | None = None  # 認識結果待ちの声の特徴 (utterance_id, 埋め込み)
        self._speaker: int | None = None  # 今の話し相手 (speakers.id)。None = 知らない声 / 未判定
        self._switch_cand: int | None = None  # 1 回だけ一致した名前なしの声 (次も一致したら切り替える)
        self._asks: Counter[int] = Counter()  # 起動してから名前を尋ねた回数 (話者別)
        self._ask_sid: int | None = None  # 名前を尋ねた相手。その人の次の発話から名前を抜き出す
        self._ask_plan: int | None = None  # 名前を尋ねる応答を生成中の相手。最後まで再生されたら _ask_sid にする
        self._name_pending: list[str] = []  # 名前の抜き出し待ちの発話
        self.residence_questions = ResidenceQuestions()
        self._residence_plan: tuple[int, str] | None = None
        self._residence_reply: tuple[int, str, int] | None = None  # 話者、ペルソナ、返事の期限
        self._residence_answers: dict[int, int] = {}  # 居住地への返事の utterance_id -> 受信時の話者
        # ドラマモード (設計書 6.5)。画面でタブ共有を始めると ui.drama で on。main が [drama] の設定で差し替える
        self.drama = DramaListener(Drama(), EnergyVad(adaptive=True), self.cfg.MIN_SEG, clock)
        self.drama_on = False
        self._drama_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="drama-asr")
        self._drama_uid = 0
        self._drama_issued = 0  # 認識に回したドラマの区間の数
        self._drama_settled = 0  # そのうち結果 (失敗・幻聴も含む) が出た数
        self._speech_bled = False  # 現在のマイクの発話がドラマの音と重なった
        self._transcript_bleed: tuple[int | None, bool] | None = None  # 今 _on_transcript に渡している発話の重なり (_take_bleed)
        self.bleed_meter = BleedMeter(clock)  # タブの音量から見積もったマイクへの回り込み
        self.drama_mic = True  # ドラマモード中もマイクを聞く ([drama].mic、画面の「ドラマ中もマイク」)
        self._digest_task: asyncio.Task | None = None  # 台詞をあらすじメモに要約する裏の LLM 呼び出し
        self._digest_stop = threading.Event()
        # 短い認識結果の判定 ([asr].short_chars / short_reply_s。main が設定から差し替える)
        self.short_chars, self.short_reply_s = 2, 20
        self._ai_heard_at: float | None = None  # AI の声 (応答・自発発話・一言・相槌) を最後に再生した時刻
        # 一言・感想に画面 1 枚を添える (mmproj ありのときだけ main が True にする)
        self.drama_vision = False
        self._snap_id = 0
        self._snap_wait: tuple[int, asyncio.Future] | None = None  # 返事待ちの (id, 結果)
        self.snap_dir: Path | None = None  # [drama].keep_snaps の保存先 (main が data/snaps にする)
        self._loop_main: asyncio.AbstractEventLoop | None = None  # _page_shot (別スレッド) から画像を画面に出すため
        # 画面モード (設計書 6.7)。画面で画面共有を始めると ui.screen で on。main が [screen] の設定で差し替える
        self.screen = ScreenWatcher(Screen(), clock)
        self.screen_on = False
        # [screen].follow_window なら前面のウィンドウを撮る (wincap.WindowCapture.grab。main が結線)。None ならブラウザの共有
        self.screen_capture: Callable[[], object] | None = None
        # ドラマモードで共有したウィンドウのハンドル (ui.drama_window。0 はウィンドウ以外の共有) と、それを撮る
        # wincap.WindowCapture.grab (Windows で main が結線)。Chrome の共有映像が黒くなるアプリ (TVTest) 向け
        self.drama_window = 0
        self.window_capture: Callable[[int], object] | None = None
        # [drama].window のタイトルのウィンドウを撮る (wincap.WindowCapture.grab_title。main が結線)。前面・重なりに関係なく撮る
        self.drama_capture: Callable[[], object] | None = None
        self.camera_on = False  # カメラモード (ui.camera)。screen_on と一緒に立ち、cameras のソースを順に見る
        self.cameras = CameraCycle(Cameras())  # main が cameras.toml で差し替える。既定はブラウザの Web カメラだけ
        # ブラウザ補正なしモード。画面の「ブラウザ補正なし」で ui.pc が on。AI の声はブラウザではなくモニターが鳴らす
        self.pc_on = False
        self.open_monitor: Callable[[], object] | None = None  # モニターの出力機器を開く (main が結線)
        self.monitor: Monitor | None = None
        self.open_mic: Callable[[], object] | None = None  # マイクの入力機器を開く (main が結線)。None ならブラウザのマイクのまま
        self.mic: MicCapture | None = None  # ブラウザ補正なしモード中のマイク。動いている間はブラウザのマイクを捨てる
        self._loop: asyncio.AbstractEventLoop | None = None
        # 文字起こしモード (設計書 6.10)。画面の「文字起こし」で ui.transcribe が on。AI は話さず、認識結果を話者の仮名つきで残す
        self.transcribe_on = False
        self.transcribe = Transcribe()  # main が [transcribe] で差し替える
        # 話者の切り替わりは認識の区間とは別に、0.5 秒ずつずらした窓で測って talk.log に SPEAKER 行で出す
        self.track: SpeakerTrack | None = None
        self.ingress.on_discard = self._keep_partial
        self._partial_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="partial-asr")
        self._partial_busy: Future | None = None
        self._partial_n = 0  # 前に仮の文字を求めたフレーム番号
        self._partials: dict[int, str] = {}  # 区間 (確定するときの utterance_id) -> 最後の仮の文字
        self._final_uid = 0  # 確定した区間の utterance_id の最大 (遅れて届いた古い区間の仮の文字は捨てる)
        self.silero = None  # Silero VAD の onnx セッション (main が data/models/silero_vad_v6.onnx から読む)。None なら音量の VAD
        self._energy_vad: Vad | None = None  # 文字起こしの間だけ Silero に差し替えた元の VAD
        self._voiced_last = False
        self._vad_ratio: float | None = None  # 文字起こしの間だけ差し替えた [vad].ratio の元の値
        self._level_log = (0, 0.0, 0, 0)  # (開始フレーム, 最大音量, 声のフレーム数, 確定認識の最大待ち件数)
        self._changes = ChangeDetector()
        self._mic_ref = (0, 0.0)  # (フレーム番号, そのフレームを受けた時刻)。talk.log の時刻をマイクの音の位置から出す
        self.wall = time.time
        # 呼びかけで ChatGPT の音声会話へ引き渡す (設計書 6.11)。main が [chatgpt].on のときだけ結線する
        self.chatgpt: ChatgptVoice | None = None
        self.handoff_on = False  # 引き渡し中: 休止して上りの音を捨てる (聞かない・話さない)
        self._handoff_task: asyncio.Task | None = None
        self._handoff_tail = 0.0  # 戻った直後もこの時刻までは上りの音を捨てる (ChatGPT の最後の声・終了音)

    # ---- M1 計測 (設計書 11.1): 1 ターン 5 段階を events に kind 別で記録 ----
    def _m_mark(self, stage: str) -> None:
        if self.metrics is None:
            return
        if stage == "eot_wait":
            if "eot_wait" in self._m_marked:  # 前ターンが未完 (中断・無効発話): 破棄して新ターン
                self._m_turn += 1
                self._m_marked = set()
        elif "eot_wait" not in self._m_marked or stage in self._m_marked:
            return
        self._m_marked.add(stage)
        self.metrics.mark(self._m_turn, stage, self.now_ms(), self.epoch.current, bool(self._gpu1_load()))
        if stage == "play_start":  # ターン完了
            self._m_turn += 1
            self._m_marked = set()

    def _m_abandon(self) -> None:
        """相槌判定の発話はターンとして数えない (G1 から除外)。"""
        if "eot_wait" in self._m_marked:
            self._m_turn += 1
            self._m_marked = set()

    def close(self) -> None:
        """run_meta 行を書いてから store を閉じる。sample_count は run_meta 以外の events 行数。"""
        if self.metrics is not None and not self._m_closed:
            self._m_closed = True
            n = self.store.query("SELECT COUNT(*) FROM events WHERE kind!='run_meta'")[0][0]
            ended = max(self.now_ms(), self._m_started_at)
            meta = {"host": socket.gethostname() or "unknown", "started_at": self._m_started_at,
                    "ended_at": ended, "app_commit": self.app_commit, "sample_count": n}
            self.store.add_event(ended, self.epoch.current, "run_meta", json.dumps(meta))
        for dev in (self.mic, self.monitor):  # ブラウザ補正なしモードの機器を閉じる
            if dev is not None:
                dev.stop()
        if self.track is not None:
            self.track.close()
        self._partial_pool.shutdown(wait=False, cancel_futures=True)
        self._asr_pool.shutdown(wait=False, cancel_futures=True)
        self._drama_pool.shutdown(wait=False, cancel_futures=True)
        self.store.close()

    # ---- 相槌 (設計書 6.1): 事前合成クリップも通常応答と同じ play_utterance / cancel 経路を通る ----
    def _synth_or_clip(self, text: str) -> bytes:
        if text == self._bc_active and text in self._bc_wavs:
            return self._bc_wavs[text]
        self._m_mark("llm_first_clause")  # LLM が最初の句を返し TTS へ渡す時点
        return self._synthesize(text)

    def enable_backchannel(self, clips: list[tuple[str, bytes]]) -> Backchannel:
        self._bc_wavs = dict(clips)
        self.backchannel = Backchannel(clips, self._bc_play, lambda: self._cancel_path("backchannel"),
                                       self._bc_record, self.cfg, self.clock)
        return self.backchannel

    def enable_voice_id(self, embed: Callable[[bytes], object], threshold: float) -> VoiceBook:
        self.voices = VoiceBook(self.store, threshold)
        self.ingress.embed, self.ingress.on_voice, self.ingress.voice_min_ms = embed, self._on_voice, MIN_VOICE_MS
        return self.voices

    def _bc_play(self, text: str, wav: bytes) -> None:
        self._bc_active = text
        self.path_calls.append(("backchannel", "play_utterance"))
        t = asyncio.get_running_loop().create_task(self.pipeline.play_utterance(iter([text])))
        self._cancels.add(t)
        t.add_done_callback(self._cancels.discard)

    def _bc_record(self, kind: str, payload: dict) -> None:
        self.store.add_event(self.now_ms(), self.epoch.current, kind, event_payload(payload))

    def backchannel_tick(self, silence_ms: float) -> bool:
        """無音継続 (ms) を通知する。発話中 (非 AI 再生) のみ有効。"""
        bc = self.backchannel
        if bc is None or self.fsm.ctx.state is State.AI_PLAYING:
            return False
        return bc.on_silence(silence_ms)

    def _bc_track(self, frames: int) -> None:
        speaking = self.ingress._buf is not None
        if speaking:
            if not self._bc_speaking:
                self.backchannel.on_speech_start()
            self._bc_speaking, self._bc_silence_ms = True, 0
        elif self._bc_speaking:
            self._bc_silence_ms += frames * 20
            self.backchannel_tick(self._bc_silence_ms)

    # ---- 送信 ----
    def _emit(self, msg: dict) -> None:
        if self.monitor is not None:  # ブラウザ補正なしモード: AI の声はモニターが鳴らすので、止める指示もモニターへ
            # duck は渡さない。モニターの声はマイクのエコー除去で消えず、自分の声で毎回音量が下がった (実機 2026-10-19)。
            # 割り込みは認識結果で判定し、語があれば cancel で止まる
            if msg.get("t") == "cancel":
                self.monitor.cancel()
        if self.core.conn is not None:
            self.core.conn.send_text(json.dumps(msg, ensure_ascii=False))

    def _send_down(self, ep: int, utt: int, chunk: int, pcm: bytes) -> None:
        self._down_q.append((ep, utt, chunk, pcm))
        self._flush_down()

    def _flush_down(self) -> None:
        """再生中 1 + 先読み DOWN_LOOKAHEAD を超えないよう、再生終了の報告を待って次を送る。旧世代は捨てる。"""
        cur = self.epoch.current
        self._down_sent = {k for k in self._down_sent if k[0] == cur}  # 旧世代の報告はサーバで捨てられ届かない
        monitor = self.monitor  # ブラウザ補正なしモードではブラウザではなくモニターに渡す
        while self._down_q and len(self._down_sent) <= DOWN_LOOKAHEAD:
            ep, utt, chunk, pcm = self._down_q.popleft()
            if ep != cur or (monitor is None and self.core.conn is None):
                continue
            self._down_sent.add((ep, utt, chunk))  # 送出前に登録 (送出中に再生終了の報告が来ても取りこぼさない)
            if monitor is not None:
                monitor.play(ep, utt, chunk, pcm)
            else:
                self.core.conn.send_bytes(pack_down_chunk(ep, utt, chunk, pcm))

    def _on_disconnect(self) -> None:
        """サーバは残し、接続に属する録音・生成・再生を停止する。"""
        self._audio_session += 1
        self.ingress.reset()
        previous_epoch = self.epoch.current
        self._act_cancel_generation(None)
        self.fsm.enqueue(Event(Ev.FAILURES))
        self._pump()
        self._act_stop_background(None)
        # 相槌は USER_SPEAKING のまま鳴るので、FSM の取消対象外でも失効させる。
        if self.epoch.current == previous_epoch:
            self.epoch.bump()
            self.fsm.ctx = replace(self.fsm.ctx, epoch=self.epoch.current)
        for task in tuple(self._cancels):
            if not task.done():
                task.cancel()
        self._finalize_utterance("interrupt", interrupted=True)
        if self.backchannel is not None:
            self.backchannel.on_speech_start()
        if self.drama_on:
            self._set_drama(False)
        if self.screen_on:
            self._set_screen(False)
        if self.pc_on:
            self._set_pc(False)
        if self.transcribe_on:
            self._set_transcribe(False)
        self._down_q.clear()
        self._down_sent.clear()
        self._idle_since = None
        self._bc_speaking, self._bc_silence_ms, self._bc_active = False, 0, None

    def _on_hello(self) -> None:
        if self.fsm.ctx.state is State.REST and not self.fsm.ctx.muted and not self.handoff_on:
            self.fsm.enqueue(Event(Ev.WAKE))
            self._pump()
        self._last_op = self.clock()
        ctx = self.fsm.ctx
        self._down_q.clear()  # 新しい接続: 前の接続向けの送出待ち・未報告は無効
        self._down_sent.clear()
        if self.spontaneous.pending:  # 前の接続で再生されずに残った自発発話は完了通知が来ないので取消す
            self._cancel_spontaneous()
        self.spontaneous.on_user_speech()  # 新しい聞き手: 無反応による待ち時間の延長を戻す
        if ctx.state is State.IDLE:  # 沈黙は接続時から測る (接続前の時間で即座に話しかけない)
            self._idle_since = self.clock()
        self._emit({"t": "state", "state": ctx.state.value, "muted": ctx.muted})
        if self.handoff_on:  # 引き渡し中に画面を開き直した
            self._emit({"t": "handoff", "active": True, "reason": ""})

    def _send_state(self, ctx: Ctx) -> None:
        if ctx.state is not State.IDLE:
            self._idle_since = None
        elif self._idle_since is None:
            self._idle_since = self.clock()
        self._emit({"t": "state", "state": ctx.state.value, "muted": ctx.muted})
        if self.topic_worker is not None:
            self.topic_worker.on_state(ctx.state.value)

    def request_rest(self) -> None:
        """LLM_RETRY 超過など復旧不能な障害で休止へ移る (設計書 12.4「超過で休止 + warn」)。"""
        self.fsm.enqueue(Event(Ev.FAILURES))
        self._pump()

    def _confirm_interrupt(self, text: str) -> None:
        """INTERRUPT_CHECK 中に相槌・雑音・自声ではない語が出た: 止めてその発話に応答する (設計書 5.1)。"""
        self.fsm.enqueue(Event(Ev.JUDGED, verdict="interrupt" if is_stop_word(text, self.cfg) else "unknown"))
        self.fsm.enqueue(Event(Ev.VAD_END, seg_ms=self.cfg.MIN_SEG))  # 発話は既に終了済み: 終話確認へ進める

    def _heard_out(self, in_ai: bool, text: str) -> bool:
        """AI の話の途中の相槌か。もう話し終えた・問いかけた直後なら、相槌の語でも返事として扱う。"""
        if not in_ai or self._cur is None or self._played_out(self._cur) or not is_backchannel(text):
            return False
        return self._asked_at is None or self._asked_at < self._speech_at - QUESTION_REPLY_S

    def _note_backchannel(self, uid: int, text: str, utt: int | None) -> None:
        """利用者の相槌を記録し、次の AI の発話で LLM に伝える。履歴・記憶には積まない。"""
        log.info("user backchannel: utterance %d %r", uid, text)
        talk_log.info("USER(相槌): %s", text)
        self.store.add_event(self.now_ms(), self.epoch.current, USER_BC_KIND,
                             json.dumps({"utterance_id": uid, "text": text}, ensure_ascii=False))
        self._show_heard(uid, text)
        self.spontaneous.on_user_speech()  # 聞いている: 無反応による待ち時間の延長を戻す
        if utt is not None:
            self._bc_notes = (self._bc_notes + [(utt, text)])[-BC_NOTE_MAX:]

    def _backchannel_note(self) -> str:
        words = dict.fromkeys(re.sub(r"[。、!！]+$", "", t) for _, t in self._bc_notes)
        return BC_NOTE.format(words="".join(f"「{w}」" for w in words)) if words else ""

    # ---- 発話として始まらない短い声 (soft_voice) ----
    def _soft_feed(self, frame: bytes, threshold: float) -> None:
        """Ingress に渡した後のフレームを見る。普段の経路が発話を始めたらそちらに任せて捨てる。"""
        if (self.ingress._buf is not None or threshold <= 0 or self.ingress.asr is None
                or self.pc_on or self.transcribe_on or self.drama_on or self.handoff_on):
            self.soft.reset()
            return
        pcm = self.soft.feed(frame, rms(frame) >= threshold, self.ingress.vad.playing and self._cur is not None)
        if pcm is not None and not self._soft_busy and self._cur is not None and self.ingress.asr_pending == 0:
            self._soft_asr(pcm, self._cur["utt"])

    def _soft_asr(self, pcm: bytes, utt: int) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # ループ外 (同期テスト): 相槌は拾わなくてよい
            return
        self._soft_n += 1
        uid, name = SOFT_UID_BASE + self._soft_n, self.ingress._put_shm(pcm)
        self._soft_busy = True
        session = self._audio_session

        def done(fut: Future) -> None:
            self._soft_busy = False
            self.ingress.release(name)
            if fut.cancelled() or session != self._audio_session:
                return
            if fut.exception() is not None:
                log.warning("soft voice asr failed: %s", fut.exception())
            elif fut.result() is not None:
                self._on_soft_voice(uid, fut.result()["text"], utt)
        self._asr_pool.submit(self.ingress.asr.transcribe, uid, name, len(pcm) / 32000).add_done_callback(
            lambda f: loop.is_closed() or loop.call_soon_threadsafe(done, f))

    def _on_soft_voice(self, uid: int, text: str, utt: int) -> None:
        """相槌なら記録する。それ以外 (物音の聞き違い・AI の声の回り込み) は再生に触れずに捨てる。"""
        if not _alnum(text) or not is_backchannel(text) or self._is_echo(uid, text):
            log.info("soft voice discarded: %r", text)  # 拾えなかった相槌の調整用
            return
        self._note_backchannel(uid, text, utt)

    def _pump(self) -> None:
        self.fsm.pump()

    # ---- 入力 ----
    def _offload_asr(self, work: Callable[[], object], done: Callable[[object], None]) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # ループ外 (同期テスト等): その場で実行
            done(work())
            return
        bleed = self._take_bleed()
        fut = self._asr_pool.submit(work)
        fut.add_done_callback(lambda f: loop.call_soon_threadsafe(self._asr_finished, f, done, bleed))

    def _take_bleed(self) -> tuple[int | None, bool] | None:
        """終わった発話がドラマの音と重なっていれば (待つ区間, 音量で回り込みとみなしたか)。重なっていなければ None。"""
        bled, self._speech_bled = self._speech_bled, False
        voice = self.bleed_meter.take()
        if not (bled and self.drama_on):
            return None
        echo = voice is not None and voice < LEVEL_VOICE_RATIO
        log.info("mic over tab: voice frames %s%s", "-" if voice is None else f"{voice:.0%}",
                 " (bleed)" if echo else "")  # LEVEL_VOICE_RATIO の調整用
        # 音量で回り込みと決まらなければ、文字で比べるため重なった台詞の認識が出るまで待つ
        return (None if echo else self.drama.closed + self.drama.seg_open()), echo

    def _asr_finished(self, fut: Future, done: Callable[[object], None],
                      bleed: tuple[int | None, bool] | None = None) -> None:
        if fut.cancelled():
            return
        if bleed is not None and bleed[0] is not None:
            asyncio.get_running_loop().create_task(self._after_drama(fut, done, bleed))
            return
        self._deliver(fut, done, bleed)

    def _deliver(self, fut: Future, done: Callable[[object], None], bleed: tuple[int | None, bool] | None) -> None:
        self._transcript_bleed = bleed
        try:
            done(fut.result())
        finally:
            self._transcript_bleed = None
        self._pump()

    def _drama_wait_s(self) -> float:
        """重なった台詞の認識を待つ上限。区間 (max_seg_s) の ASR の HTTP_TIMEOUT (区間長x2+2s)。"""
        return 2 * self.drama.s.max_seg_s + 2

    async def _after_drama(self, fut: Future, done: Callable[[object], None], bleed: tuple[int | None, bool]) -> None:
        """マイクの認識が先に出ると、ドラマ側の台詞がまだ無く回り込みを捨てられなかった (実機 2026-10-19、
        動画ビュワーの音は Chrome のエコー除去で消えない)。target 個目の区間が閉じ、それまでに回した認識が全部出てから渡す。"""
        loop = asyncio.get_running_loop()
        target, end, issued = bleed[0], loop.time() + self._drama_wait_s(), None
        while self.drama_on and loop.time() < end:
            if issued is None and self.drama.closed >= target:
                issued = self._drama_issued
            if issued is not None and self._drama_settled >= issued:
                break
            await asyncio.sleep(0.05)
        else:
            if self.drama_on:
                log.info("drama asr not settled in %.0fs: compare with current lines", self._drama_wait_s())
        self._deliver(fut, done, bleed)

    def _on_up_audio(self, seq: int, pcm: bytes) -> None:
        if not self.core.hello_done:
            return
        if self.handoff_on or self.clock() < self._handoff_tail:  # ChatGPT と会話中: 音は VAD にも ASR にも入れない
            if self.handoff_on and not is_drama(seq):
                self._handoff_hear(pcm)
            return
        if is_drama(seq):  # 共有したタブの音: マイクの VAD・FSM・相槌・E6 には入れない
            if self.drama_on:
                for i in range(0, len(pcm), FRAME_BYTES):
                    self.bleed_meter.tab(rms(pcm[i:i + FRAME_BYTES]))
                    seg = self.drama.feed(pcm[i:i + FRAME_BYTES])
                    if seg is not None:
                        self._drama_asr(seg)
            return
        if self.mic is not None:  # ブラウザ補正なしモード: マイクは Python が録る (二重に聞かない)
            return
        if self.drama_on and not self.drama_mic:  # ドラマを聞くだけ: 拾った台詞を話しかけと取らない
            return
        self._feed_mic(pcm)

    def _feed_mic(self, pcm: bytes) -> None:
        self._mic_ref = (self.ingress._n, self.wall())
        cur = self.epoch.current  # 再生中 = 現行世代の送出済みチャンクが再生終了の報告待ち (VAD の自動校正が使う)
        self.ingress.vad.playing = any(k[0] == cur for k in self._down_sent)
        # ドラマの音が鳴っている間は、スピーカーからの回り込みを測ってマイクの閾値を上げる (笑い声や BGM を声と取らない)
        self.ingress.vad.bleed = self.drama_on and self.drama.sounding()
        for i in range(0, len(pcm), FRAME_BYTES):
            before, was_speaking = self.fsm.ctx.state, self.ingress._buf is not None
            threshold = getattr(self.ingress.vad, "current_threshold", 0.0)
            self.ingress.feed(pcm[i:i + FRAME_BYTES])
            self._soft_feed(pcm[i:i + FRAME_BYTES], threshold)
            if self.transcribe_on:
                self._partial_tick()
                self._voiced_last = self._voiced(pcm[i:i + FRAME_BYTES])
                self._log_level(rms(pcm[i:i + FRAME_BYTES]))
            if self.track is not None:
                self.track.feed(pcm[i:i + FRAME_BYTES], self.ingress._n, self._voiced(pcm[i:i + FRAME_BYTES]))
            if not was_speaking and self.ingress._buf is not None:
                spont_playing = self.spontaneous.pending and self._cur is not None
                self._speech_in_ai = before in (State.AI_PLAYING, State.INTERRUPT_CHECK) or spont_playing
                self._speech_at = self.clock()
                self._speech_bled = False
            if self.ingress._buf is not None and self.ingress.vad.bleed:
                self._speech_bled = True
            if self.drama_on:
                self.bleed_meter.mic(rms(pcm[i:i + FRAME_BYTES]), self.ingress._buf is not None, self.ingress.vad.bleed)
            # ブラウザ補正なしモード: 相槌は相手に届いて答えさせてしまう。文字起こしモードでは AI は話さない
            if self.backchannel is not None and not (self.pc_on or self.transcribe_on):
                self._bc_track(1)

    def _on_ui(self, settings: dict) -> None:
        try:
            self.spontaneous.apply_settings(settings)
        except ValueError as e:
            self._emit({"t": "error", "code": ERR_OUT_OF_RANGE, "message": str(e)[:200]})
        if "speaker" in settings and self.set_speaker is not None:
            try:
                self.set_speaker(settings["speaker"])
            except ValueError as e:
                self._emit({"t": "error", "code": ERR_OUT_OF_RANGE, "message": str(e)[:200]})
        if "persona" in settings:
            try:
                self.personas.select(settings["persona"])
            except ValueError as e:
                self._emit({"t": "error", "code": ERR_OUT_OF_RANGE, "message": str(e)[:200]})
        if bool(settings.get("pc")) != self.pc_on:
            self._set_pc(bool(settings.get("pc")))
        if bool(settings.get("transcribe")) != self.transcribe_on:
            self._set_transcribe(bool(settings.get("transcribe")))
        if "drama_mic" in settings:
            self.drama_mic = bool(settings["drama_mic"])
        window = int(settings.get("drama_window") or 0) if settings.get("drama") else 0
        if window != self.drama_window or (window == 0 and bool(settings.get("drama")) and not self.drama_on):
            # 0 = ウィンドウ以外 (画面全体・タブ) の共有。そのときは [drama].window → follow_window → ブラウザの共有で撮る
            log.info("drama window: %s", window or "none (screen or tab shared)")
            self.drama_window = window
        if bool(settings.get("drama")) != self.drama_on:
            self._set_drama(bool(settings.get("drama")))
        camera = bool(settings.get("camera"))  # カメラモードは画面モードの見る先を Web カメラに替えたもの
        want = bool(settings.get("screen")) or camera
        if want != self.screen_on or (want and camera != self.camera_on):
            if self.screen_on:
                self._set_screen(False)
            self.camera_on = camera
            if want:
                self._set_screen(True)
        self._last_op = self.clock()
        muted = bool(settings.get("mute"))
        if muted and not self.fsm.ctx.muted:
            self.fsm.enqueue(Event(Ev.MUTE))
        elif not muted and not self.handoff_on and (self.fsm.ctx.muted or self.fsm.ctx.state is State.REST):
            self.fsm.enqueue(Event(Ev.WAKE))  # 無操作・連続失敗による休止もミュートなしの操作で解除する
        self._pump()

    def _out_of_context(self, in_ai: bool, text: str) -> bool:
        """short_chars 字以下で、AI の声の最中でも直後 (short_reply_s 秒以内) でもない = 物音の聞き違いとみなす。
        short_reply_s が 0 なら AI の声の最中も含めて常に捨てる (AI が話し続けると文脈の条件が常に成り立つため)。"""
        if not 0 < len(_alnum(text)) <= self.short_chars:
            return False
        if self.transcribe_on:  # 文字起こし: 話者が替わる所の「私は」「さあ」「もう」まで捨てて欠けた (実機 2026-10-28)
            return False
        if self.short_reply_s == 0:
            return True
        if in_ai:
            return False
        return self._ai_heard_at is None or self.clock() - self._ai_heard_at > self.short_reply_s

    def _on_transcript(self, uid: int, text: str) -> bool:
        """認識結果を受ける。語が無い・自声・相槌なら False (Ingress が捨てて DISCARDED を送る)。"""
        in_ai, self._speech_in_ai = self._speech_in_ai, False
        if not _alnum(text):
            log.info("transcript without words discarded: utterance %d %r", uid, text)
            if not self._keep_partial(uid):
                self.ingress.hold(uid)  # 発話の出だしだけの区間かもしれない: 次の区間の頭に足して認識し直す
            return False
        if in_ai and self._is_echo(uid, text):
            return False
        if in_ai and self.pc_on and not is_stop_word(text, self.cfg):
            # ブラウザ補正なしモード: モニターの声はマイクのエコー除去で消えず、聞き違い (「嬉しいわ」→「うれしい」) は
            # 文字の一致で捨てられずに割り込みになった (実機 2026-10-19)。AI の声の最中は停止語だけで止める
            log.info("pc echo discarded: utterance %d %r", uid, text)
            self.store.add_event(self.now_ms(), self.epoch.current, PC_ECHO_KIND,
                                 json.dumps({"utterance_id": uid, "text": text}, ensure_ascii=False))
            return False
        why = self._drama_echo(uid, text)
        if why:  # スピーカーから回り込んだドラマの台詞
            log.info("drama echo discarded (%s): utterance %d %r", why, uid, text)
            self.store.add_event(self.now_ms(), self.epoch.current, DRAMA_ECHO_KIND,
                                 json.dumps({"utterance_id": uid, "text": text, "by": why}, ensure_ascii=False))
            return False
        short = self._out_of_context(in_ai, text) and not self._awaiting_residence()
        # AI の声の最中の「うん」「はい」は 2 字以下でも相槌として残す (捨てると聞いていないように見えた。実機 2026-12-31)
        if self._heard_out(in_ai, text) or (short and in_ai and is_backchannel(text)):
            self._note_backchannel(uid, text, self._cur["utt"] if self._cur is not None else None)  # 止めずに話し続ける
            self._m_abandon()
            return False  # Ingress が DISCARDED を送り、duck を戻す (続きの発話があればその結果で決める)
        if short:
            log.info("short transcript out of context discarded: utterance %d %r", uid, text)
            self.ingress.hold(uid)
            self.store.add_event(self.now_ms(), self.epoch.current, SHORT_KIND,
                                 json.dumps({"utterance_id": uid, "text": text}, ensure_ascii=False))
            return False
        if self._wants_handoff(text):
            self._start_handoff(uid, text)
            return False  # 応答しない (休止に入ってから DISCARDED が届くので待機には戻らない)
        self._wake_near(uid, text)
        if self.transcribe_on:
            self._transcribe(uid, text)
            return False  # 応答しない (Ingress が DISCARDED を送り、待機に戻る)
        self._text = text
        self._identify(uid)
        self._show_heard(uid, text)
        self._m_mark("asr_done")
        self._release_spont_hold(speech=True)
        if self.fsm.ctx.state is State.INTERRUPT_CHECK:
            self._confirm_interrupt(text)
        elif self.fsm.ctx.state is State.USER_SPEAKING and self.ingress._buf is None:
            # 割り込み扱いになった後に届いた認識結果: 発話は終わっているので終話確認へ進める
            self.fsm.enqueue(Event(Ev.VAD_END, seg_ms=self.cfg.MIN_SEG))
        if self.pc_on:  # ブラウザ補正なしモード: マイクで聞いた相手は PC の音声 AI。名前の質問と記憶の抽出はしない
            talk_log.info("PC: %s", text)
            self.store.add_turn(self.now_ms(), "pc", text, 0, None, uid)
            return True
        talk_log.info("USER: %s", text)
        self.store.add_turn(self.now_ms(), "user", text, 0, None, uid)  # user 行は completed=0 (ai の再生完了のみ 1)
        if self._awaiting_residence():
            self._residence_answers[uid] = self._speaker
            self._residence_reply = None
        if self._ask_sid is not None and self._speaker == self._ask_sid:  # 名前を尋ねた相手の返事
            self._name_pending = self._name_pending[-1:] + [text]
        if ((self.voices is None or self._speaker is not None)
                and (len(text) >= MIN_UTTERANCE_CHARS
                     or (text and self.voices is not None and self.voices.name(self._speaker))
                     or (text and memory_snapshot(self.store, self.personas.current_id, self._speaker)))):
            # 話者は受信時に固定する。未知の声の情報を直前の人や共通の記憶にしない。
            self._mem_pending = self._mem_pending[-(MEM_BATCH - 1):] + [(uid, text, self._speaker)]
            pending_ids = {uid for uid, _, _ in self._mem_pending}
            self._residence_answers = {uid: sid for uid, sid in self._residence_answers.items() if uid in pending_ids}
        return True

    # ---- ChatGPT への引き渡し (設計書 6.11) ----
    def _wants_handoff(self, text: str) -> bool:
        """呼びかけか。文字起こし・ブラウザ補正なしモードでは起こさない (テレビ・相手の AI の声で起きる)。"""
        return (self.chatgpt is not None and not self.handoff_on and not (self.transcribe_on or self.pc_on)
                and self.chatgpt.matches(text))

    def _wake_near(self, uid: int, text: str) -> None:
        """呼びかけらしいが一致しなかった発話をログと画面に出す (phrases の調整用。起こさない)。"""
        near = getattr(self.chatgpt, "near", None)
        if near is None or self.handoff_on or self.transcribe_on or self.pc_on or not near(text):
            return
        log.info("wake near-miss: utterance %d %r (not in [chatgpt].phrases)", uid, text)
        talk_log.info("HANDOFF?: %s", text)
        self.store.add_event(self.now_ms(), self.epoch.current, HANDOFF_KIND,
                             json.dumps({"utterance_id": uid, "text": text, "phase": "near"}, ensure_ascii=False))
        self._emit({"t": "wake", "matched": False, "text": text})

    def _start_handoff(self, uid: int, text: str) -> None:
        """鳴っている声・作りかけの話しかけを取消して休止し (ChatGPT の開始音より先に黙る)、音声会話を始める。"""
        log.info("wake: utterance %d %r -> chatgpt", uid, text)
        talk_log.info("HANDOFF: %s", text)
        self.store.add_event(self.now_ms(), self.epoch.current, HANDOFF_KIND,
                             json.dumps({"utterance_id": uid, "text": text, "phase": "start"}, ensure_ascii=False))
        self.handoff_on = True
        self.fsm.enqueue(Event(Ev.HANDOFF))
        self._pump()
        self._emit({"t": "wake", "matched": True, "text": text})
        self._emit({"t": "handoff", "active": True, "reason": ""})
        self._handoff_task = asyncio.get_running_loop().create_task(self._handoff())

    async def _handoff(self) -> None:
        reason = "error"
        try:
            result = await self.chatgpt.start()
            log.info("chatgpt: start -> %s", result)
            talk_log.info("HANDOFF: start (%s)", result)
            self.store.add_event(self.now_ms(), self.epoch.current, HANDOFF_KIND,
                                 json.dumps({"phase": "started", "result": result}, ensure_ascii=False))
            if result in OK_RESULTS:
                self._emit({"t": "handoff", "active": True, "reason": result})
            reason = await self.chatgpt.session() if result in OK_RESULTS else result
        except asyncio.CancelledError:
            reason = "cancelled"
            raise
        except Exception:  # 引き渡しの失敗で休止のまま残らない
            log.exception("chatgpt: handoff failed")
        finally:
            self._end_handoff(reason)

    def _end_handoff(self, reason: str) -> None:
        if not self.handoff_on:
            return
        log.info("chatgpt: handoff ended (%s)", reason)
        talk_log.info("HANDOFF: end (%s)", reason)
        self.store.add_event(self.now_ms(), self.epoch.current, HANDOFF_KIND,
                             json.dumps({"phase": "end", "reason": reason}, ensure_ascii=False))
        self.handoff_on = False
        self._handoff_tail = self.clock() + HANDOFF_TAIL_S
        self._last_op = self.clock()
        self._emit({"t": "handoff", "active": False, "reason": reason})
        if not self.fsm.ctx.muted:
            self.fsm.enqueue(Event(Ev.WAKE))
            self._pump()

    def _handoff_hear(self, pcm: bytes) -> None:
        """会話中のマイクの音量だけを見て、無操作の締め切りを延ばす (認識はしない)。"""
        threshold = getattr(self.ingress.vad, "current_threshold", None)
        if self.chatgpt is None or threshold is None:
            return
        for i in range(0, len(pcm), FRAME_BYTES):
            self.chatgpt.hear(rms(pcm[i:i + FRAME_BYTES]), threshold)

    def _drama_echo(self, uid: int, text: str) -> str | None:
        """マイクの認識結果がドラマの回り込みなら理由 (level / text / voice)。ドラマの音と重なった発話だけ音量と声で見る。"""
        if not self.drama_on:
            return None
        bleed = self._transcript_bleed
        if bleed is not None and bleed[1]:
            return "level"
        if self.drama.contains(text, bleed is not None):
            return "text"
        if bleed is not None and self.voices is not None and self._voice is not None and self._voice[0] == uid:
            score = self.voices.named_score(self._voice[1])
            log.info("mic over tab: similarity to named speakers %s", "-" if score is None else f"{score:.2f}")
            if score is not None and score < DRAMA_VOICE_MIN:
                return "voice"
        return None

    # ---- 話者識別 (設計書 6.4) ----
    def _on_voice(self, uid: int, emb: object) -> None:
        self._voice = (uid, emb)

    def _identify(self, uid: int, threshold: float | None = None) -> None:
        """自声・語なしを除いた発話の声で話し相手を決める。声の特徴が無い (短い発話) なら直前の相手のまま。"""
        v, self._voice = self._voice, None
        if self.voices is None or v is None or v[0] != uid:
            return
        # ドラマの音と重なった発話からは新しい声を登録しない (ドラマの人物が名前なしで溜まった。2026-10-19)
        sid = self.voices.identify(v[1], self.now_ms(), enroll=self._transcript_bleed is None,
                                   threshold=threshold)
        cand, self._switch_cand = self._switch_cand, None
        if (threshold is None and sid is not None and sid != self._speaker and not self.voices.name(sid)
                and sid != self.voices.enrolled and sid != cand):
            # 名前の無い登録済みの声への切り替えは 2 回続けて一致してから。利用者の声が 1 回だけ文字起こし・ドラマで
            # 溜まった名前なしの声に一致し、名前をまた尋ねた (実機 2026-10-19 / 10-26、類似度 0.67)
            log.info("speaker switch to %s held (1st match)", sid)
            self._switch_cand = sid
            return
        if sid != self._speaker:
            log.info("speaker changed: %s -> %s (%s)", self._speaker, sid, self.voices.name(sid) or "名前未登録")
        self._speaker = sid

    # ---- 文字起こしモード (設計書 6.10) ----
    def _set_transcribe(self, on: bool) -> None:
        if on:
            self._switch_output()  # 話している途中の声・作りかけの自発発話を止める
            self._cancel_memory()
            self._cancel_digest()
        self.transcribe_on = on
        self._start_track(on)
        # ブラウザはエコー除去・雑音抑制なしでマイクを開き直す。生の音は静かな部屋で RMS 0.5 程度になり、
        # 無音判定 (E6) で誤って休止した (ブラウザ補正なしモード、実機 2026-10-19) ので、モード中は切る
        self.ingress.silence_check = not on and self.mic is None
        # テレビ・ドラマの音は途切れず、発話が終わらないまま文字にならなかった (実機 2026-10-27)。TRANSCRIBE_SPLIT_MS で
        # 直近の一番静かな所で切って確定し、溜めている間も PARTIAL_MS ごとに認識し直して仮の文字を出す
        self.ingress.max_seg_ms = TRANSCRIBE_SPLIT_MS if on else 0
        self.ingress.voice_max_ms = self.transcribe.voice_max_s * 1000 if on else 0
        # 発話検出は Silero VAD に替える (音量の VAD は BGM と声を区別できず、文の途中で切った。CER 18.4% → 13.7%)。
        # モデルが無ければ音量の VAD のまま、下の調整 (floor_track・vad_ratio) で使う
        if on and self.silero is not None and not isinstance(self.ingress.vad, SileroVad):
            self._energy_vad = self.ingress.vad
            self.ingress.set_vad(SileroVad(self.silero, idle_reset=self.transcribe.silero_idle_reset))
        elif not on and self._energy_vad is not None:
            self.ingress.set_vad(self._energy_vad)
            self._energy_vad = None
        vad = self._energy_vad or self.ingress.vad
        if hasattr(vad, "floor_track"):  # 雑音は直近の小さい音 (台詞の切れ目の BGM) で見る
            vad.floor_track = on
        if hasattr(vad, "ratio"):  # 小さい声の話者も拾う (会話の ratio は物音対策で高め)
            if on and self._vad_ratio is None:
                self._vad_ratio, vad.ratio = vad.ratio, self.transcribe.vad_ratio
            elif not on and self._vad_ratio is not None:
                vad.ratio, self._vad_ratio = self._vad_ratio, None
        self._level_log = (self.ingress._n, 0.0, 0, 0)
        log.info("transcribe mode %s", "on" if on else "off")
        self._bc_record("transcribe_mode", {"on": on})

    def _start_track(self, on: bool) -> None:
        if self.track is not None:
            self.track.close()
            self.track = None
        self._changes.reset()
        if not on or self.voices is None or self.ingress.embed is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        def done(n: int, pcm: bytes, emb: object) -> None:  # 声の特徴のスレッドから: イベントループに戻して照合する
            if loop is None:
                self._on_window(n, pcm, emb)
            elif not loop.is_closed():
                loop.call_soon_threadsafe(self._on_window, n, pcm, emb)
        self.track = SpeakerTrack(self.ingress.embed, done)

    def _voiced(self, frame: bytes) -> bool:
        """そのフレームが声か。Silero VAD なら声らしさ、音量の VAD なら閾値で見る。"""
        vad = self.ingress.vad
        if isinstance(vad, SileroVad):
            return vad.prob >= SILERO_ON
        return rms(frame) >= getattr(vad, "current_threshold", 500.0)

    def _log_level(self, level: float) -> None:
        """文字起こし中の音量・声の検出・確定認識待ちを LEVEL_LOG_S ごとに記録する。"""
        n0, peak, loud, pending_max = self._level_log
        vad = self.ingress.vad
        peak, loud = max(peak, level), loud + self._voiced_last
        pending_max = max(pending_max, self.ingress.asr_pending)
        frames = self.ingress._n - n0
        if frames < LEVEL_LOG_S * 1000 // FRAME_MS:
            self._level_log = (n0, peak, loud, pending_max)
            return
        noise = getattr(vad, "_noise_db", None)
        log.info("transcribe level: vad %s threshold %.0f noise %s peak %.0f voiced %d%% state_resets=%s asr_pending_max=%d",
                 type(vad).__name__,
                 getattr(vad, "current_threshold", 0.0), "-" if noise is None else f"{10 ** (noise / 20):.0f}",
                 peak, 100 * loud // frames, getattr(vad, "state_resets", "-"), pending_max)
        self._level_log = (self.ingress._n, 0.0, 0, 0)

    def _keep_partial(self, uid: int) -> bool:
        """文字起こしで区間の確定が捨てられた (認識の失敗・幻聴・語なし) とき、その区間の最後の仮の文字を確定にする。
        灰色で見えていた文字が、確定が出ないまま次の確定で消えた (実機 2026-10-28)。仮の文字が無ければ偽。"""
        if not self.transcribe_on or not self._partials.get(uid):
            return False
        log.info("final discarded, partial kept: utterance %d", uid)
        self._transcribe(uid, self._partials[uid])
        return True

    def _partial_tick(self) -> None:
        """溜めている区間が PARTIAL_MS ごとに伸びたら、そこまでの音を認識し直して仮の文字を画面に出す (talk.log には
        出さない)。前の分の認識が終わっていなければ飛ばす (遅れを溜めない)。"""
        n = self.ingress._n
        audio = self.ingress.partial_audio()
        if audio is None or self.ingress.asr is None:
            self._partial_n = n
            return
        if n - self._partial_n < PARTIAL_MS // FRAME_MS or len(audio) < PARTIAL_MS * 32:
            return
        if self._partial_busy is not None and not self._partial_busy.done():
            return
        self._partial_n = n
        seg = self.ingress._uid + 1  # この区間を確定したときの utterance_id (画面は確定が来たら仮の文字を消す)
        asr, name = self.ingress.asr, self.ingress._put_shm(audio)
        audio_s = len(audio) / (FRAME_BYTES * 50)

        def work() -> object:
            try:
                return asr.transcribe(seg, name, audio_s)
            except Exception as e:  # noqa: BLE001  仮の文字が 1 回出ないだけ
                log.debug("partial asr failed: %s", e)
                return None
            finally:
                self.ingress.release(name)

        def done(res: object) -> None:
            if self.transcribe_on and isinstance(res, dict) and _alnum(res["text"]) and seg > self._final_uid:
                self._partials[seg] = res["text"]
                self._emit({"t": "partial", "seg": seg, "text": res["text"]})
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # ループ外 (同期テスト等): その場で実行
            done(work())
            return
        self._partial_busy = self._partial_pool.submit(work)
        self._partial_busy.add_done_callback(lambda f: None if f.cancelled() or loop.is_closed()
                                             else loop.call_soon_threadsafe(done, f.result()))

    def _on_window(self, n: int, pcm: bytes, emb: object) -> None:
        """窓の声を照合し、話者が替わったら talk.log に SPEAKER 行を出す (時刻は替わった窓の真ん中)。"""
        if not self.transcribe_on or self.voices is None:
            return
        # 照合だけで登録はしない (登録は確定した区間の声で。窓で登録すると BGM 混じりの窓から仮名が 59 まで増えた)
        sid = self.voices.identify(emb, self.now_ms(), enroll=False, threshold=self.transcribe.threshold, verbose=False)
        change = self._changes.push(sid, n)
        if change is None:
            return
        prev, new, at = change
        mid = at - WINDOW_MS // FRAME_MS // 2  # 替わった最初の窓の真ん中
        before = self._label(prev, b"") if prev is not None else "-"
        talk_log.info("SPEAKER(%s): %s → %s", self._frame_time(mid), before, self._label(new, pcm))
        if prev is not None:
            # 替わり目で区間を切って 1 区間 1 人にする。何人もの声が混ざった 8 秒の区間は「最高っすね」だけになるなど、
            # ReazonSpeech が一部しか文字にしなかった (実機 2026-10-28)
            self.ingress.split_at(mid)

    def _frame_time(self, n: int) -> str:
        """フレーム番号をマイクの音の時刻 (時:分:秒.1/10) にする。ブラウザは 20ms ごとに途切れず送るので数で戻せる。"""
        n0, t0 = self._mic_ref
        return datetime.fromtimestamp(t0 + (n - n0) * FRAME_MS / 1000).strftime("%H:%M:%S.%f")[:-5]

    def _label(self, sid: int, pcm: bytes) -> str:
        """名前、無ければ仮名。仮名が無ければ pcm の声の高さと抑揚から付ける。"""
        name = self.voices.name(sid) or self.voices.alias(sid)
        return name or self.voices.set_alias(sid, voice_word(pcm) if pcm else "声", self.now_ms())

    def _transcribe(self, uid: int, text: str) -> None:
        """認識結果を話者のラベルつきで talk.log・turns・画面に出す。知らない声は会話と同じく ENROLL_N 回続けて
        一致したら登録して仮名を付け、それまでは「不明」 (1 回で登録すると、外れるたびに別人が増えた。実機 2026-10-27)。"""
        self._identify(uid, self.transcribe.threshold)
        partial = self._partials.pop(uid, "")
        self._final_uid = max(self._final_uid, uid)
        self._partials = {k: v for k, v in self._partials.items() if k > uid}
        merged = merge_final(partial, text)
        if merged != text:
            log.info("final shorter than partial: utterance %d final %r partial %r -> %r", uid, text, partial, merged)
            text = merged
        label = self._speaker_label(uid)
        span = self.ingress.seg_span.get(uid)  # 話者は SPEAKER 行 (窓で測った切り替わり) で別に出す
        talk_log.info("TEXT(%s): %s", f"{self._frame_time(span[0])}-{self._frame_time(span[1])}" if span else "-", text)
        self.store.add_turn(self.now_ms(), "transcript", f"{label}: {text}", 0, None, uid)  # 会話の履歴には入れない
        self._emit({"t": "transcript", "uid": uid, "speaker": label, "text": text, "ts": self.now_ms()})

    def _show_heard(self, uid: int, text: str) -> None:
        """文字起こしモード以外でも、使った認識結果を画面の文字起こし欄に出す (画面だけ。turns・talk.log は従来どおり)。
        話者は名前が分かれば名前、ブラウザ補正なしモードは PC、それ以外は HEARD_SPEAKER (仮名は付けない)。"""
        name = self.voices.name(self._speaker) if self.voices is not None and self._speaker is not None else None
        label = "PC" if self.pc_on else name or HEARD_SPEAKER
        self._emit({"t": "transcript", "uid": uid, "speaker": label, "text": text, "ts": self.now_ms()})

    def _speaker_label(self, uid: int) -> str:
        """名前が分かればその名前、無ければ仮名 (無ければ今の発話の声から付ける)。話者識別なし・判定前は「不明」。"""
        sid = self._speaker
        if self.voices is None or sid is None:
            return UNKNOWN_SPEAKER
        seg = self.ingress._segs.get(uid)  # 認識に渡した音 (Ingress は結果を渡し終えてから捨てる)
        return self._label(sid, seg[0] if seg else b"")

    def _speaker_section(self, ask: bool) -> str:
        """今の話し相手の節。名前の分からない登録済みの相手には、ask なら ASK_MAX 回まで名前を尋ねさせる。"""
        self._ask_plan = None
        if self.voices is None or self._speaker is None:
            return ""
        name = self.voices.name(self._speaker)
        if not name and self._ask_sid == self._speaker and self._name_pending:  # 尋ねた直後の返事 (抜き出しは再生後)
            return ASKED_PROMPT
        if name:
            return speaker_prompt(name)
        if not ask or self._asks[self._speaker] >= ASK_MAX:
            return UNNAMED_PROMPT
        self._ask_plan = self._speaker  # 尋ねたことにするのは再生し終えてから (割り込みで聞こえていない返事を名前にしない)
        return ASK_PROMPT

    def _asked(self, heard: bool) -> None:
        """名前を尋ねる応答が最後まで再生されたら (heard)、その人の次の発話から名前を抜き出す。"""
        sid, self._ask_plan = self._ask_plan, None
        if sid is None or not heard:
            return
        self._asks[sid] += 1
        self._ask_sid, self._name_pending = sid, []

    async def _learn_name(self, utterances: list[str], stop: threading.Event) -> tuple[int, int] | None:
        sid = self._ask_sid
        try:
            text = await asyncio.to_thread(self._collect, name_messages(utterances), stop)
        except Exception as e:  # noqa: BLE001  LLM の失敗で会話を止めない (次に尋ねたときに再挑戦)
            log.warning("name extraction failed: %s", e)
            return
        if text is None or asyncio.current_task() is not self._mem_task or sid != self._ask_sid:
            return
        self._name_pending = []
        name, self._ask_sid = parse_name(text), None  # 名乗らなかったら、次の応答で (ASK_MAX まで) 改めて尋ねる
        if name is None:
            return
        return self._save_name(sid, name)

    def _awaiting_residence(self) -> bool:
        reply = self._residence_reply
        return bool(reply and reply[0] == self._speaker and reply[1] == self.personas.current_id
                    and self.now_ms() <= reply[2]
                    and not (self.pc_on or self.drama_on or self.transcribe_on or self.handoff_on))

    def _plan_residence_question(self, spontaneous: bool = False) -> str:
        self._residence_plan = None
        sid = self._speaker
        if (sid is None or self.voices is None or not self.voices.name(sid)
                or self._ask_plan is not None or self._ask_sid == sid
                or self.pc_on or self.drama_on or self.screen_on or self.transcribe_on or self.handoff_on
                or self.spontaneous.radio or self._awaiting_residence()
                or any(speaker == sid and uid in self._residence_answers for uid, _, speaker in self._mem_pending)
                or (not spontaneous and re.search(r"住|暮ら|在住|引っ越|転居", self._text))
                or self._question_note(history_window(self.store, self.cfg))):
            return ""
        question = self.residence_questions.choose(self.store, self.personas.current_id, sid, self.now_ms())
        if question:
            self._residence_plan = (sid, question)
        return question

    def _residence_question_heard(self, turn_id: int | None) -> None:
        plan, self._residence_plan = self._residence_plan, None
        if plan is None or turn_id is None or plan[0] != self._speaker:
            return
        row = self.store.query("SELECT text FROM turns WHERE id=? AND completed=1", (turn_id,))
        if row and plan[1] in row[0]["text"]:
            now = self.now_ms()
            self.residence_questions.heard(self.store, plan[0], now, self.epoch.current)
            self._residence_reply = (plan[0], self.personas.current_id, now + REPLY_WINDOW_MS)

    def _save_name(self, sid: int, name: str) -> tuple[int, int]:
        """登録名と、統合後の話者・抽出待ちの記憶の紐付けを揃える。"""
        kept = self.voices.set_name(sid, name, self.now_ms())
        self._mem_pending = [(uid, text, kept if speaker == sid else speaker)
                             for uid, text, speaker in self._mem_pending]
        self._residence_answers = {uid: kept if speaker == sid else speaker
                                   for uid, speaker in self._residence_answers.items()}
        if self._speaker == sid:
            self._speaker = kept
        log.info("speaker %d named %r%s", sid, name, f" (merged into {kept})" if kept != sid else "")
        return sid, kept

    def _is_echo(self, uid: int, text: str) -> bool:
        """AI 再生中に始まった発話の認識結果が直近 AI 発話の本文に含まれる = スピーカーから回り込んだ自声 (§6.2)。

        句読点・空白を除いた部分文字列一致のみ (閾値なし)。言い換えや部分的な誤認識は検出できない。"""
        if _alnum(text) not in _alnum(self._ai_text):
            return False
        log.info("echo discarded: utterance %d %r", uid, text)
        if self.metrics is not None:
            self.store.add_event(self.now_ms(), self.epoch.current, ECHO_SUPPRESSED_KIND,
                                 json.dumps({"utterance_id": uid, "text": text}, ensure_ascii=False))
        return True

    def _on_playback(self, msg: dict) -> None:
        self.history.on_playback(msg)
        self._ai_heard_at = self.clock()
        if self.metrics is not None and msg["utterance_id"] not in self._bc_utts:  # 相槌クリップは turns に載らないので G3/履歴照合から除外
            self.store.add_event(self.now_ms(), self.epoch.current, "playback", json.dumps(
                {k: msg[k] for k in ("epoch", "utterance_id", "chunk_id", "state", "position_ms")}))
        if msg["state"] != "started":
            self._down_sent.discard((msg["epoch"], msg["utterance_id"], msg["chunk_id"]))
            self._flush_down()
        c = self._cur
        if c and msg["state"] == "started" and msg["epoch"] == c["epoch"] and msg["utterance_id"] == c["utt"]                 and msg["chunk_id"] == 0:
            self._m_mark("play_start")
        if c and msg["epoch"] == c["epoch"] and msg["utterance_id"] == c["utt"] and msg["state"] != "started":
            # dropped も終了扱い: 待ち続けると再生完了が来ず、応答・自発発話が終わらない
            c["finished"].add(msg["chunk_id"])
            if msg["chunk_id"] in c["asks"]:
                self._asked_at = self.clock()
            self._check_done()

    # ---- 出力 (pipeline.on_audio) ----
    def _on_chunk(self, ep: int, utt: int, chunk: int, text: str, wav: bytes) -> None:
        if not self.epoch.is_current(ep):  # 旧世代チャンクは送出しない (G3)
            self.pipeline._discard(ep, text)
            return
        if self._bc_active is not None and text == self._bc_active:  # 相槌: 音声のみ送出、FSM・履歴には触れない
            self._bc_active = None
            self._bc_utts.add(utt)
            self._send_down(ep, utt, chunk, wav_to_pcm(wav))
            return
        if self._cur is None or self._cur["utt"] != utt:
            self._cur = {"epoch": ep, "utt": utt, "chunks": set(), "finished": set(), "asks": set()}
        self._cur["chunks"].add(chunk)
        if is_question(text):
            self._cur["asks"].add(chunk)
        if chunk == 0:
            self._ai_prev = self._ai_text
        self._ai_text = text if chunk == 0 else self._ai_text + text
        if chunk == 0:
            self._m_mark("tts_first")
        self.history.register_chunk(ep, utt, chunk, text)
        self._emit({"t": "text", "epoch": ep, "utterance_id": utt, "text": text})
        self._send_down(ep, utt, chunk, wav_to_pcm(wav))
        if chunk == 0:
            self.fsm.enqueue(Event(Ev.FIRST_CLAUSE, epoch=ep))
            self._pump()

    def _played_out(self, c: dict | None) -> bool:
        return bool(c and self._gen_done and c["chunks"] and c["finished"] >= c["chunks"])

    def _check_done(self) -> None:
        c = self._cur
        if self.spontaneous.pending and self._gen_done and self.fsm.ctx.state is State.IDLE:
            if self._spont_hold:  # 利用者の発話か雑音かの判定待ち: 完了は保留解除で確定する
                return
            if c is None or self._played_out(c):  # 自発発話の再生完了
                turn_id = self._finalize_utterance("spontaneous", interrupted=False)
                self._residence_question_heard(turn_id)
                self.spontaneous.done()
                self._idle_since = self.clock()  # 自発発話は IDLE のまま再生するので、沈黙の計測をここで始め直す
            return
        if self._played_out(c):
            self.fsm.enqueue(Event(Ev.PLAYBACK_DONE, epoch=c["epoch"]))
            self._pump()

    # ---- アクション実行 ----
    def _run_actions(self, acts: tuple[Action, ...]) -> None:
        for a in acts:
            h = getattr(self, "_act_" + a.name, None)
            if h:
                h(a)

    def _act_call_llm(self, a: Action) -> None:
        if self.backchannel is not None:  # T_silence 到達: 未完の相槌を取消 (T-BC)
            self.backchannel.resolve(self.cfg.T_silence)
            self._bc_speaking, self._bc_silence_ms, self._bc_active = False, 0, None
        self._gen_done = False
        self._task = asyncio.get_running_loop().create_task(self._respond())

    def _act_cancel_generation(self, a: Action) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

    def _act_cancel(self, a: Action) -> None:
        self._cancel_path("interrupt")
        if self.metrics is None or self.fsm.ctx.state is State.REST:  # 休止遷移の取消は割り込みではない
            return
        self.store.add_event(self.now_ms(), self.epoch.current, CANCEL_KIND,
                             json.dumps({"epoch": self.epoch.current}))  # 確定した割り込み取消 1 回 = 1 行 (M5)

    def _act_abort_background(self, a: Action) -> None:
        """利用者発話開始: 準備中/再生中の自発発話は duck して認識結果まで取消を保留する (雑音・自声で止めない)。"""
        self._last_op = self.clock()
        if self.spontaneous.pending:
            if not self._spont_hold:
                self._spont_hold = True
                self._act_duck(a)
        else:
            self.spontaneous.on_user_speech()
        self._cancel_memory()
        self._start_prefill()

    def _prefill_messages(self) -> list[dict]:
        """終話後の _respond が最初に LLM へ渡す頭 (system + 履歴) を、今の状態から組む。
        履歴の窓は今回の発話が入って 1 件ずれるので、古い方を 1 件落とす。"""
        plan = self._ask_plan  # _speaker_section が書き換えるので戻す (尋ねる予定は _respond で決める)
        try:
            msgs = self._chat_messages(ask=not (self.pc_on or self.drama_on), include_capabilities=True)
        finally:
            self._ask_plan = plan
        msgs = [msgs[0], *msgs[1:][-(self.cfg.N_TURNS - 1):]] if self.cfg.N_TURNS > 1 else msgs[:1]
        return self.pipeline.first_messages(msgs, search=self.web_search is not None,
                                            control=self.remo is not None and not (self.pc_on or self.drama_on))

    def _start_prefill(self) -> None:
        """発話の間に LLM の KV キャッシュを温めておき、終話後の最初のトークンを速くする (2026-12-19)。
        自発発話の生成中・文字起こし中は LLM を取り合う・応答しないので先読みしない。失敗は無視する。"""
        if (self.llm_prefill is None or self.transcribe_on or self.handoff_on or self.spontaneous.pending
                or (self._prefill_task is not None and not self._prefill_task.done())):
            return
        try:
            msgs = self._prefill_messages()
        except Exception as e:  # noqa: BLE001  先読みは速くするだけ: 組めなくても応答は普段どおり
            log.warning("prefill skipped: %s", e)
            return
        fn = self.llm_prefill
        t0 = self.clock()

        async def run() -> None:
            try:
                n = await asyncio.to_thread(fn, msgs)
                log.info("prefill: %s tokens in %.0f ms", n, (self.clock() - t0) * 1000)
            except Exception as e:  # noqa: BLE001
                log.info("prefill failed: %s", e)
        self._prefill_task = asyncio.get_running_loop().create_task(run())

    async def _wait_prefill(self) -> None:
        task = self._prefill_task
        if task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), PREFILL_WAIT_S)
        except Exception as e:  # noqa: BLE001  待ちきれなければ (TimeoutError) そのまま投げる
            log.info("prefill not finished before response: %s", type(e).__name__)

    def _act_discard_segment(self, a: Action) -> None:
        self._release_spont_hold(speech=False)

    def _release_spont_hold(self, speech: bool) -> None:
        """保留中の自発発話を、語が認識されたら取消し (反応ありとして待ち時間を戻す)、雑音なら再生を戻す。"""
        if not self._spont_hold:
            return
        self._spont_hold = False
        if speech:
            self._cancel_spontaneous()
            self.spontaneous.on_user_speech()
        else:
            self._emit({"t": "resume", "epoch": self.epoch.current})
            self._check_done()  # 保留中に再生し終えていれば完了扱いにする

    def _act_stop_background(self, a: Action) -> None:
        if self.spontaneous.pending:
            self._cancel_spontaneous()
        self._cancel_memory()
        self._cancel_digest()

    def _cancel_spontaneous(self) -> None:
        self._spont_hold = False
        if self._spont_task and not self._spont_task.done():
            self._spont_task.cancel()
        self.spontaneous.cancel()
        self._cancel_path("spontaneous")

    def _act_commit_history(self, a: Action) -> None:
        self._last_op = self.clock()
        self._asked(heard=True)
        turn_id = self._finalize_utterance("response", interrupted=False)
        self._residence_question_heard(turn_id)
        self._start_memory()

    def _act_duck(self, a: Action) -> None:
        self._emit({"t": "duck", "epoch": self.epoch.current, "gain": self.cfg.DUCK_GAIN})

    def _act_resume(self, a: Action) -> None:
        self._emit({"t": "resume", "epoch": self.epoch.current})
        if self._played_out(self._cur):  # 判定中 (INTERRUPT_CHECK) に再生し終えた: その PLAYBACK_DONE は捨てられている
            self.fsm.enqueue(Event(Ev.PLAYBACK_DONE, epoch=self._cur["epoch"]))

    # ---- 自発発話 / 無操作休止 (設計書 4.2 / 6.1) ----
    def spontaneous_tick(self, now: float | None = None) -> str | None:
        """定期呼び出し。'rest' (IDLE_TIMEOUT 遷移) / 'spontaneous' (発火) / None を返す。"""
        now = self.clock() if now is None else now
        idle = self.fsm.ctx.state is State.IDLE
        if self.transcribe_on or self.handoff_on:  # 文字起こし・ChatGPT と会話中は AI は話さず、休止の判定もしない
            return None
        if self.drama_on:  # 見ている間は黙って長く過ごすので、無操作休止と普段の自発発話の代わりに一言の判定だけ
            return self._drama_tick(idle)
        if self.screen_on:  # 画面を見ている間も同じく、無操作休止と普段の自発発話の代わりに画面の一言だけ
            return self._screen_tick(idle)
        if self.pc_on:  # ブラウザ補正なしモード: 会話は PC の音声 AI と続くので、無操作休止も普段の自発発話もしない
            return None
        if idle and not self.spontaneous.radio and now - self._last_op >= self.cfg.IDLE_TIMEOUT:  # ラジオは聞き流し前提
            self.fsm.enqueue(Event(Ev.IDLE_TIMEOUT))
            self._pump()
            return "rest"
        listening = self.core.conn is not None and self.core.hello_done  # 聞き手がいないと再生完了が来ない
        # 記憶抽出と LLM を取り合わない。ラジオは間を空けない (llama-server は複数スロットで並行処理する)
        if not self.spontaneous.radio and self._mem_task is not None and not self._mem_task.done():
            return None
        if listening and self.spontaneous.should_fire(now, self._idle_since if idle else None):
            self.spontaneous.fire(now)
            self._gen_done = False
            self._spont_task = asyncio.get_running_loop().create_task(self._spontaneous_respond())
            return "spontaneous"
        return None

    async def _spontaneous_respond(self) -> None:
        me = asyncio.current_task()
        weather = await self._pick_weather()
        if self._spont_task is not me or not self.spontaneous.pending:
            return
        residence_question = "" if weather else self._plan_residence_question(spontaneous=True)
        if residence_question:
            topic, card = "身近な地域の話", None
        else:
            topic, card = (weather.summary, None) if weather else await self._pick_topic()
        if weather:
            self.pipeline.links = link_items([{"title": "天気予報（Open-Meteo）", "url": weather.url}])
            self._emit({"t": "links", "items": self.pipeline.links})
        if card is not None and (card["source_url"] or "").startswith(("http://", "https://")):
            # カードで話すニュースは聞かれる前に画面の URL 欄へ出し、「URL を教えて」にも答えられるよう覚えておく
            self.pipeline.links = link_items([{"title": card["hook"], "url": card["source_url"]}])
            self._emit({"t": "links", "items": self.pipeline.links})
        messages = self._chat_messages(CARD_TURNS if card or weather else None)
        if residence_question:
            messages[0]["content"] += ASK_NOTE
            prompt = ("(利用者は黙っています。住んでいる地域を後で軽く尋ねるので、近所の散歩などの身近な話を"
                      "一言だけ自然に添えてください。まだ知らない利用者の地域や天気は推測せず、本文では質問しません)")
        elif weather:
            prompt = WEATHER_PROMPT.format(summary=weather.summary)
        elif card:
            prompt = (RADIO_CARD_PROMPT if self.spontaneous.radio else CARD_PROMPT).format(topic=topic)
        elif self.spontaneous.radio:
            prompt = RADIO_PROMPT.format(topic=topic)
        else:
            prompt = ("(利用者は黙っています。これまでの会話と違う話題を自分から振ってください。"
                      f"例えば{topic}について、自分の話を一言添えて 1〜2 文で短く話しかけてください。"
                      "感想で終える回と、話の流れで気になることを自然に一つ尋ねる回を織り交ぜてください)")
        messages.append({"role": "user", "content": prompt + SPONT_AGE_NOTE})
        self.path_calls.append(("spontaneous", "play_utterance"))  # 通常応答と同じ play_utterance を通る
        me = asyncio.current_task()
        await self.pipeline.respond(messages, tail=residence_question)
        if self._spont_task is not me or not self.spontaneous.pending:
            return
        self._gen_done = True
        self._check_done()

    async def _pick_weather(self) -> Forecast | None:
        """現在の話者だけ。天気を選ばない回・取得失敗時はいつもの話題へ戻す。"""
        provider, sid, persona = self.weather, self._speaker, self.personas.current_id
        if provider is None or sid is None or self.voices is None:
            return None
        place = residence(self.store, persona, sid)
        now = self.now_ms()
        if not place or not provider.due(sid, place, now):
            return None
        forecast = await asyncio.to_thread(provider.forecast, place, now)
        if (forecast is None or self._speaker != sid or self.personas.current_id != persona
                or residence(self.store, persona, sid) != place):
            return None
        provider.used(sid, place, self.now_ms())
        return forecast

    # ---- ドラマモード (設計書 6.5): 一言は自発発話と同じ pending / 保留 / 取消 / 再生完了の経路を通る ----
    def _set_drama(self, on: bool) -> None:
        self.drama_on = on
        self.bleed_meter.reset()
        if on:
            self.drama.start()
        else:
            self._cancel_digest()
            self.drama.stop()
            if self.spontaneous.pending and self._spont_task is not None:  # 作りかけ・再生中の一言も取消す
                self._cancel_spontaneous()
        log.info("drama mode %s", "on" if on else "off")
        self._bc_record("drama_mode", {"on": on})

    def _drama_asr(self, pcm: bytes) -> None:
        """ドラマの区間を別ワーカーで認識し、台詞に足す。利用者の発話の認識 (_asr_pool) を待たせない。"""
        asr = self.ingress.asr
        if asr is None:
            return
        self._drama_uid = (self._drama_uid + 1) % (1 << 31)
        uid = self._drama_uid
        self._drama_issued += 1
        name = self.ingress._put_shm(pcm)
        seg_s = len(pcm) / (FRAME_BYTES * 50)

        def work() -> object:
            try:
                if session != self._audio_session:
                    return None
                return asr.transcribe(uid, name, seg_s)
            except Exception as e:  # noqa: BLE001  台詞が 1 区間欠けるだけ
                log.info("drama asr failed: %s", e)
                return None
            finally:
                self.ingress.release(name)

        session = self._audio_session

        def done(res: object) -> None:
            self._drama_settled += 1
            if session != self._audio_session:
                return
            if isinstance(res, dict) and self.drama_on:
                if is_ai_voice(res["text"], self._ai_prev + self._ai_text):
                    log.info("drama line discarded (ai voice): %d chars", len(res["text"]))
                    self._bc_record(DRAMA_SELF_KIND, {"chars": len(res["text"])})  # 台詞の本文は残さない (設計書 7)
                    return
                self.drama.add_line(res["text"])
                if _alnum(res["text"]):  # 画面の文字起こし欄にも出す (画面だけ)。uid は付けない (マイクの番号と別系統)
                    self._emit({"t": "transcript", "speaker": DRAMA_SPEAKER, "text": res["text"].strip(),
                                "ts": self.now_ms()})
                # 台詞の本文は残さない (設計書 7)。聞き取れているかは字数で見る
                log.info("drama line: %d chars (pending %d)", len(res["text"]), self.drama._new_chars)
            elif res is None:
                log.info("drama segment discarded (hallucination / failed): %.1fs", seg_s)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # ループ外 (同期テスト等): その場で実行
            done(work())
            return
        fut = self._drama_pool.submit(work)
        fut.add_done_callback(lambda f: None if f.cancelled() or loop.is_closed()  # 終了中に届いた結果は捨てる
                              else loop.call_soon_threadsafe(done, f.result()))

    def _drama_tick(self, idle: bool) -> str | None:
        listening = self.core.conn is not None and self.core.hello_done
        if not (listening and idle and not self.spontaneous.pending):
            return None
        if self.drama.should_finale():  # 台詞が長く途切れた: 見終わった (一時停止) とみなし、それまでの感想を話す
            self._cancel_digest()  # まだ要約していない台詞は感想の材料にそのまま渡す
            notes, rest = self.drama.finale_material()
            self.drama.mark_finale()
            self.spontaneous.pending = True
            self._bc_record("drama_finale", {"notes": len(notes), "rest": len(rest)})
            self._gen_done = False
            self._spont_task = asyncio.get_running_loop().create_task(self._drama_finale(notes, rest))
            return "drama_finale"
        if not self.drama.should_react():
            if self.drama.should_digest() and (self._digest_task is None or self._digest_task.done()):
                self._digest_stop = threading.Event()
                self._digest_task = asyncio.get_running_loop().create_task(self._drama_digest(self._digest_stop))
            return None
        scene = self.drama.scene_text()  # 前の一言以降の台詞
        self.drama.mark_reacted()
        self.spontaneous.pending = True
        self._bc_record("drama_react", {})
        self._gen_done = False
        self._spont_task = asyncio.get_running_loop().create_task(self._drama_respond(scene))
        return "drama"

    def _log_drama(self, kind: str, text: str, jpeg: str | None = None) -> None:
        """[drama].log_prompt なら LLM に渡した台詞・メモを talk.log に 1 行で残す (画像は大きさだけ)。"""
        if not self.drama.s.log_prompt:
            return
        body = " / ".join(line.strip() for line in text.splitlines() if line.strip()) or "(なし)"
        if jpeg:  # data URL
            body += f" [画像あり {len(jpeg.partition(',')[2]) * 3 // 4 // 1024} KB]"
        talk_log.info("DRAMA(%s): %s", kind, body)

    # ---- 画面 (設計書 6.5): 一言・感想の直前に 1 枚だけ求め、使ったら捨てる ----
    def _on_snap(self, msg: dict) -> None:
        if self._snap_wait is not None and self._snap_wait[0] == msg["id"] and not self._snap_wait[1].done():
            if not msg.get("jpeg"):  # 映像が無い・描けない: ブラウザが送った理由を残す (無言で画像なしになると原因が追えない)
                log.info("drama snapshot: no image (%s)", msg.get("reason") or "no reason")
            self._snap_wait[1].set_result(msg)

    async def _snapshot(self) -> str | None:
        """一言・感想に添える今の画面の data URL。無効・未接続・時間切れ・映像なしは None。
        ウィンドウを共有していればそのウィンドウ (ui.drama_window)、でなく [screen].follow_window なら前面のウィンドウを
        wincap で撮る (Chrome の共有で黒く写るアプリ (TVTest 等) 向け)。撮れなければ (除外・最小化・失敗) ブラウザの共有に求める。"""
        grab = None
        if self.drama_window and self.window_capture is not None:
            hwnd = self.drama_window
            grab = lambda: self.window_capture(hwnd)  # noqa: E731
        elif self.drama_capture is not None:  # [drama].window のタイトルのウィンドウ
            grab = self.drama_capture
        elif self.screen_capture is not None:
            grab = self.screen_capture
        if grab is not None and self.drama_vision:
            try:
                shot = await asyncio.to_thread(grab)
            except Exception as e:  # noqa: BLE001  撮れなければブラウザの共有へ
                log.warning("drama window capture failed: %s", e)
                shot = None
            if shot is None:  # 無言でブラウザの共有に落ちると、指定したウィンドウが撮れていないことに気づけない
                log.info("drama window not captured (not found / minimized / excluded): falling back to browser share")
            else:
                self._snap_id = (self._snap_id + 1) % (1 << 31)
                log.info("drama snapshot (window): %d KB", len(shot.png) * 3 // 4 // 1024)
                self._keep_snap(shot.png, "png")
                return "data:image/png;base64," + shot.png
        jpeg = (await self._snap())[0]
        return "data:image/jpeg;base64," + jpeg if jpeg else None

    async def _snap(self) -> tuple[str | None, bytes | None]:
        """ブラウザに今の画面を求め、(JPEG の base64, 縮小画像) を返す。取れなかったものは None。"""
        if not (self.drama_vision and self.core.conn is not None and self.core.hello_done):
            if self.drama_vision:
                log.info("drama snapshot: skipped (not connected)")
            return None, None
        self._snap_id = (self._snap_id + 1) % (1 << 31)
        fut = asyncio.get_running_loop().create_future()
        self._snap_wait = (self._snap_id, fut)
        self._emit({"t": "snap", "id": self._snap_id})
        try:
            msg = await asyncio.wait_for(fut, SNAP_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.info("drama snapshot timed out")
            return None, None
        finally:
            self._snap_wait = None
        jpeg = msg.get("jpeg") or None
        if jpeg:
            log.info("drama snapshot: %d KB", len(jpeg) * 3 // 4 // 1024)  # 画像そのものは keep_snaps のときだけ残す
            self._keep_snap(jpeg)
        return jpeg, decode_thumb(msg.get("thumb"))

    def _keep_snap(self, image: str, ext: str = "jpg") -> None:
        """[drama].keep_snaps 枚まで画面を snap_dir に残す (確認用)。古いものから消す。失敗はログのみ。"""
        keep = self.drama.s.keep_snaps
        if keep <= 0 or self.snap_dir is None:
            return
        try:
            self.snap_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.now_ms() / 1000))
            path = self.snap_dir / f"snap-{stamp}-{self._snap_id:010d}.{ext}"
            path.write_bytes(base64.b64decode(image))
            for old in sorted(self.snap_dir.glob("snap-*.*"))[:-keep]:
                old.unlink(missing_ok=True)
            log.info("drama snapshot saved: %s", path.name)
        except (OSError, ValueError) as e:
            log.warning("drama snapshot save failed: %s", e)

    def _show_vision(self, url: str | None, label: str) -> None:
        """LLM に見せる画像を画面に出す (確認用。ブラウザは最新の 1 枚だけ表示し、保存しない)。"""
        if url:
            self._emit({"t": "vision", "url": url, "label": label[:100], "ts": self.now_ms()})

    @staticmethod
    def _with_image(prompt: str, url: str | None) -> str | list[dict]:
        """画面 (data URL) があれば user の content を文章 + 画像の部品にする。"""
        if not url:
            return prompt
        return [{"type": "text", "text": prompt + DRAMA_VISION_NOTE},
                {"type": "image_url", "image_url": {"url": url}}]

    def _collect_vision(self, messages: list[dict], stop: threading.Event) -> str | None:
        """画像つきで失敗したら (mmproj 無しの llama-server が先に動いていた等) 画像なしで 1 回だけ呼び直す。"""
        try:
            return self._collect(messages, stop)
        except Exception as e:  # noqa: BLE001
            if not isinstance(messages[-1]["content"], list):
                raise
            log.warning("drama llm with image failed, retrying without image: %s", e)
            text = messages[-1]["content"][0]["text"].removesuffix(DRAMA_VISION_NOTE)
            return self._collect(messages[:-1] + [{"role": "user", "content": text}], stop)

    async def _drama_respond(self, scene: str) -> None:
        me = asyncio.current_task()
        jpeg = await self._snapshot()
        self._show_vision(jpeg, "ドラマ (一言)")
        self._log_drama("一言", scene, jpeg)
        messages = [{"role": "system", "content": self.personas.system_prompt()},
                    {"role": "user", "content": self._with_image(DRAMA_PROMPT.format(scene=scene), jpeg)}]
        stop = threading.Event()
        try:
            text = await asyncio.to_thread(self._collect_vision, messages, stop)
        except asyncio.CancelledError:
            stop.set()  # 取消 (利用者が話し始めた): llama-server を応答に譲る
            raise
        except Exception as e:  # noqa: BLE001  一言は言わなくても困らない
            log.warning("drama reaction failed: %s", e)
            text = None
        if self._spont_task is not me or not self.spontaneous.pending:
            return
        line = (text or "").strip().strip("「」『』\"").split("\n")[0].strip()  # 4B は 2 文目を足すことがある
        held = 0.0
        while _alnum(line) and self.drama.quiet_ms() < self.drama.s.gap_ms and held < DRAMA_HOLD_S:
            # 生成中に台詞が再開した: かぶせず次の切れ目まで待つ (利用者の発話ならこのタスクごと取消される)
            await asyncio.sleep(0.1)
            held += 0.1
        if not _alnum(line) or _alnum(line).startswith("なし") or DRAMA_UNHEARD.search(line) or self.drama.quiet_ms() < self.drama.s.gap_ms:
            # 言うことが無い / 切れ目が来ないまま古くなった: 黙る
            self._bc_record("drama_skip", {"text": line[:50], "held_s": round(held, 1)})
            self.spontaneous.done()
            return
        self.path_calls.append(("spontaneous", "play_utterance"))  # 通常応答と同じ play_utterance を通る
        await self.pipeline.play_utterance(iter([line]))
        if self._spont_task is not me or not self.spontaneous.pending:
            return
        self._gen_done = True
        self._check_done()

    async def _drama_finale(self, notes: str, rest: str) -> None:
        me = asyncio.current_task()
        jpeg = await self._snapshot()
        if self._spont_task is not me or not self.spontaneous.pending:
            return
        self._show_vision(jpeg, "ドラマ (感想)")
        prompt = DRAMA_FINALE_PROMPT.format(notes=notes or "(なし)", rest=rest or "(なし)")
        self._log_drama("感想・メモ", notes)
        self._log_drama("感想・台詞", rest, jpeg)
        messages = [{"role": "system", "content": self.personas.system_prompt()},
                    {"role": "user", "content": self._with_image(prompt, jpeg)}]
        self.path_calls.append(("spontaneous", "play_utterance"))  # 通常応答と同じ play_utterance を通る
        await self.pipeline.respond(messages)
        if self._spont_task is not me or not self.spontaneous.pending:
            return
        self._gen_done = True
        self._check_done()

    async def _drama_digest(self, stop: threading.Event) -> None:
        """溜まった台詞をあらすじメモに要約する。失敗・取消なら台詞を残して次の tick で再試行する。"""
        lines = list(self.drama.undigested)
        try:
            text = await asyncio.to_thread(self._collect, [{"role": "user", "content": DIGEST_PROMPT.format(
                lines="\n".join(lines))}], stop)
        except Exception as e:  # noqa: BLE001  メモが 1 つ欠けても感想は言える
            log.warning("drama digest failed: %s", e)
            return
        if text is None or asyncio.current_task() is not self._digest_task or not self.drama_on:
            return
        note = text.strip().split("\n")[0].strip()
        self._log_drama("要約・台詞", "\n".join(lines))
        self._log_drama("要約・メモ", note)
        self.drama.add_note("" if _alnum(note).startswith("なし") else note, len(lines))
        log.info("drama digest: %d lines -> %d chars (notes %d)", len(lines), len(note), len(self.drama.notes))

    def _cancel_digest(self) -> None:
        self._digest_stop.set()
        if self._digest_task is not None and not self._digest_task.done():
            self._digest_task.cancel()

    # ---- 画面モード (設計書 6.7): 一言は自発発話と同じ pending / 保留 / 取消 / 再生完了の経路を通る ----
    def _set_screen(self, on: bool) -> None:
        self.screen_on = on
        if on:
            self.screen.start()
            self.cameras.reset()
        else:
            self.screen.stop()
            if self.spontaneous.pending and self._spont_task is not None:  # 作りかけ・再生中の一言も取消す
                self._cancel_spontaneous()
        log.info("%s mode %s", "camera" if self.camera_on else "screen", "on" if on else "off")
        self._bc_record("screen_mode", {"on": on, "camera": self.camera_on})

    def _screen_tick(self, idle: bool) -> str | None:
        listening = self.core.conn is not None and self.core.hello_done
        if not (listening and idle and not self.spontaneous.pending and self.screen.due()):
            return None
        self.screen.mark_checked()
        self.spontaneous.pending = True
        self._gen_done = False
        self._spont_task = asyncio.get_running_loop().create_task(self._screen_respond())
        return "screen"

    async def _screen_shot(self) -> tuple[str | None, bytes | None, str | None]:
        """(画像の data URL, 縮小画像, ウィンドウタイトル)。follow_window なら前面のウィンドウ、でなければブラウザの共有から。"""
        if self.screen_capture is None:
            jpeg, thumb = await self._snap()
            return ("data:image/jpeg;base64," + jpeg if jpeg else None), thumb, None
        if not self.drama_vision:  # LLM が画像を読めない
            return None, None, None
        try:
            shot = await asyncio.to_thread(self.screen_capture)
        except Exception as e:  # noqa: BLE001  撮れなければ黙るだけ
            log.warning("screen capture failed: %s", e)
            return None, None, None
        if shot is None:  # 除外・最小化
            return None, None, None
        self._snap_id = (self._snap_id + 1) % (1 << 31)
        self._keep_snap(shot.png, "png")
        return "data:image/png;base64," + shot.png, shot.thumb, shot.title

    async def _camera_shot(self) -> tuple[str | None, bytes | None, Source]:
        """次のソースの (画像の data URL, 縮小画像, ソース)。ブラウザの Web カメラは snap、他は ffmpeg で取る。"""
        src = self.cameras.next()
        if src.browser:
            jpeg, thumb = await self._snap()
        elif not self.drama_vision:
            return None, None, src
        else:
            try:
                jpeg, thumb = await asyncio.to_thread(grab_camera, src, self.cameras.c.ffmpeg)
            except (OSError, subprocess.SubprocessError) as e:  # 取れなければ黙るだけ
                log.warning("camera grab failed (%s): %s", describe_camera(src), e)
                return None, None, src
            log.info("camera snapshot (%s): %d KB", describe_camera(src), len(jpeg) * 3 // 4 // 1024)
            self._snap_id = (self._snap_id + 1) % (1 << 31)
            self._keep_snap(jpeg)
        return ("data:image/jpeg;base64," + jpeg if jpeg else None), thumb, src

    async def _screen_respond(self) -> None:
        me = asyncio.current_task()
        src = None
        if self.camera_on:
            url, thumb, src = await self._camera_shot()
            title = None
        else:
            url, thumb, title = await self._screen_shot()
        if self._spont_task is not me or not self.spontaneous.pending:
            return
        diff = self.cameras.diff(thumb) if src is not None else self.screen.diff(thumb, title)
        if not url or diff < self.screen.s.min_diff:  # 画面が取れない / 前に話したときからあまり変わっていない: 黙る
            self._bc_record("screen_skip", {"diff": round(diff, 1), "image": bool(url)})
            log.info("screen skipped: diff %.1f%% (image %s)", diff, bool(url))
            self.spontaneous.done()
            return
        self._show_vision(url, f"カメラ: {src.label}" if src is not None and src.label
                          else "カメラ" if src is not None else f"画面: {title}" if title else "画面")
        if src is not None:
            self.cameras.mark_shown(thumb)
            prompt = CAMERA_PROMPT + (CAMERA_LABEL_NOTE.format(label=src.label) if src.label else "")
        else:
            self.screen.mark_shown(thumb, title)
            prompt = SCREEN_PROMPT + (SCREEN_TITLE_NOTE.format(title=title) if title else "")
        prompt += self._question_note(history_window(self.store, self.cfg))
        messages = [{"role": "system", "content": self.personas.system_prompt()},
                    {"role": "user", "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": url}}]}]
        stop = threading.Event()
        try:
            text = await asyncio.to_thread(self._collect, messages, stop)
        except asyncio.CancelledError:
            stop.set()  # 取消 (利用者が話し始めた): llama-server を応答に譲る
            raise
        except Exception as e:  # noqa: BLE001  一言は言わなくても困らない
            log.warning("screen reaction failed: %s", e)
            text = None
        if self._spont_task is not me or not self.spontaneous.pending:
            return
        line = (text or "").strip().strip("「」『』\"").split("\n")[0].strip()
        if not _alnum(line) or _alnum(line).startswith("なし"):
            self._bc_record("screen_skip", {"diff": round(diff, 1), "text": line[:50]})
            self.spontaneous.done()
            return
        log.info("screen reaction: diff %.1f%%", diff)
        self.path_calls.append(("spontaneous", "play_utterance"))  # 通常応答と同じ play_utterance を通る
        await self.pipeline.play_utterance(iter([line]))
        if self._spont_task is not me or not self.spontaneous.pending:
            return
        self._gen_done = True
        self._check_done()

    # ---- ブラウザ補正なしモード: AI の声を Chrome の外 (モニター) から鳴らし、スピーカーとマイクで PC の音声 AI と話す ----
    def _set_pc(self, on: bool) -> None:
        """AI の声の出口をモニターに切り替える。相手 (ブラウザの ChatGPT 等) のエコー除去は、Chrome が鳴らした声を
        別のタブの音でも消したが、Chrome の外から鳴らした声は消さなかった (実測 2026-10-18)。"""
        if on:
            if self.open_monitor is None:
                self._emit({"t": "error", "code": ERR_OUT_OF_RANGE, "message": "pc: モニターの出力機器が設定されていません"})
                return
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = None
            monitor = Monitor(self._monitor_report, self.epoch.is_current, self.open_monitor)
            mic = MicCapture(self._mic_frame, self.open_mic, self._mic_lost) if self.open_mic is not None else None
            try:
                monitor.start()
                if mic is not None:
                    mic.start()
            except OSError as e:  # 機器が開けない・sounddevice が無い: モードを始めない
                monitor.stop()
                log.warning("pc mode not started: %s", e)
                self._emit({"t": "error", "code": ERR_OUT_OF_RANGE, "message": f"pc: {e}"[:200]})
                return
            self._switch_output()
            self.monitor, self.mic = monitor, mic
            self.ingress.silence_check = mic is None
        else:
            self._switch_output()
            if self.mic is not None:
                self.mic.stop()
                self.mic = None
            self.ingress.silence_check = True
            if self.monitor is not None:
                self.monitor.stop()
                self.monitor = None
        self.pc_on = on
        self._cancel_memory()
        log.info("pc mode %s", "on" if on else "off")
        self._bc_record("pc_mode", {"on": on})

    def _switch_output(self) -> None:
        """出口を切り替える前に、鳴っている途中の声を止める (切り替えると前の出口の再生の報告が来ない)。"""
        if self.spontaneous.pending:
            self._cancel_spontaneous()
        if self.fsm.ctx.state in (State.PREPARING, State.AI_PLAYING, State.INTERRUPT_CHECK):
            self._act_cancel_generation(None)
            self._cancel_path("interrupt")
            self.fsm.ctx = replace(self.fsm.ctx, state=State.IDLE, epoch=self.epoch.current)
            self._send_state(self.fsm.ctx)

    def _mic_frame(self, pcm: bytes) -> None:
        """Python のマイクの録音スレッドから: イベントループに渡し、ブラウザの上りと同じ経路で聞く。"""
        def deliver() -> None:
            if self.mic is not None and self.core.hello_done:
                self._feed_mic(pcm)
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(deliver)
        else:
            deliver()

    def _mic_lost(self) -> None:
        """Python のマイクが読めなくなった (録音スレッドから)。休止して 5005 を出す。"""
        def deliver() -> None:
            if self.mic is not None:
                self.ingress.lost()
                self._pump()
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(deliver)
        else:
            deliver()

    def _monitor_report(self, msg: dict) -> None:
        """モニターの再生スレッドから: イベントループに渡す。ブラウザの playback と同じく旧世代は捨てる。"""
        def deliver() -> None:
            if self.epoch.is_current(msg["epoch"]):
                self._on_playback(msg)
                self._pump()
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(deliver)
        else:
            deliver()

    async def _pick_topic(self) -> tuple[str, dict | None]:
        """(話題, 使ったカード)。未使用・未期限切れの話題カードがあれば使用済みにしてニュースを返す。無ければ SPONT_TOPICS から選ぶ。
        候補が 2 枚以上なら上位 PICK_MAX 件から LLM に一番明るいものを選ばせ、失敗・番号なしは語の点数の 1 位を使う。"""
        cards = select_cards(self.store, self.now_ms(), limit=PICK_MAX)
        if len(cards) < 2 and self.topic_worker is not None:  # これで在庫切れ: 次の発話までにニュースを仕入れる
            self.topic_worker.request_refill()
        if not cards:
            return f"「{random.choice(SPONT_TOPICS)}」", None
        card = cards[0]
        if len(cards) > 1:
            stop = threading.Event()
            try:
                text = await asyncio.to_thread(self._collect, pick_messages(cards), stop)
            except asyncio.CancelledError:
                stop.set()  # 取消 (利用者が話し始めた): llama-server を応答に譲る
                raise
            except Exception as e:  # noqa: BLE001  選べなくても語の点数で話せる
                log.warning("topic pick failed: %s", e)
                text = None
            i = parse_pick(text, len(cards))
            if i is not None:
                card = cards[i]
            log.info("topic pick: %s of %d (llm %r)", "fallback" if i is None else i + 1, len(cards), (text or "")[:20])
        mark_used(self.store, card["id"], self.now_ms())
        facts = re.sub(r"<[^>]+>", "", card["facts"] or "").strip()[:CARD_FACTS_MAX]
        label = "X で話題になっている「{}」" if card["angle"] == X_TREND else "最近見かけたニュース「{}」"
        return label.format(card["hook"]) + (f"(概要: {facts})" if facts else ""), card

    # ---- 記憶 (設計書 3.4): 応答の再生完了後に、溜まった利用者発話から抜き出して保存する ----
    def _question_note(self, rows: list[dict]) -> str:
        """直近の再生済み AI 発話に質問終わりがあれば、今回は質問で締めないよう指示する (RATIO_Q)。"""
        ai = [t["text"] for t in rows if t["role"] == "ai" and t["text"]]
        return "" if QuestionRatio.from_texts(ai, self.cfg.RATIO_Q[1]).can_ask() else NO_QUESTION_NOTE

    def _mode_section(self) -> str:
        """今のモードの説明。ドラマを優先する (_on_ui と同じ)。"""
        if self.drama_on:
            return MODE_DRAMA_PROMPT
        if self.screen_on and self.camera_on:
            labels = "、".join(s.label for s in self.cameras.c.sources if s.label) or "Web カメラ"
            return MODE_CAMERA_PROMPT.format(labels=labels)
        if self.screen_on:
            title = self.screen.title
            return MODE_SCREEN_PROMPT + "\n" + (MODE_SCREEN_TITLE_NOTE.format(title=title) if title else "")
        if self.pc_on:
            return MODE_PC_PROMPT
        return ""

    def _capabilities(self) -> Capabilities:
        """今使える機能 (通常応答の system に一覧で足す。capabilities)。"""
        mode = "ドラマモード" if self.drama_on else "ブラウザ補正なしモード" if self.pc_on else ""
        return Capabilities(
            search=self.web_search is not None, realtime=bool(getattr(self.web_search, "realtime", False)),
            page=self.page_reader is not None,
            signals=tuple(self.remo.signals) if self.remo is not None else (), control_off=mode,
            wake=tuple(getattr(getattr(self.chatgpt, "cfg", None), "phrases", ())),
            voice_id=self.voices is not None, vision=self.drama_vision,
            topics=self.topic_worker is not None, weather=self.weather is not None)

    def _chat_messages(self, turns: int | None = None, ask: bool = False, *,
                       include_capabilities: bool = False) -> list[dict]:
        """system + 履歴。turns を指定すると直近 turns 件だけ渡す。ask なら名前の分からない相手に名前を尋ねさせる。
        include_capabilities なら利用可能な機能を system に足す。"""
        rows = history_window(self.store, self.cfg)
        history = [{"role": "assistant" if t["role"] == "ai" else "user", "content": t["text"]}
                   for t in rows if t["text"]]
        memories = memory_prompt(self.store, self.personas.current_id, self._speaker,
                                 include_speaker=self.voices is None or self._speaker is not None)
        system = (self.personas.system_prompt() + memories
                  + self._speaker_section(ask) + self._mode_section() + self._question_note(rows)
                  + self._backchannel_note())
        lines = self.drama.context_text() if self.drama_on else ""
        if lines:
            system += DRAMA_CONTEXT_PROMPT.format(lines=lines)
        if include_capabilities:
            system += capability_note(self._capabilities())
        return [{"role": "system", "content": system}] + (
            history[-turns:] if turns else history)

    def _start_memory(self) -> None:
        """応答と LLM を取り合わないよう、再生完了 (IDLE) 後にだけ走らせる。利用者発話で取消し、次回まとめて再試行する。"""
        if self.pc_on:  # ブラウザ補正なしモード: PC の発言は利用者の事実ではないので抜き出さない
            return
        if not (self._mem_pending or self._name_pending) or (self._mem_task is not None and not self._mem_task.done()):
            return
        self._mem_stop = threading.Event()
        self._mem_task = asyncio.get_running_loop().create_task(
            self._background(list(self._mem_pending), list(self._name_pending), self._mem_stop,
                             self.personas.current_id))

    async def _background(self, batch: list[tuple[int, str, int | None]], names: list[str], stop: threading.Event,
                          persona: str) -> None:
        """名前の抜き出し (尋ねた直後なので先に) と記憶の抽出を順に行う。"""
        if names:
            merged = await self._learn_name(names, stop)
            if merged is not None:
                old, kept = merged
                batch = [(uid, text, kept if sid == old else sid) for uid, text, sid in batch]
        for sid in dict.fromkeys(sid for _, _, sid in batch):
            if stop.is_set():
                return
            await self._extract_memory([(uid, text) for uid, text, speaker in batch if speaker == sid],
                                       stop, persona, sid)

    def _cancel_memory(self) -> None:
        self._mem_stop.set()
        if self._mem_task is not None and not self._mem_task.done():
            self._mem_task.cancel()

    def _collect(self, messages: list[dict], stop: threading.Event) -> str | None:
        out: list[str] = []
        for tok in self._llm(messages):
            if stop.is_set():
                return None
            out.append(tok)
        return "".join(out)

    async def _extract_memory(self, batch: list[tuple[int, str]], stop: threading.Event, persona: str,
                              speaker_id: int | None = None) -> None:
        """受信時の話者と、抜き出し開始時点のペルソナに紐づける。別の話者の発話は混ぜない。"""
        snapshot = memory_snapshot(self.store, persona, speaker_id)
        name = self.voices.name(speaker_id) if self.voices is not None else None
        speaker = (speaker_id, name) if speaker_id is not None and name else None
        reply_ids = {uid for uid, _ in batch if speaker_id is not None and self._residence_answers.get(uid) == speaker_id}
        try:
            text = await asyncio.to_thread(self._collect, extract_messages(
                [t for _, t in batch], snapshot, speaker, [t for uid, t in batch if uid in reply_ids]), stop)
        except Exception as e:  # noqa: BLE001  LLM の失敗で会話を止めない (未処理分は次回に回す)
            log.warning("memory extraction failed: %s", e)
            return
        if text is None or stop.is_set() or asyncio.current_task() is not self._mem_task:
            return
        done = {uid for uid, _ in batch}
        if speaker_id is not None and not self.store.query("SELECT id FROM speakers WHERE id=?", (speaker_id,)):
            self._mem_pending = [p for p in self._mem_pending if p[0] not in done]
            self._residence_answers = {uid: sid for uid, sid in self._residence_answers.items() if uid not in done}
            return
        try:
            remember_extracted(self.store, text, batch, snapshot, self.now_ms(), persona, speaker_id, reply_ids)
            correction = parse_name_correction(text, speaker_id, batch) if speaker else None
            if correction and correction != name and self.voices.name(speaker_id) == name:
                row = self.store.query("SELECT name FROM speakers WHERE id=?", (speaker_id,))
                if row and row[0]["name"] == name:
                    self._save_name(speaker_id, correction)
        except Exception as e:  # noqa: BLE001 保存失敗時も会話を止めず、未処理分を次回に回す
            log.warning("memory save failed: %s", e)
            return
        self._mem_pending = [p for p in self._mem_pending if p[0] not in done]
        self._residence_answers = {uid: sid for uid, sid in self._residence_answers.items() if uid not in done}
        log.info("memory extraction processed (%s, speaker %s)", persona, speaker_id)

    # ---- 唯一の再生/キャンセル/確定経路 (不変条件 3) ----
    async def _respond(self) -> None:
        # ブラウザ補正なしモード: 名前の質問は相手に答えさせてしまう。ドラマモード: 動画の声は名乗らない (拾った台詞に尋ねた。2026-10-19)
        messages = self._chat_messages(ask=not (self.pc_on or self.drama_on), include_capabilities=True)
        residence_question = self._plan_residence_question()
        if residence_question:
            messages[0]["content"] += ASK_NOTE
        self.path_calls.append(("response", "play_utterance"))
        me = asyncio.current_task()
        ep = self.epoch.current
        self._loop_main = asyncio.get_running_loop()
        try:
            await self._wait_prefill()
            await self.pipeline.respond(messages, search=self.web_search, page=self.page_reader,
                                        control=self.remo if not (self.pc_on or self.drama_on) else None,
                                        shot=self._page_shot if self.page_capture and self.drama_vision else None,
                                        tail=ASK_QUESTION if self._ask_plan is not None else residence_question,
                                        length_hint=True)
        except asyncio.CancelledError:  # 準備中の再発話で生成が取り消された: 旧世代の結果は破棄扱い (E15)
            self.pipeline._discard(ep, "<cancelled generation>")
            raise
        if self._task is not me:  # キャンセル後に走り終えた古い応答は状態に触れない
            return
        self._gen_done = True
        if self._cur is None and self.fsm.ctx.state is State.PREPARING:  # 音声ゼロ (TTS 全失敗)
            self.fsm.enqueue(Event(Ev.FIRST_CLAUSE, epoch=self.epoch.current))
            self.fsm.enqueue(Event(Ev.PLAYBACK_DONE, epoch=self.epoch.current))
            self._pump()
        else:
            self._check_done()

    def _page_shot(self) -> tuple[str, str] | None:
        """前面のウィンドウの (画像の data URL, タイトル)。撮れなければ None (別スレッドで呼ばれる)。"""
        try:
            shot = self.page_capture()
        except OSError as e:
            log.warning("page shot failed: %s", e)
            return None
        if shot is None:
            return None
        self._keep_snap(shot.png, "png")
        url = "data:image/png;base64," + shot.png
        if self._loop_main is not None:  # 別スレッド: WS 送信はループ上で行う
            self._loop_main.call_soon_threadsafe(self._show_vision, url, f"見ているページ: {shot.title or ''}".rstrip(": "))
        return url, shot.title

    def _cancel_path(self, route: str) -> None:
        """pipeline.cancel は await を含まないので eager 実行して epoch を即時に確定させる。"""
        self.path_calls.append((route, "cancel"))
        self._residence_plan = None
        if route == "interrupt":
            self._asked(heard=False)
        t = asyncio.Task(self.pipeline.cancel(), loop=asyncio.get_running_loop(), eager_start=True)
        self._cancels.add(t)
        t.add_done_callback(self._cancels.discard)
        self._finalize_utterance(route, interrupted=True)

    def _finalize_utterance(self, route: str, interrupted: bool) -> int | None:
        self.path_calls.append((route, "_finalize_utterance"))
        c, self._cur = self._cur, None
        if c is None:
            return
        self._bc_notes = [n for n in self._bc_notes if n[0] == c["utt"]]  # 伝えるのは次の発話だけ
        return self.history.commit(c["epoch"], c["utt"], self.now_ms(), interrupted=interrupted)
