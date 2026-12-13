---
type: research
---

# Smart Turn v3.2 で終話判定を良くできるか

2026-12-14 測定。設計書 §9 の「終話判定：G4 の試行での早切り数で Smart Turn v3.2 と比較」を、合成音声で先に測った。
[Smart Turn v3.2](https://github.com/pipecat-ai/smart-turn)（BSD-2、Whisper Tiny のエンコーダ + 線形層、8MB の int8 ONNX、日本語を含む 23 言語）。

## 結論

- **合成音声では、固定無音（今の `T_silence` 400ms）より悪い。** 早切りが同数（39/160）になる設定（無音 300ms で判定、確率 0.7 以上、未満なら 800ms）では、終話の待ちの平均が 400 → 585ms に延びる。
- 終話と途中の間（「、」）を見分ける力が弱い。AUC 0.61（無音 200ms 時点）、0.57（300ms 時点）。0.5 で当て推量。
- 推論は CPU 1 スレッドで 1 回約 75〜80ms（特徴量込み）。公表の 12ms より遅い。
- 合成音声の「、」の抑揚は人の言いよどみより整っており、Smart Turn に不利な可能性がある。入れるか決めるには、自分の声で録って測り直す（下の「再現」）。

## 測り方

| 項目 | 内容 |
|---|---|
| データ | `tools/turn_bench_sentences.txt` の会話文 40 文（「、」で 2〜3 か所の間）を AivisSpeech の 4 話者で合成（`tools/turn_synth.py`、160 ターン）。「、」の間は `pauseLengthScale` 1.0〜3.0 で散らした（途中の間 286 か所、中央値 256ms、最大 960ms） |
| ラベル | Silero VAD で声の切れ目を探し、ファイルの途中の間を「未完」、最後の声の終わりを「終話」とした |
| 判定 | 無音が S1 ms 続いた時点までの音（最大 8 秒）で Smart Turn の確率を出す。th 以上なら終話、未満なら無音が S2 ms 続くまで待つ |
| 前処理 | 公式の `inference.py` と同じ（末尾 8 秒、足りなければ頭に 0、Whisper の 80 次元 log-mel）を numpy で書いた。`WhisperFeatureExtractor(chunk_length=8)` との差は最大 2.4e-6 |

## 結果（AivisSpeech、160 ターン）

| 方式 | 早切り | 待ち平均 | p95 |
|---|---|---|---|
| 固定 300ms | 75 | 300 | 300 |
| **固定 400ms（今）** | **39** | **400** | **400** |
| 固定 600ms | 9 | 600 | 600 |
| 固定 800ms | 2 | 800 | 800 |
| smart 200 / 0.5 / 800 | 75 | 491 | 800 |
| smart 300 / 0.5 / 800 | 50 | 564 | 800 |
| smart 300 / 0.7 / 800 | 39 | 585 | 800 |
| smart 300 / 0.7 / 1500 | 37 | 926 | 1500 |

- 終話の確率の中央値 0.79、途中の間 0.45（無音 200ms）。終話の 4 割は 0.5 未満で、S2 まで待たされた。
- 早切りの数は、固定無音を 400 → 600ms にする方が Smart Turn より安く減らせる（待ちは平均 +200ms）。
- テレビの 80 クリップ（`data/asr_bench_tv`、ナレーション）では、途中の間の確率の中央値が 0.90 と高かった。字幕の区切りが文の終わりに近いためで、未完のラベルとして使えない。

## 再現

```
curl -L -o data/models/smart-turn-v3.2-cpu.onnx https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/main/smart-turn-v3.2-cpu.onnx
python tools/turn_synth.py                       # AivisSpeech を起動しておく。data/turn_bench_aivis に 160 ファイル
python tools/turn_bench.py                       # 点ごとの確率は data/turn_bench_aivis/turn_results.csv
# 自分の声で：「、」で間を置いて読む
python tools/asr_record.py --sentences tools/turn_bench_sentences.txt --out data/turn_bench_rec
python tools/turn_bench.py --wavs data/turn_bench_rec
```
