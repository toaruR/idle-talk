"""TTS エンジン (AivisSpeech / chibi_server) の遅延と資源を、idle-talk と同じ経路 (TtsClient + voice_fx) で測る。

python tools/tts_bench.py --url http://127.0.0.1:10101 --pid <エンジンの PID> [--speaker N] [--reps 3] [--wav-dir DIR]

文は 1 文ずつ合成する (idle-talk と同じ)。声パラメータと [voice_fx] は --config から読む。
資源はエンジンのプロセス (子プロセスを含む) の RSS と CPU 時間 (合成の前後の差) を psutil で取る。
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
import wave
import io
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from idle_talk import voice_fx  # noqa: E402
from idle_talk.config import load_speaker, load_voice, load_voice_fx  # noqa: E402
from idle_talk.clients import TtsClient  # noqa: E402

SENTENCES = [
    "こんにちは。", "今日はいい天気ですね。", "そうなんだ、それはちょっと意外だったなあ。",
    "最近は寒くなってきたから、温かいものが食べたくなるよね。", "えっ、本当に？",
    "ニュースによると、来週は雪が降るかもしれないんだって。", "なるほどね。",
    "AIの話題だと、新しいモデルがまた出たみたいだよ。", "ちょっと調べてみるね。", "もう少し待ってね。",
]


def tree(pid: int) -> list[psutil.Process]:
    p = psutil.Process(pid)
    return [p, *p.children(recursive=True)]


def rss_mb(pid: int) -> float:
    return sum(q.memory_info().rss for q in tree(pid)) / 2**20


def cpu_s(pid: int) -> float:
    return sum(sum(q.cpu_times()[:2]) for q in tree(pid))


def seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as w:
        return w.getnframes() / w.getframerate()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:10101")
    ap.add_argument("--pid", type=int, required=True)
    ap.add_argument("--config", default="idle_talk.toml")
    ap.add_argument("--speaker", type=int, default=None)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--wav-dir", type=Path, default=None)
    a = ap.parse_args()
    speaker = a.speaker if a.speaker is not None else load_speaker(a.config)
    tts = TtsClient(a.url, speaker, voice=load_voice(a.config))
    fx = load_voice_fx(a.config)
    idle_rss = rss_mb(a.pid)
    t = time.perf_counter()
    tts.warmup()  # AivisSpeech の初回は 10 秒以上かかる (idle-talk も起動時に済ませる)
    print(f"warmup {time.perf_counter() - t:.1f}s")
    tts.synthesize("準備。")
    lat, fx_ms, rtf, peak = [], [], [], idle_rss
    audio = 0.0
    c0, t0 = cpu_s(a.pid), time.perf_counter()
    for r in range(a.reps):
        for i, s in enumerate(SENTENCES):
            t = time.perf_counter()
            wav = tts.synthesize(s)
            e = time.perf_counter() - t
            t = time.perf_counter()
            out = voice_fx.apply(wav, fx)
            fx_ms.append((time.perf_counter() - t) * 1000)
            d = seconds(wav)
            audio += d
            lat.append(e * 1000)
            rtf.append(e / d)
            peak = max(peak, rss_mb(a.pid))
            if a.wav_dir and r == 0:
                a.wav_dir.mkdir(parents=True, exist_ok=True)
                (a.wav_dir / f"{i:02d}.wav").write_bytes(out)
    wall, cpu = time.perf_counter() - t0, cpu_s(a.pid) - c0
    lat.sort()
    print(f"url={a.url} speaker={speaker} n={len(lat)} fx={'on' if voice_fx.is_active(fx) else 'off'}")
    print(f"latency p50={statistics.median(lat):.0f}ms p95={lat[int(len(lat) * 0.95) - 1]:.0f}ms "
          f"max={lat[-1]:.0f}ms rtf_med={statistics.median(rtf):.3f} fx_p50={statistics.median(fx_ms):.0f}ms")
    print(f"engine rss idle={idle_rss:.0f}MB peak={peak:.0f}MB cpu={cpu:.1f}s for {audio:.1f}s audio "
          f"(cpu/audio={cpu / audio:.3f}, avg cores busy={cpu / wall:.2f})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
