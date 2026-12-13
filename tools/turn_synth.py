"""終話判定ベンチ (tools/turn_bench.py) の入力を AivisSpeech で作る。

python tools/turn_synth.py [--sentences tools/turn_bench_sentences.txt] [--out data/turn_bench_aivis]
                           [--speakers 888753760,893625024,1929056672,497929760] [--url http://127.0.0.1:10101]
会話文ごと・話者ごとに 16kHz mono の <out>/<id>_<話者>.wav と <out>/refs.tsv を書く。「、」の間の長さは
pauseLengthScale を PAUSE_SCALES から順に替えて散らす (固定無音の T_silence の前後に間が来るように)。
合成した声の「、」の抑揚は人の言いよどみより整っているので、人の声は tools/asr_record.py で録って比べる。
"""
from __future__ import annotations

import argparse
import io
import json
import urllib.parse
import urllib.request
from pathlib import Path

import soundfile as sf

RATE = 16000
PAUSE_SCALES = (1.0, 1.5, 2.0, 3.0)
POST_PHONEME_S = 0.3  # 末尾の無音 (ベンチは足りなければ 0 を足す)


def load_sentences(path: Path) -> list[tuple[str, str]]:
    """tools/asr_record.py と同じ書式 (id<TAB>文、# はコメント)。asr_record は sounddevice を読むので写す。"""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            sid, _, text = line.partition("\t")
            out.append((sid.strip(), text.strip()))
    return out


def post(url: str, body: bytes | None = None) -> bytes:
    req = urllib.request.Request(url, data=body if body is not None else b"", method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def synth(base: str, speaker: int, text: str, pause_scale: float):
    q = json.loads(post(f"{base}/audio_query?text={urllib.parse.quote(text)}&speaker={speaker}"))
    q.update(outputSamplingRate=RATE, outputStereo=False, pauseLengthScale=pause_scale,
             postPhonemeLength=POST_PHONEME_S)
    wav = post(f"{base}/synthesis?speaker={speaker}", json.dumps(q).encode())
    pcm, rate = sf.read(io.BytesIO(wav), dtype="int16")
    assert rate == RATE, rate
    return pcm


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--sentences", type=Path, default=Path(__file__).resolve().parent / "turn_bench_sentences.txt")
    p.add_argument("--out", type=Path, default=Path("data/turn_bench_aivis"))
    p.add_argument("--speakers", default="888753760,893625024,1929056672,497929760")
    p.add_argument("--url", default="http://127.0.0.1:10101")
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    speakers = [int(s) for s in a.speakers.split(",")]
    rows = []
    for i, (sid, text) in enumerate(load_sentences(a.sentences)):
        for j, spk in enumerate(speakers):
            cid = f"{sid}_{j}"
            path = a.out / f"{cid}.wav"
            if not path.exists():
                sf.write(path, synth(a.url, spk, text, PAUSE_SCALES[(i + j) % len(PAUSE_SCALES)]), RATE, subtype="PCM_16")
            rows.append(f"{cid}\t{text}")
        print(sid, flush=True)
    (a.out / "refs.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
