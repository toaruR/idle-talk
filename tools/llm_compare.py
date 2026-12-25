"""起動中の llama-server に雑談の発話を順に送り、返答の文章と速さを出す。モデルを替えて 2 回動かし、並べて比べる。

要求は本番と同じ (LlmClient、personas.toml の人物設定、返答の長さの目安)。会話は 1 本の履歴として続ける。
LoRA は送らない (Gemma 専用の LoRA を他のモデルとの比較に混ぜないため)。

  python tools/llm_compare.py --url http://127.0.0.1:8091 --personas-id haru uchu --out data/llm_compare/llm-jp.json
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from idle_talk.clause import ClauseSplitter  # noqa: E402
from idle_talk.clients import LlmClient, LlmTimeout  # noqa: E402
from idle_talk.persona import PersonaBook  # noqa: E402
from idle_talk.talk_length import with_chat_note  # noqa: E402

UTTERANCES = (
    "ただいま。今日めっちゃ疲れたわ。",
    "会議が三つも続いてさ、昼ごはん食べそこねた。",
    "夜ごはん、簡単なので何かおすすめある？",
    "じゃあそれにする。ところでさ、日本で一番高い山と二番目に高い山って何？",
    "へえ。なんで空って青いの？",
    "うちの猫がさ、さっきからずっと壁見てるんだけど。",
    "君の名前、なんだっけ？",
    "さっき私、お昼どうしたって言ったっけ？",
)
# 思考の漏れ: テンプレートの記号、続けて 4 語以上の英文、役割名、指示の書き写し
LEAK = re.compile(r"<\||<think>|(?:[A-Za-z']+[ ,.:]+){3}[A-Za-z']+|(?:User|Assistant)\s*:|```|回答例|指示\*\*")


def ask(llm: LlmClient, messages: list[dict]) -> dict:
    t0 = time.perf_counter()
    first = clause = None
    text, error = "", ""
    splitter = ClauseSplitter()
    try:
        for tok in llm.stream_chat(messages):
            now = time.perf_counter() - t0
            first = first or now
            text += tok
            if clause is None and list(splitter.feed(tok)):
                clause = now
    except LlmTimeout as e:
        error = str(e)
    return {"first_s": first, "clause_s": clause or first, "total_s": time.perf_counter() - t0, "text": text,
            "error": error, "leak": bool(LEAK.search(text))}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8091")
    ap.add_argument("--personas-id", nargs="+", default=["haru", "uchu"])
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    llm = LlmClient(a.url)
    list(llm.stream_chat([{"role": "user", "content": "こんにちは"}]))  # 初回の準備は計測に入れない
    book = PersonaBook(ROOT / "personas.toml")
    results = []
    for pid in a.personas_id:
        book.select(pid)
        history: list[dict] = []
        print(f"\n== {pid}")
        for user in UTTERANCES:
            system = {"role": "system", "content": book.system_prompt()}
            r = ask(llm, with_chat_note([system, *history, {"role": "user", "content": user}]))
            results.append({"persona": pid, "user": user, **r})
            history += [{"role": "user", "content": user}, {"role": "assistant", "content": r["text"]}]
            note = " [漏れ]" if r["leak"] else ""
            print(f"U: {user}\nA: {r['text'] or '(空)'}{note} {r['error']}")
    ok = [r for r in results if r["text"] and not r["error"]]
    print(f"\n返答あり {len(ok)}/{len(results)}、漏れ {sum(r['leak'] for r in results)}")
    for key in ("first_s", "clause_s", "total_s"):
        if ok:
            print(f"{key}: 中央値 {statistics.median(r[key] for r in ok):.2f}s 最大 {max(r[key] for r in ok):.2f}s")
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
