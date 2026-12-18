# Haas-ASR の推論コード（写し）

- 取得元: https://github.com/third-intelligence/Haas-ASR
- コミット: `b4c7a4febb51c91ca8ec9d11e1851ae61022866c`
- ライセンス: Apache License 2.0（同じフォルダの `LICENSE`）
- 写したファイル: `ondevice/onnx/{run,decoder,boosting,__init__}.py`、`ondevice/common/{decoder,runtime,__init__}.py`
- 変更点: パッケージの外から読めるよう、`ondevice/onnx/run.py` と `ondevice/onnx/decoder.py` の
  `from ondevice.common.…` / `from ondevice.onnx.…` を相対の import（`from ..common.…` / `from .…`）にした。ほかは元のまま。
  `ondevice/common/decoder.py` の `save_decoder_weights`（モデルの書き出し用。PyTorch が要る）は idle-talk からは呼ばない。

idle-talk は `idle_talk.asr_worker.load_haas15_model` から `ondevice.onnx.run.OnnxTranscriber` だけを使う
（onnxruntime と numpy で動く。PyTorch・NeMo は要らない）。モデルは third-intelligence/Haas-ja-v1.5-ONNX。
