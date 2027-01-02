# idle-talk

Windows PC に常駐して、日本語で気軽に雑談できる音声アプリです。音声認識・会話・音声合成はすべて手元の PC で動きます。

![idle-talk の画面](docs/assets/webui.png)

## できること

- **話しかければ声で答えます。** AI が話している途中でも割り込めます（「うん」などの相槌では止まりません）。
- **黙っていると AI から話しかけます。** ニュースの見出しを話題にすることもあります。
- **調べないと答えられない質問は、Web で検索してから答えます。**
- **声で相手を見分けて、名前で呼びます。** 事前の登録は要りません。
- **ドラマを一緒に見ます。** 流しているタブの音を聞いて、場面の切れ目にたまに一言つぶやきます。
- **画面を一緒に見ます。** ときどき画面をのぞいて、変化があれば話しかけます。
- **人物設定（ペルソナ）と声を、画面で切り替えられます。**
- **Nature Remo mini を LAN 内で操作できます。**「照明を50%にして」「暑いから温度下げて」など、登録した赤外線信号を自然言語で送れます（[設定手順](#nature-remo-mini-を-lan-内で操作する)）。

構成: ブラウザ（マイク・再生）⇄ Director（Python）⇄ llama-server（LLM）/ AivisSpeech（声）/ ReazonSpeech（音声認識）。
設計は [docs/spec/design-idle-talk.md](docs/spec/design-idle-talk.md)、細かい動きは [docs/spec/specification.md](docs/spec/specification.md) にあります。

## 必要なもの

| もの | 用途 | 備考 |
|---|---|---|
| Windows 11 + NVIDIA GPU | LLM | 動作確認は RTX 3060 |
| Python 3.13 以上 | 本体 | |
| [llama.cpp](https://github.com/ggml-org/llama.cpp) の `llama-server` | 会話 | 同梱の設定は Gemma 4 12B（QAT Q4_0、gguf）。軽くしたいなら Qwen3.5-4B Q4_K_M |
| [AivisSpeech](https://aivis-project.com/) | 声 | idle-talk が AivisSpeech Engine を起動できます（`127.0.0.1:10101`） |
| [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) + ReazonSpeech | 音声認識（CPU） | モデルは約 680MB（Apache-2.0）。`[asr].engine = "whisper"` で faster-whisper `small`（GPU）に戻せます |
| onnxruntime-gpu + [Haas-ja-v1.0](https://huggingface.co/third-intelligence/Haas-ja-v1.0)（任意） | 音声認識（GPU） | ReazonSpeech と切り換えて使えます。誤りが少なく、感情のこもった声や文頭の「はぁ？」「えー」を落としにくい（[比較](docs/research/2026-10-31-asr-comparison-haas-ja.md)）。モデルは約 2.4GB（Apache-2.0） |
| onnxruntime + [WeSpeaker ResNet34](https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM) | 声で相手を見分ける（任意） | モデルは約 26MB（CC-BY-4.0）。無ければ見分けずに動きます |
| Chrome などのブラウザ | マイク・再生・画面 | |

## セットアップ

1. **Python パッケージを入れる**
   ```
   pip install -e .[dev]
   pip install sherpa-onnx
   ```
2. **音声認識のモデルを `data/models/reazonspeech/` に展開する**（約 680MB）
   ```
   curl -L -o reazonspeech.tar.bz2 https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-zipformer-ja-reazonspeech-2024-08-01.tar.bz2
   tar -xjf reazonspeech.tar.bz2 -C data/models
   move data\models\sherpa-onnx-zipformer-ja-reazonspeech-2024-08-01 data\models\reazonspeech
   ```
   - **（任意）Haas-ja も使うなら**、GPU 版の onnxruntime とモデルを入れる（下の「音声認識の切り換え」）。
3. **[idle_talk.sample.toml](idle_talk.sample.toml) を `idle_talk.toml` にコピーし、`[llm]` を自分の環境に合わせる**（`idle_talk.toml` は手元の設定なので git に入れない）
   ```toml
   [llm]
   server = "D:/tools/llama.cpp/llama-server.exe"
   model = "D:/models/gemma-4-12b-it-qat-q4_0.gguf"
   mmproj = "D:/models/mmproj-gemma-4-12b-it-qat-q4_0.gguf"  # 任意。画面を見る機能に使う
   ```
   - `model` を書くと、idle-talk が llama-server を起動し、落ちたら再起動します。
   - `model` を空にすると、自分で起動した llama-server（ポート `[ports].llm`）を使います。
   - `mmproj`（画像を読む部品）を書くと、ドラマモードで画面も見て、画面モードも使えます。空なら音だけです。
   - GPU が 2 枚ある場合、`main_gpu = 0` にすると GPU0 だけに載せます。`-1` だと 2 枚に分けて載ります。
4. **[idle_talk.toml](idle_talk.toml) の `[aivis]` に AivisSpeech Engine の場所を書く**
   ```toml
   [aivis]
   engine = "C:/Program Files/AivisSpeech/AivisSpeech-Engine/run.exe"
   ```
   - `idle-talk.cmd start` が先にエンジンを起動し、`stop` で止めます。
   - 空にするか、AivisSpeech アプリを先に起動しておけば、idle-talk はエンジンを起動しません。
5. **（任意）声で相手を見分けるなら、話者識別モデルを置く**
   ```
   pip install onnxruntime
   curl -L -o data/models/voxceleb_resnet34_LM.onnx https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/main/voxceleb_resnet34_LM.onnx
   ```
   `idle_talk.toml` の `[voice_id]` で `on = true` にします。

### 音声認識の切り換え（ReazonSpeech / Kanaria / Haas-ja）

Haas-ja-v1.0 は GPU で動く音声認識です。ReazonSpeech と切り換えて使えます。

1. **GPU 版の onnxruntime を入れる**（CPU 版と入れ替える。話者識別もそのまま動きます）
   ```
   pip uninstall -y onnxruntime
   pip install onnxruntime-gpu[cuda,cudnn]
   ```
   - CUDA が使えない場合は、`pip install onnxruntime-directml` でも動きます（DirectML）。
2. **モデルを `data/models/haas-ja/` に置く**（約 2.4GB）
   - 配布用に詰めたファイル（`encoder.pack.000`〜、`manifest.json` など）がある場合は、元に戻す:
     ```
     python tools/haas_pack.py unpack <詰めたファイルのフォルダ> data/models/haas-ja
     ```
     （SHA-256 で元のファイルと同じか確かめます）
   - 無い場合は、Linux / WSL2 で書き出す（1 回だけ、GPU は不要）:
     ```
     pip install "nemo-toolkit[asr]>=2.7.3,<2.8" onnx
     python tools/haas_export_onnx.py --out data/models/haas-ja
     ```
3. **切り換える**（起動中なら音声認識だけ入れ替わり、会話は止まりません）
   ```
   idle-talk.cmd asr haas     # Haas-ja にする
   idle-talk.cmd asr reazon   # ReazonSpeech に戻す
   idle-talk.cmd asr          # 今のエンジンを表示
   ```
   - 使う GPU は `[asr].gpu`（既定 0、`nvidia-smi` の番号）。重みだけで VRAM を約 2.4GB 使います。
   - 実際に GPU で動いているかは `data/asr_worker.log` の `haas on CUDAExecutionProvider` で確かめられます。
     `CPUExecutionProvider` と出たら GPU 版の onnxruntime が読めていません（CPU でも動きますが、1 発話に 1〜2 秒かかります）。

#### Haas-ja-v1.5（haas15）

[Haas-ja-v1.5 の公式 ONNX 版](https://huggingface.co/third-intelligence/Haas-ja-v1.5-ONNX)を GPU で動かします。
会話の発話で Kanaria より誤りが約 2 割少なく、1 発話の中央値は約 70ms です（[比較](docs/research/2026-12-18-haas-ja-v1.5.md)）。
推論コード（[Haas-ASR](https://github.com/third-intelligence/Haas-ASR) の一部、Apache-2.0）は `src/idle_talk/haas_asr/` に同梱しています。

1. 上と同じく GPU 版の onnxruntime を入れる。
2. モデルの `Haas-ja-v1.5-fp16/` フォルダ（約 1.3GB）を `data/models/haas-ja-v1.5-fp16/` に置く。
   ```
   hf download third-intelligence/Haas-ja-v1.5-ONNX --revision c456bae7792f550169e40c6141ce311f112795c7 --include "Haas-ja-v1.5-fp16/*" --local-dir .cache/haas15
   ```
   （`.cache/haas15/Haas-ja-v1.5-fp16` の中身を `data/models/haas-ja-v1.5-fp16` に移す）
3. `idle-talk.cmd asr haas15` で切り換える（`kanaria` で戻す）。VRAM を約 3.1GB 使います。
   - `data/asr_worker.log` に `haas15 on CUDAExecutionProvider` と出れば GPU で動いています。
   - `Haas-ja-v1.5-int8` は CPU 向けです（CUDA ではかえって遅い）。CPU で使うなら `haas15_dir` をそのフォルダにして `gpu = -1`。

#### Haas-ja-v1.5 を CPU で（haas15-cpu）

[sherpa-onnx 向けの int8 版](https://huggingface.co/mikasa0231/Haas-ja-v1.5-sherpa-onnx-int8-fast)（非公式の変換、Apache-2.0）を CPU で動かします。
VRAM を使わず、会話の誤りは haas15 とほぼ同じです。認識は Kanaria の約 1.6〜2.4 倍かかります（[比較](docs/research/2026-12-31-haas15-sherpa-fast.md)）。

1. `pip install sherpa-onnx`（reazon・kanaria を使っていれば導入済み）
2. モデル（約 680MB）を `data/models/haas-ja-v1.5-sherpa-int8-fast/` に置く。
   ```
   hf download mikasa0231/Haas-ja-v1.5-sherpa-onnx-int8-fast --revision 6f056441f35d650261e86f0a9d19b65fd7419bf8 --include "*.onnx" tokens.txt --local-dir data/models/haas-ja-v1.5-sherpa-int8-fast
   ```
3. `idle-talk.cmd asr haas15-cpu` で切り換える（`kanaria` で戻す）。下の特殊モードも `asr haas15-cpu --fallback kanaria` で使えます。

**特殊モード（haas15 + kanaria）**：haas15 は、テレビ・ドラマの声が自分の声と同じくらいの大きさで重なると、何も書かずに空を返します。
そのあいだ文字起こし・返事が止まったように見えます。特殊モードでは、haas15 が空を返した区間のうち声の多いものだけを kanaria で認識し直します。

```
idle-talk.cmd asr haas15 --fallback kanaria
```

- 通常のモードに戻すには、`--fallback` を付けずに `idle-talk.cmd asr haas15` とします（`[asr].fallback = ""`）。どちらも asr_worker だけを入れ替えます。
- `idle-talk.cmd asr` で今のモードが分かります。
- kanaria も読み込むので RAM が約 0.5GB 増えます。認識し直した区間だけ約 0.2 秒遅れます。通常のモードでは kanaria を読み込みません。
- 認識し直すたびに、`data/asr_worker.log` に `fallback kanaria <回数> (<秒>s, voiced <割合>, <ms>, text|empty; recovered <語が出た回数>/<回数>)` と出ます。
- 声の割合は Silero VAD（`data/models/silero_vad_v6.onnx`）で測ります。無ければ、空のときは毎回認識し直します。

#### Cohere Transcribe 2（試用）

torch が要るので、別の venv に入れて `[asr].python` で指します（[比較](docs/research/2026-12-13-cohere-transcribe-2-ja.md)）。

```
uv venv .cache/cohere-venv --python 3.12
uv pip install --python .cache/cohere-venv/Scripts/python.exe torch --index-url https://download.pytorch.org/whl/cu128
uv pip install --python .cache/cohere-venv/Scripts/python.exe "transformers[audio]>=5.27.0" accelerate numpy jsonschema
idle-talk.cmd asr cohere
```

- `idle_talk.toml` の `[asr]` に `python = ".cache/cohere-venv/Scripts/python.exe"`、モデルは `cohere_model`（既定は Nano、VRAM 約 1GB）。
- `data/asr_worker.log` に `cohere ... on cuda:0` と出れば GPU で動いています。

## Nature Remo mini を LAN 内で操作する

音声認識・ローカルLLM・RemoのLocal APIを使います。この機能はクラウドAPIやトークンを使いません。既存のニュース検索などの通信設定は別です。

1. `remo.example.toml` を `remo.toml` にコピーし、`host` に Remo mini の IPv4 アドレスを書きます（ルーターの接続端末一覧で確認し、DHCP予約を推奨）。`idle_talk.toml` と同じ場所に置きます。
2. Remo に向けて**実物のリモコンを押し、信号を登録**します。下記コマンドはまず現在の受信信号を読み、案内を出します。案内後に対応するボタンを押して Enter を押してください。コマンド自体は赤外線を送信しませんが、リモコンの操作で家電は動きます。
   ```powershell
   idle-talk.cmd remo learn light:on
   idle-talk.cmd remo learn light:off
   idle-talk.cmd remo learn light:level:100
   idle-talk.cmd remo learn light:level:50
   idle-talk.cmd remo learn light:up
   idle-talk.cmd remo learn light:down
   idle-talk.cmd remo learn ac:cool:26
   idle-talk.cmd remo learn ac:cool:25
   idle-talk.cmd remo learn ac:heat:24
   idle-talk.cmd remo learn ac:off
   ```
   - 必要な信号だけ登録します。照明の `level:N` は1〜100%、エアコンの `cool:N` / `heat:N` は16〜32度の0.5度刻みです。**その家電で実際に設定できる値に対応する信号だけ**登録してください。
   - エアコンは**モード・設定温度・風量・風向などをまとめた信号**です。登録時は同じ風量・風向にそろえ、最後の温度変更ボタンなどで目的の設定を送ってください。温度だけを変える場合も、登録時のほかの設定が一緒に送られます。
   - `light:up` / `light:down` は明るく／暗くするボタンを一段階分登録します。絶対の明るさボタンがない機器ではパーセント指定は使えません。オン／オフも別々の信号が必要です。電源トグルを両方の名前で登録しないでください。
   - `ac:on` は任意です。登録した時点の設定で運転する信号になり、その後の相対温度指定には使えません。代わりに「冷房26度にして」のような指定を推奨します。
3. `idle-talk.cmd remo status` で登録信号名を確認します。必要なら `idle-talk.cmd remo send ac:cool:26` などで**一度送信し、実物の動作を確認**します。
4. `remo.toml` の `on = true` にし、`idle-talk.cmd restart` で読み直します。

話し方の例:

- 「冷房を26度にして」→ `ac:cool:26` を送信。
- 続けて「暑いから温度下げて」→ 最後に送った温度から1度下げ、`ac:cool:25` を送信。
- 「照明を100%にして」、続けて「少し暗くして」→ 登録した明るさのうち一つ下の段階へ。
- 明るさが不明でも、`light:down` があれば「少し暗くして」で一段階分の信号を送信。
- 「照明を暗くできる？」など質問形の操作依頼にも対応します。「暗くする方法は？」など説明を求める質問では操作しません。
- 絶対明るさが100%しか登録されていない場合も、`light:down` があれば一段階暗くできます。
- 「エアコン消して」「電気消して」→ 対応するオフ信号を送信。

**家電の実際の状態は取得できません。**相対指定の基準はこのアプリから最後に送った設定だけで、既定15分で不明に戻ります（`state_ttl_s`、1〜3600秒）。再起動・送信失敗の後も不明に戻り、温度や明るさを推測して送りません。リモコンやNatureアプリで変更した後は「冷房26度にして」など絶対値で指定し直してください。未登録の設定は送信せず、登録を案内します。

操作の解釈はローカルLLMを使います。解釈できない・複数操作・曖昧な指示は言い直しを求めます。ドラマ・ブラウザ補正なしモード・AIからの自発発話では機器を操作しません。送信成功の返答は**Remoが信号を受け付けたこと**を表し、家電の動作確認ではありません。タイムアウト時は到達が不明なため自動再送しません。

`remo.toml`・`remo-signals.json` はGit対象外です。登録済みの信号を置き換える場合は、`remo-signals.json` の該当項目を削除して登録し直します。`--config <path>` で別の設定ファイルを指定できます（サブコマンドの前に指定）。

Local APIの仕様: [Nature公式API概要](https://developer.nature.global/) / [Local API仕様](https://local-swagger.nature.global/)。Local APIでは家電名や設定温度を直接指定できないため、受信した赤外線を設定ごとに登録して使います。

## 起動と停止

リポジトリ直下で:

```
idle-talk.cmd start     # 起動（AivisSpeech Engine・音声認識・本体をバックグラウンドで起動）
idle-talk.cmd stop      # 停止
idle-talk.cmd restart   # 再起動
idle-talk.cmd status    # 動いているかを表示
idle-talk.cmd memories  # 話者・ペルソナごとの記憶を表示
idle-talk.cmd knowledge # 全話者・全ペルソナ共通の知識を表示
idle-talk.cmd asr haas  # 音声認識を Haas-ja に切り換え（reazon で戻す）
```

起動したら、ブラウザで **http://127.0.0.1:8000/** を開きます。
HTML ファイルを直接（`file://` で）開くと接続できません。

## 画面の使い方

### 会話する

接続をオフにすると「停止中」になり、マイク・音声認識・発話・ドラマや画面の共有を停止します。サーバは動いたままなので、接続をオンにすれば再開できます。停止前に認識中だった音声は、再接続後の会話やログに追加しません。

1. 右上の **接続** をオンにし、マイクの使用を許可します。これで会話が始まります。
2. 「状態」に今の様子が出ます。

   | 表示 | 意味 |
   |---|---|
   | 待機 | 話しかけを待っています |
   | ユーザー発話中 / 終話確認中 | あなたの声を聞いています |
   | 返答準備中 | 答えを考えています |
   | AI再生中 | AI が話しています |
   | 割り込み確認中 | AI の発話中にあなたの声を拾い、音量を下げて内容を確かめています |
   | 休止 | 「休止」にチェック中か、長く操作が無かったので休んでいます |
   | 再接続中… | 本体との接続が切れました。2 秒ごとに自動でつなぎ直します |

   Web 検索中は「Web で「〜」を調べています…」と出ます。

### 設定欄

変更はすぐに効きます。ただし保存はされず、次回はまた `idle_talk.toml` の値から始まります（音量だけはブラウザが覚えます）。

| 項目 | 内容 |
|---|---|
| 休止 | AI の発話を休止します。音声認識は続きます。外すと再開します |
| 自発発話 ON | 黙っていると AI から話しかけます |
| ラジオ | 返事を待たずに、数秒おきに話し続けます |
| 沈黙秒数 | この秒数黙っていると、AI が話しかけます（10〜3600） |
| 静音開始 / 静音終了 | この時間帯は、AI から話しかけません |
| ペルソナ | AI の人物設定（性格・口調）を切り替えます（`personas.toml` に 2 人以上いるときだけ表示） |
| 声 | AivisSpeech の話者を選びます（AivisSpeech が動いているときだけ表示） |
| 音量 | AI の声の大きさ（0〜200%）。このブラウザにだけ効きます |

### ドラマを一緒に見る

開始後に押せます。ドラマを流しているタブを共有すると、AI もその音を聞きます。

- 共有の画面では「**タブの音声も共有する**」をオンにしてください。音声が無いとエラーになります。
- 画面全体をシステム音声つきで共有しても、idle-talk のタブが鳴らす AI の声は共有の音に入れません（`restrictOwnAudio`、Chrome 141 以降）。古いブラウザでは AI の声も入りますが、AI が話した内容と同じ台詞は捨てます。確実にするにはドラマのタブだけを共有してください。
- 場面の切れ目に、たまに一言つぶやきます。頻度は `[drama]` で変えられます。
- 「今の誰？」などと話しかければ、直近の台詞を踏まえて答えます。
- 台詞が 1 分（`[drama].finale_gap_s`）聞こえなくなると、見終わったとみなして全体の感想を話します。
- `[llm].mmproj` を設定していれば、一言・感想の直前に画面も 1 枚見ます。設定していなければ音だけです。
- 見ている間は、普段の自発発話と無操作による休止が止まります。
- もう一度押すか、ブラウザの「共有を停止」で終わります。

### 画面を一緒に見る

開始後に押せます。`[llm].mmproj` を設定して、LLM が画像を読めるときだけ使えます。

- 共有した画面（タブ・ウィンドウ・画面全体）を、AI が `[screen].interval_s` 秒ごとに見て一言話しかけます。
- 前に話したときから画面があまり変わっていなければ（`[screen].min_diff` 未満）、黙っています。同じページを読んでいる間は話しかけません。
- 音は聞きません。ドラマにはドラマモードを使ってください。ドラマモードとは同時に使えません。
- 見ている間は、普段の自発発話と無操作による休止が止まります。
- もう一度押すか、ブラウザの「共有を停止」で終わります。

**前面のウィンドウを自動で見る**（`[screen].follow_window = true`、Windows のみ、既定はオフ）:

- 共有はせず、そのとき前面にあるウィンドウを idle-talk が撮ります。ウィンドウを切り替えれば、AI が見るものも替わります。
- ウィンドウのタイトルも AI に渡します。ウィンドウが替わると、話す候補になります。
- 1280×720（`width`）まで細かく撮るので、画面の文字もおおむね読めます（応答は 3 秒前後）。
- 次のウィンドウは撮りません: idle-talk 自身の画面、最小化中のウィンドウ、タイトルに `exclude` の語（パスワード管理ソフトなど）を含むウィンドウ。
- 何でも撮るので、見られたくない画面があるときはオフにするか `exclude` に足してください。

### ブラウザ補正なし

開始後に押せます。マイクと AI の声を、ブラウザ（Chrome）のエコー除去などの補正に通さず、idle-talk が直接録って鳴らします。PC で動く別の音声 AI（ブラウザの ChatGPT の音声会話など）とも、スピーカーとマイクでそのまま話せます。共有はしません。

- **スピーカーで使ってください。** 相手は、スピーカーから出る AI の声を自分のマイクで聞きます。AI は、相手の声をマイクで聞きます。
- AI の声は、ブラウザではなく idle-talk がスピーカーに鳴らします。ブラウザが鳴らすと、ブラウザで動く ChatGPT のエコー除去に消されるためです。
- マイクも、ブラウザではなく idle-talk が録ります（`[pc].mic`）。ブラウザのマイクはエコー除去で、ブラウザの ChatGPT の声まで消してしまうためです。
- Python の `sounddevice` が要ります（`pip install sounddevice`）。
- マイクで聞いた発言は、`data/talk.log` に `PC:` で残ります（普段は `USER:`）。
- 話している間は、普段の自発発話・無操作による休止・相槌・名前の質問・記憶の保存が止まります。
- AI と相手は、どちらかが黙るまで話し続けます。止めるときは、もう一度押すか休止にしてください。
- 補正が無いので、AI は自分の声をマイクで拾います。AI が話している間の発言は「待って」「ストップ」などの停止語だけ聞き、ほかは捨てます。

### 呼びかけで ChatGPT と話す

`idle_talk.toml` の `[chatgpt]` で `on = true` にすると使えます。「チャッピー」と呼ぶと、ChatGPT の音声会話を始めます。

- 初回だけ、idle-talk が開く専用の Chrome のウィンドウ（`data/chatgpt-chrome` のプロファイル）で ChatGPT にログインしてください。普段の Chrome とは別なので、ログインもここで別に要ります。
- 呼びかけを聞くと、上がる 2 音が鳴って、鳴っている途中の AI の声が止まります。その後、ChatGPT の音声会話が始まります。
- 会話の間、idle-talk は聞かず話しません。画面に「ChatGPT と会話中」と出ます。この会話は履歴にも `talk.log` にも残しません。
- 誰も話さないまま 20 秒（話した後は 30 秒）経つと、ChatGPT の音声会話を終えて idle-talk に戻ります。下がる 2 音が鳴ります。ChatGPT の画面で自分で終えても戻ります。
- 呼びかけは、発話が「チャッピー」だけ（「ねえチャッピー」「チャッピーさん」も可）のときに起動します。「チャッピーで大丈夫だよ」のように文の中で言っても起動しません。
- 「チャッピー、今日の天気は？」と続けて言っても、用件は ChatGPT に届きません。音が鳴ってから話してください。
- 文字起こし・ブラウザ補正なしのモード中は、呼びかけに反応しません（テレビの声や相手の AI の声で起動しないようにするため）。
- 始められないとき（ログインしていない等）は、低い 2 音が鳴り、画面に理由が出ます。

### 会話のコツ

- AI の話を止めたいときは、「待って」「ストップ」などと言うとすぐに止まります。
- 「うん」「へえ」などの相槌なら、AI は少し音量を下げるだけで話し続けます。
- 「はい」「うん」のような 2 字だけの言葉は、AI が話した後 20 秒以内でないと聞き流します。食器の音や咳を聞き違えて反応しないためです。間が空いたら、少し長めに話しかけてください。
- 初めての声だと、2 回ほど話したあとで AI が名前を聞いてきます。答えると、以後は名前で呼びます。別人扱いされたら、同じ名前を答えれば 1 人にまとまります。

### うまくいかないとき

| 困りごと | 対処 |
|---|---|
| 画面に何も出ない・起動しない | `data/idle_talk.log` の末尾を見ます。`idle_talk.toml` の値が範囲外だと起動しません |
| 声が出ない | `data/aivisspeech.log` を見ます。`idle-talk.cmd status` で AivisSpeech が動いているか確かめます |
| 物音に反応しすぎる | `[vad].ratio` を上げます |
| 声を拾ってくれない | `[vad].ratio` を下げます |
| スピーカーだと AI 自身の声やドラマの音を拾う | 同じ内容なら捨てていますが、気になるならヘッドホンを使います |
| ドラマの一言が AI 自身の発言をなぞる | 画面全体の共有で AI の声が入っています。Chrome を 141 以降に更新するか、ドラマのタブだけを共有します |
| 「[5001]」などのエラーが出た | LLM・声・音声認識の一時的な失敗です。次に AI が話し始めると消えます |
| 「画面を一緒に見る」でエラーになる | `[llm].mmproj` を設定して再起動します |

音声認識のログは `data/asr_worker.log` にあります。

## 設定ファイル

[idle_talk.toml](idle_talk.toml) の主な項目です。各項目の説明は、ファイル内のコメントにあります。

| セクション | 内容 |
|---|---|
| `[ports]` | 各サービスのポート（画面は `web`=8000） |
| `[llm]` | llama-server とモデル、画像を読む部品（`mmproj`）、載せる GPU（`main_gpu`） |
| `[aivis]` | AivisSpeech Engine の場所。書けば idle-talk が起動・停止します |
| `[tts]` | 声の話者 ID・話速・音量など |
| `[asr]` | 音声認識のエンジン。短い言葉を聞き流す条件（`short_chars` / `short_reply_s`） |
| `[vad]` | 声の検出感度。物音に反応しすぎるなら `ratio` を上げ、声を拾わないなら下げます |
| `[spontaneous]` | 自発発話・ラジオモードの初期値 |
| `[topics]` | 話題に使うニュースの RSS。`x_trends = true` なら X のトレンドも話題にします（Yahoo! リアルタイム検索、ログイン不要） |
| `[search]` | Web 検索の有無。`realtime = true` なら X の新しい投稿も添えて答えます。on のときは、話題のニュースが尽きたら Bing ニュースで補充もします。`on = false` なら検索も補充もせず、ネットワークにも出ません |
| `[voice_id]` | 声で相手を見分ける。取り違えるなら `threshold` を上げ、同じ人を別人扱いするなら下げます |
| `[drama]` | ドラマモードで一言つぶやく間隔（`interval_s`）、場面の切れ目とみなす無音（`gap_ms`）、確認用の記録（`log_prompt` / `keep_snaps`）、ドラマ中もマイクを聞くか（`mic`。画面の「ドラマ中もマイク」でも切替） |
| `[screen]` | 画面モードで画面を見る間隔（`interval_s`）と、話すのに要る画面の変化（`min_diff`）。差はログの `screen skipped: diff` で確かめます |
| `[pc]` | ブラウザ補正なしモードで AI の声を鳴らす機器（`monitor`）とマイク（`mic`）。空なら Windows の既定の機器。モード中はブラウザのマイクを使わない |
| `personas.toml` | AI のペルソナ（名前 `name`・表示名 `label`・性格・口調。記憶はペルソナごとに分かれる）と、全員共通の話し方（トップレベルの `style_rules`）。`prompt` と `style_rules` の変更は保存すれば次の応答から効きます。人の追加・削除は再起動で画面に出ます |

## データとプライバシー

- 音声・書き起こし・画面は外部に送りません。外部に出るのは、ニュースの取得と Web 検索（検索語と読むページの URL）だけです。
- ドラマの台詞は、メモリにだけ置きます（直近 `[drama].window_s` 秒分）。
- 画面は手元の LLM にだけ渡し、使ったら捨てます。
- `[chatgpt].on` なら、専用の Chrome を remote debugging（`127.0.0.1:[chatgpt].port`）つきで開きます。この PC の他のプログラムからもそのポートで Chrome を操作できるので、信頼できない人とは共有しない PC で使ってください。ChatGPT との会話は ChatGPT 側の設定に従います。
- 次の設定をオンにすると、何を見て AI が話したかを後で確かめられるよう保存します。
  - `[drama].log_prompt = true`: AI に渡した台詞とあらすじを `data/talk.log` に残します。
  - `[drama].keep_snaps` を 1 以上にする: AI に見せた画面を、新しい方からその枚数だけ `data/snaps` に残します（画面モードも同じ）。
- 会話の履歴は `data/idle_talk.db`、発話の文字は `data/talk.log` に保存されます。消すには、これらのファイルを削除してください。
- AI が覚えた記憶は、次のコマンドで確認・削除できます（起動中でも可）。
  ```
  idle-talk.cmd memories              # 一覧
  idle-talk.cmd memories --delete ID  # 1 件削除
  idle-talk.cmd memories --clear      # 全削除
  ```
- 覚えた声と名前も、同じように確認・削除できます。声の特徴は `data/idle_talk.db` にだけ保存します（起動中に消した場合は、再起動後に効きます）。
  ```
  idle-talk.cmd speakers              # 一覧
  idle-talk.cmd speakers --delete ID  # 1 件削除
  idle-talk.cmd speakers --clear      # 全削除
  ```
- 話者の居住地を覚えると、`[search].on = true` のとき、自発発話やラジオの合間にその地域の当日の天気予報をたまにつぶやきます（約 10 回に 1 回を候補にし、同じ話者・居住地は 3 時間以上空けます）。居住地が不明・取得失敗の場合は普段の話題を続けます。
- 名前の分かった話者の居住地が未登録なら、通常の会話や自発発話の合間にたまに尋ねます（約 10 回に 1 回を候補にし、同じ話者は 1 日以上空けます）。質問への「横浜」のような短い返事や、会話中に明言された居住地は話者別に記録し、以後の天気予報に使います。
- 天気は [Open-Meteo](https://open-meteo.com/) の予報を使い、市区町村までの地名と緯度経度を送信します。出典リンクは画面に表示します。

## 開発者向け

- テスト: `pytest`（外部サービス不要）、`node --test web/tests/*.test.js`
- ソースは `src/idle_talk/`（Python）と `web/`（ブラウザ）にあります。
- 仕様は [docs/spec/specification.md](docs/spec/specification.md)、設計は [docs/spec/design-idle-talk.md](docs/spec/design-idle-talk.md) にあります。

## ライセンス

このリポジトリのコードは [MIT License](LICENSE) です。

次のものはこのリポジトリに含まれず、それぞれのライセンス・利用規約に従います。

- AivisSpeech と音声モデル（話者ごとに規約が異なり、合成音声の商用利用やクレジット表記に条件があるものがあります）
- LLM のモデル（Gemma 4・Qwen3.5 など）と llama.cpp、sherpa-onnx・ReazonSpeech（faster-whisper）
- 外部サービス（DuckDuckGo、Bing、r.jina.ai、Yahoo! リアルタイム検索、ニュースの RSS 配信元、Open-Meteo）
