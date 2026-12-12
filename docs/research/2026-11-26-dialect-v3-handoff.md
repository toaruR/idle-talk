---
type: research
owner: ai
---

# 村山弁 LoRA 第3版の Codex 引き継ぎ

Claude Code セッション `6cee6cc4-6a71-4beb-967f-8cbf753d501e`（「gemma-4-12b-it-qat-q4_0.gguf のチューニング」）から、生成済みデータとスクリプトを引き継いだ。

## 確認した停止原因

`data/dialect/v3/convert_extra.log` に Claude の5時間利用上限による失敗が記録され、未処理は63件だった。
`talklog_convert.py` はバッチ失敗後も処理を続けるため、プロセス終了コード0だけでは全件完了と判断できない。入力IDと出力IDを突き合わせ、元の場面が除外済みのペルソナ複製は未処理から除く必要がある。

## 完了した処理

- 残り63件を Codex が編集。62件は返答を追加し、名前登録の場面1件は既存の編集ルールに従って除外。
- `converted_extra.jsonl` に追記し、新規行に `editor: codex` を記録。既存1,170行は変更していない。
- `python -X utf8 tools/dialect/build_v3.py` で再集計。

| 内訳 | 件数 |
| --- | ---: |
| 雑談 | 1,023 |
| 話題カード | 700 |
| 第2版から採用 | 26 |
| 検索 | 40 |
| 合計 | 1,789 |
| train | 1,706 |
| valid | 83 |

質問終わりは82件、文数は1文359件・2文1,406件・3文22件・4文2件。

## 検証と復旧用データ

JSON・メッセージ形式、変換ID重複なし、処理対象の残り0件、既存行の保持を検証。
元の場面とペルソナ複製が train / valid をまたがないこと、および両側に完全一致する例がないことを検証した。
返答は編集したが、モデルへの効果は未検証。全件の意味・事実の正確性を保証する検証ではない。

`.cache/dialect-codex-handoff/` に追加返答 `replies.json`、処理・検証用 `finish.py`、件数と変更前後のSHA-256を含む `manifest.json` を保存した。
同ディレクトリの `before/` に追記前の `converted_extra.jsonl` と再集計前の `train.jsonl` / `valid.jsonl` を保存済み。
`finish.py` は二重追記を防ぐため再実行を拒否する。

## 次の工程

学習・GGUF変換・実機比較は未実施。
WSL の既存キャッシュにある実際の tokenizer を使い、`train_lora.py` と同じ「生成プロンプト＋返答＋終端」の形で長さを検証した。
train 1,706件・valid 83件の全件が2,048トークン以内で、長さによる除外は0件。最大は train 1,243 / valid 946トークンだった。
生成プロンプトのトークン列と全体の先頭が一致すること、全件に学習対象の返答トークンが残ることも確認した。
検証スクリプトは `.cache/dialect-codex-handoff/check-token-length.py`、結果は `token-length.json`。

### 学習開始前の環境障害

Windows からは GPU0 が RTX 3060 12GB、使用量0MiBと確認できた。
Ubuntu の学習環境には torch 2.14.1+cu130 / unsloth 2026.11.3 / transformers 5.17.0 / trl 1.15.0 とモデルキャッシュが残っていた。
第3版の出力ディレクトリとGGUFは未作成。

一方、Ubuntu 側の `/usr/lib/wsl/lib/nvidia-smi` が segmentation fault。
PyTorch の `torch.cuda.is_available()` は True だったが、`device_count()` が NVML ライブラリ読み込み中に segmentation fault となった。
WSL付属ライブラリを優先しても改善せず、診断プロセス内で NVML の台数取得を迂回しても CUDA 初期化 (`_lazy_init`) で segmentation fault が再現した。
したがって `is_available() == True` だけでは、この環境で学習できるとは判断できない。
原因は未確定であり、ドライバやWSLの特定の不具合とは断定していない。

ユーザーの了承を得て `wsl --terminate Ubuntu` を実行し、Ubuntu を起動し直した。
再起動後は `/dev/dxg` が存在したが、WSL の `nvidia-smi` は `Failed to initialize NVML: Generic operating system error` を返し、診断プロセスで NVML の台数取得を迂回しても PyTorch は CUDA GPU を0台と報告した。Windows の `nvidia-smi` では GPU0 の使用量は0 MiBだった。
WSL全体の再起動には稼働中の Docker Desktop も含まれる。`docker ps` で Goodspress の Web、phpMyAdmin、DB の3コンテナが稼働中と確認したため、Ubuntu 単体への了承の範囲で作業を止めた。Windows の既定 Python には学習用のパッケージが入っていなかった。
診断ファイルは `.cache/dialect-codex-handoff/` の `cuda-probe.py` / `check-cuda.sh` / `nvml-libs.sh`。

### WSL 全体の再起動と学習開始

ユーザーの了承を得て `wsl --shutdown` を実行した。Ubuntu で `nvidia-smi` が復旧し、CUDA を GPU0 に限定した PyTorch の行列積は 32.0 を返した。
Docker Desktop を再起動し、Goodspress の Web、phpMyAdmin、DB の3コンテナが `Up` に戻ったことを確認した。

`.cache/dialect-codex-handoff/run-training.sh` から学習を開始した。学習は1,706件を2エポック、428ステップ。初期化後のステップは約23秒で進んだ。学習ログは `.cache/dialect-codex-handoff/train-v3.log`。
環境の xformers が PyTorch と互換性がなく、Unsloth は PyTorch の attention に切り替えた。学習完了後に `train.sh` が第3版の GGUF を変換する。

### 学習コマンド

GPU0を空けた後、既存の学習手順で第2版とは別の出力先を指定する。

```bash
cd /mnt/d/vagrant/idle-talk
DATA=data/dialect/v3 OUT=~/lora/yamagata-v3 GGUF=/mnt/d/models/lora-yamagata-murayama-v3.gguf bash tools/dialect/train.sh
```

既存の変換スクリプトは今も `claude -p --model opus` を呼ぶ。今後の増量時にそのまま実行すると Claude 側の利用量を消費するため、今回の残件補完では呼び出していない。

## 第2版と第3版の応答比較

学習は428ステップ・2エポックで完了し、最終検証損失は1.176。第3版GGUFの生成と llama-server での読み込みを確認した。
同じ Gemma 4 12B QAT、GPU0、温度0.7、top-p 0.9、seed 42で、さくらとうずの計32ケースを各版で1回ずつ生成した。
既存のペルソナ、長さ調整、検索、質問を控える注記、話題カードのプロンプトを組み合わせたテキストの単発比較。全64応答は生成上限に達する前に終了した。

| 指標 | 第2版 | 第3版 |
| --- | ---: | ---: |
| 通常の雑談の平均出力トークン | 44.8 | 30.5 |
| 通常の雑談が1〜2文 | 10/12 | 12/12 |
| 通常の雑談の質問終わり（アプリ判定） | 1/12 | 1/12 |
| 質問を控える注記付きの質問終わり（アプリ判定） | 0/8 | 0/8 |
| 検索を1行で返した | 8/8 | 8/8 |
| 話題カードが1〜2文 | 3/4 | 4/4 |

第3版は短くなり、「ほんてん」「軽ぐ」「休んでけろ」などの方言表現も出た。一部では「鍋をかぐ」「ぴったんだず」のように表現が不自然で、展示の題材を本と補った例もあった。うずは第2版のほうが今回の雑談で宇宙人の設定を頻繁に持ち出した。
質問終わり判定は相手に話を促す表現のすべてを捕捉しない。検索はマーカーの生成までを評価し、検索結果や、その後の回答は検証していない。音声と複数ターンでの効果は未確認。

実行スクリプト、全応答、集計は `.cache/dialect-codex-handoff/compare.py`、`compare-replies.md`、`summarize-compare.py` に保存した。
