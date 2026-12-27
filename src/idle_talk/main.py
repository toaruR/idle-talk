"""起動エントリ (設計書 12.2 / 12.4)。二重起動は終了コード 4。"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sqlite3
import subprocess
import sys
import threading
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .clients import AsrClient, LlmClient, TtsClient
from .config import (SETTINGS_FILE, Config, load_llm_launch, load_ports, load_speaker, load_spontaneous,
                     load_asr, load_drama, load_pc, load_screen, load_search, load_topics, load_transcribe, load_vad,
                     load_voice, load_voice_fx, load_voice_id, VoiceFx, load_chatgpt)
from .chatgpt_voice import PROFILE_DIR as CHATGPT_PROFILE, ChatgptVoice, ChromeHost
from . import voice_fx
from .director import IdleTalkDirector
from .drama import DramaListener
from .history import TALK_LOG_FILE, talk_log
from .llm_supervisor import LlmSupervisor, build_llama_argv, has_vision, is_ready, popen_starter, wait_ready, watch
from .metrics import MetricsRecorder
from .monitor import open_device, open_input
from .persona import PERSONAS_FILE, PersonaBook
from .portlock import acquire_or_exit
from .resource_sampler import SAMPLE_INTERVAL_MS, ResourceSampler
from .remo import SETTINGS_FILE as REMO_FILE, load_control
from .camera import CAMERAS_FILE, CameraCycle, load_cameras
from .camera import describe as describe_camera
from .screen import ScreenWatcher
from .server import serve
from .store import Store
from .topic_worker import TopicWorker
from .browser_page import PageReader
from .web_search import NEWS_QUERIES, WebSearch, http_fetch, news_search, x_trends
from .wincap import WindowCapture
from .vad import FRAME_MS, EnergyVad

log = logging.getLogger("idle_talk.main")

LLM_READY_TIMEOUT_S = 120  # 起動時のモデル読込待ち上限 (4B Q4 の実測は約 5s)
SPONT_TICK_S = 1.0  # 自発発話の判定周期 (沈黙秒数の分解能)
STOP_POLL_S = 0.5  # 停止ファイル (ctl stop) の確認周期
PID_FILE = "idle_talk.pid"  # data_dir 直下。二重起動検査と ctl の停止対象
STOP_FILE = "idle_talk.stop"  # data_dir 直下。置かれたら正常終了する (ctl stop)
DB_FILE = "idle_talk.db"  # data_dir 直下。ctl memories も読む
SNAP_DIR = "snaps"  # data_dir 直下。[drama].keep_snaps でドラマの画面を残す
SILERO_FILE = "models/silero_vad_v6.onnx"  # data_dir 下。文字起こしモードの発話検出 (faster-whisper 同梱のものを複製、MIT)
WEB_DIR = Path(__file__).resolve().parents[2] / "web"  # src レイアウト前提 (リポジトリ直下の web/)


def _asr_send(url: str):
    def send(req: dict, timeout: float) -> tuple[int, dict]:
        r = urllib.request.Request(url, data=json.dumps(req).encode("utf-8"),
                                   headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")
    return send


def git_commit() -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], check=False, capture_output=True, text=True, timeout=5)
        out = r.stdout.strip()
        return out if r.returncode == 0 and out else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


class SpeakerChoices:
    """画面の声の選択肢 (AivisSpeech の話者一覧)。get() のたびに取り直し、取れなければ前に取れた一覧を使う。

    idle-talk が AivisSpeech より先に起動しても、AivisSpeech に声を足しても、画面を読み直せば選択欄に出る。
    in / bool は取り直さない (取れていなければ空。set_speaker の検査を飛ばす)。"""

    def __init__(self, fetch: Callable[[], list[dict]]) -> None:
        self._fetch = fetch
        self._items: list[dict] = []
        self._lock = threading.Lock()

    def get(self) -> list[dict]:
        with self._lock:
            self._items = self._fetch() or self._items
            return self._items

    def __contains__(self, speaker: object) -> bool:
        return any(s["id"] == speaker for s in self._items)

    def __bool__(self) -> bool:
        return bool(self._items)


class TtsSettingsReloader:
    """設定ファイルの更新時刻が変わったら [tts] (話者・声パラメータ) と [voice_fx] を読み直して反映する。

    合成のたびに呼ぶので、ファイルを保存すれば再起動なしで次の発話から効く。
    不正な値は警告して前の値を使い続ける。--speaker 指定時は話者を上書きしない。
    話者はファイルの speaker が変わったときだけ反映する (声パラメータの編集で画面の選択を戻さない)。"""

    def __init__(self, tts: TtsClient, path: str | Path, fixed_speaker: bool = False,
                 speaker_ids: frozenset[int] | SpeakerChoices = frozenset(),
                 fx: VoiceFx = VoiceFx()) -> None:
        self.tts = tts
        self.fx = fx  # 合成後に掛けるエフェクト (voice_fx.apply)
        self.path = Path(path)
        self.fixed_speaker = fixed_speaker
        self.speaker_ids = speaker_ids  # AivisSpeech の話者一覧。空なら検査しない (一覧取得失敗時)
        self._mtime = self._stat()
        self._file_speaker = tts.speaker

    def _stat(self) -> float | None:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return None

    def reload_if_changed(self) -> bool:
        mtime = self._stat()
        if mtime == self._mtime:
            return False
        self._mtime = mtime
        try:
            speaker = self._file_speaker if self.fixed_speaker else load_speaker(self.path)
            voice = load_voice(self.path)
            fx = load_voice_fx(self.path)
        except (ValueError, OSError, tomllib.TOMLDecodeError) as e:
            log.warning("tts settings not reloaded (keeping previous): %s", e)
            return False
        if speaker != self._file_speaker:
            self._file_speaker = self.tts.speaker = speaker
        self.tts.voice = voice
        self.fx = fx
        log.info("tts settings reloaded: speaker=%d voice=%s fx=%s", self.tts.speaker, voice,
                 fx._asdict() if fx.on else "off")
        return True

    def set_speaker(self, speaker: int) -> None:
        """画面で選んだ話者に切り替える。一覧に無い ID は ValueError (5006)。次の文の合成から効く。"""
        if self.speaker_ids and speaker not in self.speaker_ids:
            raise ValueError(f"unknown speaker: {speaker}")
        if speaker != self.tts.speaker:
            self.tts.speaker = speaker
            log.info("tts speaker set from ui: %d", speaker)

    def synthesize(self, text: str) -> bytes:
        self.reload_if_changed()
        return voice_fx.apply(self.tts.synthesize(text), self.fx)


def build_director(data_dir: Path, args: argparse.Namespace, cfg: Config) -> IdleTalkDirector:
    store = Store(data_dir / DB_FILE, bool(cfg.DB_BACKUP))
    llm = LlmClient(args.llm_url, cfg)
    launch = load_llm_launch(args.config)
    llm.temperature = launch.temperature
    if launch.lora:  # 読み込んだ LoRA はペルソナごとに要求で効かせる
        llm.lora_scale = args.personas.lora_scale
    tts = TtsClient(args.tts_url, args.speaker, cfg, voice=load_voice(args.config))
    if not tts.warmup():
        log.warning("tts warmup failed: %s", args.tts_url)
    asr = AsrClient(_asr_send(args.asr_url), cfg)
    reloader = TtsSettingsReloader(tts, args.config, fixed_speaker=args.speaker_from_cli,
                                   speaker_ids=args.speakers, fx=load_voice_fx(args.config))
    vad = load_vad(args.config)
    director = IdleTalkDirector(store, llm.stream_chat, reloader.synthesize, lambda: None,
                                EnergyVad(vad.threshold, onset_frames=vad.onset_ms // FRAME_MS, adaptive=vad.adaptive,
                                          ratio=vad.ratio, min_threshold=vad.min_threshold), asr, cfg,
                                metrics=MetricsRecorder(store), app_commit=git_commit())
    director.set_speaker = reloader.set_speaker
    director.personas = args.personas
    if launch.prefill:  # 話している間に system + 履歴を KV キャッシュへ入れておく
        director.llm_prefill = llm.prefill
        log.info("llm prefill on speech start enabled (swa_full=%s)", launch.swa_full)
    director.remo = load_control(Path(args.config).with_name(REMO_FILE))
    if director.remo is None:
        log.info("Remo voice control disabled (config missing or on=false): %s", Path(args.config).with_name(REMO_FILE))
    else:
        log.info("Remo voice control enabled: %d registered profiles (%s)", len(director.remo.signals),
                 Path(args.config).with_name(REMO_FILE))
    drama = load_drama(args.config)
    director.drama_mic = drama.mic  # 画面の「ドラマ中もマイク」の初期値 (接続時に ui で上書きされる)
    director.drama = DramaListener(drama, EnergyVad(adaptive=True, ratio=vad.ratio,
                                                                      onset_frames=vad.onset_ms // FRAME_MS,
                                                                      min_threshold=vad.min_threshold),
                                   cfg.MIN_SEG)
    director.snap_dir = data_dir / SNAP_DIR
    pc = load_pc(args.config)  # ブラウザ補正なしモード: AI の声はモニターが [pc].monitor の機器に鳴らす
    gpt = load_chatgpt(args.config)  # 呼びかけで ChatGPT の音声会話を始める (設計書 6.11)
    if gpt.on:
        director.chatgpt = ChatgptVoice(gpt, ChromeHost(gpt, data_dir / CHATGPT_PROFILE))
    director.open_monitor = lambda: open_device(pc.monitor)
    director.open_mic = lambda: open_input(pc.mic)  # マイクもブラウザを通さず録る (Chrome のエコー除去が相手の声を消す)
    screen = load_screen(args.config)
    director.screen = ScreenWatcher(screen)
    if screen.follow_window:  # ブラウザの共有の代わりに前面のウィンドウを撮る (設計書 6.7)
        try:
            director.screen_capture = WindowCapture(screen.exclude, screen.width, screen.color_bits).grab
        except OSError as e:
            log.warning("[screen].follow_window ignored: %s", e)
    if sys.platform == "win32":  # ドラマモードで共有したウィンドウを直接撮る (Chrome の共有映像が黒くなるアプリ向け)
        try:
            wc = WindowCapture((), screen.width, screen.color_bits)
            director.window_capture = wc.grab
            if drama.window:  # 画面全体を共有しても、見ているアプリのウィンドウだけを撮る
                director.drama_capture = lambda: wc.grab_title(drama.window)
        except OSError as e:
            log.warning("drama window capture unavailable: %s", e)
    director.cameras = CameraCycle(load_cameras(Path(args.config).with_name(CAMERAS_FILE)))  # カメラモードのソース (設計書 6.9)
    log.info("camera sources: %s", ", ".join(describe_camera(s) for s in director.cameras.c.sources))
    asr_settings = load_asr(args.config)
    director.short_chars, director.short_reply_s = asr_settings.short_chars, asr_settings.short_reply_s
    enable_voice_id(director, args.config)
    director.transcribe = load_transcribe(args.config)  # 文字起こしモードの話者の見分け方 (設計書 6.10)
    try:  # 文字起こしモードの発話検出。無ければ音量の VAD で続ける
        from .silero_vad import load_session

        director.silero = load_session(data_dir / SILERO_FILE)
    except (ImportError, OSError, RuntimeError) as e:
        log.warning("silero vad unavailable (transcribe uses energy vad): %s", e)
    topics = load_topics(args.config)
    search = load_search(args.config)
    if search.on:
        director.web_search = WebSearch(engines=search.engines, read_page=search.read_page, realtime=search.realtime)
        from .weather import WeatherTopics
        director.weather = WeatherTopics()
        if search.read_window and sys.platform == "win32":  # 見ているページを読む (URL だけ r.jina.ai に送る)
            director.page_reader = PageReader(http_fetch, screen.exclude)
            try:  # 本文が読めないときは前面のウィンドウの画面で答える (LLM が画像を読めるときだけ)
                director.page_capture = WindowCapture(screen.exclude, screen.width, screen.color_bits).grab
            except OSError as e:
                log.warning("page capture unavailable: %s", e)
    if topics.feeds or topics.x_trends or search.on:  # 話題カードが尽きたらニュース検索でも補充する ([search].on のとき)
        director.topic_worker = TopicWorker(store, list(topics.feeds), news=news_search if search.on else None,
                                            news_queries=NEWS_QUERIES, trends=x_trends if topics.x_trends else None)
        director.topic_worker.start()
    return director


def enable_voice_id(director: IdleTalkDirector, config: str | Path) -> bool:
    """[voice_id].on なら話者埋め込みモデルを読んで話者識別を有効にする。読めなければ警告して識別なしで続ける。"""
    vid = load_voice_id(config)
    if not vid.on:
        return False
    try:
        from .voice_id import Embedder, forget_unnamed

        embed = Embedder(vid.model)
    except (ImportError, OSError, RuntimeError) as e:  # モデル未配置・onnxruntime 未導入・モデル不正
        log.warning("voice id disabled: %s", e)
        return False
    forget_unnamed(director.store, director.now_ms(), vid.forget_days, vid.forget_few_days)  # VoiceBook が読む前に
    director.enable_voice_id(embed, vid.threshold)
    log.info("voice id enabled: %s (threshold %.2f)", vid.model, vid.threshold)
    return True


def ui_defaults(cfg: Config) -> dict:
    """画面の設定欄の初期値 (ui メッセージと同じキー)。idle_talk.toml の [spontaneous] を反映した cfg から作る。"""
    return {"on": cfg.spontaneous_enabled, "radio": cfg.radio, "interval_s": cfg.spont_interval_s,
            "quiet_start": cfg.quiet_start, "quiet_end": cfg.quiet_end}


def ui_with_speaker(ui: dict, choices: list[dict]) -> dict:
    """既定の声が選択肢に無ければ先頭の声にする。AivisSpeech の番号のまま chibi-tts に替えると画面の欄が空になり、
    ブラウザが speaker: null を送って ui が丸ごと 5006 で捨てられた (2026-12-20)。"""
    ids = [c.get("id") for c in choices]
    if not ids or "speaker" not in ui or ui["speaker"] in ids:
        return ui
    log.warning("speaker %s is not in the voice list; using %s", ui["speaker"], ids[0])
    return ui | {"speaker": ids[0]}


def start_web(port: int, ws_port: int, ui: dict | None = None, speakers: list[dict] | SpeakerChoices | None = None,
              root: Path = WEB_DIR, personas: list[dict] | None = None,
              vision: Callable[[], bool] = lambda: False, follow_window: bool = False,
              camera_browser: bool = True) -> ThreadingHTTPServer:
    """web/ を 127.0.0.1:port で配信する。/config.json で WS ポート・設定欄の初期値・声とペルソナの選択肢をブラウザへ渡す。

    vision はドラマモードで画面も送るか (LLM が画像入力に対応しているか。LLM の起動後に決まるので要求ごとに聞く)。
    follow_window なら画面モードはブラウザで共有せず、サーバが前面のウィンドウを撮る。
    camera_browser が偽ならカメラモードでブラウザの Web カメラを開かない (cameras.toml に url = "browser" が無い)。
    file:// だと Origin が null で WS に拒否されるため、ブラウザはこの URL から開く。"""
    def config() -> bytes:  # 声の一覧は AivisSpeech が後から起動したときのため要求ごとに取る
        choices = speakers.get() if isinstance(speakers, SpeakerChoices) else speakers or []
        return json.dumps({"ws_port": ws_port, "ui": ui_with_speaker(ui or {}, choices), "speakers": choices,
                           "personas": personas or [], "vision": vision(),
                           "follow_window": follow_window, "camera_browser": camera_browser}).encode("utf-8")

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(root), **kw)

        def do_GET(self):
            if self.path == "/config.json":
                body = config()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            super().do_GET()

        def end_headers(self):  # 毎回再検証させる (JS 更新後に古いキャッシュで動かないように)
            self.send_header("Cache-Control", "no-cache")
            super().end_headers()

        def log_message(self, format, *args):  # アクセスログは出さない
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=httpd.serve_forever, name="web", daemon=True).start()
    log.info("web ui: http://127.0.0.1:%d/", httpd.server_address[1])
    return httpd


def start_llm(args: argparse.Namespace, data_dir: Path, cfg: Config) -> LlmSupervisor | None:
    """[llm].model があれば llama-server を起動して監督する。無ければ手動起動扱いで None。

    既に同じポートで応答している llama-server がある場合は二重起動せず、監督もしない。"""
    launch = load_llm_launch(args.config)
    if not launch.model:
        return None
    if is_ready(args.llm_url):
        log.warning("llama-server already running at %s: not supervised", args.llm_url)
        return None
    argv = build_llama_argv(launch, urllib.parse.urlparse(args.llm_url).port)
    sup = LlmSupervisor(popen_starter(argv, data_dir / "llama-server.log"), cfg, warn=log.warning)
    sup.start()
    if not wait_ready(args.llm_url, LLM_READY_TIMEOUT_S):
        log.warning("llama-server not ready within %ds: %s", LLM_READY_TIMEOUT_S, args.llm_url)
    return sup


async def soak_loop(sampler: ResourceSampler, interval_ms: int = SAMPLE_INTERVAL_MS,
                    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
    """interval_ms ごとに RSS/VRAM を events(kind='soak_sample') へ記録する (§11.1 常駐 G5)。

    計測失敗 (nvidia-smi 不在等) はログのみで継続する。キャンセルで終了。
    """
    while True:
        await sleep(interval_ms / 1000)
        try:
            await asyncio.to_thread(sampler.sample)
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, sqlite3.Error):  # 計測器 (nvidia-smi/psutil/DB) の失敗で常駐ループを止めない
            log.exception("soak sample failed")


async def llm_watch(director: IdleTalkDirector, sup: LlmSupervisor) -> None:
    """llama-server の異常終了を LLM_RETRY に従って再起動し、上限超過で休止へ移す (E7)。"""
    if await watch(sup) == "rest":
        director.request_rest()


async def spontaneous_loop(director: IdleTalkDirector, interval_s: float = SPONT_TICK_S,
                           sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
    """interval_s ごとに自発発話と無操作休止 (IDLE_TIMEOUT) を判定する。キャンセルで終了。"""
    while True:
        await sleep(interval_s)
        director.spontaneous_tick()


async def topic_loop(worker: TopicWorker, interval_s: float,
                     sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
    """起動直後と interval_s ごとにフィードを取得して話題カードを保存する。休止中は poll_once が何もしない。
    在庫切れで worker.wake が立ったら待たずに refill (フィードの取り直し + ニュース検索) する。"""
    refill = False
    while True:
        try:
            n = await asyncio.to_thread(worker.refill if refill else worker.poll_once)
            if n:
                log.info("topic cards saved: %d", n)
        except sqlite3.Error:  # 保存失敗で常駐ループを止めない (取得失敗は poll_once 内で握る)
            log.exception("topic poll failed")
        worker.wake.clear()
        refill = await _sleep_or_wake(sleep(interval_s), worker.wake)


async def _sleep_or_wake(sleeping: Awaitable[None], wake: asyncio.Event) -> bool:
    """sleeping が終わるか wake が立つまで待つ。wake で起きたら True。"""
    timer = asyncio.ensure_future(sleeping)
    waiter = asyncio.ensure_future(wake.wait())
    try:
        await asyncio.wait({timer, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        timer.cancel()
        waiter.cancel()
    return wake.is_set()


async def stop_watch(path: Path, stop: Callable[[], None], interval_s: float = STOP_POLL_S,
                     sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
    """path が現れたら削除して stop を呼ぶ (ctl stop からの正常終了要求)。キャンセルで終了。"""
    while True:
        await sleep(interval_s)
        if path.exists():
            path.unlink(missing_ok=True)
            log.info("stop requested: %s", path)
            stop()
            return


async def _run(director: IdleTalkDirector, port: int, sup: LlmSupervisor | None = None,
               stop_file: Path | None = None, topic_interval_s: float = 0) -> None:
    server, pinger = await serve(director.core, port)
    log.info("listening on 127.0.0.1:%d", port)
    sampler = ResourceSampler(director.store, clock=director.now_ms)
    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    tasks = [pinger, loop.create_task(soak_loop(sampler)), loop.create_task(spontaneous_loop(director))]
    if sup is not None:
        tasks.append(loop.create_task(llm_watch(director, sup)))
    if director.topic_worker is not None:
        tasks.append(loop.create_task(topic_loop(director.topic_worker, topic_interval_s)))
    if stop_file is not None:
        tasks.append(loop.create_task(stop_watch(stop_file, stopped.set)))
    if director.chatgpt is not None:  # 専用の Chrome と ChatGPT のタブを先に開いておく (呼びかけからの開始を速くする)
        tasks.append(loop.create_task(director.chatgpt.warm()))
    try:
        await stopped.wait()  # Ctrl+C はキャンセルで抜ける
    finally:
        if director.topic_worker is not None:
            director.topic_worker.stop()  # 取得中のフィード処理を打ち切って終了を待たせない
        for t in tasks:
            t.cancel()
        server.close()
        await server.wait_closed()


def open_talk_log(path: Path) -> logging.Handler:
    """発話文言 (USER / AI) を path に UTF-8 で追記する。他のログ (idle_talk.log) には流さない。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    h = logging.FileHandler(path, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    talk_log.addHandler(h)
    talk_log.setLevel(logging.INFO)
    talk_log.propagate = False
    return h


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="idle-talk")
    p.add_argument("--config", default=SETTINGS_FILE)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--web-port", type=int, default=None)
    p.add_argument("--data-dir", default="data")
    p.add_argument("--pid-file", default=None)
    p.add_argument("--llm-url", default=None)
    p.add_argument("--tts-url", default=None)
    p.add_argument("--asr-url", default=None)
    p.add_argument("--speaker", type=int, default=None)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ports = load_ports(args.config)  # CLI 指定が設定ファイルより優先
    args.port = ports.ws if args.port is None else args.port
    args.web_port = ports.web if args.web_port is None else args.web_port
    args.llm_url = args.llm_url or f"http://127.0.0.1:{ports.llm}"
    args.tts_url = args.tts_url or f"http://127.0.0.1:{ports.tts}"
    args.asr_url = args.asr_url or f"http://127.0.0.1:{ports.asr}"
    args.speaker_from_cli = args.speaker is not None
    args.speaker = load_speaker(args.config) if args.speaker is None else args.speaker
    data_dir = Path(args.data_dir)
    lock = acquire_or_exit(args.pid_file or data_dir / PID_FILE)  # 二重起動は SystemExit(4)
    stop_file = data_dir / STOP_FILE
    stop_file.unlink(missing_ok=True)  # 前回の停止要求の残りで即終了しない
    director = sup = web = None
    talk = open_talk_log(data_dir / TALK_LOG_FILE)
    try:
        cfg = Config(**load_spontaneous(args.config))
        args.speakers = SpeakerChoices(TtsClient(args.tts_url).speakers)  # 画面の声の選択肢。取れるまで画面の読込ごとに取り直す
        # personas.toml は設定ファイルと同じフォルダから読む。無ければ既定の 1 人だけ (選択欄を出さない)
        args.personas = PersonaBook(Path(args.config).with_name(PERSONAS_FILE))
        web = start_web(args.web_port, args.port,
                        ui_defaults(cfg) | {"speaker": args.speaker, "persona": args.personas.current_id,
                                           "drama_mic": load_drama(args.config).mic},
                        args.speakers, personas=args.personas.choices(),
                        vision=lambda: director is not None and director.drama_vision,
                        follow_window=load_screen(args.config).follow_window and sys.platform == "win32",
                        camera_browser=CameraCycle(load_cameras(Path(args.config).with_name(CAMERAS_FILE))).needs_browser)
        sup = start_llm(args, data_dir, cfg)
        director = build_director(data_dir, args, cfg)
        director.drama_vision = has_vision(args.llm_url)  # mmproj 付きなら一言・感想に画面を添える (設計書 6.5)
        log.info("drama vision: %s", "on" if director.drama_vision else "off")
        asyncio.run(_run(director, args.port, sup, stop_file, load_topics(args.config).interval_min * 60))
    except KeyboardInterrupt:
        pass
    finally:
        if director is not None:
            director.close()
        if sup is not None:
            sup.stop()
        if web is not None:
            web.shutdown()
            web.server_close()
        talk_log.removeHandler(talk)
        talk.close()
        lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
