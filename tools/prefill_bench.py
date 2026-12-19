"""発話中の先読み (KV キャッシュの温め) で応答の出だしが速くなるかを測る (2026-12-19)。

DuplexKit のように、利用者が話している間に仮の文字を LLM の KV キャッシュへ先に入れておき、
終話後の要求で処理するトークンを減らす。llama-server の /completion に n_predict=0 で
「system + 履歴 + 仮の利用者発話 (閉じない)」を送り、最後に本番の /v1/chat/completions を送る。

会話は data/idle_talk.db の turns から取り、system は personas.toml の今のペルソナ + 機能の一覧。
履歴は本番と同じ直近 N_TURNS 件の窓で、ターンごとに窓がずれる (先頭の履歴が変わる)。

  python tools/prefill_bench.py --url http://127.0.0.1:8091 --turns 20
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from idle_talk.capabilities import Capabilities, capability_note
from idle_talk.clause import ClauseSplitter
from idle_talk.config import Config
from idle_talk.persona import PersonaBook
from idle_talk.talk_length import with_chat_note

CLOSE = "<turn|>\n<|turn>model\n<|channel>thought\n<channel|>"  # Gemma 4 の生成プロンプトの末尾


def post(url: str, body: dict, timeout: float = 60) -> dict:
    r = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read())


def dialogs(db: Path, n_turns: int, count: int) -> list[list[dict]]:
    """user と ai が交互に続く区間から、(窓 + 今回の利用者発話) を count 個取る。"""
    c = sqlite3.connect(db)
    rows = [{"role": r, "text": t} for r, t in
            c.execute("SELECT role, text FROM turns WHERE role IN ('user','ai') AND text != '' ORDER BY id DESC LIMIT 4000")]
    rows.reverse()
    out = []
    i = len(rows) - 1
    while i > n_turns and len(out) < count:
        last = rows[i]
        if (last["role"] == "user" and len(last["text"]) >= 8 and rows[i - 1]["role"] == "ai"
                and rows[i - 2]["role"] == "user"):
            out.append(rows[i - n_turns - 1:i + 1])  # 先頭は前のターンの窓にだけ入る
            i -= 3
        else:
            i -= 1
    out.reverse()
    return out


def messages(system: str, window: list[dict], user: str) -> list[dict]:
    hist = [{"role": "assistant" if t["role"] == "ai" else "user", "content": t["text"]} for t in window]
    return with_chat_note([{"role": "system", "content": system}, *hist, {"role": "user", "content": user}])


def open_prompt(base: str, system: str, window: list[dict], partial: str) -> str:
    """仮の利用者発話までのプロンプト (発話を閉じない)。"""
    msgs = messages(system, window, partial)
    msgs[-1]["content"] = partial  # 長さの目安は最後に付くので先読みでは付けない
    p = post(f"{base}/apply-template", {"messages": msgs})["prompt"]
    assert p.endswith(CLOSE), p[-80:]
    return p[: -len(CLOSE)]


def prefill(base: str, prompt: str, slot: int, lora: float) -> dict:
    t = time.perf_counter()
    r = post(f"{base}/completion", {"prompt": prompt, "n_predict": 0, "cache_prompt": True, "id_slot": slot,
                                       "lora": [{"id": 0, "scale": lora}]})
    tm = r.get("timings", {})
    return {"ms": (time.perf_counter() - t) * 1000, "prompt_n": tm.get("prompt_n"), "cached": tm.get("cache_n")}


def chat(base: str, msgs: list[dict], slot: int, lora: float) -> dict:
    """本番と同じ要求。最初のトークンと最初の節までの時間 (ms)。"""
    body = {"model": "local", "messages": msgs, "stream": True, "max_tokens": 300, "id_slot": slot,
            "lora": [{"id": 0, "scale": lora}], "timings_per_token": True}
    r = urllib.request.Request(f"{base}/v1/chat/completions", data=json.dumps(body).encode(),
                               headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    first = clause = None
    prompt_n = cache_n = None
    sp = ClauseSplitter()
    text = ""
    with urllib.request.urlopen(r, timeout=60) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                continue
            obj = json.loads(line[5:])
            tm = obj.get("timings")
            if tm and prompt_n is None:
                prompt_n, cache_n = tm.get("prompt_n"), tm.get("cache_n")
            for ch in obj.get("choices", []):
                c = ch.get("delta", {}).get("content")
                if not c:
                    continue
                now = (time.perf_counter() - t0) * 1000
                first = first or now
                text += c
                if clause is None and list(sp.feed(c)):
                    clause = now
            if clause is not None:
                break
    return {"ttft": first, "clause": clause or first, "prompt_n": prompt_n, "cache_n": cache_n, "text": text}


def partials(text: str, step: int) -> list[str]:
    """ASR の仮の文字を模す: 1 秒ごとに約 step 字ずつ伸びる。"""
    return [text[:k] for k in range(step, len(text), step)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8091")
    ap.add_argument("--db", default=str(ROOT / "data" / "idle_talk.db"))
    ap.add_argument("--personas", default=str(ROOT / "personas.toml"))
    ap.add_argument("--turns", type=int, default=20)
    ap.add_argument("--step", type=int, default=6, help="仮の文字が 1 回に伸びる字数 (話す速さ 6〜8 字/秒)")
    ap.add_argument("--modes", default="base,hist,prefill,revised")
    ap.add_argument("--slot", type=int, default=0)
    ap.add_argument("--out", default=str(ROOT / ".cache" / "prefill_bench.jsonl"))
    a = ap.parse_args()
    book = PersonaBook(a.personas)
    lora = book.lora_scale([{"role": "system", "content": book.system_prompt()}])
    system = book.system_prompt() + capability_note(Capabilities(
        search=True, page=True, signals=("light:on", "light:off", "ac:on", "ac:off"), voice_id=True,
        vision=True, topics=True, weather=True, wake=("チャッピー",)))
    cfg = Config()
    ds = dialogs(Path(a.db), cfg.N_TURNS, a.turns)
    out = open(a.out, "w", encoding="utf-8")
    res: dict[str, list[dict]] = {m: [] for m in a.modes.split(",")}
    for i, d in enumerate(ds):
        window, user = d[1:-1], d[-1]["text"]
        prev = messages(system, d[:-3], d[-3]["text"])  # 前のターンの要求 (窓は 1 つ前にずれている)
        for mode in res:
            chat(a.url, prev, a.slot, lora)  # 前の利用者発話への応答を作った直後の KV にする
            pf = []
            if mode != "base":
                ps = [""] if mode == "hist" else partials(user, a.step)  # hist: 発話開始時に履歴までだけ
                if mode == "revised":  # 仮の文字の末尾 1 字が確定で変わる
                    ps = [p[:-1] + "あ" for p in ps]
                for p in ps:
                    pf.append(prefill(a.url, open_prompt(a.url, system, window, p), a.slot, lora))
            r = chat(a.url, messages(system, window, user), a.slot, lora)
            r.update(mode=mode, i=i, chars=len(user), prefills=pf)
            res[mode].append(r)
            out.write(json.dumps(r, ensure_ascii=False) + "\n")
            out.flush()
            print(f"{i:2d} {mode:8s} ttft={r['ttft']:6.0f} clause={r['clause']:6.0f} "
                  f"prompt_n={r['prompt_n']} cache_n={r['cache_n']} prefills={[(x['prompt_n'], round(x['ms'])) for x in pf]}")
    print()
    for mode, rs in res.items():
        tt = sorted(r["ttft"] for r in rs)
        cl = sorted(r["clause"] for r in rs)
        pn = [r["prompt_n"] or 0 for r in rs]
        q = lambda v, p: v[min(len(v) - 1, int(p * len(v)))]
        print(f"{mode:8s} n={len(rs)} ttft p50={statistics.median(tt):.0f} p95={q(tt, .95):.0f} "
              f"clause p50={statistics.median(cl):.0f} p95={q(cl, .95):.0f} prompt_n p50={statistics.median(pn):.0f}")


if __name__ == "__main__":
    main()
