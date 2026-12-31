"""asr_worker.main の試験。faster_whisper / sherpa_onnx は import せず、fake モデル/注入で検証する。"""
import json
import sys
import threading
import urllib.request
from multiprocessing import shared_memory
from types import SimpleNamespace

import numpy as np
import pytest

from idle_talk import asr_worker
from idle_talk.config import Asr, load_asr


class FakeModel:
    def __init__(self, segs):
        self.segs = segs
        self.calls = 0

    def transcribe(self, audio, language):
        self.calls += 1
        return iter(self.segs), None


def seg(text, nsp=0.1, cr=1.0):
    return SimpleNamespace(text=text, no_speech_prob=nsp, compression_ratio=cr)


def test_main_serves_once_with_model_loaded_once():
    loads = []
    model = FakeModel([seg("やあ"), seg("幻聴", nsp=0.9), seg("です")])
    out = {}

    def run(server):
        assert server.server_address[0] == "127.0.0.1"
        shm = shared_memory.SharedMemory(create=True, size=640)
        port = server.server_address[1]

        def client():
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/", data=json.dumps(
                    {"utterance_id": 7, "pcm_ref": shm.name, "lang": "ja"}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                out["body"] = json.loads(r.read())

        t = threading.Thread(target=client)
        t.start()
        server.handle_request()
        t.join()
        shm.close()
        shm.unlink()

    rc = asr_worker.main(["--port", "0"], load_model=lambda: loads.append(1) or model, run=run)
    assert rc == 0 and loads == [1] and model.calls == 1
    assert out["body"] == {"utterance_id": 7, "text": "やあです", "no_speech_prob": 0.1,
                           "compression_ratio": 1.0}


def test_all_hallucination_returns_discardable_res():
    shm = shared_memory.SharedMemory(create=True, size=640)
    try:
        tr = asr_worker.make_transcribe(FakeModel([seg("x", nsp=0.9)]))
        res = tr(3, shm.name)
    finally:
        shm.close()
        shm.unlink()
    assert res["text"] == "" and asr_worker.is_hallucination(res["no_speech_prob"], res["compression_ratio"])


def test_default_port_is_8090(monkeypatch):
    seen = {}
    monkeypatch.setattr(asr_worker, "make_server",
                        lambda tr, host, port: seen.update(host=host, port=port) or SimpleNamespace(
                            server_close=lambda: None))
    assert asr_worker.main([], load_model=lambda: object(), run=lambda s: None) == 0
    assert seen == {"host": "127.0.0.1", "port": 8090}


@pytest.mark.parametrize("engine,module,msg", [("whisper", "faster_whisper", "faster_whisper is not installed"),
                                                ("reazon", "sherpa_onnx", "sherpa_onnx is not installed"),
                                                ("haas", "onnxruntime", "onnxruntime is not installed")])
def test_missing_engine_package_exits_nonzero_with_message(monkeypatch, capsys, tmp_path, engine, module, msg):
    monkeypatch.setitem(sys.modules, module, None)  # import を ImportError にする
    f = tmp_path / "s.toml"
    f.write_text(f'[asr]\nengine = "{engine}"\n', encoding="utf-8")
    rc = asr_worker.main(["--config", str(f), "--port", "0"],
                         run=lambda s: (_ for _ in ()).throw(AssertionError("served")))
    assert rc != 0
    assert msg in capsys.readouterr().err


def test_reazon_missing_model_dir_exits_nonzero(monkeypatch, capsys, tmp_path):
    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(OfflineRecognizer=None))
    f = tmp_path / "s.toml"
    f.write_text(f'[asr]\nmodel_dir = "{(tmp_path / "none").as_posix()}"\n', encoding="utf-8")
    rc = asr_worker.main(["--config", str(f), "--port", "0"],
                         run=lambda s: (_ for _ in ()).throw(AssertionError("served")))
    assert rc != 0 and "model_dir" in capsys.readouterr().err


def test_haas_missing_model_dir_exits_nonzero(monkeypatch, capsys, tmp_path):
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace())
    f = tmp_path / "s.toml"
    f.write_text(f'[asr]\nengine = "haas"\nhaas_dir = "{(tmp_path / "none").as_posix()}"\n', encoding="utf-8")
    rc = asr_worker.main(["--config", str(f), "--port", "0"],
                         run=lambda s: (_ for _ in ()).throw(AssertionError("served")))
    assert rc != 0 and "haas_dir" in capsys.readouterr().err


def test_kanaria_missing_model_dir_exits_nonzero(monkeypatch, capsys, tmp_path):
    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(OfflineRecognizer=None))
    f = tmp_path / "s.toml"
    f.write_text(f'[asr]\nengine = "kanaria"\nkanaria_dir = "{(tmp_path / "none").as_posix()}"\n', encoding="utf-8")
    rc = asr_worker.main(["--config", str(f), "--port", "0"],
                         run=lambda s: (_ for _ in ()).throw(AssertionError("served")))
    assert rc != 0 and "kanaria_dir" in capsys.readouterr().err


def test_kanaria_loads_from_kanaria_dir(monkeypatch, tmp_path):
    for k in ("encoder.q8", "decoder", "joiner"):
        (tmp_path / f"{k}.onnx").write_bytes(b"")
    got = {}

    def from_transducer(**kw):
        got.update(kw)
        return FakeRecognizer([])

    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(
        OfflineRecognizer=SimpleNamespace(from_transducer=from_transducer)))
    m = asr_worker.load_asr_model(Asr(engine="kanaria", kanaria_dir=str(tmp_path), model_dir="unused", threads=3))
    assert isinstance(m, asr_worker.ReazonModel)
    assert got["encoder"] == str(tmp_path / "encoder.q8.onnx") and got["tokens"] == str(tmp_path / "tokens.txt")
    assert got["num_threads"] == 3


def test_haas_model_filters_noise_and_splits_long_audio():
    seen = []

    def rec(audio):
        seen.append(len(audio))
        return ["あ。", "うん。", "はぁ?またお説教ですか?"][len(seen) - 1]

    n = asr_worker.REAZON_MAX_S * 16000
    m = asr_worker.HaasModel(rec)
    segs, _ = m.transcribe(np.zeros(2 * n + 50, np.float32))
    assert [s.text for s in segs] == ["うん。", "はぁ?またお説教ですか?"] and seen == [n, n, 50]


def test_load_asr_model_dispatches_haas(monkeypatch):
    monkeypatch.setattr(asr_worker, "_LOADERS", {**asr_worker._LOADERS, "haas": lambda asr: ("haas", asr.gpu)})
    assert asr_worker.load_asr_model(Asr(engine="haas", gpu=1)) == ("haas", 1)


class FakeRecognizer:
    """sherpa-onnx OfflineRecognizer の代わり。受け取った音声の長さを記録し、texts を順に返す。"""

    def __init__(self, texts):
        self.texts = list(texts)
        self.lengths = []

    def create_stream(self):
        stream = SimpleNamespace(result=SimpleNamespace(text=""))
        stream.accept_waveform = lambda rate, audio: self.lengths.append(len(audio))
        return stream

    def decode_stream(self, stream):
        stream.result.text = self.texts.pop(0)


def test_reazon_model_returns_whisper_shaped_segments():
    m = asr_worker.ReazonModel(FakeRecognizer(["こんにちは"]))
    segs, _ = m.transcribe(np.zeros(16000, np.float32), language="ja")
    segs = list(segs)
    assert [s.text for s in segs] == ["こんにちは"]
    assert segs[0].no_speech_prob == 0.0 and segs[0].compression_ratio == asr_worker.compression_ratio("こんにちは")
    assert not asr_worker.is_hallucination(segs[0].no_speech_prob, segs[0].compression_ratio)


def test_reazon_model_empty_text_gives_no_segment_and_discardable_res():
    shm = shared_memory.SharedMemory(create=True, size=640)
    try:
        res = asr_worker.make_transcribe(asr_worker.ReazonModel(FakeRecognizer([" "])))(4, shm.name)
    finally:
        shm.close()
        shm.unlink()
    assert res["text"] == "" and asr_worker.is_hallucination(res["no_speech_prob"], res["compression_ratio"])


@pytest.mark.parametrize("text,kept", [("え", False), ("あっ", False), ("何", False), ("えー？", False),
                                       ("うん", True), ("へえ", True), ("え、本当？", True), ("待って", True)])
def test_reazon_model_drops_single_mora_noise(text, kept):
    segs, _ = asr_worker.ReazonModel(FakeRecognizer([text])).transcribe(np.zeros(16000, np.float32))
    assert [s.text for s in segs] == ([text] if kept else [])


def test_reazon_model_splits_long_audio():
    rec = FakeRecognizer(["前半", "後半"])
    n = asr_worker.REAZON_MAX_S * 16000
    segs, _ = asr_worker.ReazonModel(rec).transcribe(np.zeros(n + 100, np.float32))
    assert [s.text for s in segs] == ["前半", "後半"] and rec.lengths == [n, 100]


def test_compression_ratio_flags_repetition():
    assert asr_worker.compression_ratio("") == 0.0
    assert asr_worker.compression_ratio("今日は雨が降っていて少し寒いね") < 2.4
    assert asr_worker.compression_ratio("ありがとう" * 40) > 2.4


def test_load_asr_defaults_and_validation(tmp_path):
    f = tmp_path / "s.toml"
    assert load_asr(f) == Asr("reazon", "data/models/reazonspeech", 2)
    f.write_text('[asr]\nengine = "whisper"\nthreads = 4\n', encoding="utf-8")
    assert load_asr(f) == Asr("whisper", "data/models/reazonspeech", 4)
    f.write_text('[asr]\nengine = "haas"\nhaas_dir = "D:/m/haas"\ngpu = 1\n', encoding="utf-8")
    assert load_asr(f) == Asr("haas", haas_dir="D:/m/haas", gpu=1)
    assert Asr().haas_dir == "data/models/haas-ja" and Asr().gpu == 0
    f.write_text('[asr]\nengine = "cohere"\npython = "C:/v/python.exe"\n', encoding="utf-8")
    assert load_asr(f) == Asr("cohere", python="C:/v/python.exe")
    assert Asr().cohere_model == "CohereLabs/cohere-transcribe-2.0-nano" and Asr().python == ""
    for bad in ('engine = "vosk"', "threads = 0", 'threads = "2"', 'model_dir = ""', "foo = 1",
                'haas_dir = ""', "gpu = -2", 'gpu = "0"', "gpu = 16",
                'cohere_model = ""', "python = 1"):
        f.write_text(f"[asr]\n{bad}\n", encoding="utf-8")
        with pytest.raises(ValueError):
            load_asr(f)


def test_port_from_settings_file_and_cli_override(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(asr_worker, "make_server",
                        lambda tr, host, port: seen.append(port) or SimpleNamespace(server_close=lambda: None))
    f = tmp_path / "s.toml"
    f.write_text("[ports]\nasr = 9191\n", encoding="utf-8")
    assert asr_worker.main(["--config", str(f)], load_model=lambda: object(), run=lambda s: None) == 0
    assert asr_worker.main(["--config", str(f), "--port", "9292"], load_model=lambda: object(),
                           run=lambda s: None) == 0
    assert seen == [9191, 9292]


def test_haas15_missing_onnxruntime_exits_nonzero(monkeypatch, capsys, tmp_path):
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    f = tmp_path / "s.toml"
    f.write_text('[asr]\nengine = "haas15"\n', encoding="utf-8")
    rc = asr_worker.main(["--config", str(f), "--port", "0"],
                         run=lambda s: (_ for _ in ()).throw(AssertionError("served")))
    assert rc != 0 and "onnxruntime is not installed" in capsys.readouterr().err


def test_haas15_missing_model_dir_exits_nonzero(monkeypatch, capsys, tmp_path):
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(get_available_providers=lambda: ["CPUExecutionProvider"]))
    f = tmp_path / "s.toml"
    f.write_text(f'[asr]\nengine = "haas15"\nhaas15_dir = "{(tmp_path / "none").as_posix()}"\n', encoding="utf-8")
    rc = asr_worker.main(["--config", str(f), "--port", "0"],
                         run=lambda s: (_ for _ in ()).throw(AssertionError("served")))
    assert rc != 0 and "haas15_dir" in capsys.readouterr().err


def test_haas15_loads_on_cuda_device_and_warms_up(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    preloaded = []
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(
        get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
        preload_dlls=lambda: preloaded.append(1)))
    made = {}

    class FakeTranscriber:
        def __init__(self, d, provider, threads):
            made.update(dir=d, threads=threads, obj=self)
            self.providers = ["CPUExecutionProvider"]
            self.calls = []

        def transcribe(self, audio, mode):
            self.calls.append((len(audio), mode))
            return "こんにちは。"

        def _get_encoder(self):
            return SimpleNamespace(get_providers=lambda: [self.providers[0][0]])

    from idle_talk.haas_asr.ondevice.onnx import run as haas15_run
    monkeypatch.setattr(haas15_run, "OnnxTranscriber", FakeTranscriber)
    m = asr_worker.load_asr_model(Asr(engine="haas15", haas15_dir=str(tmp_path), gpu=1, threads=3))
    t = made["obj"]
    assert preloaded == [1] and made["threads"] == 3 and str(made["dir"]) == str(tmp_path)
    assert t.providers[0][0] == "CUDAExecutionProvider" and t.providers[0][1]["device_id"] == 1
    assert t.calls == [(16000, "verbatim")]  # 1 秒の無音でウォームアップ
    segs, _ = m.transcribe(np.zeros(8000, np.float32))
    assert [s.text for s in segs] == ["こんにちは。"]


def test_haas15_vendored_transcriber_imports():
    pytest.importorskip("onnxruntime")
    from idle_talk.haas_asr.ondevice.onnx.run import OnnxTranscriber

    assert callable(OnnxTranscriber.transcribe)


def test_limit_blas_threads_sets_defaults_and_keeps_existing():
    env = {"OPENBLAS_NUM_THREADS": "8"}
    asr_worker.limit_blas_threads(3, env)
    assert env == {"OMP_NUM_THREADS": "3", "OPENBLAS_NUM_THREADS": "8", "MKL_NUM_THREADS": "3"}


def test_main_limits_blas_threads_to_asr_threads(monkeypatch, tmp_path):
    for k in asr_worker.BLAS_THREAD_VARS:
        monkeypatch.setenv(k, "x")  # 試験の後で元に戻すために登録してから消す
        monkeypatch.delenv(k)
    monkeypatch.setattr(asr_worker, "make_server", lambda tr, host, port: SimpleNamespace(server_close=lambda: None))
    f = tmp_path / "s.toml"
    f.write_text("[asr]\nthreads = 3\n", encoding="utf-8")
    assert asr_worker.main(["--config", str(f), "--port", "0"], load_model=lambda: object(), run=lambda s: None) == 0
    import os
    assert all(os.environ[k] == "3" for k in asr_worker.BLAS_THREAD_VARS)


def test_load_asr_haas15_dir(tmp_path):
    f = tmp_path / "s.toml"
    assert Asr().haas15_dir == "data/models/haas-ja-v1.5-fp16"
    f.write_text('[asr]\nengine = "haas15"\nhaas15_dir = "D:/m/h15"\n', encoding="utf-8")
    assert load_asr(f) == Asr("haas15", haas15_dir="D:/m/h15")
    f.write_text('[asr]\nhaas15_dir = ""\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_asr(f)


def test_haas15_cpu_loads_as_nemo_transducer_and_warms_up(monkeypatch, tmp_path):
    for k in ("encoder.tuned", "decoder", "joiner"):
        (tmp_path / f"{k}.onnx").write_bytes(b"")
    got, warm = {}, []
    monkeypatch.setattr(asr_worker.ReazonModel, "recognize", lambda self, a: warm.append(len(a)) or "")
    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(
        OfflineRecognizer=SimpleNamespace(from_transducer=lambda **kw: got.update(kw))))
    m = asr_worker.load_asr_model(Asr(engine="haas15-cpu", haas15_cpu_dir=str(tmp_path), threads=3))
    assert isinstance(m, asr_worker.ReazonModel) and warm == [16000]
    assert got["encoder"] == str(tmp_path / "encoder.tuned.onnx") and got["num_threads"] == 3
    assert got["model_type"] == "nemo_transducer" and got["feature_dim"] == 128


def test_haas15_cpu_missing_model_dir_exits_nonzero(monkeypatch, capsys, tmp_path):
    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(OfflineRecognizer=None))
    f = tmp_path / "s.toml"
    f.write_text(f'[asr]\nengine = "haas15-cpu"\nhaas15_cpu_dir = "{(tmp_path / "none").as_posix()}"\n', encoding="utf-8")
    rc = asr_worker.main(["--config", str(f), "--port", "0"],
                         run=lambda s: (_ for _ in ()).throw(AssertionError("served")))
    assert rc != 0 and "haas15_cpu_dir" in capsys.readouterr().err


def test_haas15_cpu_supports_fallback():
    m = asr_worker.load_fallback(Asr(engine="haas15-cpu", fallback="kanaria"), FakeModel([]),
                                 load=lambda asr: FakeModel([seg("やあ")]), load_vad=lambda: "vad")
    assert isinstance(m, asr_worker.FallbackModel)


# ---------------- [asr].fallback (haas15 の特殊モード) ----------------

AUDIO_1S = np.zeros(16000, np.float32)


def test_load_asr_fallback_default_off_and_validation(tmp_path):
    f = tmp_path / "s.toml"
    assert Asr().fallback == ""
    f.write_text('[asr]\nengine = "haas15"\nfallback = "kanaria"\n', encoding="utf-8")
    assert load_asr(f).fallback == "kanaria"
    for bad in ('fallback = "haas"', "fallback = 1", 'fallback = "whisper"'):
        f.write_text(f"[asr]\n{bad}\n", encoding="utf-8")
        with pytest.raises(ValueError):
            load_asr(f)


def test_fallback_off_does_not_load_second_engine(monkeypatch):
    monkeypatch.setattr(asr_worker, "_LOADERS", {**asr_worker._LOADERS, "haas15": lambda asr: "h15",
                                                 "kanaria": lambda asr: pytest.fail("loaded kanaria")})
    assert asr_worker.load_asr_model(Asr(engine="haas15")) == "h15"


def test_fallback_wraps_haas15_only(monkeypatch, capsys):
    primary = FakeModel([])
    m = asr_worker.load_fallback(Asr(engine="haas15", fallback="kanaria"), primary,
                                 load=lambda asr: FakeModel([seg("やあ")]), load_vad=lambda: "vad")
    assert isinstance(m, asr_worker.FallbackModel) and m.primary is primary
    assert asr_worker.load_fallback(Asr(engine="kanaria", fallback="kanaria"), primary,
                                    load=lambda asr: pytest.fail("loaded")) is primary
    assert "使わない" in capsys.readouterr().err


def test_fallback_load_failure_keeps_primary(capsys):
    def boom(asr):
        raise FileNotFoundError("no kanaria")
    primary = FakeModel([])
    assert asr_worker.load_fallback(Asr(engine="haas15", fallback="kanaria"), primary, load=boom) is primary
    assert "haas15 だけで動く" in capsys.readouterr().err


def test_fallback_without_vad_retries_without_ratio(capsys):
    def no_vad():
        raise FileNotFoundError("no silero")
    m = asr_worker.load_fallback(Asr(engine="haas15", fallback="kanaria"), FakeModel([]),
                                 load=lambda asr: FakeModel([seg("やあ")]), load_vad=no_vad)
    assert m.voiced is None
    assert [s.text for s in m.transcribe(AUDIO_1S)[0]] == ["やあ"]


def test_fallback_model_keeps_primary_text():
    fb = FakeModel([seg("別")])
    m = asr_worker.FallbackModel(FakeModel([seg("こんにちは")]), fb, voiced=lambda a: 1.0)
    assert [s.text for s in m.transcribe(AUDIO_1S)[0]] == ["こんにちは"]
    assert fb.calls == 0 and m.count == 0


@pytest.mark.parametrize("primary_segs", [[], [seg("あああああああああああああ", cr=3.0)]])
def test_fallback_model_retries_when_primary_empty_and_voiced(primary_segs, capsys):
    m = asr_worker.FallbackModel(FakeModel(primary_segs), FakeModel([seg("ただいま")]), voiced=lambda a: 0.8)
    assert [s.text for s in m.transcribe(AUDIO_1S)[0]] == ["ただいま"]
    assert (m.count, m.recovered) == (1, 1)
    err = capsys.readouterr().err
    assert "voiced 80%" in err and "ただいま" not in err  # 認識結果はログに出さない


def test_fallback_model_skips_unvoiced_and_short_audio():
    fb = FakeModel([seg("物音")])
    m = asr_worker.FallbackModel(FakeModel([]), fb, voiced=lambda a: 0.1)
    assert list(m.transcribe(AUDIO_1S)[0]) == []
    m.voiced = lambda a: 1.0
    assert list(m.transcribe(np.zeros(int(16000 * asr_worker.FALLBACK_MIN_S) - 1, np.float32))[0]) == []
    assert fb.calls == 0


def test_fallback_result_goes_through_hallucination_filter():
    m = asr_worker.FallbackModel(FakeModel([]), FakeModel([seg("ははははははははははは", cr=3.0)]), voiced=lambda a: 1.0)
    pcm = (np.zeros(16000, np.int16)).tobytes()
    assert asr_worker.transcribe_pcm(pcm, 1, m) == []


def test_voiced_ratio_counts_chunks_over_speech_on():
    probs = iter([0.9, 0.1, 0.6, 0.2])

    class Sess:
        def run(self, _, feeds):
            assert feeds["input"].shape == (1, 512 + 64)
            return np.array([[next(probs)]], np.float32), feeds["h"], feeds["c"]
    assert asr_worker.voiced_ratio(np.zeros(512 * 4 + 100, np.float32), Sess()) == 0.5
    assert asr_worker.voiced_ratio(np.zeros(100, np.float32), Sess()) == 0.0
