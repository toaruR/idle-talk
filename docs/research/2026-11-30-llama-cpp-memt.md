---
type: research
owner: ai
---

# llama.cpp-memt を idle-talk の記憶に使えるか

現行の Gemma 4 12B と公開 MemT 重みは互換性がない。Qwen に切り替えても、事実単位で管理する idle-talk の SQLite 記憶は置換できない。試すなら、SQLite を正本としたまま別の Qwen サーバーで、会話を再開したときの想起を補助する用途に限る。

## 確認した版とモデル

- llama.cpp-memt は [`60a5fc4429b6b61f9dc1ad9186e2232f8d21ce0c`](https://github.com/kabedayo/llama.cpp-memt/commit/60a5fc4429b6b61f9dc1ad9186e2232f8d21ce0c) を固定した。
- 公開 sidecar は [Hugging Face の `44abbd68`](https://huggingface.co/kabe0515/memt-Qwen3.8-27b-nf4-gguf/tree/44abbd68a0fb49bde6665e6eb1363446d9861899) の `memt.gguf`。SHA-256 `bae876379b49422ab2bcf47c23cb211e9b053a966ba1614d491adb0d384bc97f` と一致した。
- Gemma は [`idle_talk.toml`](../../idle_talk.toml) で指定された `gemma-4-12b-it-qat-q4_0.gguf` のメタデータを、Windows 上で読み取った。現在の構成では Gemma 用の画像エンコーダーと村山弁 LoRA も指定している。

| GGUF メタデータ | 現行 Gemma 4 12B | 公開 MemT sidecar |
| --- | --- | --- |
| アーキテクチャ | `gemma4` | `memt_v2_sidecar`。Qwen3.8-27B 用 |
| 隠れ次元 | 3840 | 5120 |
| クエリヘッド数 | 16 | 24 |
| KV ヘッド数 | 層によって 8 または 1 | 4 |
| K/V ヘッド次元 | フルアテンション 512、スライディング窓 256 | 256 |
| 層 | 48 層 | 記憶対象は 16 層、最大インデックス 63 |

ローダーは隠れ次元・ヘッド数・ヘッド次元を照合し、不一致を拒否する。MemT の読み書きは Qwen の計算グラフに組み込まれている。Gemma のグラフへ接続し、そのモデルに合う追加重みを用意する作業が別途必要になる。 [ローダー](https://github.com/kabedayo/llama.cpp-memt/blob/60a5fc4429b6b61f9dc1ad9186e2232f8d21ce0c/src/llama-memt.cpp#L105-L183) [Qwen のグラフ](https://github.com/kabedayo/llama.cpp-memt/blob/60a5fc4429b6b61f9dc1ad9186e2232f8d21ce0c/src/models/qwen35.cpp#L300-L344)

## sandbox-vet での実行結果

取得前に `agent-sandbox` の実行ユーザーが `agent`（UID 1001）で、sudo グループに属さずパスワードがロックされ、実効ケーパビリティが空であることを確認した。Windows のドライブは未マウントで、WSL の Windows 相互運用は無効。Git は固定 SHA を `--no-tags --no-recurse-submodules --depth=1` で bare リポジトリへ取得した。サブモジュールとシンボリックリンクがないことを確認してから `git archive` で展開した。

実行時は `bubblewrap 0.9.0` で PID、マウント、ネットワーク等の名前空間を分け、UID 1001 に全ケーパビリティを落とした。元のホーム、Windows 側マウント、WSL のドライバー・相互運用、SSH エージェント用ソケットは見えない。入力のソースと追加重みは読み取り専用。ネットワークはループバックのみで IPv4/IPv6 の経路が空であり、外部とプライベートアドレスへの接続は `ENETUNREACH` になった。

`cmake -S /src -B /build -G Ninja` で CPU 静的ビルドを構成し、`cmake --build /build --target llama --parallel 8` で `libllama.a` を作成した。サーバー、追加ツール、テスト、CUDA、OpenMP、OpenSSL、LLGuidance、KleidiAI は無効にした。検証用の `check_gemma_memt` をローダーにリンクし、同じ隔離条件で `check_gemma_memt /data/memt.gguf` を実行した。

検証プログラムは現行 GGUF から読んだ寸法を Gemma 4 のモデル定義に設定し、`llama_memt::load` に渡した。sidecar 未指定の対照では MemT は無効のまま。公開 sidecar を渡すと次のエラーで拒否された。

```text
load: MemT dims (H=5120, Q=24, G=4, D=256) do not match base model (H=3840, Q=16, G=8, Dk=256, Dv=256)
```

確認範囲は CPU ローダーの互換性判定。Gemma 本体の推論、公開 Qwen による想起、Windows/CUDA の実行は未検証。idle-talk の記憶の仕様照合では、`test_memory_reconcile.py` と `test_memory_topics.py` の 38 件、および `test_memory.py` の抽出結果・保存・話者分離等の単体テスト 8 件が通過した。

## idle-talk の記憶との違い

| idle-talk で必要な動作 | 固定版で確認した MemT の動作 |
| --- | --- |
| 話者・ペルソナ別に保存し、共有知識と区別する | 状態はサーバースロット単位。呼び出し側で `id_slot` を指定する。永続化はサーバー全体の設定と 1 個の `--memt-state-file` を共有する。コミットしたスロットの状態をそのパスに書き、再起動時は同じ状態で全スロットを初期化する。 |
| 根拠発話 ID とともに事実を保持し、個別に一覧・訂正・削除する | GGUF に学習済みブロックの状態を保存する。API は状態全体の取得・置換・初期化を提供する。事実 ID、根拠発話、1 件単位の削除は API にない。著者が測った上書きは、会話による想起結果の変更である。 |
| 保存済みの居住地を天気の話題に使う | 想起は生成結果として得る。居住地の構造化参照は idle-talk 側の DB が担う。 |
| 保存処理を発話で中断し、次のアイドル時間に再試行する | 生成と状態更新は別リクエスト。付属 UI は生成後に `memt_commit: true` を送る。現在の `LlmClient` の通常の `/v1/chat/completions` 呼び出しだけでは状態を更新しない。 |

[idle-talk の記憶仕様](../spec/specification.md#記憶-設計書-34) · [MemT の初期化](https://github.com/kabedayo/llama.cpp-memt/blob/60a5fc4429b6b61f9dc1ad9186e2232f8d21ce0c/tools/server/server-context.cpp#L1407-L1451) · [コミット時の保存](https://github.com/kabedayo/llama.cpp-memt/blob/60a5fc4429b6b61f9dc1ad9186e2232f8d21ce0c/tools/server/server-context.cpp#L4089-L4106) · [公開 API](https://github.com/kabedayo/llama.cpp-memt/blob/60a5fc4429b6b61f9dc1ad9186e2232f8d21ce0c/MEMT.md)

## Qwen を実験に使う場合

配布元の Q4_K_M は約 16.8 GB、Q8_0 は約 29.0 GB、追加重みは約 167 MB。実機で確認した RTX 3060 は 12 GiB × 2 枚。Q4_K_M の全体は 1 枚に載らず、2 枚への分割または CPU オフロードが候補になる。状態・計算バッファ・既存 Gemma の使用メモリを含めた同時運用と応答速度は未測定。MemT 有効時はフォークが投機デコードと RAM プロンプトキャッシュを無効にする。 [配布モデル](https://huggingface.co/kabe0515/memt-Qwen3.8-27b-nf4-gguf/blob/44abbd68a0fb49bde6665e6eb1363446d9861899/README.md) [サーバーの設定](https://github.com/kabedayo/llama.cpp-memt/blob/60a5fc4429b6b61f9dc1ad9186e2232f8d21ce0c/tools/server/server-context.cpp#L1090-L1103)

著者の V100 32 GB での報告では、Q8_0 は dev-200 全体で 81.5%、複数事実が混ざるケースで 60.0%。spot-20 は Q4_K_M が 15/20、Q8_0 が 16/20。idle-talk の日本語音声会話での結果は未確認。補助用途の採否には、話者をまたぐ誤想起、訂正・削除後の再出現、再起動後の想起、会話の初回応答とコミットの遅延を現行方式と比較する必要がある。 [著者の評価](https://huggingface.co/kabe0515/memt-Qwen3.8-27b-nf4-gguf/blob/44abbd68a0fb49bde6665e6eb1363446d9861899/README.md)

## Gemma 4 12B 用に学習する場合の所要時間

著者は V100 32 GB 1 枚で Qwen3.8-27B を NF4 で読み込み、本体を凍結して約 4,175 万個の追加パラメーターを学習した。公開版は 1,500 ステップ時点のチェックポイント。学習には合成会話を使い、記憶から答える損失に加えて、会話を読ませた同じモデルを教師とする蒸留と、書き込みゲートの損失を使った。確認したモデルカードとメタデータに学習の経過時間はない。公開ファイル一覧には実行・評価用コードがあり、学習エントリーポイントは見当たらない。 [学習条件](https://huggingface.co/kabe0515/memt-Qwen3.8-27b-nf4/blob/bccd69397fc96b02ea2dc7d66ca34443ecad185c/README.md) · [チェックポイント](https://huggingface.co/kabe0515/memt-Qwen3.8-27b-nf4/blob/bccd69397fc96b02ea2dc7d66ca34443ecad185c/memtv2_ckpt.json)

手元の Gemma 4 12B の村山弁 LoRA は RTX 3060 12 GiB 1 枚で 428 ステップに約 3 時間（ログの `train_runtime` は約 10,700 秒、平均約 25 秒/ステップ）。1,500 ステップを仮定すると、25 秒/ステップで 10 時間 25 分、60 秒で 25 時間、120 秒で 50 時間。これらは学習ループの時間を換算した例であり、MemT の実測や 1,500 ステップでの収束を示さない。書き込み・想起・蒸留の計算とバッチ構成が異なるため、Gemma 版の試走で速度と VRAM のピークを測る必要がある。 [LoRA の実験記録](2026-11-26-dialect-v3-handoff.md#学習開始前の環境障害)

Gemma 用の学習処理、会話データ、GGUF 変換と llama.cpp の接続は別作業。12 GiB 1 枚に収まるかは未検証で、2 枚を使う場合もモデルや処理を分割できる構成が必要になる。
