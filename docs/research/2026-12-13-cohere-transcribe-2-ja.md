---
type: research
owner: ai
---
# Cohere Transcribe 2 を idle-talk の音声認識に使えるか

2026-12-13 測定。[Cohere Transcribe 2](https://cohere.com/ja/blog/transcribe-2)（Apache 2.0、日本語を含む 14 言語）の 2B 版と Nano（450M）を、
現行の ReazonSpeech と Haas-ja-v1.0 に並べて測った。

## 結論

- **入れ替える価値は薄い。** 精度は 2B でも ReazonSpeech とほぼ同じ（CER 10.8% → 10.5%）。Nano は少し悪い（12.1%）。
- **遅い。** 1 発話の中央値は ReazonSpeech（CPU 2 スレッド）が 221ms、2B（GPU）が 922ms、Nano（GPU）が 536ms、Nano（CPU 2 スレッド）が約 1.25 秒。G1 の ASR の予算は 200ms。
- **GPU を取り合う。** 2B のピークの VRAM は 4.07GiB で、ASR に足せる 3GiB（設計書 §1.4）を超える。Nano は 0.93GiB。
- 文の途切れや取りこぼしは ReazonSpeech より少なく、数字も算用数字で出る。ただし「揺れます」が「揺れました」、「描いた」が「描く」のように語尾の時制が変わることがある（既定の `transcript_mode="verbatim"` でも起きる）。

## 測り方

| 項目 | 内容 |
|---|---|
| データ | `data/asr_bench_tv` の TV 80 クリップ（放送字幕が正解。2026-10-14 の比較と同じ） |
| 計測 | `tools/asr_bench.py --engines reazon,haas,cohere-nano,cohere --gpu 0`。本番の `transcribe_pcm`（物音・幻聴の除外）を通す |
| Cohere | transformers 5.27.1・torch 2.11.0+cu128（専用の venv、`.cache/cohere-venv`）。`language="ja"`、bf16、RTX 3060（GPU0、LLM は止めた状態） |
| Haas-ja | 本番と同じ `HaasRecognizer`（onnxruntime-gpu、GPU0） |

## 結果

| エンジン | CER | 完全一致 | 遅延 p50 | 遅延 p95 | RTF |
|---|---|---|---|---|---|
| reazon（CPU 2 スレッド） | 10.8% | 43/80 | 221ms | 386ms | 0.041 |
| haas（GPU） | 11.9% | 36/80 | 200ms | 544ms | 0.041 |
| cohere-nano（GPU） | 12.1% | 35/80 | 536ms | 821ms | 0.099 |
| cohere 2B（GPU） | **10.5%** | **44/80** | 922ms | 1405ms | 0.165 |

- 雑音（ガウス雑音 2 秒）では、Nano・2B のどちらも空文字を返した。
- 2B が ReazonSpeech より 2 字以上よかったのは 13 クリップ。末尾に余計な語を足さない（ReazonSpeech は「描いた」「こちら」「終了」等を足した）、「火山」→「家族」のような誤りが無い、数字が字幕と同じ算用数字、の 3 つ。
- 2B が 2 字以上悪かったのは 14 クリップ。多くは、クリップの頭にかかった前の字幕の語（「湖と」「瞬間を」「警官が」）を拾ったもの。字幕の区切りで切ったクリップなので、本番の VAD 区間ではこの差は小さいはず。残りは語尾の時制・丁寧さの書き換え。
- TV クリップの正解は放送字幕で、話した言葉どおりとは限らない。Haas-ja が asr-ja-bench（2026-10-31）より悪く出たのもこのため（読み上げ・感情音声では Haas-ja が大きく上だった）。

## 導入するなら

- torch・transformers が要り、idle-talk の依存（sherpa-onnx・onnxruntime）より大きい。ONNX 版は公開されていない。
- onnxruntime-gpu と同じプロセスで使うと、onnxruntime が先に読んだ cuDNN で `import torch` が `WinError 127` になった。torch を先に読む。
- 長い区間は 35 秒を超えると静かな所で自動で切られる。ストリーミング（仮の文字）は無い。

## 再現

```
uv venv .cache/cohere-venv --python 3.12
uv pip install --python .cache/cohere-venv/Scripts/python.exe torch --index-url https://download.pytorch.org/whl/cu128
uv pip install --python .cache/cohere-venv/Scripts/python.exe "transformers[audio]>=5.27.0" soundfile numpy sherpa-onnx onnxruntime-gpu accelerate jsonschema
.cache/cohere-venv/Scripts/python.exe tools/asr_bench.py --wavs data/asr_bench_tv --engines reazon,haas,cohere-nano,cohere --gpu 0 --out .cache/asr_bench_tv_cohere.csv
```
