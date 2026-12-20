"""chibi-tts add-voice を、教師だけ AivisSpeech で作っておいた音声 (tools/chibi_teacher.py) に替えて動かす。

Irodori-TTS (speech.cpp) で声を真似る代わりに、--teacher-dir の wav48/<text_id>.wav をそのまま教師の音声にする。
残り (音素の確認・特徴・注釈・微調整・位相ノイズ) は chibi-tts の add-voice のまま。
chibi-tts / chibi-yomi のソースを --src に置き、torch・data extra の入った Python で動かす。

    python tools/chibi_addvoice.py --src SRC --teacher-dir DIR -- --voice morioki --base base/ --work work/morioki \
        --yomi YOMI --yomi-words WORDS
"""
import argparse
import json
import sys
from pathlib import Path


def make_backend(Local, to_24k, teacher_dir):
    import soundfile as sf

    class AivisTeacher(Local):
        """speak は作っておいた WAV を読むだけ。決まった音声なので撮り直し (別の seed) でも同じ音になる。"""

        def make_voice(self, references, folder):
            voice = Path(folder) / "voice.gguf"
            if not voice.exists():
                voice.parent.mkdir(parents=True, exist_ok=True)
                voice.write_text("aivisspeech teacher (no voice file)\n")
            return voice

        def speak(self, jobs, voice_files, folder):
            folder = Path(folder)
            (folder / "wav48").mkdir(parents=True, exist_ok=True)
            (folder / "wav24").mkdir(parents=True, exist_ok=True)
            manifest = folder / "manifest.jsonl"
            done = set()
            if manifest.exists():
                done = {json.loads(x)["id"] for x in manifest.read_text(encoding="utf-8").splitlines() if x.strip()}
            with manifest.open("a", encoding="utf-8") as out:
                for job in jobs:
                    if job["id"] in done:
                        continue
                    samples, rate = sf.read(teacher_dir / "wav48" / f"{job['text_id']}.wav", dtype="float32")
                    sf.write(folder / "wav48" / f"{job['id']}.wav", samples, rate, subtype="PCM_16")
                    audio = to_24k(samples, rate)
                    sf.write(folder / "wav24" / f"{job['id']}.wav", audio, 24000, subtype="PCM_16")
                    row = {**{k: v for k, v in job.items() if k != "voices"}, "audio": f"wav24/{job['id']}.wav",
                           "teacher_model": "aivisspeech", "seconds": round(len(audio) / 24000, 3), "stop": "end"}
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")
            return manifest

    return AivisTeacher


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--src", type=Path, required=True, help="chibi-tts と chibi-yomi のソースを置いたフォルダ")
    p.add_argument("--teacher-dir", type=Path, required=True, help="chibi_teacher.py の出力 (wav48/ がある)")
    p.add_argument("rest", nargs=argparse.REMAINDER, help="-- の後は chibi-tts add-voice の引数")
    a = p.parse_args()
    for name in ("chibi-tts", "chibi-yomi"):
        sys.path.insert(0, str(a.src / name / "src"))
    from chibi_tts import voice
    from chibi_tts.prepare.dataset import Local
    from chibi_tts.prepare.teacher import to_24k
    rest = a.rest[1:] if a.rest[:1] == ["--"] else a.rest
    teacher = a.teacher_dir.resolve()
    original = voice.add_voice

    def add_voice(args, backend):
        Backend = make_backend(Local, to_24k, teacher)
        return original(args, Backend(args.yomi, args.yomi_words))
    voice.add_voice = add_voice
    voice.main(rest)


if __name__ == "__main__":
    main()
