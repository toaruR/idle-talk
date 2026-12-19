---
type: research
---

# 話している間に LLM の KV キャッシュを温める (DuplexKit 風の先読み)

2026-12-19 測定。DuplexKit のデモ (ASR の文字を発話中に LLM の KV キャッシュへ書き足し、終話後の応答を速くする) を、
idle-talk の構成 (Gemma 4 12B QAT Q4_0 + 村山弁 LoRA、llama-server b11564) で試した。

## 結論

- **一番効いたのは先読みではなく `--swa-full`。** Gemma 4 は SWA (窓つき注意) の層を持ち、llama-server の既定では
  前の要求の KV を使い回すたびに checkpoint から戻すので、7 トークンの追加でも約 0.7 秒かかっていた。
  `--swa-full` で最初のトークンまでが p50 1177ms → 305ms になる。VRAM の増分は約 0.1GB (ctx 4096)。
- **先読みは `--swa-full` の上でさらに約 170ms 縮める** (305ms → 134ms)。最初の節 (TTS に渡せる所) までは 501ms → 322ms。
- **仮の文字は要らない。** 話し始めに system + 履歴まで入れれば (hist)、仮の文字まで書き足した場合 (prefill) と差は 7ms。
  利用者の発話は 30 トークンほどで、処理は数十 ms で済む。仮の文字の末尾が確定で変わっても (revised) 遅くならない。
- 前のスレッドで「1 ターンのテキストの前処理は約 50ms」としたのは、使い回しの要求の固定コスト (約 0.7 秒) を見ていなかった。

## 測り方

- `tools/prefill_bench.py`。`data/idle_talk.db` の会話から、user・ai が交互に続く 20 か所を取る。
  system は `personas.toml` の今のペルソナ (LoRA あり) + 機能の一覧、履歴は本番と同じ直近 8 件の窓 (ターンごとに 1 件ずれる)。
- 各ターンで、まず前のターンの要求を投げて「前の応答を作った直後」の KV にし、次の 4 通りで本番の要求の時間を測る。
  - base：何もしない (今の動き)
  - hist：話し始めに system + 履歴 + 開いた利用者発話の頭までを `/completion` に `n_predict: 0` で送る
  - prefill：さらに仮の文字を 6 字ずつ (1 秒ごとの仮の文字を模す) 書き足す
  - revised：prefill の仮の文字の末尾 1 字を確定と違う字にする
- 最初のトークン (ttft) と最初の節 (clause、`ClauseSplitter`) までの時間。slot は 0 に固定。
- llama-server は本番と同じ引数 (`-ngl 99 -c 4096`、LoRA、自動配置で GPU0/GPU1 に分割)。GPU1 は別のアプリが動いていた。

## 結果 (20 ターン、ms)

| 構成 | 先読み | ttft p50 | ttft p95 | 最初の節 p50 | 最初の節 p95 | 本番で処理したトークン p50 |
|---|---|---|---|---|---|---|
| 既定 | base | 1177 | 1305 | 1401 | 1659 | 231 |
| 既定 | hist | 1004 | 1090 | 1203 | 1435 | 36 |
| 既定 | prefill | 765 | 886 | 981 | 1183 | 32 |
| 既定 | revised | 755 | 821 | 966 | 1110 | 32 |
| `--swa-full` | base | 305 | 374 | 501 | 719 | 158 |
| `--swa-full` | **hist** | **134** | 193 | **322** | 608 | 31 |
| `--swa-full` | prefill | 127 | 187 | 344 | 549 | 28 |
| `--swa-full` | revised | 121 | 152 | 341 | 550 | 29 |

- 既定で prefill が hist より速いのは、最後の書き足しで固定コストを先に払うため (仮の文字を何回も送り、そのたびに約 0.7 秒)。
- 既定の構成の使い回しの要求 (同じ頭に 7〜9 トークン足す) は 1 回 540〜890ms。`--ctx-checkpoints 0` では使い回さず毎回頭から処理し、550 トークンで 470〜720ms。
  `--swa-full` では 40〜90ms (550 トークンの頭からの処理は 450〜920ms)。GPU 1 枚 (`-sm none -mg 0`) でも傾向は同じ。
- VRAM (nvidia-smi、起動後)：既定 GPU0 5519MiB・GPU1 9231〜9272MiB、`--swa-full` GPU0 5519MiB・GPU1 9326〜9328MiB。

## 実装 (opt-in)

- `[llm].swa_full = true`：Director が起動する llama-server に `--swa-full` を付ける (手動起動なら自分で付ける)。
- `[llm].prefill = true`：待機から話し始めたら、終話後に投げる要求の頭を先に入れる (`director._start_prefill`、`clients.LlmClient.prefill`)。
  終話時にまだ走っていれば 0.5 秒まで待つ。詳細は `docs/spec/specification.md`「応答パイプライン」。
- 実機の llama-server で、先読みの後の本番の要求は 10〜15 トークンだけ処理し、最初のトークンは 121〜141ms だった。

## 未確認

- idle-talk 全体 (ASR・TTS と同時) での応答遅延 (G1)。先読みは ASR (haas15、GPU0) と GPU を取り合う。
- 話者の判定で system の話者の節が替わったときの割合 (替われば使い回せない)。
- 記憶の抽出・名前の抜き出しなど別の要求が同じ slot を使ったときの影響 (slot は 4 つ、llama-server が頭の一致で選ぶ)。
