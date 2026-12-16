---
type: research
---

# Kanaria v1.0 を idle-talk の音声認識に使えるか

2026-12-16 測定。[Parakeet-Inc/kanaria](https://huggingface.co/Parakeet-Inc/kanaria)（RNN-T 262M、日本語、Apache 2.0、ONNX）を、
現行の ReazonSpeech（k2 v2 int8）と比べた。Kanaria は ReazonSpeech k2 v2 の一部から初期化され、44,300 時間で学習している。

## 結論

- **会話の発話では大きく良い。** AivisSpeech で合成した雑談文 160 クリップで CER 10.7% → 4.7%（完全一致 65 → 96）。
  ReazonSpeech は「今日さ」「えっと」「それでね」「あのさ」等の発話の頭を落とし、ひらがなだけで書くことがあった。Kanaria ではほぼ起きない。
- **テレビの字幕クリップでは少し悪い**（10.8% → 11.8%）。悪化した 20 クリップの多くは、クリップの頭にかかった前の字幕の語
  （「湖と」「警官が」）を拾ったもので、クリップの切り方の影響（Cohere 2B と同じ傾向）。ReazonSpeech が文の前半・後半を落とした所
  （tv009・tv026・tv080）は Kanaria では出ている。語尾を「揺れます」→「揺れました」と書き換えることがある。
- **途切れなくつないだテレビの音を Silero VAD で区切った場合**（`tools/stream_bench.py --vad silero --methods segment`）：
  BGM ありで 13.7% → 12.3%、BGM なしで 12.8% → 12.7%。
- **速さは同程度。** CPU 2 スレッドで 1 発話の中央値 217ms → 239ms（TV）、182ms → 197ms（会話）。
- sherpa-onnx の `OfflineRecognizer.from_transducer` でそのまま動くので、コードを変えずに試せる
  （`[asr].model_dir` を `data/models/kanaria` にする。`_pick_onnx` が `encoder.q8.onnx` を選ぶ）。

## 測り方

| 項目 | 内容 |
|---|---|
| 取得 | リビジョン `v1.0`（コミット `fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d`）の `encoder.q8.onnx`・`decoder.onnx`・`joiner.onnx`・`tokens.txt`・`model.json` を `data/models/kanaria` に置いた。sha256 は `model.json` の値と一致 |
| 確認 | agent-sandbox（WSL）で取得し、グラフの演算子が ai.onnx と com.microsoft（ORT 標準の量子化・注意機構）だけで外部データが無いことを確かめてから、ネットワークを切って読み込んだ |
| データ | `data/asr_bench_tv`（TV 80 クリップ、放送字幕が正解）と `data/turn_bench_aivis`（AivisSpeech の雑談文 40 文 × 4 話者） |
| 計測 | `tools/asr_bench.py --engines reazon,kanaria`（本番の `transcribe_pcm` を通す） |

## 結果

| データ | エンジン | CER | 完全一致 | 遅延 p50 | 遅延 p95 |
|---|---|---|---|---|---|
| TV 80 | reazon | **10.8%** | **43/80** | 217ms | 381ms |
| TV 80 | kanaria | 11.8% | 35/80 | 239ms | 424ms |
| 会話 160 | reazon | 10.7% | 65/160 | 182ms | 223ms |
| 会話 160 | kanaria | **4.7%** | **96/160** | 197ms | 254ms |

- 会話 160 では、Kanaria が良かったのが 63 クリップ、悪かったのが 12 クリップ。
- 公式の推論コード（`examples/v1_0/python/recognize.py`）は予測ネットワークの初期文脈を `[-1, 0]`（-1 はゼロ埋め）にしており、
  sherpa-onnx は `[0, 0]`（blank）を使う。デコーダの出力は変わるが、TV 80 での CER は公式どおりで 12.0%、`[0, 0]` で 11.9% と差は無かった。

## 未確認

- 本物の人の声（マイク・部屋の響き）での精度。会話 160 は合成音声。
- 物音での出力。ReazonSpeech 向けの `asr_worker._REAZON_NOISE`（「え」「あ」「何」を語なしにする）が Kanaria にも合うか。
- FP32 のエンコーダ（`encoder.onnx`、1.03GB）。q8 しか測っていない。
