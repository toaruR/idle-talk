---
type: research
owner: ai
---

# Haas-ja v1.5 の sherpa-onnx int8-fast 版を haas15 (GPU)・Kanaria と比べる

2026-12-31 測定。[mikasa0231/Haas-ja-v1.5-sherpa-onnx-int8-fast](https://huggingface.co/mikasa0231/Haas-ja-v1.5-sherpa-onnx-int8-fast)
（非公式の CPU 向け変換。以下 fast）を、本番の `haas15`（公式 fp16、CUDA）と `kanaria`（q8、CPU）に並べた。

## 結論

- 普通の会話の精度は haas15 (GPU) とほぼ同じで、Kanaria より少し良い。テレビ 80 は 3 つともほぼ同じ。
- 遅延は Kanaria の約 1.6〜2.4 倍、haas15 (GPU) の約 4〜7 倍。
- 声がテレビより 3〜6dB 大きい重なりでは、3 つの中で一番誤りが少ない。同じ大きさ (0dB) では Kanaria が一番良い。空を返す問題は残る。
- 公式 int8 の CPU 版より速くはない（WSL で同じ条件。下の表）。「fast」は変換元の sherpa-onnx 版との比較。

## 結果（Windows、2 スレッド）

| データ | エンジン | CER | 完全一致 | 空 | p50 | p95 | プロセスのメモリ（ピーク） |
|---|---|---|---|---|---|---|---|
| 会話 160 | fast (CPU) | 3.7% | 98 | 0 | 333ms | 415ms | 899MB |
| 会話 160 | haas15 fp16 (GPU) | 3.5% | 100 | 0 | 78ms | 107ms | 2772MB + VRAM |
| 会話 160 | kanaria q8 (CPU) | 4.7% | 96 | 0 | 210ms | 267ms | 444MB |
| TV 80 | fast (CPU) | 12.2% | 40 | 0 | 450ms | 783ms | 1007MB |
| TV 80 | haas15 fp16 (GPU) | 11.9% | 40 | 0 | 64ms | 94ms | 2765MB + VRAM |
| TV 80 | kanaria q8 (CPU) | 11.8% | 35 | 0 | 188ms | 322ms | 482MB |

テレビの音を重ねた会話 40 発話（2026-12-18 と同じ音声。3 エンジンを並列に流したので遅延は載せない）:

| 声とテレビの差 | fast CER / 空 | haas15 CER / 空 | kanaria CER / 空 |
|---|---|---|---|
| +6dB | 4.0% / 1 | 11.0% / 3 | 7.6% / 0 |
| +3dB | 8.9% / 3 | 28.7% / 8 | 18.2% / 0 |
| 0dB | 39.2% / 9 | 67.0% / 7 | 34.0% / 0 |

物音 9 種では fast・haas15 は 0 字、kanaria は 8 字を出した。

公式 int8 との比較（WSL、2 スレッド、順番に実行）: 会話は公式 3.4%・p50 283ms、fast 3.4%・331ms。TV は公式 10.8%・342ms、fast 12.3%・370ms。

## 測り方

- リビジョン `6f056441f35d650261e86f0a9d19b65fd7419bf8`。LFS の sha256 は 3 ファイルとも一致。演算子は ai.onnx (opset 17) だけ、外部データなし。同梱の `tune.py` は読んだだけで実行していない。
- agent-sandbox で通信を切って動かしてから、Windows の `.cache/haas15-sherpa-fast/` に置いた。
- `.cache/haas15-sherpa-fastbench.py`（`tools/asr_bench.py` の計測と本番の物音・幻聴除外を使う）。cohere-venv（sherpa-onnx 2.0.4、onnxruntime 1.32.0）。`from_transducer(model_type="nemo_transducer", feature_dim=128)` が要るので、本番の `load_reazon_model`（80 次元）では読めない。同日、エンジン `haas15-cpu`（`load_haas15_cpu_model`）として足した。
- idle-talk が動いたまま（CPU 使用率 約 22〜30%）。haas15 は GPU0 の空きが足りず GPU1（同じ RTX 3060）で測った。
- fast の会話の 1 回目は p50 432ms・p95 1010ms とぶれたので測り直した値を載せた（CER は同じ）。

## 未確認

- 本物の人の声（会話 160 は合成音声）と、「うん」等の 1 秒未満の短い発話（変換元の説明では空になることがある）。
- 重なりの差が出た理由。特徴量の計算（sherpa-onnx は kaldi-native-fbank）が haas15 と違うが、確かめていない。
