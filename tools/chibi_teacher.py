"""chibi-tts add-voice の教師の音声を AivisSpeech で作る (Irodori-TTS の代わり)。

chibi-tts の corpus から add-voice と同じ順で文を選び (voice.choose_texts と同じ)、AivisSpeech の話者に
既定のパラメータ (話速・音高・抑揚 1) で読ませて 48kHz の WAV にする。texts.jsonl も書く。
出力は sandbox の add-voice (tools/chibi_addvoice.py の教師) が読む。

    python tools/chibi_teacher.py --speaker 497929760 --voice morioki --out .cache/chibi-teacher/morioki
"""
import argparse
import hashlib
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

CORPUS = Path(".cache/chibi/chibi-tts/src/chibi_tts/corpus/texts.jsonl")
RATE = 48000
# chibi_tts.voice.PREVIEWS (add-voice が最初に読ませる 2 文)
PREVIEWS = ("おはよう。今日は少し寒いから、上着を持っていってね。", "明日の会議は、午後三時から第二会議室で行われる予定です。")


def ordered(rows, key):
    return sorted(rows, key=lambda r: hashlib.sha256(f"{key}:{r['text_id']}".encode()).hexdigest())


def choose_texts(rows, voice, train, held_out):
    """chibi_tts.voice.choose_texts と同じ選び方。"""
    chosen = []
    for split, number in {"train": train, "validation": held_out, "test": held_out}.items():
        part = [r for r in ordered(rows, voice) if r["split"] == split][:number]
        if len(part) < number:
            raise ValueError(f"the corpus has only {len(part)} {split} sentences")
        chosen += [{**r, "voices": [voice]} for r in part]
    return chosen


def post(url, body=None, timeout=60.0):
    data = json.dumps(body).encode() if body is not None else b""
    req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read()


def synthesize(base, speaker, text):
    q = urllib.parse.urlencode({"text": text, "speaker": speaker})
    query = json.loads(post(f"{base}/audio_query?{q}"))
    query["outputSamplingRate"] = RATE
    query["outputStereo"] = False
    return post(f"{base}/synthesis?speaker={speaker}", query)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--speaker", type=int, required=True, help="AivisSpeech のスタイル ID")
    p.add_argument("--voice", required=True, help="add-voice の --voice (文の選び方が決まる)")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--url", default="http://127.0.0.1:10101")
    p.add_argument("--sentences", type=int, default=700)
    p.add_argument("--held-out", type=int, default=24)
    a = p.parse_args(argv)
    rows = [json.loads(line) for line in CORPUS.read_text(encoding="utf-8").splitlines() if line.strip()]
    texts = choose_texts(rows, a.voice, a.sentences, a.held_out)
    texts += [{"text_id": f"preview-{n}", "text": t, "split": "preview"} for n, t in enumerate(PREVIEWS)]
    wavs = a.out / "wav48"
    wavs.mkdir(parents=True, exist_ok=True)
    (a.out / "texts.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in texts if r["split"] != "preview"),
                                       encoding="utf-8", newline="\n")
    started, made = time.time(), 0
    for n, row in enumerate(texts, 1):
        path = wavs / f"{row['text_id']}.wav"
        if not path.exists():
            tmp = path.with_suffix(".part")
            tmp.write_bytes(synthesize(a.url, a.speaker, row["text"]))
            tmp.replace(path)
            made += 1
        if n % 50 == 0 or n == len(texts):
            print(f"[{time.time() - started:6.0f}s] {n}/{len(texts)} (new {made})", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
