"""faster-whisper (本番と同じ設定) と ReazonSpeech (sherpa-onnx) の CER と遅延を比べる。

python tools/asr_bench.py [--wavs data/asr_bench] [--reazon-dir data/models/reazonspeech] [--threads 2]
入力は tools/asr_record.py が作る <wavs>/<id>.wav と <wavs>/refs.tsv。
- whisper: idle_talk.asr_worker の WhisperModel("small", cuda, float16) + transcribe_pcm (幻聴フィルタ込み)
- reazon : sherpa-onnx OfflineRecognizer (transducer, greedy)。<reazon-dir> の encoder/decoder/joiner*.onnx と tokens.txt
- kanaria: Kanaria v1.0 (Parakeet-Inc/kanaria、RNN-T 262M、encoder.q8.onnx) を reazon と同じ sherpa-onnx で。<kanaria-dir>。
  --kanaria-provider cuda なら sherpa-onnx の CUDA 版 (k2-fsa の +cuda の wheel) で GPU に載せる。<kanaria-dir> に encoder*.onnx が
  1 つ (FP32 の encoder.onnx か q8) だけのフォルダを渡すと、どちらを使うか選べる
- haas   : 本番の asr_worker と同じ Haas-ja-v1.0 (onnxruntime、GPU は --gpu)
- haas15 / haas15-intended : Haas-ja-v1.5 の公式 ONNX 版 (third-intelligence/Haas-ja-v1.5-ONNX の fp16 か int8)。
  本番の asr_worker.load_haas15_model (同梱の idle_talk.haas_asr) で。--haas15-dir にモデルのフォルダ、GPU は --gpu (-1 で CPU)。
  haas15 は既定の verbatim (言い淀みも書く)、haas15-intended は言い淀み・言い直しを除いた書き方
numpy のスレッド数は本番の asr_worker と同じく --threads に絞る (OMP_NUM_THREADS 等が既にあればそれを使う)。
- cohere / cohere-nano : Cohere Transcribe 2 (2B / 450M、transformers>=5.27 + torch、GPU は --gpu、bf16)。
  本番の ChunkedModel に包み、reazon と同じ物音除外・幻聴除外を通す
CER は NFKC + 句読点・空白除去 + 漢数字→算用数字の後の文字単位編集距離 / 正解文字数 (全体)。正解が空の録音は「出力文字数」を幻聴として数える。
遅延は 1 クリップの認識呼び出しの壁時計 (最初の 1 回はウォームアップとして別計測)。結果は <wavs>/results.csv にも書く。
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import statistics
import sys
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path


def _threads_arg(argv: list[str]) -> str:
    for i, a in enumerate(argv):
        if a.startswith("--threads="):
            return a.split("=", 1)[1]
        if a == "--threads" and i + 1 < len(argv):
            return argv[i + 1]
    return "2"


for _k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):  # numpy を読む前に (asr_worker.limit_blas_threads と同じ)
    os.environ.setdefault(_k, _threads_arg(sys.argv[1:]))

import numpy as np  # noqa: E402
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

RATE = 16000
_DROP = set("、。，．,.!?！？「」『』（）()…・〜~ー-　 ")


_KDIGIT = dict(zip("〇一二三四五六七八九", "0123456789"))
_KUNIT = {"十": 10, "百": 100, "千": 1000}


def _kanji_num(run: str) -> str:
    """「十八」→「18」。万・億は単位のまま残す (Whisper の「100億」と ReazonSpeech の「百億」がそろう)。"""
    if all(c in _KDIGIT for c in run):
        return "".join(_KDIGIT[c] for c in run)
    total, cur = 0, 0
    for c in run:
        if c in _KDIGIT:
            cur = int(_KDIGIT[c])
        else:
            total += (cur or 1) * _KUNIT[c]
            cur = 0
    return str(total + cur)


def normalize(text: str) -> str:
    """NFKC・句読点と空白の除去・漢数字を算用数字に (ReazonSpeech は数字を漢数字で出す)。"""
    t = unicodedata.normalize("NFKC", text)
    t = re.sub(f"[{''.join(_KDIGIT)}{''.join(_KUNIT)}]+", lambda m: _kanji_num(m.group()), t)
    return "".join(c for c in t if c not in _DROP and not c.isspace())


def edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def load_clips(wav_dir: Path) -> list[tuple[str, str, np.ndarray]]:
    clips = []
    for line in (wav_dir / "refs.tsv").read_text(encoding="utf-8").splitlines():
        sid, _, ref = line.partition("\t")
        pcm, rate = sf.read(wav_dir / f"{sid}.wav", dtype="int16")
        if rate != RATE:
            raise SystemExit(f"{sid}.wav: {rate}Hz (16000Hz のみ対応)")
        clips.append((sid, ref, pcm))
    return clips


def make_whisper() -> Callable[[np.ndarray], str]:
    from idle_talk.asr_worker import load_whisper_model, transcribe_pcm

    model = load_whisper_model()
    return lambda pcm: "".join(s["text"] for s in transcribe_pcm(pcm.tobytes(), 0, model))


def make_reazon(model_dir: Path, threads: int) -> Callable[[np.ndarray], str]:
    """本番の asr_worker と同じ読み込み・物音除外・幻聴除外で認識する。"""
    from idle_talk.asr_worker import load_reazon_model, transcribe_pcm
    from idle_talk.config import Asr

    model = load_reazon_model(Asr("reazon", str(model_dir), threads))
    return lambda pcm: "".join(s["text"] for s in transcribe_pcm(pcm.tobytes(), 0, model))


def make_kanaria(model_dir: Path, threads: int, provider: str) -> Callable[[np.ndarray], str]:
    """make_reazon と同じ読み込み・物音除外・幻聴除外で、sherpa-onnx の provider (cpu / cuda) を選ぶ。"""
    if provider == "cpu":
        return make_reazon(model_dir, threads)
    import sherpa_onnx

    from idle_talk.asr_worker import ReazonModel, _pick_onnx, transcribe_pcm

    files = {k: _pick_onnx(model_dir, k) for k in ("encoder", "decoder", "joiner")}
    print(f"kanaria: {Path(files['encoder']).name} provider={provider}", file=sys.stderr)
    model = ReazonModel(sherpa_onnx.OfflineRecognizer.from_transducer(
        **files, tokens=str(model_dir / "tokens.txt"), num_threads=threads, sample_rate=ReazonModel.RATE,
        feature_dim=80, decoding_method="greedy_search", provider=provider))
    return lambda pcm: "".join(s["text"] for s in transcribe_pcm(pcm.tobytes(), 0, model))


def make_haas(haas_dir: Path, gpu: int, threads: int) -> Callable[[np.ndarray], str]:
    from idle_talk.asr_worker import load_haas_model, transcribe_pcm
    from idle_talk.config import Asr

    model = load_haas_model(Asr(engine="haas", haas_dir=str(haas_dir), gpu=gpu, threads=threads))
    return lambda pcm: "".join(s["text"] for s in transcribe_pcm(pcm.tobytes(), 0, model))


def make_haas15(model_dir: Path, gpu: int, threads: int, mode: str) -> Callable[[np.ndarray], str]:
    from idle_talk.asr_worker import load_haas15_model, transcribe_pcm
    from idle_talk.config import Asr

    model = load_haas15_model(Asr(engine="haas15", haas15_dir=str(model_dir), gpu=gpu, threads=threads), mode)
    return lambda pcm: "".join(s["text"] for s in transcribe_pcm(pcm.tobytes(), 0, model))


def make_haas15_fallback(model_dir: Path, kanaria_dir: Path, silero: Path, gpu: int, threads: int) -> Callable[[np.ndarray], str]:
    """[asr].fallback = "kanaria" の特殊モード (本番の load_fallback と同じ包み方)。"""
    from idle_talk.asr_worker import load_fallback, load_haas15_model, transcribe_pcm
    from idle_talk.config import Asr
    from idle_talk.silero_vad import load_session

    asr = Asr(engine="haas15", haas15_dir=str(model_dir), kanaria_dir=str(kanaria_dir), gpu=gpu, threads=threads,
              fallback="kanaria")
    model = load_fallback(asr, load_haas15_model(asr), load_vad=lambda: load_session(silero))
    return lambda pcm: "".join(s["text"] for s in transcribe_pcm(pcm.tobytes(), 0, model))


COHERE_MODELS = {"cohere": "CohereLabs/cohere-transcribe-2.0", "cohere-nano": "CohereLabs/cohere-transcribe-2.0-nano"}


def make_cohere(model_id: str, gpu: int) -> Callable[[np.ndarray], str]:
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    from idle_talk.asr_worker import HaasModel, transcribe_pcm

    device = f"cuda:{gpu}" if gpu >= 0 else "cpu"
    dtype = torch.bfloat16 if gpu >= 0 else torch.float32
    processor = AutoProcessor.from_pretrained(model_id)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(model_id, dtype=dtype).to(device).eval()

    def recognize(a: np.ndarray) -> str:
        inputs = processor.apply_transcription_request(a, language="ja").to(model.device, dtype=model.dtype)
        with torch.inference_mode():
            out = model.generate(**inputs)
        text = processor.decode(out, skip_special_tokens=True, audio_chunk_index=inputs["audio_chunk_index"])[0]
        if gpu >= 0:
            torch.cuda.synchronize()
        return text

    wrapped = HaasModel(recognize)
    return lambda pcm: "".join(s["text"] for s in transcribe_pcm(pcm.tobytes(), 0, wrapped))


def bench(name: str, load: Callable[[], Callable[[np.ndarray], str]], clips) -> list[dict]:
    t0 = time.perf_counter()
    run = load()
    load_s = time.perf_counter() - t0
    t0 = time.perf_counter()
    run(clips[0][2])
    print(f"\n== {name}: 読み込み {load_s:.1f}s / ウォームアップ {time.perf_counter() - t0:.2f}s")
    rows = []
    for sid, ref, pcm in clips:
        t0 = time.perf_counter()
        hyp = run(pcm)
        ms = (time.perf_counter() - t0) * 1000
        r, h = normalize(ref), normalize(hyp)
        rows.append({"engine": name, "id": sid, "dur_ms": round(len(pcm) / RATE * 1000), "lat_ms": round(ms),
                     "ref": ref, "hyp": hyp, "edits": edit_distance(r, h) if r else 0,
                     "ref_chars": len(r), "noise_chars": 0 if r else len(h)})
        mark = "" if r == h else "  ✗"
        print(f"{sid} {ms:6.0f}ms  {hyp}{mark}")
    return rows


def summary(name: str, rows: list[dict]) -> str:
    speech = [r for r in rows if r["ref_chars"]]
    cer = sum(r["edits"] for r in speech) / max(1, sum(r["ref_chars"] for r in speech))
    lats = sorted(r["lat_ms"] for r in rows)
    p95 = lats[min(len(lats) - 1, round(0.95 * (len(lats) - 1)))]
    rtf = sum(r["lat_ms"] for r in rows) / max(1, sum(r["dur_ms"] for r in rows))
    noise = sum(r["noise_chars"] for r in rows)
    exact = sum(1 for r in speech if r["edits"] == 0)
    return (f"{name:11} CER {cer * 100:5.1f}%  完全一致 {exact}/{len(speech)}  物音での出力 {noise} 字  "
            f"遅延 p50 {statistics.median(lats):.0f}ms p95 {p95}ms  RTF {rtf:.3f}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="asr_bench")
    p.add_argument("--wavs", type=Path, default=ROOT / "data/asr_bench")
    p.add_argument("--reazon-dir", type=Path, default=ROOT / "data/models/reazonspeech")
    p.add_argument("--threads", type=int, default=2, help="sherpa-onnx の CPU スレッド数 (話者識別と同じ 2 が既定)")
    p.add_argument("--engines", default="whisper,reazon", help="whisper,reazon,kanaria,haas,haas15,haas15-intended,haas15-fallback,cohere,cohere-nano から")
    p.add_argument("--kanaria-dir", type=Path, default=ROOT / "data/models/kanaria")
    p.add_argument("--kanaria-provider", default="cpu", help="kanaria の実行先 (cpu / cuda。cuda は sherpa-onnx の CUDA 版が要る)")
    p.add_argument("--haas-dir", type=Path, default=ROOT / "data/models/haas-ja")
    p.add_argument("--haas15-dir", type=Path, default=ROOT / "data/models/haas-ja-v1.5-fp16")
    p.add_argument("--silero", type=Path, default=ROOT / "data/models/silero_vad_v6.onnx", help="haas15-fallback の声の割合を測る Silero VAD")
    p.add_argument("--gpu", type=int, default=0, help="haas / haas15 / cohere の GPU 番号 (-1 で CPU)")
    p.add_argument("--out", type=Path, help="結果の CSV (既定 <wavs>/results.csv)")
    args = p.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # Windows の cp932 では ✗ 等が書けず落ちる
    if any(e in COHERE_MODELS for e in args.engines.split(",")):
        import torch  # noqa: F401  onnxruntime-gpu (haas) が先に別版の cuDNN を読むと torch の読み込みが WinError 127 で落ちる
    clips = load_clips(args.wavs)
    loaders = {"whisper": make_whisper, "reazon": lambda: make_reazon(args.reazon_dir, args.threads),
               "kanaria": lambda: make_kanaria(args.kanaria_dir, args.threads, args.kanaria_provider),
               "haas": lambda: make_haas(args.haas_dir, args.gpu, args.threads)}
    for k, mode in (("haas15", "verbatim"), ("haas15-intended", "intended")):
        loaders[k] = lambda mode=mode: make_haas15(args.haas15_dir, args.gpu, args.threads, mode)
    loaders["haas15-fallback"] = lambda: make_haas15_fallback(args.haas15_dir, args.kanaria_dir, args.silero, args.gpu, args.threads)
    loaders.update({k: (lambda m=m: make_cohere(m, args.gpu)) for k, m in COHERE_MODELS.items()})
    results = {e: bench(e, loaders[e], clips) for e in args.engines.split(",")}
    with open(args.out or args.wavs / "results.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(next(iter(results.values()))[0]))
        w.writeheader()
        for rows in results.values():
            w.writerows(rows)
    print(f"\n== 集計 ({len(clips)} クリップ)")
    for e, rows in results.items():
        print(summary(e, rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
