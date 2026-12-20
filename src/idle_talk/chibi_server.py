"""chibi-tts を AivisSpeech Engine と同じ HTTP API で動かす TTS サーバ。

python -m idle_talk.chibi_server --config idle_talk.toml [--port N] [--pid-file P]

[chibi].on なら ctl start が AivisSpeech の代わりにこれを [ports].tts で起動する。idle-talk の TtsClient
(/audio_query -> /synthesis) と [voice_fx] はそのまま使える。chibi-tts (simulacra-inc/chibi-tts、Apache-2.0) は
4.5M パラメータで CPU で動く。声はモデルの config の voices (公開版は yamato と mio、add-voice で足した声も)
で、話者 ID はその順番 (0, 1, ...)。比較は docs/research/2026-12-20-chibi-tts.md。

声パラメータの対応: speedScale -> speed、pitchScale -> pitch_shift (log F0 に足す。AivisSpeech と同じ単位)、
intonationScale -> pitch_range、volumeScale -> 音量の倍率、pre/postPhonemeLength -> 前後の無音。
pauseLengthScale・tempoDynamicsScale は chibi に無いので無視する。
一覧に無い話者 ID (AivisSpeech の ID のままの設定) は [chibi].voice で読む。
torch と chibi-tts は [chibi].python の Python で、[chibi].src のソースから読む (pip には入れない)。
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import sys
import threading
import time
import wave
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

log = logging.getLogger("idle_talk.chibi_server")

RATE = 24000  # chibi-tts の出力 (clients.TTS_RATE と同じ)
VOICES = {"yamato": 0, "mio": 1}  # 公開版の声と話者 ID (AivisSpeech のスタイル ID とは重ならない小さい数)
SPEAKER_UUID = "chibi-tts"
VERSION = "chibi-tts-0.1.0"
MAX_TEXT = 1000  # 1 回の /audio_query の上限字数 (idle-talk は 1 文ずつ送る)
DEFAULT_QUERY = {
    "speedScale": 1.0, "pitchScale": 0.0, "intonationScale": 1.0, "volumeScale": 1.0,
    "prePhonemeLength": 0.1, "postPhonemeLength": 0.1, "pauseLengthScale": 1.0, "tempoDynamicsScale": 1.0,
    "outputSamplingRate": RATE, "outputStereo": False,
}
# Synth(text, voice, speed, pitch_shift, pitch_range) -> float32 の波形 (RATE、-1〜1)
Synth = Callable[[str, str, float, float, float], np.ndarray]


def _clip(v: object, lo: float, hi: float, default: float) -> float:
    try:
        f = float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return default if not np.isfinite(f) else min(hi, max(lo, f))


def voice_of(speaker: int, default: str, voices: dict[str, int] = VOICES) -> str:
    for name, sid in voices.items():
        if sid == speaker:
            return name
    return default


def render(synth: Synth, query: dict, voice: str) -> bytes:
    """AudioQuery の JSON から WAV (16bit モノラル) を作る。"""
    text = str(query.get("text", ""))
    speed = _clip(query.get("speedScale"), 0.25, 4.0, 1.0)
    pitch = _clip(query.get("pitchScale"), -1.0, 1.0, 0.0)
    rng = _clip(query.get("intonationScale"), 0.0, 3.0, 1.0)
    vol = _clip(query.get("volumeScale"), 0.0, 4.0, 1.0)
    pre = _clip(query.get("prePhonemeLength"), 0.0, 5.0, 0.1)
    post = _clip(query.get("postPhonemeLength"), 0.0, 5.0, 0.1)
    rate = int(_clip(query.get("outputSamplingRate"), 8000, 96000, RATE))
    x = np.asarray(synth(text, voice, speed, pitch, rng), dtype=np.float64) * vol
    x = np.concatenate([np.zeros(int(pre * RATE)), x, np.zeros(int(post * RATE))])
    if rate != RATE and len(x):  # 線形補間で合わせる (idle-talk は RATE を求めるので通常は通らない)
        n = max(1, round(len(x) * rate / RATE))
        x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
    pcm = (np.clip(x, -1.0, 1.0) * 32767).astype("<i2").tobytes()
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return out.getvalue()


def speakers_json(voices: dict[str, int] = VOICES) -> list[dict]:
    return [{"name": "chibi-tts", "speaker_uuid": SPEAKER_UUID, "version": VERSION,
             "styles": [{"name": n, "id": i, "type": "talk"} for n, i in voices.items()]}]


def make_handler(synth: Synth, default_voice: str, voices: dict[str, int] = VOICES) -> type[BaseHTTPRequestHandler]:
    lock = threading.Lock()  # torch のスレッドを取り合わないよう合成は 1 本ずつ

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            log.debug(fmt, *args)

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: object) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json")

        def _err(self, code: int, msg: str) -> None:
            self._json(code, {"error": {"code": code, "message": msg[:200]}})

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/version":
                self._json(200, VERSION)
            elif path == "/speakers":
                self._json(200, speakers_json(voices))
            else:
                self._err(404, "not found")

        def do_POST(self) -> None:
            u = urlparse(self.path)
            q = parse_qs(u.query)
            try:
                speaker = int(q.get("speaker", ["-1"])[0])
            except ValueError:
                self._err(400, "speaker must be an int")
                return
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            if u.path == "/audio_query":
                text = q.get("text", [""])[0]
                if len(text) > MAX_TEXT:
                    self._err(400, f"text longer than {MAX_TEXT}")
                    return
                self._json(200, {**DEFAULT_QUERY, "text": text})
            elif u.path == "/synthesis":
                try:
                    query = json.loads(body or b"{}")
                    if not isinstance(query, dict):
                        raise ValueError("query must be an object")
                except ValueError as e:
                    self._err(400, f"bad query: {e}")
                    return
                voice = voice_of(speaker, default_voice, voices)
                t = time.perf_counter()
                try:
                    with lock:
                        wav = render(synth, query, voice)
                except Exception as e:  # noqa: BLE001 — 読めない文など。idle-talk はその文を飛ばす
                    log.warning("synthesis failed: %s: %r", e, str(query.get("text", ""))[:40])
                    self._err(500, f"synthesis failed: {e}")
                    return
                log.info("synthesis %s %d chars %.0fms", voice, len(str(query.get("text", ""))),
                         (time.perf_counter() - t) * 1000)
                self._send(200, wav, "audio/wav")
            else:
                self._err(404, "not found")

    return Handler


def load_synth(src: Path, model_dir: Path, yomi_dir: Path, threads: int, voice: str) -> tuple[Synth, dict[str, int]]:
    """chibi-tts と chibi-yomi を読み込み、合成関数と声の一覧 (名前 -> 話者 ID) を返す。読めない文 (記号だけ等) は無音。"""
    for pkg in ("chibi-tts", "chibi-yomi"):
        sys.path.insert(0, str(src / pkg / "src"))
    import torch  # noqa: PLC0415 — [chibi].python の Python にだけある
    torch.set_num_threads(threads)
    import chibi_tts  # noqa: PLC0415
    from chibi_tts.infer import NothingToSay  # noqa: PLC0415
    from chibi_tts.text import reader  # noqa: PLC0415

    model = chibi_tts.load(str(model_dir))
    yomi = reader(str(yomi_dir), str(yomi_dir / "words.tsv"))
    if model.config.sample_rate != RATE:
        raise ValueError(f"chibi-tts sample rate {model.config.sample_rate} != {RATE}")
    voices = {name: i for i, name in enumerate(model.config.voices)}
    if voice not in voices:
        raise ValueError(f"[chibi].voice {voice!r} is not in the model {model_dir} ({', '.join(voices)})")

    def synth(text: str, voice: str, speed: float, pitch: float, rng: float) -> np.ndarray:
        try:
            w, _ = chibi_tts.speak(model, yomi, text, voice, speed=speed, pitch_shift=pitch, pitch_range=rng)
        except NothingToSay:
            return np.zeros(0, dtype=np.float32)
        return w.numpy()

    synth("準備。", voice, 1.0, 0.0, 1.0)  # 初回の遅れをここで済ませる
    return synth, voices


def main(argv: list[str] | None = None) -> int:
    from .config import SETTINGS_FILE, load_chibi, load_ports  # noqa: PLC0415
    p = argparse.ArgumentParser(prog="idle_talk.chibi_server")
    p.add_argument("--config", default=SETTINGS_FILE)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--pid-file", default=None)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    c = load_chibi(args.config)
    base = Path(args.config).resolve().parent
    port = args.port if args.port is not None else load_ports(args.config).tts

    def path(s: str) -> Path:
        return Path(s) if Path(s).is_absolute() else base / s

    t = time.perf_counter()
    synth, voices = load_synth(path(c.src), path(c.model_dir), path(c.yomi_dir), c.threads, c.voice)
    log.info("chibi-tts loaded in %.1fs (voice=%s threads=%d voices=%s)", time.perf_counter() - t, c.voice, c.threads,
             ",".join(f"{n}={i}" for n, i in voices.items()))
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(synth, c.voice, voices))
    if args.pid_file:
        Path(args.pid_file).write_text(str(os.getpid()))
    log.info("chibi_server listening on 127.0.0.1:%d", port)
    try:
        server.serve_forever()
    finally:
        if args.pid_file:
            Path(args.pid_file).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
