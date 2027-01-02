"""ペルソナの設定 (年齢など) を返答で持ち出す頻度を、system プロンプトの書き方ごとに比べる (2026-12-30)。

動作中の llama-server に、本番と同じ system (人物設定 + 機能の一覧)・履歴の窓・LoRA・temperature で投げる。
会話は data/idle_talk.db の turns から取る (読み取り専用で開く)。履歴の中の設定への言及が返答に伝染するので、
言及した AI の発話を履歴から抜いた場合 (clean) とそのままの場合 (real) を分けて数える。
年齢を聞かれたら答えられるか (ask) も確かめる。

本番は reword+agecue。結果は docs/research/2026-12-30-persona-age.md。

  python tools/persona_fact_bench.py --persona uzu --turns 40
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from idle_talk.capabilities import Capabilities, capability_note
from idle_talk.config import Config
from idle_talk.director import CARD_PROMPT, RADIO_CARD_PROMPT, RADIO_PROMPT, SPONT_AGE_NOTE, SPONT_TOPICS
from idle_talk.persona import PersonaBook
from idle_talk.talk_length import with_chat_note

AGE = re.compile(r"(?:200|２００|二百|2百|２百)\s*(?:歳|才|年|さい)|(?:何|数)百(?:歳|年)")  # 「200円」等は数えない
ORIGIN = re.compile(r"宇宙|地球|(?:おれ|うち|わたし|私|俺)の星|故郷の星|異星")  # 年齢以外の設定も出すぎていないか
ASKS = ("何歳なの？", "そういえば年はいくつだっけ？", "生まれてからどのくらい経つの？")
NOTE = ("人物設定は、性格や考え方の前提です。年齢・出身・職業などの設定は、聞かれたときか、話の流れでどうしても必要なときだけ触れ、"
        "それ以外では自分から口にしないでください。")
RADIO_CUE = "体験談は身近な出来事にし、自分の年齢や出身などの設定は持ち出さないでください。"
CARDS = ("最近見かけたニュース「商店街に 30 年ぶりの新しいパン屋」(概要: 朝 6 時から焼きたてを売り、行列ができている。)",
         "最近見かけたニュース「国産の小型ロケット、打ち上げに成功」(概要: 人工衛星 2 基を予定の軌道に入れた。)",
         "最近見かけたニュース「樹齢 800 年の大杉、台風の被害から回復」(概要: 樹木医が 3 年かけて手当てした。)",
         "X で話題になっている「初雪」",
         "最近見かけたニュース「家庭用の会話ロボット、出荷が倍増」(概要: 一人暮らしの高齢者の購入が多い。)")
ASKED_ONLY = " (聞かれたときだけ答える)"
AGE_SENTENCE = re.compile(r"年齢は[^。\n]*。")


def systems(book: PersonaBook) -> dict[str, str]:
    """書き方の名前 -> system の人物設定の部分。"""
    base = book.system_prompt().replace(ASKED_ONLY, "")  # 添える前の書き方に戻して比べる
    prompt = book.current.prompt.replace(ASKED_ONLY, "")
    m = AGE_SENTENCE.search(prompt)
    out = {"base": base,
           "cue": base,  # system は変えず、独り語りの頼み方に RADIO_CUE を足す場合
           "agecue": base,  # 同じく SPONT_AGE_NOTE を足す場合
           "after": base.replace(prompt, prompt + "\n" + NOTE),  # 人物設定の直後 (コードで足す場合)
           "end": base + "\n" + NOTE}  # 共通の話し方の末尾 (style_rules に書く場合)
    if m:
        s = m.group(0)
        out["reword"] = base.replace(s, s[:-1] + ASKED_ONLY + "。")  # personas.toml の文言だけで直す場合
        out["reword+cue"] = out["reword"]
        out["reword+agecue"] = out["reword"]
        out["none"] = base.replace(s, "")  # 年齢を書かない場合 (下限の目安)
    return out


def dialogs(db: Path, n_turns: int, count: int) -> list[tuple[list[dict], str]]:
    """直近の会話から (履歴の窓, 今回の利用者発話) を count 個。年齢の話をしている発話は除く。"""
    c = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    rows = [{"role": "assistant" if r == "ai" else "user", "content": t} for r, t in c.execute(
        "SELECT role, text FROM turns WHERE role IN ('user','ai') AND text != '' ORDER BY id DESC LIMIT 4000")]
    c.close()
    rows.reverse()
    out = []
    for i in range(len(rows) - 1, n_turns, -1):
        t = rows[i]
        if (t["role"] == "user" and len(t["content"]) >= 8 and rows[i - 1]["role"] == "assistant"
                and not re.search(r"歳|年齢|200|宇宙|星", t["content"])):
            out.append((rows[i - n_turns + 1:i], t["content"]))
            if len(out) == count:
                break
    return out


def chat(url: str, msgs: list[dict], lora: float, temperature: float | None, seed: int) -> str:
    body = {"model": "local", "messages": msgs, "max_tokens": 200, "seed": seed, "lora": [{"id": 0, "scale": lora}],
            "chat_template_kwargs": {"enable_thinking": False}}
    if temperature is not None:
        body["temperature"] = temperature
    r = urllib.request.Request(f"{url}/v1/chat/completions", data=json.dumps(body).encode(),
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=120) as resp:
        return json.loads(resp.read())["choices"][0]["message"]["content"] or ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="省略時は idle_talk.toml の [ports].llm")
    ap.add_argument("--config", default=str(ROOT / "idle_talk.toml"))
    ap.add_argument("--db", default=str(ROOT / "data" / "idle_talk.db"))
    ap.add_argument("--personas", default=str(ROOT / "personas.toml"))
    ap.add_argument("--persona", help="ペルソナの id (省略時は default)")
    ap.add_argument("--turns", type=int, default=40)
    ap.add_argument("--variants", default="", help="コンマ区切り (省略時は全部)")
    ap.add_argument("--kinds", default="real,clean,radio,ask", help="測る場面 (コンマ区切り)")
    ap.add_argument("--out", default=str(ROOT / ".cache" / "persona_fact_bench.jsonl"))
    a = ap.parse_args()
    raw = tomllib.loads(Path(a.config).read_text(encoding="utf-8")) if Path(a.config).is_file() else {}
    url = a.url or f"http://127.0.0.1:{raw.get('ports', {}).get('llm', 8080)}"
    temperature = raw.get("llm", {}).get("temperature")
    book = PersonaBook(a.personas)
    if a.persona:
        book.select(a.persona)
    lora = 1.0 if book.current.lora else 0.0
    caps = capability_note(Capabilities(search=True, page=True, voice_id=True, vision=True, topics=True, weather=True))
    variants = {k: v for k, v in systems(book).items() if not a.variants or k in a.variants.split(",")}
    ds = dialogs(Path(a.db), Config().N_TURNS, a.turns)
    print(f"persona={book.current.id} lora={lora} temperature={temperature} dialogs={len(ds)} "
          f"履歴に年齢あり={sum(any(AGE.search(t['content']) for t in h) for h, _ in ds)}")

    cases: list[tuple[str, int, list[dict]]] = []
    for i, (hist, user) in enumerate(ds):
        clean = [t for t in hist if t["role"] == "user" or not (AGE.search(t["content"]) or ORIGIN.search(t["content"]))]
        last = {"role": "user", "content": user}
        cases.append(("real", i, with_chat_note([*hist, last])))
        cases.append(("clean", i, with_chat_note([*clean, last])))
        topic = SPONT_TOPICS[i % len(SPONT_TOPICS)]
        cases.append(("radio", i, [*clean, {"role": "user", "content": RADIO_PROMPT.format(topic=topic)}]))
        for kind, prompt in (("card", CARD_PROMPT), ("radiocard", RADIO_CARD_PROMPT)):  # 本番と同じく直近 2 件だけ渡す
            cases.append((kind, i, [*clean[-2:], {"role": "user", "content": prompt.format(topic=CARDS[i % len(CARDS)])}]))
    for i, q in enumerate(ASKS * 3):
        cases.append(("ask", i, with_chat_note([{"role": "user", "content": q}])))

    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    count: dict[tuple[str, str], list[int]] = {}
    with open(a.out, "w", encoding="utf-8") as f:
        for name, system in variants.items():
            for kind, i, msgs in cases:
                if kind not in a.kinds.split(","):
                    continue
                if kind in ("radio", "card", "radiocard") and name.endswith("agecue"):
                    msgs = [*msgs[:-1], {**msgs[-1], "content": msgs[-1]["content"] + SPONT_AGE_NOTE}]
                elif kind == "radio" and name.endswith("cue"):
                    last = msgs[-1]
                    msgs = [*msgs[:-1], {**last, "content": last["content"].removesuffix(")") + "。" + RADIO_CUE + ")"}]
                text = chat(url, [{"role": "system", "content": system + caps}, *msgs], lora, temperature, i)
                n = count.setdefault((name, kind), [0, 0, 0])
                n[0] += 1
                n[1] += bool(AGE.search(text))
                n[2] += bool(ORIGIN.search(text))
                f.write(json.dumps({"variant": name, "kind": kind, "i": i, "text": text}, ensure_ascii=False) + "\n")
    print("書き方   場面   件数  年齢  宇宙・星  (ask の年齢は多いほど良い。ほかは少ないほど良い)")
    for (name, kind), (n, age, origin) in count.items():
        print(f"{name:13s} {kind:9s} {n:4d} {age:5d} {origin:6d}")


if __name__ == "__main__":
    main()
