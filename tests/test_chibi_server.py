"""chibi_server: AivisSpeech 互換の API、声パラメータの対応、[chibi] の読み込み、ctl の起動先。"""
import io
import json
import threading
import urllib.request
import wave
from http.server import ThreadingHTTPServer

import numpy as np
import pytest

from idle_talk import chibi_server as cs
from idle_talk import ctl
from idle_talk.clients import TTS_RATE, TtsClient
from idle_talk.config import Chibi, load_chibi


def fake_synth(calls):
    def synth(text, voice, speed, pitch, rng):
        calls.append((text, voice, speed, pitch, rng))
        return np.full(2400, 0.5, dtype=np.float32)  # 0.1 秒
    return synth


def read_wav(b):
    with wave.open(io.BytesIO(b)) as w:
        return w.getnchannels(), w.getsampwidth(), w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), "<i2")


def test_render_maps_voice_params():
    calls = []
    q = {**cs.DEFAULT_QUERY, "text": "こんにちは。", "speedScale": 1.2, "pitchScale": 0.05, "intonationScale": 1.5,
         "volumeScale": 0.5, "prePhonemeLength": 0.0, "postPhonemeLength": 0.2}
    ch, width, rate, x = read_wav(cs.render(fake_synth(calls), q, "mio"))
    assert calls == [("こんにちは。", "mio", 1.2, 0.05, 1.5)]
    assert (ch, width, rate) == (1, 2, cs.RATE) and cs.RATE == TTS_RATE
    assert len(x) == 2400 + int(0.2 * cs.RATE)  # 後ろの無音
    assert abs(int(x[0]) - round(0.25 * 32767)) <= 1 and x[-1] == 0  # 音量 0.5 倍


def test_render_clips_and_resamples():
    calls = []
    q = {"text": "あ", "speedScale": 99, "outputSamplingRate": 48000, "prePhonemeLength": 0, "postPhonemeLength": 0}
    _, _, rate, x = read_wav(cs.render(fake_synth(calls), q, "yamato"))
    assert calls[0][2] == 4.0 and rate == 48000 and len(x) == 4800


def test_voice_of_falls_back():
    assert cs.voice_of(0, "mio") == "yamato" and cs.voice_of(1, "yamato") == "mio"
    assert cs.voice_of(497929760, "mio") == "mio"  # AivisSpeech の ID のままの設定


@pytest.fixture
def server():
    calls = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), cs.make_handler(fake_synth(calls), "mio"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", calls
    srv.shutdown()


def test_tts_client_against_server(server):
    url, calls = server
    tts = TtsClient(url, 497929760, voice={"speedScale": 0.9, "volumeScale": 1.0})
    _, _, rate, x = read_wav(tts.synthesize("今日はいい天気ですね。"))
    assert rate == TTS_RATE and len(x) > 2400
    assert calls[-1] == ("今日はいい天気ですね。", "mio", 0.9, 0.0, 1.0)
    assert tts.warmup()
    assert [s["name"] for s in tts.speakers()] == ["chibi-tts yamato", "chibi-tts mio"]
    assert ctl.tts_ready(url)


def test_server_errors(server):
    url, _ = server
    req = urllib.request.Request(f"{url}/synthesis?speaker=1", data=b"[1]", method="POST")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 400 and "error" in json.loads(e.value.read())
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(f"{url}/nope", timeout=5)
    assert e.value.code == 404


def test_synthesis_failure_is_500():
    def bad(*a):
        raise RuntimeError("boom")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), cs.make_handler(bad, "mio"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/synthesis?speaker=1",
                                     data=json.dumps({"text": "あ"}).encode(), method="POST")
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 500
    finally:
        srv.shutdown()


def test_load_chibi(tmp_path):
    f = tmp_path / "c.toml"
    assert load_chibi(f) == Chibi()
    f.write_text('[chibi]\non = true\nvoice = "yamato"\nthreads = 4\n', encoding="utf-8")
    assert load_chibi(f) == Chibi(on=True, voice="yamato", threads=4)


@pytest.mark.parametrize("body", ['[chibi]\non = 1\n', '[chibi]\nvoice = "も り"\n', '[chibi]\nthreads = 0\n',
                                  '[chibi]\nvoise = "mio"\n'])
def test_load_chibi_rejects(tmp_path, body):
    f = tmp_path / "c.toml"
    f.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError):
        load_chibi(f)


def test_start_launches_chibi_server(tmp_path, monkeypatch, capsys):
    f = tmp_path / "c.toml"
    f.write_text('[chibi]\non = true\npython = "venv/py.exe"\n[aivis]\nengine = "C:/aivis/run.exe"\n', encoding="utf-8")
    seen = []

    class P:
        pid = 4321

        def poll(self):
            return None
    monkeypatch.setattr(ctl, "spawn_exe", lambda argv, log: seen.append((argv, log)) or P())
    ready = iter([False, True])
    monkeypatch.setattr(ctl, "tts_ready", lambda url: next(ready))
    ctl.start_aivis(ctl.argparse.Namespace(config=f), tmp_path)
    argv, log = seen[0]
    assert argv[0] == str(tmp_path / "venv/py.exe") and argv[1:3] == ["-m", "idle_talk.chibi_server"]
    assert log == tmp_path / "chibi_tts.log" and (tmp_path / ctl.AIVIS_PID_FILE).read_text() == "4321"
    assert "chibi-tts: started" in capsys.readouterr().out


def test_voices_from_model():
    voices = {"yamato": 0, "mio": 1, "morioki": 2}  # add-voice で足した声はモデルの voices の順
    assert cs.voice_of(2, "mio", voices) == "morioki"
    assert cs.voice_of(497929760, "morioki", voices) == "morioki"
    styles = cs.speakers_json(voices)[0]["styles"]
    assert [(s["name"], s["id"]) for s in styles] == [("yamato", 0), ("mio", 1), ("morioki", 2)]


FAKE_WORKER = r'''
import base64, json, struct, sys
print(json.dumps({"ready": True, "voices": ["yamato", "mio", "morioki"], "sample_rate": 24000, "memory_mb": 15.0}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req["text"] == "die":
        sys.exit(3)
    if req["text"] == "bad":
        print(json.dumps({"ok": False, "error": "boom"}), flush=True)
        continue
    n = 240
    pcm = base64.b64encode(struct.pack("<%df" % n, *([req["speed"] / 10] * n))).decode()
    print(json.dumps({"ok": True, "samples": n, "pcm": pcm, "memory_mb": 16.0, "echo": req}), flush=True)
'''


def test_runtime_worker_protocol(tmp_path):
    import sys
    fake = tmp_path / "w.py"
    fake.write_text(FAKE_WORKER, encoding="utf-8")
    w = cs.RuntimeWorker([sys.executable, str(fake)])
    try:
        assert w.voices == ["yamato", "mio", "morioki"] and w.memory_mb == 15.0
        x = w.synth("こんにちは。", 2, 1.2, 0.05, 1.5)
        assert x.dtype == np.float32 and len(x) == 240 and abs(float(x[0]) - 0.12) < 1e-6 and w.memory_mb == 16.0
        with pytest.raises(RuntimeError, match="boom"):
            w.synth("bad", 0, 1.0, 0.0, 1.0)
        with pytest.raises(RuntimeError, match="no answer"):
            w.synth("die", 0, 1.0, 0.0, 1.0)
        assert len(w.synth("また。", 0, 1.0, 0.0, 1.0)) == 240  # 落ちたら次の要求で起動し直す
    finally:
        w.close()


def test_load_chibi_engine(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('[chibi]\non = true\nengine = "runtime"\nweights = "int8"\nnode = "C:/node/node.exe"\n', encoding="utf-8")
    c = load_chibi(f)
    assert (c.engine, c.weights, c.node) == ("runtime", "int8", "C:/node/node.exe")
    for body in ('[chibi]\nengine = "onnx"\n', '[chibi]\nweights = "f16"\n'):
        f.write_text(body, encoding="utf-8")
        with pytest.raises(ValueError):
            load_chibi(f)


def test_runtime_engine_uses_idle_talk_python(tmp_path):
    import sys
    f = tmp_path / "c.toml"
    f.write_text('[chibi]\non = true\npython = "venv/py.exe"\nengine = "runtime"\n', encoding="utf-8")
    assert ctl.chibi_python(f) == sys.executable


REPO = __import__("pathlib").Path(__file__).resolve().parents[1]
RUNTIME = REPO / ".cache/chibi-runtime/package"
TTS_GGUF = REPO / "data/models/chibi-tts-morioki/chibi-tts-int4.gguf"
YOMI = REPO / "data/models/chibi-yomi"


@pytest.mark.skipif(not (RUNTIME.exists() and TTS_GGUF.exists() and (YOMI / "chibi-yomi-int4.gguf").exists())
                    or __import__("shutil").which("node") is None, reason="chibi-runtime / GGUF / node が無い")
def test_runtime_synth_real():
    synth, voices = cs.load_runtime_synth("node", RUNTIME, TTS_GGUF, YOMI / "chibi-yomi-int4.gguf", YOMI / "words.tsv",
                                          "morioki")
    assert voices == {"yamato": 0, "mio": 1, "morioki": 2}
    x = synth("今日はいい天気ですね。", "morioki", 1.0, 0.0, 1.0)
    assert 0.8 * cs.RATE < len(x) < 4 * cs.RATE and 0.05 < float(np.abs(x).max()) <= 1.0
    assert len(synth("！？", "mio", 1.0, 0.0, 1.0)) == 0  # 読めない文は無音
    slow = synth("今日はいい天気ですね。", "morioki", 0.8, 0.0, 1.0)
    assert len(slow) > len(x)
