"""終話判定を、固定無音 (今の T_silence) と Smart Turn v3 (pipecat-ai/smart-turn、BSD-2) で比べる (設計書 §9 の終話判定、G4)。

python tools/turn_bench.py [--wavs data/turn_bench_aivis] [--model data/models/smart-turn-v3.2-cpu.onnx] [--threads 1]
入力は <wavs>/refs.tsv と <wavs>/<id>.wav (16kHz mono)。1 ファイル = 1 ターン (利用者の 1 回の発話) とみなし、
Silero VAD (data/models/silero_vad_v6.onnx) で声の切れ目を探して、
- ファイルの途中の間 → 未完 (ここで終話にしたら早切り。G4 の数え方)
- 最後の声の終わり → 終話 (ここで待つ時間が応答遅延 G1 に足される)
とラベルを付ける。入力は tools/turn_synth.py (AivisSpeech) か tools/asr_record.py --sentences tools/turn_bench_sentences.txt
(自分の声) で作る。テレビの 80 クリップ (data/asr_bench_tv) も渡せるが、字幕の区切りが文の終わりとは限らずラベルは粗い。

比べる方式 (ターン単位で数える):
- fixed S      : 無音が S ms 続いたら終話。途中の間が S 以上なら早切り。終話の待ちは S
- smart S1/th/S2: 無音が S1 ms 続いたら、そこまでの音 (最大 8 秒) を Smart Turn にかけ、確率が th 以上なら終話。
                 未満なら無音が S2 ms 続くまで待つ。途中の間で「S1 以上かつ確率 th 以上」か「S2 以上」なら早切り。
                 終話の待ちは確率が th 以上なら S1 (+ 推論時間)、未満なら S2
Smart Turn の前処理は公式の inference.py と同じ (末尾 8 秒、足りなければ頭に 0、Whisper の 80 次元 log-mel) を
numpy で書いた (transformers を足さないため。WhisperFeatureExtractor(chunk_length=8) との差は最大 2.4e-6、2026-12-14 確認)。
点ごとの確率は <wavs>/turn_results.csv に書く。
"""
from __future__ import annotations

import argparse
import csv
import statistics
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from asr_bench import RATE, ROOT, load_clips  # noqa: E402

sys.path.insert(0, str(ROOT / "src"))
from idle_talk.silero_vad import CHUNK, SPEECH_OFF, SPEECH_ON, SileroVad, load_session  # noqa: E402

CHUNK_MS = CHUNK * 1000 // RATE  # 32
MAX_S = 8  # Smart Turn の入力の長さ
N_FFT, HOP, N_MELS = 400, 160, 80
MIN_PAUSE_MS = 96  # これより短い切れ目は数えない (VAD の揺れ)
FIXED_MS = (200, 300, 400, 600, 800)
SMART_S1_MS = (200, 300)
SMART_TH = (0.3, 0.5, 0.7)
SMART_S2_MS = (800, 1500)


# ---- Whisper の log-mel (transformers.WhisperFeatureExtractor(chunk_length=8) と同じ計算) ----

def _hz_to_mel(f):
    f = np.asarray(f, dtype=np.float64)
    lin = f / (200.0 / 3)
    logstep = np.log(6.4) / 27.0
    return np.where(f >= 1000.0, 15.0 + np.log(np.maximum(f, 1e-10) / 1000.0) / logstep, lin)


def _mel_to_hz(m):
    m = np.asarray(m, dtype=np.float64)
    logstep = np.log(6.4) / 27.0
    return np.where(m >= 15.0, 1000.0 * np.exp(logstep * (m - 15.0)), m * (200.0 / 3))


def mel_filters() -> np.ndarray:
    """slaney の mel 尺度・slaney 正規化の三角フィルタ (80, 201)。"""
    fft_freqs = np.linspace(0, RATE / 2, N_FFT // 2 + 1)
    hz = _mel_to_hz(np.linspace(_hz_to_mel(0.0), _hz_to_mel(RATE / 2), N_MELS + 2))
    fdiff = np.diff(hz)
    ramps = hz[:, None] - fft_freqs[None, :]
    lower = -ramps[:-2] / fdiff[:-1, None]
    upper = ramps[2:] / fdiff[1:, None]
    w = np.maximum(0, np.minimum(lower, upper))
    return w * (2.0 / (hz[2:] - hz[:-2]))[:, None]


_FILTERS = mel_filters().astype(np.float32)
_WINDOW = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(N_FFT) / N_FFT)  # 周期的な Hann
# 窓をかけた DFT を cos / sin の行列の積で (np.fft.rfft の長さ 400 は 2 のべきでなく遅かった。64ms → 数 ms)
_K = np.outer(np.arange(N_FFT), np.arange(N_FFT // 2 + 1)) * (2 * np.pi / N_FFT)
_DFT = np.concatenate([np.cos(_K), -np.sin(_K)], axis=1) * _WINDOW[:, None]
_DFT = _DFT.astype(np.float32)


def features(pcm: np.ndarray) -> np.ndarray:
    """int16 の音 → (1, 80, 800) の float32。末尾 MAX_S 秒を使い、足りなければ頭に 0 を足す。"""
    x = pcm.astype(np.float32) / 32768
    n = MAX_S * RATE
    x = x[-n:] if len(x) >= n else np.pad(x, (n - len(x), 0))
    x = (x - x.mean()) / np.sqrt(x.var() + 1e-7)
    xp = np.pad(x.astype(np.float32), N_FFT // 2, mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(xp, N_FFT)[::HOP]
    spec = frames @ _DFT
    half = N_FFT // 2 + 1
    power = spec[:, :half] ** 2 + spec[:, half:] ** 2
    mel = _FILTERS @ power.T
    log = np.log10(np.maximum(mel, 1e-10))[:, :-1]
    log = np.maximum(log, log.max() - 8.0)
    return ((log + 4.0) / 4.0).astype(np.float32)[None]


class SmartTurn:
    def __init__(self, path: Path, threads: int) -> None:
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads, opts.inter_op_num_threads = threads, 1
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        opts.log_severity_level = 4
        self.sess = ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])
        self.times: list[float] = []

    def __call__(self, pcm: np.ndarray) -> float:
        t = time.perf_counter()
        prob = float(np.asarray(self.sess.run(None, {"input_features": features(pcm)})[0]).reshape(-1)[0])
        self.times.append((time.perf_counter() - t) * 1000)
        return prob


# ---- 声の切れ目 ----

def voiced_chunks(pcm: np.ndarray, vad: SileroVad) -> np.ndarray:
    """32ms ごとの声 (True) / 間 (False)。SPEECH_ON 以上で声、SPEECH_OFF 未満で間、その間は前の状態を続ける。"""
    vad.reset()
    x = pcm.astype(np.float32) / 32768
    out, state = [], False
    for i in range(len(x) // CHUNK):
        prob = vad._run(x[i * CHUNK:(i + 1) * CHUNK])
        if prob >= SPEECH_ON:
            state = True
        elif prob < SPEECH_OFF:
            state = False
        out.append(state)
    return np.array(out, dtype=bool)


def find_points(voiced: np.ndarray) -> tuple[list[tuple[int, int]], int | None]:
    """途中の間 [(始まりのサンプル位置, 長さ ms)] と、最後の声の終わりのサンプル位置。声が無ければ ([], None)。"""
    idx = np.flatnonzero(voiced)
    if not len(idx):
        return [], None
    pauses, run_start = [], None
    for i in range(idx[0], idx[-1] + 1):
        if not voiced[i] and run_start is None:
            run_start = i
        elif voiced[i] and run_start is not None:
            if (i - run_start) * CHUNK_MS >= MIN_PAUSE_MS:
                pauses.append((run_start * CHUNK, (i - run_start) * CHUNK_MS))
            run_start = None
    return pauses, (idx[-1] + 1) * CHUNK


def upto(pcm: np.ndarray, pos: int, silence_ms: int) -> np.ndarray:
    """pos から silence_ms ぶんの音 (足りなければ 0) までを返す。VAD が無音を待ってから呼ぶ形。"""
    end = pos + RATE * silence_ms // 1000
    seg = pcm[:end]
    return np.pad(seg, (0, end - len(seg))) if len(seg) < end else seg


# ---- 集計 ----

def auc(pos: list[float], neg: list[float]) -> float:
    """終話の確率が途中の間の確率より高い組の割合 (同点は 0.5)。0.5 なら見分けられていない。"""
    if not pos or not neg:
        return float("nan")
    return sum((x > y) + 0.5 * (x == y) for x in pos for y in neg) / (len(pos) * len(neg))


def evaluate(turns: list[dict]) -> list[tuple[str, int, float, float, float]]:
    """[(方式, 早切りのターン数, 終話の待ち 平均 ms, p50, p95)]。"""
    rows = []
    for s in FIXED_MS:
        cuts = sum(any(ms >= s for ms, _ in t["pauses"]) for t in turns)
        rows.append((f"fixed {s}", cuts, float(s), float(s), float(s)))
    infer = statistics.median(t["infer_ms"] for t in turns)
    for s1 in SMART_S1_MS:
        for th in SMART_TH:
            for s2 in SMART_S2_MS:
                cuts = sum(any((ms >= s1 and p[s1] >= th) or ms >= s2 for ms, p in t["pauses"]) for t in turns)
                waits = [s1 + infer if t["end"][s1] >= th else float(s2) for t in turns]
                q = statistics.quantiles(waits, n=20) if len(waits) > 1 else waits * 19
                rows.append((f"smart {s1}/{th}/{s2}", cuts, statistics.mean(waits), statistics.median(waits), q[18]))
    return rows


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--wavs", type=Path, default=ROOT / "data/turn_bench_aivis")
    p.add_argument("--model", type=Path, default=ROOT / "data/models/smart-turn-v3.2-cpu.onnx")
    p.add_argument("--vad", type=Path, default=ROOT / "data/models/silero_vad_v6.onnx")
    p.add_argument("--threads", type=int, default=1)
    a = p.parse_args()

    vad = SileroVad(load_session(a.vad))
    model = SmartTurn(a.model, a.threads)
    model(np.zeros(RATE, dtype=np.int16))  # ウォームアップ
    model.times.clear()

    turns, rows = [], []
    for sid, _ref, pcm in load_clips(a.wavs):
        pauses, end = find_points(voiced_chunks(pcm, vad))
        if end is None:
            print(f"{sid}: 声なし (除外)")
            continue
        t0 = len(model.times)
        t = {"id": sid, "pauses": [], "end": {s1: model(upto(pcm, end, s1)) for s1 in SMART_S1_MS}}
        for pos, ms in pauses:
            probs = {s1: model(upto(pcm, pos, s1)) if ms >= s1 else 0.0 for s1 in SMART_S1_MS}
            t["pauses"].append((ms, probs))
            rows.append((sid, "pause", pos * 1000 // RATE, ms, *(probs[s] for s in SMART_S1_MS)))
        rows.append((sid, "end", end * 1000 // RATE, 0, *(t["end"][s] for s in SMART_S1_MS)))
        t["infer_ms"] = statistics.median(model.times[t0:])
        turns.append(t)

    with (a.wavs / "turn_results.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "kind", "at_ms", "pause_ms", *(f"prob_{s}" for s in SMART_S1_MS)])
        w.writerows([r[:4] + tuple(f"{x:.3f}" for x in r[4:]) for r in rows])

    n = len(turns)
    pause_ms = [ms for t in turns for ms, _ in t["pauses"]]
    print(f"\nターン {n} / 途中の間 {len(pause_ms)} (中央値 {statistics.median(pause_ms) if pause_ms else 0:.0f}ms、"
          f"最大 {max(pause_ms, default=0)}ms)")
    print(f"推論 1 回 (特徴量込み、CPU {a.threads} スレッド): p50 {statistics.median(model.times):.1f}ms "
          f"/ p95 {statistics.quantiles(model.times, n=20)[18]:.1f}ms ({len(model.times)} 回)")
    for s1 in SMART_S1_MS:
        ends = [t["end"][s1] for t in turns]
        mids = [p[s1] for t in turns for ms, p in t["pauses"] if ms >= s1]
        print(f"無音 {s1}ms 時点の確率: 終話 中央値 {statistics.median(ends):.2f} (0.5 以上 {sum(x >= 0.5 for x in ends)}/{n})"
              f" / 途中の間 中央値 {statistics.median(mids) if mids else 0:.2f} (0.5 以上 {sum(x >= 0.5 for x in mids)}/{len(mids)})"
              f" / AUC {auc(ends, mids):.3f}")
    print(f"\n{'方式':<22}{'早切り':>10}{'待ち平均':>10}{'p50':>8}{'p95':>8}")
    for name, cuts, mean, p50, p95 in evaluate(turns):
        print(f"{name:<22}{cuts:>5}/{n:<4}{mean:>9.0f}{p50:>8.0f}{p95:>8.0f}")


if __name__ == "__main__":
    main()
