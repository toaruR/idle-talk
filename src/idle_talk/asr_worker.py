"""ASR ワーカー (設計書 12.1)。req 検証・ハルシネーション除外・HTTP ハンドラ・認識エンジン呼び出し。

エンジンは [asr].engine で選ぶ。reazon (既定) は ReazonSpeech を、kanaria は Kanaria v1.0 を sherpa-onnx で CPU 実行し、
haas は Haas-ja-v1.0 を onnxruntime で GPU ([asr].gpu) 実行する (idle_talk.haas_onnx)。
haas15 は Haas-ja-v1.5 の公式 ONNX 版を、同梱した Haas-ASR の推論コード (idle_talk.haas_asr) で GPU 実行する。
haas15-cpu は同じ Haas-ja-v1.5 の sherpa-onnx int8 版 (非公式の変換) を CPU で実行する。
cohere は Cohere Transcribe 2 を transformers で GPU ([asr].gpu) 実行する (torch が要るので [asr].python で venv を指せる)。
どちらも faster-whisper と同じ形のセグメント (text / no_speech_prob / compression_ratio) を返す。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import zlib
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from multiprocessing import shared_memory
from pathlib import Path
from types import SimpleNamespace

from jsonschema import Draft7Validator

from .config import FALLBACK_ENGINES, SETTINGS_FILE, Asr, Config, load_asr, load_ports
from .errors import ERR_ASR_FAILED
from .portlock import acquire_or_exit

ASR_REQ_SCHEMA = {"type":"object","required":["utterance_id","pcm_ref","lang"],"additionalProperties":False,"properties":{"utterance_id":{"type":"integer","minimum":0,"maximum":4294967295},"pcm_ref":{"type":"string","minLength":1},"lang":{"const":"ja"}}}
ASR_RES_SCHEMA = {"type":"object","required":["utterance_id","text","no_speech_prob","compression_ratio"],"additionalProperties":False,"properties":{"utterance_id":{"type":"integer","minimum":0},"text":{"type":"string"},"no_speech_prob":{"type":"number","minimum":0,"maximum":1},"compression_ratio":{"type":"number","minimum":0}}}

_REQ = Draft7Validator(ASR_REQ_SCHEMA)


def is_hallucination(no_speech_prob: float, compression_ratio: float, cfg: Config | None = None) -> bool:
    """no_speech_prob > 0.6 または compression_ratio > 2.4 で破棄 (境界値は採用)。"""
    h = (cfg or Config()).ASR_HALLU
    return no_speech_prob > h.no_speech_prob or compression_ratio > h.compression_ratio


def err_body(message: str) -> dict:
    return {"error": {"code": ERR_ASR_FAILED, "message": message[:200]}}


def handle_request(raw: bytes, transcribe: Callable[[int, str], dict]) -> tuple[int, dict]:
    """(HTTP status, body)。不正 req は 400 + {"error":{"code","message"}}。"""
    try:
        req = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return 400, err_body("invalid json")
    errs = sorted(_REQ.iter_errors(req), key=lambda e: list(e.path))
    if errs:
        return 400, err_body(errs[0].message)
    try:
        return 200, transcribe(req["utterance_id"], req["pcm_ref"])
    except (OSError, ValueError, KeyError, RuntimeError, TypeError) as e:  # ASR モデル/共有メモリ (FileNotFoundError は OSError) 由来。500 を返して worker を落とさない
        return 500, err_body(str(e))


def make_server(transcribe: Callable[[int, str], dict], host: str = "127.0.0.1", port: int = 0) -> HTTPServer:
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            status, body = handle_request(self.rfile.read(n), transcribe)
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    return HTTPServer((host, port), H)


def load_whisper_model():
    """faster-whisper モデルを読み込む (未導入なら ImportError)。"""
    from faster_whisper import WhisperModel

    return WhisperModel("small", device="cuda", compute_type="float16")


REAZON_MAX_S = 25  # ReazonSpeech は約 30 秒までの音声しか扱えないので、長い区間はこの秒数で切る
# ReazonSpeech は物音 (無音・打鍵・机を叩く・咳・ハム) を必ず 1 音の声 (「え」「あ」「何」「あっ」) に聞き違える。
# no_speech_prob が無く幻聴除外で捨てられないので、1 音 (+促音・長音・小書き・句読点) だけの結果は語なしとする。
# 「うん」「へえ」など 2 音以上の相槌は残る。
_REAZON_NOISE = re.compile(r"[あいうえおんアイウエオン何][っッーぁぃぅぇぉ]?[、。!?！？…]*")


def compression_ratio(text: str) -> float:
    """faster-whisper と同じ定義 (UTF-8 の長さ / zlib 圧縮後の長さ)。同じ語の繰り返しで大きくなる。"""
    b = text.encode("utf-8")
    return len(b) / len(zlib.compress(b)) if b else 0.0


class ChunkedModel:
    """1 発話ずつ文字列にする認識器 (recognize) を faster-whisper の transcribe と同じ形で呼べるようにする。

    no_speech_prob は出ないので 0 とし、語が出ない・物音の聞き違い (_REAZON_NOISE) ならセグメントを返さない (呼出側で語なしとして破棄)。
    約 30 秒までしか扱えないモデルのため、長い区間は REAZON_MAX_S 秒ごとに切る。"""

    RATE = 16000

    def recognize(self, audio) -> str:
        raise NotImplementedError

    def transcribe(self, audio, language="ja"):
        segs = []
        step = REAZON_MAX_S * self.RATE
        for i in range(0, max(len(audio), 1), step):
            text = self.recognize(audio[i:i + step]).strip()
            if text and not _REAZON_NOISE.fullmatch(text):
                segs.append(SimpleNamespace(text=text, no_speech_prob=0.0, compression_ratio=compression_ratio(text)))
        return iter(segs), None


class ReazonModel(ChunkedModel):
    """ReazonSpeech (sherpa-onnx の transducer)。"""

    def __init__(self, recognizer):
        self.rec = recognizer

    def recognize(self, audio) -> str:
        s = self.rec.create_stream()
        s.accept_waveform(self.RATE, audio)
        self.rec.decode_stream(s)
        return s.result.text


class HaasModel(ChunkedModel):
    """Haas-ja-v1.0 (idle_talk.haas_onnx.HaasRecognizer、または 16kHz の音声を受け取って文字列を返す関数)。"""

    def __init__(self, recognizer):
        self.rec = recognizer

    def recognize(self, audio) -> str:
        return self.rec(audio) if len(audio) else ""


def _pick_onnx(d: Path, stem: str) -> str:
    """<stem>*.onnx を探す。int8 量子化版があればそちらを使う。"""
    found = sorted(d.glob(f"{stem}*.onnx"))
    if not found:
        raise FileNotFoundError(f"{d} に {stem}*.onnx がありません")
    int8 = [f for f in found if "int8" in f.name]
    return str((int8 or found)[0])


def load_reazon_model(asr: Asr) -> ReazonModel:
    """ReazonSpeech を読み込む (sherpa-onnx 未導入なら ImportError、モデルが無ければ FileNotFoundError)。"""
    import sherpa_onnx

    d = Path(asr.model_dir)
    files = {k: _pick_onnx(d, k) for k in ("encoder", "decoder", "joiner")}
    return ReazonModel(sherpa_onnx.OfflineRecognizer.from_transducer(
        **files, tokens=str(d / "tokens.txt"), num_threads=asr.threads, sample_rate=ReazonModel.RATE,
        feature_dim=80, decoding_method="greedy_search"))


def load_haas_model(asr: Asr) -> HaasModel:
    """Haas-ja を読み込む (onnxruntime 未導入なら ImportError、モデルが無ければ FileNotFoundError)。

    読み込み後に 1 秒の無音を 1 回認識しておく (GPU の初期化を最初の発話に持ち越さない)。"""
    import numpy as np

    from .haas_onnx import HaasRecognizer

    rec = HaasRecognizer(asr.haas_dir, gpu=asr.gpu, threads=asr.threads)
    rec(np.zeros(HaasModel.RATE, np.float32))
    print(f"asr_worker: haas on {rec.device}", file=sys.stderr)
    return HaasModel(rec)


def load_cohere_model(asr: Asr) -> HaasModel:
    """Cohere Transcribe 2 ([asr].cohere_model) を読み込む (transformers>=5.27 と torch が要る)。

    GPU は bfloat16、CPU は float32。language="ja" で 1 発話ずつ認識する。読み込み後に 1 秒の無音を 1 回認識しておく。"""
    import numpy as np
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    device = f"cuda:{asr.gpu}" if asr.gpu >= 0 else "cpu"
    dtype = torch.bfloat16 if asr.gpu >= 0 else torch.float32
    if asr.gpu < 0:
        torch.set_num_threads(asr.threads)
    processor = AutoProcessor.from_pretrained(asr.cohere_model)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(asr.cohere_model, dtype=dtype).to(device).eval()

    def recognize(audio) -> str:
        inputs = processor.apply_transcription_request(np.asarray(audio, np.float32), language="ja")
        inputs = inputs.to(model.device, dtype=model.dtype)
        with torch.inference_mode():
            out = model.generate(**inputs)
        return processor.decode(out, skip_special_tokens=True, audio_chunk_index=inputs["audio_chunk_index"])[0]

    recognize(np.zeros(HaasModel.RATE, np.float32))
    print(f"asr_worker: cohere {asr.cohere_model} on {device}", file=sys.stderr)
    return HaasModel(recognize)


def load_kanaria_model(asr: Asr) -> ReazonModel:
    """Kanaria v1.0 ([asr].kanaria_dir) を ReazonSpeech と同じ sherpa-onnx の transducer で読み込む。

    予測ネットワークの初期文脈は sherpa-onnx の [blank, blank] (公式の推論コードは [-1, 0]) だが、TV 80 クリップの CER は同じだった
    (docs/research/2026-12-16-kanaria-ja.md)。"""
    return load_reazon_model(asr._replace(model_dir=asr.kanaria_dir))


def load_haas15_cpu_model(asr: Asr) -> ReazonModel:
    """Haas-ja-v1.5 の sherpa-onnx int8 版 ([asr].haas15_cpu_dir) を CPU で読み込む (VRAM は使わない)。

    NeMo の TDT で入力は 128 次元なので、model_type と feature_dim が ReazonSpeech・Kanaria と違う
    (docs/research/2026-12-31-haas15-sherpa-fast.md)。読み込み後に 1 秒の無音を 1 回認識しておく。"""
    import numpy as np
    import sherpa_onnx

    d = Path(asr.haas15_cpu_dir)
    files = {k: _pick_onnx(d, k) for k in ("encoder", "decoder", "joiner")}
    model = ReazonModel(sherpa_onnx.OfflineRecognizer.from_transducer(
        **files, tokens=str(d / "tokens.txt"), num_threads=asr.threads, sample_rate=ReazonModel.RATE,
        feature_dim=128, decoding_method="greedy_search", model_type="nemo_transducer"))
    model.recognize(np.zeros(ReazonModel.RATE, np.float32))
    return model


def load_haas15_model(asr: Asr, mode: str = "verbatim") -> HaasModel:
    """Haas-ja-v1.5 の公式 ONNX 版 ([asr].haas15_dir) を読み込む (onnxruntime 未導入なら ImportError、モデルが無ければ FileNotFoundError)。

    推論は Haas-ASR (b4c7a4f) の OnnxTranscriber (idle_talk.haas_asr、onnxruntime + numpy)。mode は verbatim (言い淀みも書く) か
    intended (言い淀み・言い直しを除く。tools/asr_bench.py の比較用)。
    GPU の選び方は haas と同じ (CUDA → DirectML → CPU)。fp16 のフォルダを GPU で使う想定で、int8 は CUDA だと CPU より遅い
    (docs/research/2026-12-18-haas-ja-v1.5.md)。読み込み後に 1 秒の無音を 1 回認識しておく。"""
    import numpy as np
    import onnxruntime as ort

    from .haas_onnx import _providers

    d = Path(asr.haas15_dir)
    if not (d / "config.json").is_file():
        raise FileNotFoundError(f"{d} に Haas-ja-v1.5 のモデル (config.json など) がありません")
    providers = _providers(asr.gpu, ort.get_available_providers())
    if providers[0][0] == "CUDAExecutionProvider" and hasattr(ort, "preload_dlls"):
        try:  # pip の onnxruntime-gpu[cuda,cudnn] で入れた CUDA / cuDNN を読む (呼ばないと Linux では黙って CPU で動いた)
            ort.preload_dlls()
        except Exception:  # noqa: BLE001 (読めなくても、システムの CUDA があれば動く)
            pass
    from .haas_asr.ondevice.onnx.run import OnnxTranscriber

    asr15 = OnnxTranscriber(d, provider="cpu", threads=asr.threads)
    asr15.providers = providers  # エンコーダは最初の認識で作られるので、ここで GPU (device_id) を指定する
    rec = HaasModel(lambda a: asr15.transcribe(np.ascontiguousarray(a, np.float32), mode=mode))
    rec.recognize(np.zeros(HaasModel.RATE, np.float32))
    used = asr15._get_encoder().get_providers()[0]
    print(f"asr_worker: haas15 on {used} ({d.name}, {mode})", file=sys.stderr)
    return rec


_LOADERS = {"reazon": load_reazon_model, "kanaria": load_kanaria_model, "haas": load_haas_model, "haas15": load_haas15_model,
            "haas15-cpu": load_haas15_cpu_model, "whisper": lambda asr: load_whisper_model(), "cohere": load_cohere_model}


FALLBACK_MIN_VOICED = 0.3  # 声らしさ (Silero) が SPEECH_ON 以上のチャンクがこの割合以上なら認識し直す
FALLBACK_MIN_S = 0.5  # これより短い区間は認識し直さない (sherpa-onnx は 0.3 秒未満で落ちる)
SILERO_PATH = "data/models/silero_vad_v6.onnx"  # main.SILERO_FILE と同じもの (cwd は ctl が idle-talk のフォルダにする)


def voiced_ratio(audio, session) -> float:
    """16kHz の音のうち、Silero VAD の声らしさが SPEECH_ON 以上の 32ms チャンクの割合 (silero_vad.SileroVad と同じ計算)。"""
    import numpy as np

    from .silero_vad import CHUNK, CONTEXT, SPEECH_ON

    n = len(audio) // CHUNK
    if n == 0:
        return 0.0
    h = np.zeros((1, 1, 128), np.float32)
    c = np.zeros((1, 1, 128), np.float32)
    ctx = np.zeros(CONTEXT, np.float32)
    hit = 0
    for i in range(n):
        chunk = np.asarray(audio[i * CHUNK:(i + 1) * CHUNK], np.float32)
        out, h, c = session.run(None, {"input": np.concatenate([ctx, chunk])[None, :], "h": h, "c": c})
        ctx = chunk[-CONTEXT:]
        hit += float(np.asarray(out).reshape(-1)[0]) >= SPEECH_ON
    return hit / n


class FallbackModel:
    """[asr].fallback の特殊モード。primary の結果が空 (語なし・物音・幻聴) で、声の多い区間だけ fallback で認識し直す。

    haas15 は別の声が同じくらいの大きさで重なると空を返した (会話 40 発話にテレビの音を 0〜+6dB で重ねて 3〜8 件、kanaria は 0 件。
    docs/research/2026-12-18-haas-ja-v1.5.md)。voiced が None (Silero が無い) なら声の割合を見ずに認識し直す。"""

    RATE = 16000

    def __init__(self, primary, fallback, voiced: Callable[[object], float] | None = None,
                 min_voiced: float = FALLBACK_MIN_VOICED, cfg: Config | None = None, name: str = "fallback"):
        self.primary, self.fallback, self.voiced, self.min_voiced = primary, fallback, voiced, min_voiced
        self.cfg, self.name = cfg, name
        self.count = 0  # 認識し直した回数
        self.recovered = 0  # そのうち語が出た回数

    def _kept(self, segs: list) -> bool:
        return any(not is_hallucination(s.no_speech_prob, s.compression_ratio, self.cfg) for s in segs)

    def transcribe(self, audio, language="ja"):
        segs = list(self.primary.transcribe(audio, language=language)[0])
        if self._kept(segs) or len(audio) < FALLBACK_MIN_S * self.RATE:
            return iter(segs), None
        t = time.perf_counter()
        ratio = None if self.voiced is None else self.voiced(audio)
        if ratio is not None and ratio < self.min_voiced:
            return iter(segs), None
        again = list(self.fallback.transcribe(audio, language=language)[0])
        self.count += 1
        self.recovered += self._kept(again)
        voiced = "-" if ratio is None else f"{ratio:.0%}"
        print(f"asr_worker: {self.name} {self.count} ({len(audio) / self.RATE:.1f}s, voiced {voiced}, "
              f"{(time.perf_counter() - t) * 1000:.0f}ms, {'text' if self._kept(again) else 'empty'}; "
              f"recovered {self.recovered}/{self.count})", file=sys.stderr, flush=True)
        return iter(again), None


def load_fallback(asr: Asr, primary, load: Callable[[Asr], object] | None = None,
                  load_vad: Callable[[], object] | None = None):
    """[asr].fallback があれば FallbackModel で包む。読み込めなければ warn して primary だけで動く (通常のモード)。"""
    if not asr.fallback:
        return primary
    if asr.engine not in FALLBACK_ENGINES:
        print(f"asr_worker: [asr].fallback は {'/'.join(FALLBACK_ENGINES)} だけで効く (engine {asr.engine})。使わない",
              file=sys.stderr)
        return primary
    try:
        fb = (load or _LOADERS[asr.fallback])(asr)
    except Exception as e:  # noqa: BLE001  特殊モードが使えなくても通常のモードで動き続ける
        print(f"asr_worker: fallback {asr.fallback} を読み込めない ({e})。{asr.engine} だけで動く", file=sys.stderr)
        return primary
    voiced = None
    try:
        from .silero_vad import load_session

        session = (load_vad or (lambda: load_session(SILERO_PATH)))()
        voiced = lambda a: voiced_ratio(a, session)  # noqa: E731
    except Exception as e:  # noqa: BLE001
        print(f"asr_worker: silero vad を読み込めない ({e})。空なら声の割合を見ずに認識し直す", file=sys.stderr)
    print(f"asr_worker: fallback {asr.fallback} ({asr.engine} が空で声の多い区間だけ)", file=sys.stderr)
    return FallbackModel(primary, fb, voiced, name=f"fallback {asr.fallback}")


def load_asr_model(asr: Asr):
    return load_fallback(asr, _LOADERS[asr.engine](asr))


_INSTALL_HINT = {"reazon": "sherpa_onnx is not installed ({e}); pip install sherpa-onnx",
                 "kanaria": "sherpa_onnx is not installed ({e}); pip install sherpa-onnx",
                 "haas": "onnxruntime is not installed ({e}); pip install onnxruntime-gpu (または onnxruntime-directml)",
                 "haas15": "onnxruntime is not installed ({e}); pip install onnxruntime-gpu (または onnxruntime-directml)",
                 "haas15-cpu": "sherpa_onnx is not installed ({e}); pip install sherpa-onnx",
                 "whisper": "faster_whisper is not installed ({e}); pip install faster-whisper",
                 "cohere": "torch / transformers is not installed ({e}); pip install torch \"transformers[audio]>=5.27\" "
                           "(または [asr].python に入れた venv の python を書く)"}
_MODEL_KEY = {"reazon": "model_dir", "kanaria": "kanaria_dir", "haas": "haas_dir", "haas15": "haas15_dir",
              "haas15-cpu": "haas15_cpu_dir", "whisper": "model_dir", "cohere": "cohere_model"}
BLAS_THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")


def limit_blas_threads(threads: int, environ=os.environ) -> None:
    """numpy (OpenBLAS / MKL) のスレッド数を [asr].threads にする。numpy を読む前に呼ぶ。既に環境変数があればそれを使う。

    haas・haas15 は予測ネットワークとメル変換を numpy で回す。絞らないと OpenBLAS が全コアのスレッドを立てて取り合い、
    遅延が 2〜5 倍になった (docs/research/2026-12-18-haas-ja-v1.5.md)。onnxruntime のスレッド数 (threads) とは別。"""
    for k in BLAS_THREAD_VARS:
        environ.setdefault(k, str(threads))


def make_transcribe(model, cfg: Config | None = None) -> Callable[[int, str], dict]:
    """make_server 用 transcribe(utterance_id, pcm_ref)。pcm_ref は共有メモリ名 (設計書 12.1)。

    ハルシネーション除外後に残った全セグメントを連結して 1 件の res にする。
    全セグメントが除外された場合は no_speech_prob=1.0 の空 res を返し、呼出側 AsrClient が破棄する。
    """
    def transcribe(utterance_id: int, pcm_ref: str) -> dict:
        shm = shared_memory.SharedMemory(name=pcm_ref)
        try:
            pcm = bytes(shm.buf)
        finally:
            shm.close()
        segs = transcribe_pcm(pcm, utterance_id, model, cfg)
        if not segs:
            return {"utterance_id": utterance_id, "text": "", "no_speech_prob": 1.0, "compression_ratio": 0.0}
        return {"utterance_id": utterance_id, "text": "".join(x["text"] for x in segs),
                "no_speech_prob": max(x["no_speech_prob"] for x in segs),
                "compression_ratio": max(x["compression_ratio"] for x in segs)}
    return transcribe


def main(argv: list[str] | None = None, load_model: Callable[[], object] | None = None,
         run: Callable[[HTTPServer], None] | None = None) -> int:
    """python -m idle_talk.asr_worker。モデルは起動時に 1 回だけ読み込む ([asr].engine で選ぶ)。"""
    p = argparse.ArgumentParser(prog="idle-talk-asr")
    p.add_argument("--config", default=SETTINGS_FILE)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--pid-file", default=None)  # 指定時は二重起動を拒否 (exit 4)。ctl が使う
    args = p.parse_args(argv)
    port = load_ports(args.config).asr if args.port is None else args.port
    asr = load_asr(args.config)
    limit_blas_threads(asr.threads)
    lock = acquire_or_exit(args.pid_file) if args.pid_file else None
    try:
        try:
            model = load_model() if load_model else load_asr_model(asr)
        except ImportError as e:
            print("asr_worker: " + _INSTALL_HINT[asr.engine].format(e=e), file=sys.stderr)
            return 2
        except FileNotFoundError as e:
            print(f"asr_worker: {e} ([asr].{_MODEL_KEY[asr.engine]} を確認)", file=sys.stderr)
            return 2
        print(f"asr_worker: engine {asr.engine}", file=sys.stderr)
        server = make_server(make_transcribe(model), "127.0.0.1", port)
        try:
            (run or (lambda s: s.serve_forever()))(server)
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0
    finally:
        if lock is not None:
            lock.release()


def transcribe_pcm(pcm_s16le: bytes, utterance_id: int = 0, model=None, cfg: Config | None = None) -> list[dict]:
    """faster-whisper で 16kHz mono s16le PCM を認識し、ハルシネーション除外後のセグメントを返す。"""
    import numpy as np

    if model is None:
        model = load_whisper_model()
    audio = np.frombuffer(pcm_s16le, dtype=np.int16).astype(np.float32) / 32768.0
    segs, _ = model.transcribe(audio, language="ja")
    out = []
    for s in segs:
        if is_hallucination(s.no_speech_prob, s.compression_ratio, cfg):
            continue
        out.append({"utterance_id": utterance_id, "text": s.text,
                    "no_speech_prob": float(s.no_speech_prob), "compression_ratio": float(s.compression_ratio)})
    return out


if __name__ == "__main__":
    raise SystemExit(main())
