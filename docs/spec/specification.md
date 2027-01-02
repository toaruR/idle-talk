---
type: spec
---

<!-- spec-doc:last-reviewed-commit=8ab95626c75780618880c5b3b4e28d93bcae9e41 reviewed-at=2026-11-21 -->

# 仕様書

<!--
このファイルは /spec-doc コマンドが git 差分から自動で追記・更新する。
- 先頭のマーカー行は /spec-doc が「前回どのコミットまで確認したか」を記録するためのもの。
  手で編集しない（初回はマーカーなしのままでもよく、その場合 /spec-doc が初回モードで動く）
- 構成: 対象（機能 / モジュール / API / 設定 など）ごとに節を分ける
- 実装手順ではなく「何が・どう振る舞うか」（仕様・挙動・設計意図）を書く
- 文体: 1 文 1 事実。状態遷移・分岐のある流れは Mermaid 図を添える。新しい用語は末尾の「用語集」に足す
-->

本書は、実装 (`src/idle_talk/`, `web/`) が今どう動くかをまとめる。

- 設計の根拠: `docs/spec/design-idle-talk.md`
- タスク分解: `docs/plans/plan-idle-talk.json`
- 起動手順と運用フェーズの実機確認: `README.md`

## このアプリでできること

idle-talk は、PC に常駐する日本語の音声雑談アプリである。利用者は 1 人で、Windows 11 で動く。

- 利用者が話しかけると、AI が声で答える。
- AI が話している途中でも、利用者は話して止められる。
- AI は沈黙が続くと、自分から話しかける (自発発話)。
- AI は返事を求めずに話し続けることもできる (ラジオモード)。
- AI は調べないと分からない質問に、Web を検索して答える。
- AI は声で話し相手を見分け、名前で呼ぶ。
- AI は利用者と一緒にドラマを聞き、ときどき感想を言う (ドラマモード)。LLM が画像を読めれば、画面も見る。
- AI は利用者の画面をときどき見て、変化があれば一言話しかける (画面モード)。
- AI はカメラの映像をときどき見て、変化があれば一言話しかける (カメラモード)。
- AI は前面のブラウザで見ているページを読んで、感想や要約を答える。
- AI はスピーカーで鳴る別の音声 AI と話せる (ブラウザ補正なしモード)。
- AI は話さず、聞こえた声を話者のラベルつきで文字にする (文字起こしモード)。
- 利用者が「チャッピー」と呼ぶと、AI は ChatGPT の音声会話に引き渡す。
- AI の人物設定 (ペルソナ) と声は、画面で切り替えられる。

## 全体構成

```mermaid
flowchart LR
  B["ブラウザ<br/>マイク・再生・画面"] <-- WebSocket --> D["Director<br/>状態機械"]
  D --> A["ASR ワーカー<br/>音声認識"]
  D --> L["llama-server<br/>LLM"]
  D --> T["AivisSpeech<br/>音声合成"]
  D --> S[("SQLite")]
  D -. "[search].on のとき" .-> W["Web 検索<br/>ニュース検索"]
  D -.-> R["RSS Topic Worker"]
```

- Director は Python の単一イベントループで動く。
- ASR ワーカーは `[asr].engine` の認識器を使う。既定は ReazonSpeech である。同梱の `idle_talk.toml` は Haas-ja を選ぶ。
- 外部ネットワークに出るのは次の 3 つだけである。
  - RSS Topic Worker
  - `[search].on` のときの Web 検索とニュース検索 (「Web 検索」節)
  - `[search].on` のときの居住地の天気予報。Open-Meteo に市区町村までの地名と緯度経度を送る (「自発発話」節)。
- 他の通信はすべて 127.0.0.1 で閉じる。
- 音声・書き起こし・ドラマの台詞・声の特徴・画面は、外部に送らない。
- 画面はローカルの llama-server にだけ渡す。
- 利用者はヘッドホンとスピーカーのどちらでも使える。
- スピーカーからの回り込みは、2 つの仕組みで抑える。
  - ブラウザの AEC (`echoCancellation: true`)
  - 自声除外 (「割り込み判定」節)

### LLM のモデル

- `idle_talk.toml` の `[llm].model` が LLM のモデルを決める。
- 現在の設定は Gemma 4 12B (QAT Q4_0) である。
- Gemma 4 12B は GPU0 で約 7.4GB を使う。
- 思考は `enable_thinking=false` で無効にする。
- 以前の Qwen3.5-4B は方言の聞き取りに弱かった。そのため置き換えた。
- Qwen3.5-4B の行は、設定ファイルにコメントで残す。

## プロセスと起動

| プロセス | 起動 | 既定ポート | 備考 |
|---|---|---|---|
| Director | `python -m idle_talk.main` | WS 8765 / Web 8000 | 引数は下記 |
| ASR ワーカー | `python -m idle_talk.asr_worker` | 8090 (`--port`) | 127.0.0.1 固定。詳細は下記 |
| llama-server | `[llm].model` があれば Director が起動・監督する。無ければ手動 | 8080 | 起動引数は `llm_supervisor.build_llama_argv` |
| AivisSpeech | `[aivis].engine` があれば `ctl start` が起動する。無ければ手動 | 10101 | 話者 ID の既定は 888753760 |

- Director の主な引数: `--web-port`、`--data-dir` (既定 `data`)、`--pid-file`、`--llm-url` / `--tts-url` / `--asr-url`。
- llama-server の起動引数は `--jinja` と `enable_thinking=false` を含む。これで思考を無効にする。
- AivisSpeech の話者 ID は `idle_talk.toml` の `[tts].speaker` か `--speaker` で変える。
- ASR ワーカーのポート 8090 は、設計書に定義が無い。実装上の既定値である (要確認)。

### ASR ワーカー

- ASR ワーカーは、起動時に `[asr].engine` のモデルを 1 回ロードする。
- `reazon` (既定) は ReazonSpeech (sherpa-onnx) を CPU で動かす。
  - スレッド数は `[asr].threads` で決める。
  - int8 版のモデルがあれば int8 版を使う。
  - 長い音声は 25 秒ごとに切って認識する。
- `haas` は Haas-ja-v1.0 を onnxruntime で動かす (`haas_onnx`)。
  - モデルは `[asr].haas_dir` (既定 `data/models/haas-ja`) から読む。`tools/haas_export_onnx.py` の出力である。
  - エンコーダだけを ONNX で動かす。予測ネットワークと TDT デコードは numpy で計算する。NeMo は使わない。
  - エンコーダは `[asr].gpu` の GPU に載せる (既定 0)。-1 なら CPU で動かす。
  - CUDA の DLL は pip で入れたものから読む。
  - ONNX 版の認識結果は、NeMo 版と 7,025 件すべてで一致した。
  - asr-ja-bench (JSUT・JVNV・FLEURS) で、CER strict は ReazonSpeech の 7.36% から 4.79% に下がった。比較は `docs/research/2026-10-31-asr-comparison-haas-ja.md`。
- `haas15-cpu` は Haas-ja-v1.5 の sherpa-onnx int8 版 (非公式の変換) を CPU で動かす (`load_haas15_cpu_model`)。
  - モデルは `[asr].haas15_cpu_dir` (既定 `data/models/haas-ja-v1.5-sherpa-int8-fast`) から読む。`model_type="nemo_transducer"`・128 次元で読む。
  - 重なる声で空を返すことがあるので、`haas15` と同じく `[asr].fallback` が使える。
  - 会話 160 クリップで CER 3.7%・中央値 333ms (Kanaria は 4.7%・210ms)。比較は `docs/research/2026-12-31-haas15-sherpa-fast.md`。
- `cohere` は Cohere Transcribe 2 を transformers で動かす (`load_cohere_model`、2026-12-13 に試用として追加)。
  - モデルは `[asr].cohere_model` (既定 Nano `CohereLabs/cohere-transcribe-2.0-nano`)。初回に Hugging Face から取得する。
  - `[asr].gpu` の GPU に bf16 で載せる (-1 なら CPU・float32)。`language="ja"` で 1 発話ずつ認識し、`HaasModel` に包んで物音・幻聴の除外を通す。
  - torch が要るので、`[asr].python` に torch の入った venv の Python を書くと、ctl がその Python で asr_worker を起動する (相対パスは設定ファイルのフォルダから)。
  - TV 80 クリップで CER は Nano 12.1%・2B 10.5% (ReazonSpeech 10.8%)、1 発話の中央値は Nano 536ms (GPU)。比較は `docs/research/2026-12-13-cohere-transcribe-2-ja.md`。
- `idle-talk.cmd asr reazon|haas` で、`[asr].engine` を切り換える。
- `whisper` は faster-whisper `small` を CUDA/float16 で動かす。
- パッケージやモデルが無いと、ASR ワーカーは exit 2 で終わる。

### 起動・停止 (`ctl`)

- `python -m idle_talk.ctl start|stop|restart|status` で起動と停止をする。
- Windows では `idle-talk.cmd` が同じことをする。
- `ctl start` は ASR ワーカーと Director を端末から切り離して起動する。
- `[aivis].engine` があれば、`ctl start` はその前に AivisSpeech Engine を起動する (`ctl.start_aivis`)。
  - 引数は `--host 127.0.0.1 --port <[ports].tts> --no-use_gpu` (`[aivis].use_gpu = true` なら `--use_gpu`) と `--output_log_utf8` である。
  - `/version` が応答するまで最大 `ctl.AIVIS_READY_TIMEOUT_S`=90 秒待つ。Director の起動時のウォームアップと声の一覧取得に間に合わせるためである。
  - 起動に失敗しても、待ち切れなくても、Director は起動する (声が出ないだけ)。
  - 既に `[ports].tts` で応答していれば起動しない (AivisSpeech アプリを先に起動した場合など)。
  - PID を `data/aivisspeech.pid` に書く (エンジン自身は書かない)。`ctl stop` は、この PID のプロセスだけを子プロセスごと止める。
  - `ctl status` は、`/version` が応答するかで AivisSpeech の稼働も表示する。
- 二重起動は pid ロックで検出し、exit 4 で拒否する。
  - `ctl` は PID ファイル (`data/idle_talk.pid` / `data/asr_worker.pid`) の生存を確認する。
  - `asr_worker` も、`--pid-file` があれば同じ検査をする。
- 出力は `data/idle_talk.log` / `data/asr_worker.log` / `data/aivisspeech.log` に追記する。
- Director のログは INFO 以上を出す。形式は `日時 レベル ロガー名: 本文` である。

停止の流れ:

```mermaid
flowchart LR
  A["ctl stop"] --> B["data/idle_talk.stop を置く"]
  B --> C["Director が 0.5 秒ごとに検知<br/>(main.stop_watch)"]
  C --> D["Ctrl+C と同じ終了処理"]
  D --> E{"20 秒以内に<br/>終わった?"}
  E -- はい --> F["終了"]
  E -- いいえ --> G["強制終了"]
```

- 強制終了までの待ち時間は `ctl.STOP_TIMEOUT_S`=20 秒である。
- 強制終了すると、llama-server が残ることがある。
- ASR ワーカーは、待たずに強制終了する。
- Director は、起動時に残っていた停止ファイルを消す。
- 終了時 (Ctrl+C) に、`director.close()` が `run_meta` を 1 行書く。その後でストアを閉じる。

### 記憶・共有知識と声の管理 (`ctl memories` / `ctl knowledge` / `ctl speakers`)

- `ctl memories` は保存した記憶を、ペルソナ・話者 ID・名前つきで一覧にする。古い記憶は「話者未割当」と出す。
- `ctl knowledge` は人に属さない共有知識だけを一覧にする。全話者・全ペルソナ共通であり、`memories` と ID の名前空間も分ける。
- `ctl speakers` は覚えた声を一覧にする。表示は名前・文字起こしの仮名と、平均に使った発話数である。
- `ctl speakers` は声の特徴そのものを表示しない。
- いずれも `--delete ID` で 1 件、`--clear` で全件を削除する。記憶・共有知識では `deletable=1` の行だけが対象。
- いずれも起動中に使える。
- `speakers` を削除すると、その声に紐づく記憶も削除する。声の照合への反映は再起動後である。
- 声の削除では共有知識を削除しない。`Store.delete_all` は共有知識も含めて削除する。

### ログと記録

- 会話の文言は `data/talk.log` (UTF-8) に追記する。
  - 形式は `日時 USER: …` / `日時 AI: …` である。
  - ロガーは `idle_talk.talk` である。他のログには流さない。
  - 利用者の発話は、ASR の確定時に書く。
  - AI の発話は、再生を終えたチャンクだけを確定時に書く。DB の turns と同じ規則である。
  - 途中で止まった AI の発話は `AI(中断):` と書く。
  - ブラウザ補正なしモードのマイクの発話は `PC:` と書く。
  - 文字起こしモードの発話は `TEXT(始まり-終わり): 本文`、話者の切り替わりは `SPEAKER(時刻): 前 → 新` と書く。
  - ChatGPT への引き渡しは `HANDOFF: start (結果)`、呼びかけらしいが一致しなかった発話は `HANDOFF?: 本文` と書く。
- Director は、起動中 60 秒ごとに RSS / VRAM を `soak_sample` として記録する。計測に失敗しても、ログだけ残して続ける。
- `main` は CLI 引数と `idle_talk.toml` だけを使う。
- 環境変数 `LLAMA_URL` / `AIVIS_URL` / `AIVIS_SPEAKER` は、M0 計測と実機試験だけが読む。

## 設定ファイル (`idle_talk.toml`)

設定ファイルの読み方:

- Director は、起動時のカレントディレクトリから `idle_talk.toml` を読む。
- リポジトリ直下以外で起動するときは、`--config <path>` で場所を指定する。
- ファイルが無ければ、既定値で動く。
- 未知のキー・型違い・範囲外の値は、起動時に `ValueError` になる。
- 値が範囲外だと idle-talk は起動に失敗する。画面ではなく `data/idle_talk.log` の末尾で原因を見る。

起動後に読み直すかどうか:

| セクション | 読み直し |
|---|---|
| `[tts]` | 合成のたびに更新時刻を見て、変わっていれば読み直す |
| `[ports]` / `[asr]` / `[vad]` / `[spontaneous]` / `[llm]` / `[aivis]` / `[topics]` / `[search]` / `[voice_id]` / `[drama]` / `[screen]` | 起動時だけ読む (`[aivis]` は `ctl start` が読む) |
| `personas.toml` (別ファイル) | system プロンプトを作るたびに更新時刻を見て、読み直す |
| `[voice_fx]` / `[transcribe]` / `[pc]` / `[chatgpt]` | 起動時だけ読む |
| `cameras.toml` (別ファイル) | 起動時だけ読む (「カメラモード」節) |

### ポート (`[ports]`)

- `[ports]` のキーは `ws`、`asr`、`llm`、`tts`、`web` である。
  - `ws` は Director の WebSocket である。
  - `web` は `web/` の静的配信である。
- 既定値は「プロセスと起動」の表と同じである。
- `config.load_ports` が読む。`main` / `asr_worker` / M0 計測が使う。
- 値は 0〜65535 の整数でなければならない。
- 優先順位は、CLI 引数 (`--port` / `--web-port` / `--*-url`) → 設定ファイル → 既定値 の順である。
- M0 計測では、環境変数 `LLAMA_URL` / `AIVIS_URL` が設定ファイルより優先する。
- `[aivis].engine` が空のときの AivisSpeech と、監督しない llama-server は手動で起動する。`llm` / `tts` を変えたら、各サーバの待受ポートも合わせる。
- Director が起動する llama-server には、`[ports].llm` (または `--llm-url` のポート) を渡す。

### 画面の配信と `/config.json`

- `main` は `[ports].web` のポートで `web/` を 127.0.0.1 に配信する (`main.start_web`、標準ライブラリ `http.server`)。
- `/config.json` は次の項目を返す。
  - `ws_port`: WebSocket のポート
  - `ui`: 設定欄の初期値。`speaker` と `persona` を含む
  - `speakers`: 声の選択肢
  - `personas`: ペルソナの選択肢 (`[{id, name}]`)
  - `vision`: LLM が画像を読めるか (`director.drama_vision`)
  - `follow_window`: 画面モードで前面のウィンドウを撮るか (`[screen].follow_window` かつ Windows)
  - `camera_browser`: カメラモードでブラウザの Web カメラを開くか (`cameras.toml` に `url = "browser"` のソースがあるか)
- `/config.json` の中身は、要求のたびに作る。
- 声の選択肢 (`speakers`) も、要求のたびに AivisSpeech から取り直す。画面を読み込み直せば、後から足した声が出る。
- 起動中の `/config.json` は、LLM の判定より先に応答する。そのため `vision` が偽のことがある (「ブラウザ」節の接続)。
  - `vision` は LLM の起動後に決まる。そのため、ブラウザは共有の開始時に読み直す。
  - `speakers` は、AivisSpeech が後から起動しても取れるようにするためである。
- `index.html` はポート番号を持たない。`/config.json` を読んで接続する。
- URL に `?port=` があれば、`index.html` はそのポートを使う。
- 画面は http://127.0.0.1:8000/ で開く。
- `file://` で開くと Origin が `null` になる。このとき WS は 4003 で拒否される。

### 声 (`[tts]`)

エンジン (`[chibi]`):

- `[chibi].on` なら、ctl は AivisSpeech の代わりに `idle_talk.chibi_server` (chibi-tts、CPU) を `[ports].tts` で起動する。PID は同じ `aivisspeech.pid`、ログは `chibi_tts.log`。
- chibi_server は AivisSpeech と同じ `/version`・`/speakers`・`/audio_query`・`/synthesis` を返すので、`TtsClient` と `[voice_fx]` は変えない。
- 話者 ID はモデルの config の voices の順 (公開版は yamato = 0、mio = 1。`data/models/chibi-tts-morioki` は morioki = 2 も)。それ以外の ID (AivisSpeech の ID のままの設定) は `[chibi].voice` で読み、モデルに無い声なら起動時に落ちる。
- morioki は AivisSpeech の morioki を教師にして add-voice で足した (`tools/chibi_teacher.py`・`tools/chibi_addvoice.py`)。
- `pause` (`pauseLengthScale`)・`tempo_dynamics` は効かない。合成は 1 本ずつ (ロック)。torch は `[chibi].python` の Python で動く。
- 推論は `[chibi].engine` で選ぶ。`torch` は `[chibi].python` の PyTorch で、`runtime` は chibi-runtime 0.2.0 (Rust の WebAssembly) を Node.js の子プロセス (`chibi_runtime_worker.mjs`) で動かす。runtime は 1 行 1 つの JSON で 1 文ずつ合成し、波形は float32 の base64 で返す。ワーカーが落ちたら次の要求で起動し直す。モデルは GGUF (`<model_dir>/chibi-tts-<weights>.gguf`・`<yomi_dir>/chibi-yomi-<weights>.gguf`)。runtime は torch が要らないので、ctl は `[chibi].python` によらず idle-talk と同じ Python で chibi_server を起動する。
- 比較は `docs/research/2026-12-20-chibi-tts.md`。

話者:

- `[tts].speaker` が話者 ID を決める。
- 話者 ID は、AivisSpeech が声 (モデル) とスタイルの組ごとに振る整数である。
- 話者 ID は、`/audio_query` と `/synthesis` の `speaker` パラメータに渡す。
- 既定の話者 ID は 888753760 (`config.DEFAULT_SPEAKER`) である。
- 優先順位は、`--speaker` → 設定ファイル → 既定値 の順である。
- M0 計測では、環境変数 `AIVIS_SPEAKER` が設定ファイルより優先する。
- 負数・非整数・`[tts]` の未知キーは `ValueError` になる。
- 使える ID は、AivisSpeech の `GET /speakers` で確認する。
- インストールされていない ID を指定すると、合成のたびに AivisSpeech がエラーを返す。起動時には検査しない。

声パラメータ (`config.VOICE_PARAMS`、`config.load_voice`):

| `[tts]` のキー | AudioQuery のキー | 範囲 |
|---|---|---|
| `speed` | `speedScale` | 0.5〜2.0 |
| `intonation` | `intonationScale` | 0〜2 |
| `tempo_dynamics` | `tempoDynamicsScale` | 0〜2 |
| `pitch` | `pitchScale` | -0.15〜0.15 |
| `volume` | `volumeScale` | 0〜2 |
| `pause` | `pauseLengthScale` | 0 以上 |
| `pre_silence` | `prePhonemeLength` | 0 以上 |
| `post_silence` | `postPhonemeLength` | 0 以上 |

- 範囲は、AivisSpeech Engine 1.2.0 の openapi の記載に従う。
- 範囲外・非数値は `ValueError` になる。
- `TtsClient` は `/audio_query` の結果のうち、指定したキーだけを上書きする。その後 `/synthesis` に渡す。
- 指定しなかったキーは、AivisSpeech の既定値のままである。
- 出力は `clients.TTS_RATE`=24000Hz モノラルに固定する。`web/player.js` の再生レートと一致させるためである。

起動後の反映 (`main.TtsSettingsReloader`):

- `TtsSettingsReloader` は、合成のたびに設定ファイルの更新時刻を見る。
- 更新時刻が変わっていれば、話者と声パラメータを読み直す。次の発話から効く。
- 話者は、ファイルの `speaker` の値が前回と変わったときだけ反映する。声パラメータだけの編集で、画面の選択を戻さないためである。
- 不正な値は警告し、前の値を保つ。
- `--speaker` を指定したときは、ファイルの話者で上書きしない。

声のエフェクト (`[voice_fx]`、`config.load_voice_fx`、`voice_fx.apply`。2026-11-13):

- `TtsSettingsReloader.synthesize` が、合成した WAV にエフェクトを掛けてから返す。ブラウザの再生にも、ブラウザ補正なしモードのモニターにも同じ声が届く。
- `on = false` なら何もしない。各効果は既定値 (`formant = 1.0`、`ring_hz = 0`、`comb_ms = 0`) なら掛けない。
- 順は フォルマントシフト → リングモジュレーション → コムフィルタ / フランジャー。
- フォルマントシフト：STFT (1024 点、hop 256) の各フレームで、ケプストラム (次数 30) で包絡を取り出し、包絡だけを `formant` 倍に伸縮する。声の高さは変わらない。
- リングモジュレーション：`x * ((1 - ring_mix) + ring_mix * sin(2π ring_hz t))`。
- コムフィルタ：`y[n] = x[n] + comb_feedback * y[n - d]` (`d` = `comb_ms`)。共鳴の山を `1 - comb_feedback` 倍して戻す。`flanger_hz > 0` なら帰還なしで、遅れを `comb_ms`〜`comb_ms + flanger_depth_ms` で揺らす。
- 出力のピークが元より大きくなれば、元のピーク (上限 0.98) に揃える。
- 16bit モノラル以外の WAV・読めない WAV は、そのまま返す (warning)。
- 5 秒の声の処理は 0.5 秒未満 (テストで検査)。
- `[voice_fx]` も保存すれば次の発話から効く。不正な値は `[tts]` と同じく警告して前の値を保つ。起動時に不正なら `ValueError` で起動しない。

画面の「声」選択欄:

- `main` は `/config.json` を配信するときに、AivisSpeech の `GET /speakers` を取得する (`SpeakerChoices`、`TtsClient.speakers`)。
  - 取れたら覚えて、以後は取り直さない。取れるまでは要求ごとに取り直す (AivisSpeech が後から起動しても、画面を読み直せば選択欄が出る)。
  - 取得するのは talk スタイルだけである。
  - 表記は「話者 スタイル」である。
- 一覧は `/config.json` の `speakers` で渡す。初期値は `ui.speaker` (起動時の話者) で渡す。
- 一覧を取得できなければ、画面は選択欄を出さない。
- 一覧に無い ID は 5006 になる (一覧が取れていない間は検査しない)。
- 選んだ話者は、`ui` メッセージの `speaker` で届く。
- `TtsSettingsReloader.set_speaker` が、次の文の合成からその話者を使う。
- 画面での選択は保存しない。再起動すると設定ファイルの値に戻る。
- `--speaker` を指定していても、画面からは変えられる。
- 起動時に合成済みの相槌クリップは、再起動まで前の声のままである。

### 発話検出 (`[vad]`)

| キー | 既定値 | 範囲 | 意味 |
|---|---|---|---|
| `adaptive` | true | bool | 閾値を自動で決める。false なら `threshold` 固定 |
| `ratio` | 3.0 | 1 より大、100 以下 | 自動校正の閾値 = 推定した雑音 × `ratio` |
| `min_threshold` | 100 | 0 より大、32767 以下 | 自動校正の閾値の下限 |
| `threshold` | 500 | 0 より大、32767 以下 | 発話とみなすフレームの RMS (16bit PCM) |
| `onset_ms` | 100 | 20〜1000 の整数 | 閾値以上がこの長さ続いたら発話開始 |

- 自動校正では、雑音の推定がそろうまで `threshold` を使う。そろうまでは非再生フレーム 1 秒ぶん (`vad.NOISE_WARMUP_MS`) である。
- `onset_ms` は 20ms (1 フレーム) 単位に切り捨てる。
- `onset_ms` は、短い物音 (クリック・衝突音) を発話にしないためにある。
- `config.load_vad` が読み、`main` が `EnergyVad` を作る。
- 物音で発話扱いになりすぎるときは、`ratio` か `onset_ms` を上げる。
- 声を拾わないときは、`ratio` を下げる。

自動校正の動き (`vad.EnergyVad`):

- 雑音の推定:
  - `EnergyVad` は、AI 再生中でないフレームの RMS を dB で追う。
  - 静かな方へは速く追う。時定数は `NOISE_DOWN_TAU_MS`=500ms である。
  - うるさい方へはゆっくり追う。速さは `NOISE_UP_DB_PER_S`=0.5dB/秒である。
  - 発話は断続的なので、推定は雑音の床に留まる。5 秒話し続けても +2.5dB である。
  - 部屋が恒常的にうるさくなると、推定が追いつくまで時間がかかる。その間は発話区間が終わりにくい。
- 回り込みの推定:
  - `EnergyVad` は、AI 再生中のフレームの RMS を平均する。時定数は `ECHO_TAU_MS`=2 秒である。
  - 再生中の閾値は「回り込み × `ratio`」以上に上げる。
  - 回り込みの値は再生をまたいで保つ。
  - 最初の再生の数秒は、閾値が低めになり得る。自声除外と雑音判定で補う。
  - 再生中の利用者の声も、平均に入る。
- ドラマの音の回り込みの推定 (`vad.bleed`):
  - ドラマモードでタブの音が鳴っている間、`EnergyVad` はマイクの RMS を回り込みとして別に平均する。時定数は `ECHO_TAU_MS` と同じである。
  - その間の閾値は「タブの音の回り込み × `ratio`」以上に上げる。
  - タブの音はブラウザの AEC で消えない。スピーカーだと、笑い声・BGM を「はい」「ハハ」等と認識していた。
  - この間のフレームは、雑音の推定に混ぜない。静かな場面で閾値が高くなりすぎるためである。
  - 「鳴っている」は、タブの音がドラマ用 VAD の閾値を最後に超えてから `drama.BLEED_HOLD_S`=0.3 秒以内を指す (`DramaListener.sounding`)。笑い声・音楽も含む。
- 「再生中」の定義:
  - 現行 epoch の送出済みチャンクが、`finished` / `dropped` の報告待ちである間を指す。
  - Director は、上り音声を受けるたびに `vad.playing` を設定する。

### 機能別の設定 (`[asr]` / `[search]` / `[voice_id]` / `[drama]` / `[screen]` / `[transcribe]` / `[pc]` / `[chatgpt]`)

- いずれも `config.load_*` が読む。
- セクションが無ければ既定値で動く。

| セクション | キー (既定値、範囲) | 備考 |
|---|---|---|
| `[asr]` | `engine` (`reazon`) / `model_dir` (`data/models/reazonspeech`) / `threads` (2、1〜32) / `short_chars` (2、0〜10) / `short_reply_s` (20、0〜3600) / `haas_dir` (`data/models/haas-ja`) / `gpu` (0、-1〜15) | `engine` は `reazon`・`haas`・`whisper` のどれか。変えたら再起動する。`short_*` は「割り込み判定」節の短い認識結果。`short_chars`=0 で無効。`haas_dir`・`gpu` は `haas` だけが使う |
| `[search]` | `on` (false) / `engines` (`["duckduckgo","bing"]`) / `read_page` (true) / `realtime` (false) / `read_window` (true) | `engines` は空でなく、既知のエンジンだけを並べる。`on` が false なら外部に出ない。`read_window` は「見ているページ」節 |
| `[voice_id]` | `on` (false) / `model` (`data/models/voxceleb_resnet34_LM.onnx`) / `threshold` (0.6、0 と 1 を含まない) / `forget_days` (3、0〜365) / `forget_few_days` (1、0〜365) | モデルや onnxruntime が無ければ warn し、識別なしで動く。`forget_*` は「話者識別」節 |
| `[drama]` | 下表 | `log_prompt`・`mic` は bool、`window` は文字列、他は整数 |
| `[screen]` | 下表 | 「画面モード」節 |
| `[transcribe]` | `threshold` (0.45、0 と 1 を含まない) / `voice_max_s` (8、2〜60) / `vad_ratio` (2.0、1 を含まず 10 まで) / `silero_idle_reset` (true) | 「文字起こしモード」節 |
| `[pc]` | `monitor` (空) / `mic` (空) | 機器の名前 (部分一致、100 字まで)。空なら Windows の既定の機器。「ブラウザ補正なしモード」節 |
| `[chatgpt]` | `on` (false) / `phrases` (`["チャッピー"]`、2〜20 字を 1〜10 個) / `chrome` (空) / `port` (9333、1024〜65535) / `url` (`https://chatgpt.com/`) / `first_timeout_s` (20、5〜300) / `idle_timeout_s` (30、5〜600) / `max_s` (900、60〜7200) | 「ChatGPT への引き渡し」節。`url` は `https://` で始める |

- 同梱の `idle_talk.toml` は `[asr].engine`=`haas`、`[chatgpt].phrases` に聞き違いの表記 (チャピー・ジャッピー・キャッピー等) を足している。

`[drama]` のキー:

| キー | 既定値 | 範囲 | 意味 |
|---|---|---|---|
| `interval_s` | 90 | 10〜3600 | 前の一言から最低これだけ空ける (秒) |
| `gap_ms` | 2500 | 500〜30000 | 台詞がこれだけ途切れたら場面の切れ目とみなす |
| `window_s` | 180 | 30〜1800 | 台詞をメモリに置く範囲 (直近の秒数) |
| `min_chars` | 60 | 0〜2000 | 前の一言から溜まった台詞がこれ未満なら黙る |
| `ctx_chars` | 1200 | 100〜4000 | LLM に渡す台詞の上限字数 |
| `max_seg_s` | 15 | 3〜60 | 台詞の区間をこの秒数で強制的に切る |
| `finale_gap_s` | 60 | 10〜1800 | 台詞がこれだけ聞こえなければ感想を話す (秒) |
| `finale_min_chars` | 600 | 0〜20000 | 前の感想から聞いた台詞がこれ未満なら感想は言わない |
| `digest_chars` | 800 | 100〜2000 | 台詞がこれだけ溜まったらあらすじメモに要約する |
| `log_prompt` | false | bool | 一言・感想・要約で LLM に渡した台詞とメモを `talk.log` に残す |
| `mic` | true | 真偽 | ドラマモード中もマイクを聞く。偽なら聞くだけ (話しかけは聞かず、一言・感想は続ける)。画面の「ドラマ中もマイク」(`ui.drama_mic`) でも切り替える |
| `keep_snaps` | 0 | 0〜20 | 一言・感想に使った画面を `data/snaps` に残す枚数。0 なら残さない。画面モードと共通 |
| `window` | 空 | 100 字まで | 一言・感想の画面を、タイトルにこの語を含むウィンドウから撮る (Windows のみ。例 `TVTest`)。空なら使わない |

- 同梱の `idle_talk.toml` は `interval_s`=15、`gap_ms`=800、`log_prompt`=true、`keep_snaps`=3 で上書きしている。

`[screen]` のキー:

| キー | 既定値 | 範囲 | 意味 |
|---|---|---|---|
| `interval_s` | 60 | 10〜3600 | 画面を見に行く間隔 (秒)。前に見に行った時刻から数える |
| `min_diff` | 3 | 0〜100 | 前に LLM に見せた画面との差 (%) がこれ未満なら話さない |
| `follow_window` | false | bool | ブラウザで共有せず、前面のウィンドウを撮る (Windows のみ) |
| `exclude` | 空 | 空でない文字列の配列 | `follow_window` で、タイトルにこの語を含むウィンドウは撮らない |
| `width` | 1280 | 320〜1280 | `follow_window` で撮る画像の幅の上限。高さは 16:9 |
| `color_bits` | 5 | 4〜8 | `follow_window` の PNG の各色のビット数。8 なら減らさない |

- 同梱の `idle_talk.toml` は `interval_s`=15、`follow_window`=true、`exclude`=`["1Password", "Bitwarden", "KeePass"]` で上書きしている。

### ペルソナ (`personas.toml`)

ファイルの書き方:

- `personas.toml` は、設定ファイルと同じフォルダに置く (`persona.PersonaBook`)。
- `[<id>]` ごとに 1 人を書く。
  - `name`: AI 自身の名前 (省略可)。system プロンプトの先頭に「あなたの名前は「〜」です。名前を聞かれたら名乗り、呼ばれたら自分のことだと分かって」(`persona.NAME_PROMPT`) を添える
  - `label`: 画面の表示名 (省略時は `name`、それも無ければ id)。LLM には渡さない
  - `prompt`: 性格・口調・一人称
- トップレベルの `default` が、起動時のペルソナを決める。省略時は先頭のペルソナである。
- トップレベルの `style_rules` に、全ペルソナ共通の話し方を文字列で書く。最初の `[<id>]` より前に置く。省略・空文字列・空白のみなら共通ルールを付けない。文字列以外は不正とする。
- 内容が不正なら `ValueError` になる。
- ファイルが無ければ、組み込みの 1 人 (`persona.DEFAULT`、気さくな雑談相手) だけで動く。
- 画面の選択欄は、ペルソナが 2 人以上のときだけ出る。
- 同梱のペルソナは次の 3 人である。
  - `uchu` (うちゅ): 博多弁の天才宇宙人。一人称は「うち」。既定
  - `haru` (ハル): 気さくな友達
  - `shino` (シノ): 丁寧語の聞き上手

プロンプトへの使い方:

- system プロンプトは「名前の節 (`name` があるとき)」+「選んだペルソナの `prompt`」+「`personas.toml` の共通の話し方 `style_rules`」である。
- この system プロンプトを、通常応答・自発発話・ドラマの一言と感想・画面モードの一言に使う。
- 記憶の抽出と名前の抜き出しには使わない。
- 同梱の `style_rules` の中身（ファイルで編集できる）:
  - 文の数は書かない。長さは場面ごとの目安に従う (下の「返答の長さ」)。
  - 感想や連想を一言添え、ときどき話題を振る。
  - 質問する回と感想・共感・連想で終える回を自然に混ぜ、締めの質問や「教えて」「聞かせて」を毎回付け足さない。
  - 口調は人物設定に従う。履歴の口調には合わせない。
  - 箇条書きと記号を使わない。
- 声はペルソナと別である。画面の「声」(`ui.speaker`) で選ぶ。

名前の聞き違い (`misheard`、2026-11-04):

- ペルソナに `misheard` (文字列の配列) を書ける。`name` が要る。
- `misheard` は、音声認識が名前の代わりに書きがちな語である (例: うちゅ → 宇宙)。
- 書けば、名前の節の後に「あなたの名前が〇〇と書かれることがある。呼びかけならあなたのこと。聞き違いを指摘しない」を足す。
- 認識結果そのものは直さない。

LoRA (`lora`、2026-11-08):

- ペルソナに `lora = true` を書くと、`[llm].lora` の LoRA アダプタ (GGUF、例: 村山弁) をそのペルソナにだけ効かせる。
- `idle_talk.toml` は村山弁 LoRA 第3版 (`lora-yamagata-murayama-v3.gguf`) を指定する。対象はさくらと、うず。第2版に戻すときは `[llm].lora` に同じフォルダの `lora-yamagata-murayama.gguf` を指定して再起動する。
- Director は llama-server を `--lora-init-without-apply` で起動し、LoRA を読み込むだけにする。
- Director は LLM の要求ごとに `"lora": [{"id": 0, "scale": 1 または 0}]` を付ける (`PersonaBook.lora_scale`)。
- scale 1 は、今のペルソナが `lora = true` で、system にその人物設定が入る要求だけである。
- 記憶・名前の抜き出しと話題カード選びは、scale 0 で呼ぶ。
- 学習データの作成・学習・評価の道具は `tools/dialect/` にある。計画は `docs/plans/archive/2026-11-07-yamagata-lora.md`。

返答の長さ (`talk_length`、2026-11-14):

- 声は読み飛ばせないので、雑談は短くし、頼まれて答えるときだけ長くする。
- 通常応答は、初回の LLM 入力で今回の利用者発話の末尾に長さの目安を 1 つ足す (`with_chat_note`)。返答の目安が変わっても先行する履歴の KV を再利用できるようにする。
  - 既定は「1〜2 文で短く」(`CHAT_SHORT_NOTE`)。
  - 最後の利用者発話が `LONG_USER_CHARS`=40 字以上 (句読点・空白を除く)、または「なんで」「どうして」「詳しく」「どう思う」等 (`ASK_WORDS`) を含めば「3 文ほどまで」(`CHAT_LONG_NOTE`)。
- 家電操作の意図判定・検索語の補完には元の発話を渡す。検索とページ閲覧の回答には各機能の指示で長さを指定する。ページ閲覧の目安は `ANSWER_SENTENCES` (3〜5 文)。
- 話題カード・普段の自発発話は 1〜2 文で短く話しかけ、詳しい中身は利用者が興味を示してから話す。ラジオは従来どおり 3〜5 文。
- ドラマの一言・感想、画面・カメラの一言は従来どおり (それぞれのプロンプトの字数・文の数)。

日本の現在時刻 (`now_note`、2026-12-27):

- LLM は時計を持たないので、最後の利用者発話が時刻・日付の話 (`TIME_WORDS`: 「何時」「何日」「何曜日」「時間」等) のときだけ、その末尾に日本の現在時刻を足す (`with_now_note`)。検索してから答えるときも同じ。
- 時刻は PC の時計から出し、PC の時間帯の設定によらず日本時間 (UTC+9) にする。PC の時計のずれは直さない。
- system には入れない。毎分変わるので、入れると system + 履歴の KV キャッシュと発話中の先読みが無効になる。
- 履歴に残る過去の返答の時刻は使わず、足した時刻で答えるよう指示する。履歴と記憶には元の発話だけを残す。

自分の機能の一覧 (`capabilities`、2026-12-05):

- 通常応答の system に「今使えること」「今は使えないこと」の一覧を足す (`capability_note`)。自発発話・ドラマの一言・記憶の抜き出しには足さない。
- 一覧は起動時の結線と今のモードから作る (`Director._capabilities`)。声の雑談と記憶・話者識別 (`voices`)・Web 検索と X (`web_search.realtime`)・見ているページ (`page_reader`)・家電の登録名 (`remo.signals`)・ChatGPT の呼びかけ (`[chatgpt].phrases` の先頭)・ニュース/天気の話題・画面のボタンのモード (画像を読めるときだけ画面・カメラ)。
- 家電はドラマ・ブラウザ補正なしモード中は通常応答に `control` を渡さないので、「今は使えないこと」に理由のモード名つきで出す。
- 一覧に無いこと・今は使えないことは、できないと答えさせ、やったふりをさせない。「機能を教えて」にはこの一覧から答えさせる。
- 経緯：ドラマモード中に「ライトを暗くして」と言われ、家電操作は外れていたのに LLM が「一段暗ぐしてみっぺ」と操作したふりをした。別の発話では「おれはライトを直接いじれねぇ」と答え、自分の機能を知らなかった (実機 2026-12-05)。
- 長さは約 300〜500 字 (ctx 4k のうち約 300 トークン)。

切り替えと読み直し:

- 画面の「ペルソナ」は `ui.persona` を送る。次の応答から切り替わる。
- 一覧に無い id は 5006 になる。
- 切り替えても、会話の履歴は残す。
- 記憶 (`memories`) は話者とペルソナごとに分ける。発話受信時の話者 ID を `speaker_id`、抜き出し開始時のペルソナ ID を `persona` に入れ、応答には今の話者・ペルソナの記憶だけを添える。上限 `MAX_MEMORIES` もこの組み合わせごとである。`persona` が NULL の行は同じ話者の全ペルソナ共通とする。ペルソナの id を変えると記憶を引き継がない。
- `PersonaBook` は、system プロンプトを作るたびにファイルの更新時刻を見る。変わっていれば読み直す。
- そのため、`prompt` と `style_rules` の編集は再起動なしで次の応答から効く。
- 読み直した内容が不正なら warn し、前の内容を使い続ける。
- ペルソナの増減と `label` の変更は、再起動後に画面へ反映する。`/config.json` の `personas` で渡すためである。

## WebSocket プロトコル (設計書 §12.1)

### 接続制御

- Director は 127.0.0.1 にだけバインドする。それ以外を指定すると、起動時に例外になる。
- Origin のホストが `localhost` / `127.0.0.1` / `::1` 以外なら、close 4003 で拒否する。
- Origin が無い接続も拒否する。
- 接続は常に 1 本である。新しい接続が来たら、旧接続を close 4001 で閉じる (後勝ち)。
- 2 回目以降の接続では、Director が epoch を +1 して `cancel` を送る。旧音声を無効にするためである。
- `hello` の version が 1 以外なら、close 4002 になる。
- `hello` がスキーマ違反でも、close 4002 になる。
- Director は `PING_INTERVAL` (5s) ごとに `ping` を送る。
- pong の未応答が 2 回続くと、Director は切断扱い (close 1001) にする。
- 接続が切れると、Director は接続に属する処理を止める (`director._on_disconnect`)。
  - 上りの音の区間と認識待ちを捨てる。切断前の認識結果は使わない。
  - 生成・再生・相槌を取り消し、epoch を +1 する。
  - ドラマ・画面 (カメラ)・ブラウザ補正なし・文字起こしの各モードを切る。
  - Director のプロセスとサーバは残る。

### テキストメッセージ

- Director は、受信メッセージを JSON Schema (`protocol.MESSAGE_SCHEMA`) で検証する。
- スキーマ違反と不正な JSON は、`error` 5006 を返して破棄する。

| t | 方向 | 主なフィールド |
|---|---|---|
| `hello` | B→S | `version`(=1), `sample_rate`(=16000), `client_id`(1〜64 文字) |
| `playback` | B→S | `epoch`, `utterance_id`, `chunk_id`, `position_ms`(0〜600000), `state`(started/finished/dropped) |
| `ui` | B→S | `mute`, `on`, `radio`, `interval_s`(10〜3600 秒), `quiet_start` / `quiet_end`(HH:MM), `speaker`(話者 ID), `drama`(タブ共有中か), `drama_mic`(ドラマ中もマイクを聞くか), `drama_window`(共有したウィンドウの番号、u32。ウィンドウ以外は 0), `screen`(画面モード中か), `camera`(カメラモード中か), `pc`(ブラウザ補正なしモード中か), `transcribe`(文字起こしモード中か), `persona`(ペルソナ id、1〜64 文字) |
| `snap` | S→B | `id`(u32)。今の画面を 1 枚求める |
| `snap` | B→S | `id`, `jpeg`(base64、1MiB まで), `thumb`(base64、1024 字まで), `reason`(200 字まで)。映像が無い・描けなければ `jpeg` を省き、理由を `reason` に入れる |
| `ping` / `pong` | 双方向 | `ts` |
| `duck` | S→B | `epoch`, `gain`(0〜1) |
| `cancel` | S→B | `new_epoch` |
| `resume` | S→B | `epoch` |
| `state` | S→B | `state`(状態名), `muted` |
| `error` | S→B | `code`(4000〜5999), `message`(200 字以内) |

- 現行 epoch と異なる `playback` は、黙って破棄する。
- `hello` を受けると、Director は現在の `state` を 1 件送る。状態遷移が起きるまで画面が「未接続」のままになるのを防ぐためである。
- 新しい接続では、Director は送出待ち・未報告のチャンクを捨てる。
- 前の接続で再生されずに残った自発発話は、取り消す。

スキーマ外のメッセージ (S→B):

| t | フィールド | 用途 |
|---|---|---|
| `text` | `epoch`, `utterance_id`, `text` | AI 発話の各チャンク送出時に送る。今のブラウザは表示せず無視する |
| `search` | `query`, `active` | Web 検索の開始 / 終了 |
| `links` | `items: [{title, url}]` | 画面の URL 欄に出すページ |
| `transcript` | `speaker`, `text`, `ts`, `uid`(任意) | 文字起こし欄に出す 1 発話 (「画面の文字起こし欄」節) |
| `partial` | `seg`, `text` | 文字起こしモードの仮の文字 |
| `vision` | `url`(data URL), `label`, `ts` | LLM に見せた画像。画面の「AI が見た画像」に最新の 1 枚だけ出す |
| `wake` | `matched`, `text` | 呼びかけを聞いた (`matched` 真) / 呼びかけらしいが一致しなかった (偽) |
| `handoff` | `active`, `reason` | ChatGPT の音声会話への引き渡しの開始・結果・終了 |

- `text` は `MESSAGE_SCHEMA` に無い。ブラウザから受信すると 5006 になる (要確認: 設計 §12.1 への追加要否)。
- `search`・`links`・`transcript`・`vision`・`handoff` は設計書 §3.1 に記載がある。`partial` は §6.10、`wake` は §6.11 に記載がある。

### バイナリフレーム

上り (ブラウザ → Director):

- 形式は「先頭 u32 LE の連番」+「16kHz mono s16le PCM」である。
- 1 フレームは 20〜40ms である。
- 1MiB を超えるフレームと 4 byte 未満のフレームは、破棄する。
- 連番の最上位ビット (`protocol.DRAMA_FLAG`=0x80000000) は、音の出どころを表す。
  - 立っていれば、共有したタブの音 (ドラマモード) である。
  - 立っていなければ、マイクの音である。
- 連番は、マイクとタブで別々に数える。

下り (Director → ブラウザ):

- 形式は「16 byte ヘッダ」+「PCM」である。
- ヘッダは `<epoch, utterance_id, chunk_id, length>` (u32 LE × 4) である。
- 1 チャンクは最大 1MiB である。

## エラーコード (設計書 §12.2)

| コード | 種別 | 意味 |
|---|---|---|
| 4001 | WS close | 接続の置き換え (設計書の表では 4002 と意味欄が併記されている。要確認) |
| 4002 | WS close | version 不一致 / 不正な hello |
| 4003 | WS close | Origin 不許可 |
| 5001 | error | LLM のタイムアウト・停止 |
| 5002 | error | TTS の失敗・タイムアウト |
| 5003 | error | ASR の失敗 |
| 5004 | error | DB の異常 |
| 5005 | error | マイクデバイスの喪失 |
| 5006 | error | ui / playback の範囲外値、不正なメッセージ |
| exit 4 | プロセス | 二重起動 |

## 状態機械 (設計書 §4)

- 状態は 7 つある: `idle` / `user_speaking` / `eot_check` / `preparing` / `ai_playing` / `interrupt_check` / `rest`。
- 遷移は、副作用の無い純関数 `fsm.transition` が決める。
- Director は、イベントをキューで直列に適用する。
- Director は、遷移ごとに `state` メッセージを 1 件送る。

```mermaid
stateDiagram-v2
  [*] --> idle
  idle --> user_speaking: 発話開始
  user_speaking --> eot_check: 発話終了 (区間 ≥ MIN_SEG)
  user_speaking --> idle: 短すぎる区間 / 認識結果を破棄
  eot_check --> user_speaking: 発話再開
  eot_check --> preparing: 無音 ≥ T_silence
  preparing --> ai_playing: 最初の節が確定
  ai_playing --> interrupt_check: 利用者の発話を検知
  interrupt_check --> ai_playing: 物音・相槌・破棄 (resume)
  interrupt_check --> user_speaking: 割り込み (cancel)
  ai_playing --> idle: 再生完了
  idle --> rest: ミュート・無操作・連続失敗
  rest --> idle: wake
```

各遷移の詳細:

- `idle` → `user_speaking`:
  - 条件は VAD の発話開始である。ミュート中は無視する。
  - Director は ASR を開始し、記憶抽出を中断する。
  - 自発発話の準備中・再生中なら、`duck` する。取消は認識結果まで保留する。
  - 語が出れば取り消す。語が出なければ `resume` する。
- `user_speaking` → `eot_check`:
  - 条件は、区間長 `MIN_SEG` (200ms) 以上での VAD 終了である。
  - 区間が `MIN_SEG` 未満なら、雑音として破棄し `idle` へ戻る。
- `eot_check` → `preparing`:
  - 条件は、無音が `T_silence` (400ms) 以上で、終話判定が真であることである。
  - Director は ASR を確定し、LLM を呼ぶ。
  - 途中で発話が再開したら、`user_speaking` へ戻る。
- `preparing` → `ai_playing`:
  - 条件は、現行 epoch の最初の合成可能な節が確定したことである。
  - 生成中に利用者が話し始めたら、生成を取り消す。
- `ai_playing`:
  - 利用者が停止語を言ったら、即 cancel する。
  - それ以外の発話では、`duck` (gain `DUCK_GAIN`=0.2) して `interrupt_check` へ進む。
  - 再生を終えたら、履歴を確定して `idle` へ進む。
- `interrupt_check`:
  - Director は `duck` のまま認識結果を待つ。時間切れでは止めない。
  - 区間が `MIN_SEG` 未満で終わったら (物音)、`resume` して `ai_playing` へ戻る。
  - 相槌なら、認識結果を捨てて `DISCARDED` で `ai_playing` へ戻る。
  - 停止語・普通の発話なら、cancel して `user_speaking` へ進む。
- `DISCARDED` (認識結果を捨てた):
  - 捨てる理由は、ASR 失敗・幻聴・語なし・自声・ドラマの台詞の回り込み・文脈の無い短い認識結果・AI の話の途中の相槌のいずれかである。
  - 最新の区間で発話が終わっているときだけ発生する。
  - `user_speaking` / `eot_check` なら、区間を破棄して `idle` へ進む。
  - `interrupt_check` なら、`resume` して `ai_playing` へ戻る。
- `interrupt_check` の間に再生し終えた場合:
  - FSM はその完了通知を捨てる。
  - `resume` のときに、Director が完了を再確認して `idle` へ進める。
- 任意の状態 → `rest`:
  - 条件は、ミュート・無操作 `IDLE_TIMEOUT` (1800s)・連続失敗のいずれかである。
  - 生成中・再生中なら、epoch を +1 して cancel する。
  - `rest` からは wake で `idle` に戻る。

## epoch と取消 (設計書 §3.2)

- epoch は u32 の単調増加カウンタである。
- epoch は、取消が確定したときだけ +1 する。U32 の最大値の次は 0 である。
- 旧 epoch の音声チャンク・再生通知・完了通知は、すべて破棄する。
- 取消と完了が同時に起きても、旧 epoch の完了は履歴に確定しない。
- 取消は、LLM / ASR の完了を待たない。
- 通常応答・相槌・自発発話の再生と取消は、同じ経路 (`ResponsePipeline.play_utterance` / `cancel`) だけを通る。

## 割り込み判定 (設計書 §5.1)

```mermaid
flowchart TD
  A["AI 再生中に<br/>利用者の発話"] --> B{"停止語?"}
  B -- はい --> X["即 cancel"]
  B -- いいえ --> C["duck して<br/>認識結果を待つ"]
  C --> D{"語が出た?<br/>自声ではない?"}
  D -- いいえ --> R["resume<br/>(再生を続ける)"]
  D -- はい --> E{"話の途中の<br/>相槌?"}
  E -- はい --> R
  E -- いいえ --> X
```

停止語:

- 停止語 `STOP_WORDS` は「待って / 違う / ちょっと / ストップ」である。
- 判定は NFKC 正規化の後で行う。
- 停止語と一致すれば、停止語とみなす。
- 停止語を含み、長さが停止語 +2 文字以内でも、停止語とみなす。
- 停止語は、duck を経ずに cancel する。

相槌:

- 認識結果が相槌の語の繰り返しだけなら、相槌とみなす (`interrupt.is_backchannel`)。例は「うんうん」「あ、なるほどね」「へえ、そうなんだ」「確かに」「すごい」「マジか」である。
- 笑い声・咳払い (「フフフ」「コホン」) も相槌とみなす。
- 相槌なら止めず、`duck` を戻して話し続ける。通常応答・自発発話・ドラマや画面の一言で同じである。
- 認識にかかった時間は見ない。以前は `T_confirm` (400ms) 以内に限っていたが、発話の終わりと ASR を待つため、ほぼ間に合わなかった。
- 相槌は `turns`・記憶に残さない。画面の文字起こし欄、talk.log の `USER(相槌):`、events の `user_backchannel` に出す。
- AI の声の最中に始まった発話なら、`[asr].short_chars` で捨てる短い結果 (`short_reply_s = 0` のときの「うん」等) も相槌の語なら相槌として残す。
- 発話として始まらない短い声も拾う (`soft_voice.SoftVoice`、2026-12-31)。
  - 理由: `[vad].onset_ms` = 200 では、声の部分が 200ms ほどの「うん」「はい」「へえ」が発話として始まらずに消えた。
  - AI の再生中に、閾値以上が `SOFT_ONSET_MS` (100ms) 続き、`SOFT_HANGOVER_MS` (200ms) 途切れたら認識する。`SOFT_MAX_MS` (1.5 秒) を超える音は捨てる。
  - 音量も再生も変えない。相槌でなければ捨て、idle_talk.log に `soft voice discarded` と残す。
  - ドラマ・文字起こし・ブラウザ補正なしモードでは使わない。
- 相槌は、次の AI の発話 1 回だけ LLM の system に添える (`director.BC_NOTE`、新しい方から 3 つ)。話している最中の内容は変わらない。
- 相槌の後に続きを話し始めていれば、続きの認識結果で決める。
- 次のときは、相槌の語でも返事とみなして応答する。
  - AI が問いかけの節 (末尾が ? / ですか / ますか) を言い終えてから `QUESTION_REPLY_S` (1.5 秒) 以内に話し始めた。
  - 認識を待つ間に、AI が最後まで話し終えた (`short_chars` で捨てる短い結果は相槌として残す)。
- 疑問形 (末尾が ? / ？) は相槌とみなさない。停止する。
- 用件や返事になりうる語 (「いいよ」「分かった」「ありがとう」「えっと」) と、相槌に続きがある発話 (「うん、それでさ」) も相槌とみなさない。停止する。

発話が無かったとみなすもの:

- 語が無い認識結果 (英数字・かな漢字を含まない) は捨て、再生を続ける。
- ASR の失敗と幻聴も、同じく捨てて再生を続ける。雑音で止めないためである。

文脈の無い短い認識結果 (`director._out_of_context`):

- 対象は、句読点・空白を除いて `[asr].short_chars` (2) 字以下の認識結果である。
- 次のどちらかなら使う。
  - AI の声の最中に始まった発話である。
  - AI の声を最後に再生してから `[asr].short_reply_s` (20 秒) 以内である。
- それ以外は語なしとして捨てる。`events` に `short_discarded` を記録する。
- 「AI の声を再生した時刻」は、`playback` を受けるたびに更新する。応答・自発発話・一言・相槌のすべてを含む。
- 理由: ReazonSpeech は食器・咳を「はい」「誰」「ハハ」と聞き違える。Silero VAD の声らしさと ASR の確信度では、本物の短い返事と見分けられなかった。
- そのため、何もないところに 2 字だけ話しかけても応答しない。
- `short_reply_s` = 0 なら、AI の声の最中も含めて常に捨てる (割り込みにせず再生に戻る)。
  - 理由: ニュースや自発発話で AI が話し続けると「20 秒以内」が常に成り立ち、「ハハ」「フッ」「私」が割り込みになって取消が連鎖した (実機 2026-10-17)。
  - 代わりに「うん」「いや」等の 2 字の返事・訂正も聞き流す。

出だしの区間の継ぎ足し (`Ingress.hold`、2026-10-19):

- 発話が VAD で 2 区間に割れ、出だしの 1 字だけの区間が捨てられると、最初の何語かが欠けた。
- そのため、`MIN_SEG` 未満・幻聴・語なし・文脈の無い短い結果で捨てた区間は残しておく。
- 捨てた区間の終わりから `ingress.JOIN_GAP_MS`=1 秒以内に次の区間が始まれば、その頭に足して認識し直す。
- 自声・ドラマ・ブラウザ補正なしの回り込みで捨てた区間は足さない。AI の言葉が混ざるためである。
- 次の区間を認識に出した後で捨てると決まった区間は、足せない。

自声除外:

- 対象は、AI 再生中 (自発発話を含む) に始まった発話である。
- 認識結果から句読点・空白を除く。それが直近の AI 発話本文の部分文字列なら、自分の声とみなして捨てる。
- 捨てたときは、応答も取消もしない。再生を続ける。
- 捨てたときは、`events` に `echo_suppressed` を記録する。
- 言い換えと部分的な誤認識は、検出できない。
- 短い語が偶然一致すると、利用者の発話を捨てることがあり得る (要確認)。

強い発話:

- 次のどちらかを満たす発話を、強い発話とする。
  - 確認窓の終わりまで続く。
  - AI の平均音量の `STRONG_UTT.volume_ratio` (2.0) 倍以上である。

## 応答パイプライン (設計書 §3.3 / §4.3)

```mermaid
flowchart LR
  A["発話区間"] --> B["ASR<br/>(別スレッド)"]
  B --> C["LLM<br/>(ストリーム)"]
  C -- "節ごと" --> D["TTS<br/>(1 文ずつ直列)"]
  D --> E["下りチャンク"]
  E --> F["ブラウザで再生"]
  F -- "playback 報告" --> E
```

LLM と TTS:

- Director は、LLM の出力をストリーミングで受ける。
- 句点・読点などで最初の合成可能な節が確定したら、その節を TTS に渡す。
- TTS は 1 文ずつ直列に合成する。
- 応答の生成上限は `clients.LLM_MAX_TOKENS`=300 である。検索・ページの答え (3〜5 文) まで収まる。
- LLM の SSE チャンクは、`delta.content` が null でも受け付けて読み飛ばす。llama-server は最初のチャンクで null を送るためである。
- LLM 要求の `content` は、文字列か部品の配列である (`clients.LLM_REQ_SCHEMA`)。
  - 部品は `{type: "text", text}` か `{type: "image_url", image_url: {url}}` である。
  - `url` は `data:image/` で始まらなければならない。

発話中の先読み (`[llm].prefill`、既定オフ、2026-12-19):

- 利用者が待機から話し始めたら (FSM の行 1)、Director は終話後に最初に LLM へ渡す頭 (system + 履歴 + 開いたままの利用者発話) を、生成せずに llama-server の KV キャッシュへ入れる (`director._start_prefill`)。
  - 頭は `_respond` と同じ組み立て (`_chat_messages` + `pipeline.first_messages`: 家電操作の注意・リンク・検索の指示) で、履歴の窓は今回の発話が入って 1 件ずれるので古い方を 1 件落とす。長さの目安と現在時刻は最後の利用者発話に付くので頭は変わらない。
  - `clients.LlmClient.prefill` は `/apply-template` に印 (`PREFILL_MARK`) の利用者発話を足して通し、印の前で切った文字列を `/completion` に `n_predict: 0`・`cache_prompt: true`・本番と同じ LoRA の強さで送る。
  - 終話時に先読みがまだ走っていれば `PREFILL_WAIT_S` (0.5 秒) まで待ってから本番を投げる (並べて投げると別の slot で頭から処理される)。先読みの失敗は無視する。
  - 自発発話の生成中・文字起こし・引き渡し中は先読みしない。話者の判定で相手が替わる (system の話者の節が変わる) と使い回せず、普段どおりの速さになる。
  - 仮の文字 (認識途中の発話) までは入れない。`--swa-full` なら、履歴まで入れれば最初のトークンは約 130ms で、仮の文字まで入れても差は約 7ms だった (`docs/research/2026-12-19-llm-prefill.md`)。
- `[llm].swa_full` (既定オフ) は llama-server に `--swa-full` を付ける。Gemma 4 は SWA (窓つき注意) の層を持ち、既定では KV を巻き戻すたびに保存した状態 (checkpoint) から戻すため、使い回しの要求でも約 0.7 秒かかった。全長で持つと 1 枚あたり VRAM 約 +0.1GB (ctx 4096) で、使い回しは 40〜90ms になる。

タイムアウト `HTTP_TIMEOUT`:

| 相手 | 時間 | 超えたとき |
|---|---|---|
| LLM | 最初のトークン 5s、全体 20s | 5001 |
| TTS | 1 文 6s | 5002。その文を飛ばし、次の文へ続ける |
| ASR | 区間長 ×2 + 2s | 5003。その発話を破棄する |

- TTS の 1 文は以前 3s だった。ドラマ視聴中は台詞の認識と合成が CPU を取り合い、長めの 1 文が 4.4 秒かかって飛ばされたため 6s に延ばした。
- ASR のソケットのタイムアウトと接続断も、`AsrTimeout` / `AsrFailed` に変換する。
- Ingress は、ASR のどの失敗も握り、その発話だけを捨てる。WS の接続は保つ。

ASR の実行:

- Director は、ASR を単一ワーカースレッド (`director._offload_asr`) で区間順に実行する。
- 結果はイベントループに戻して処理する。
- 認識中も、再生通知・音声送出・LLM・TTS は止まらない。
- 後続の区間の認識待ちがあるときは、終話 (SILENCE) を最後の区間の結果で確定する。
- 割り込みの認識が `T_confirm` を超えて返っても、Director はそれまで `duck` のまま待つ。
  - 語が出れば、取り消してその発話に応答する。
  - 捨てられた (失敗・幻聴・語なし・自声) ときは、再生を続ける。

ASR の幻聴除外:

- `no_speech_prob` > 0.6 のセグメントは捨てる。
- `compression_ratio` > 2.4 のセグメントも捨てる。
- 境界値ちょうどは採用する。
- ReazonSpeech は `no_speech_prob` を出さない。そのため 0 とする。
- ReazonSpeech の `compression_ratio` は、本文から計算する。定義は faster-whisper と同じ (UTF-8 長 / zlib 圧縮長) である。
- 語が出ない結果は、セグメントを返さない。
- 1 音 (+促音・長音・小書き・句読点) だけの結果も返さない。例は「え」「あっ」「何」である。物音の聞き違いだからである。
- 「うん」など 2 音以上は残す。

LLM の停止と再起動:

- LLM が停止したら、Director は定型句に縮退する。
  - 定型句は 2 種類からランダムに 1 つ選ぶ。何も話す前に失敗したら言い直しを頼む一言 (`fallback_start`)、途中まで話してから失敗したら締めの一言 (`fallback_end`) にする。「ちょっと調べてみるね。」等のお知らせは話したに数えない。`personas.toml` のトップレベルで共通の一覧、各ペルソナの表で上書きできる (無ければ `persona.FALLBACK_START` / `FALLBACK_END`)。
- llama-server は `LLM_RETRY` に従って再起動する。
  - バックオフは 1s → 2s → 4s である。
  - 600s の窓の中で最大 3 回まで再起動する。
  - 4 回目は再起動しない。Director を休止 (`rest`) に移し、警告ログを出す。
- 再起動が働くのは、Director が llama-server を起動した場合だけである。
- `idle_talk.toml` の `[llm]` のキー: `server` (実行ファイル)、`model` (gguf パス)、`ngl`、`ctx`、`main_gpu`、`mmproj`、`image_max_tokens`、`lora`、`swa_full`・`prefill` (「応答パイプライン」の発話中の先読み)、`cache_ram` (プロンプトキャッシュの上限 MiB。llama-server の `--cache-ram`。既定 -1 は渡さず llama-server の既定 8192。`--swa-full` では 1 件 200〜340MiB で、8192 だと llama-server の RAM が約 19GB になった。2026-12-20)、`temperature` (生成のランダムさ、0〜2。すべての LLM 要求に付ける。既定は送らず、モデルの既定 (Gemma 4 は 1.0)。1.0 だと村山弁 LoRA の文が崩れやすく、0.4 で減った。変更は再起動で効く。`docs/research/2026-12-27-dialect-temperature.md`)、`cache_type` (KV キャッシュの型。`"f16"`・`"q8_0"`・`"q4_0"` のどれかで、K・V の両方に `-ctk` / `-ctv` で渡す。既定は空で渡さず、llama-server の既定 f16。`"q8_0"` は Gemma 4 12B・ctx 4096 で VRAM が 628MiB 減った。`"q4_0"` はそこからさらに約 340MiB 減り、144 件の会話では質の差が見られなかったが、単語の予測のずれは約 5 倍。`docs/research/2026-12-26-gemma-vram.md`、`docs/research/2026-12-29-turboquant-kv.md`)。
  - `main_gpu` (既定 0、-1 以上): 0 以上なら `-sm none -mg <番号>` を付け、その GPU 1 枚だけに載せる。-1 なら llama-server の自動配置 (複数 GPU に分割) である。GPU1 は既存アプリ優先のためである (設計書 §1.4)。
  - `mmproj` (既定 空): 画像エンコーダ。指定すると `--mmproj` を付け、画像入力を有効にする。
  - `image_max_tokens` (既定 0): `mmproj` があり 1 以上なら `--image-max-tokens` を付ける。0 なら llama-server の既定である。
  - 同梱の `idle_talk.toml` は `main_gpu`=-1 で、`mmproj` に Gemma 4 12B の mmproj を指定している。
  - GPU を指定しないと、llama-server は 12B を GPU0 / GPU1 に分けて載せる (GPU1 に約 +4.4GiB)。`main_gpu`=0 なら GPU0 だけで約 8.0GiB である (mmproj なし、実測 2026-10-15)。
  - Gemma 4 12B の画像トークンは、約 48px 角で 1 トークンである (実測 2026-10-15: 480×272=86、640×360=106、768×432=146、1280×720=407)。1 枚の上限は `n_ubatch` (既定 512) で頭打ちになる (`-ub` で上げる)。
- llama-server は環境変数 `CUDA_DEVICE_ORDER=PCI_BUS_ID` で起動する。GPU 番号を nvidia-smi の順にそろえるためである。
- 起動後、`main` は `/props` の `modalities.vision` を見る (`llm_supervisor.has_vision`)。真なら `director.drama_vision` を真にする。
  - 取得に失敗したら偽である。
  - 監督しない llama-server でも同じく判定する。
- `model` を指定すると、`main` が起動時に llama-server を起動する。
- `main` は `/health` が 200 になるまで待つ。上限は `LLM_READY_TIMEOUT_S` (120s) である。
- llama-server の出力は `<data-dir>/llama-server.log` に追記する。
- `llm_supervisor.watch` は、`WATCH_INTERVAL_S` (0.5s) ごとにプロセスの終了を調べる。
- 終了していれば、`LlmSupervisor.on_crash` (バックオフ + 再起動) を呼ぶ。
- Director が終了するときは、監督中の llama-server も止める。
- 次の場合、Director は llama-server を起動も監督もしない。この場合、落ちても再起動しない。
  - `[llm].model` が空のとき
  - 起動時に、同じポートで llama-server がすでに応答しているとき。二重起動を避けるためで、警告ログを出す

AivisSpeech の呼び方:

- Director は `/audio_query` → `/synthesis` の順に要求する。
- `/cancellable_synthesis` は使わない。AivisSpeech Engine 1.2.0 で 501 Not Implemented のためである。
- `/synthesis` は、切断後も計算が続く。
- 中止した文の結果は、epoch の不一致で破棄する。
- 中止後に残る計算は、合成中の 1 文ぶん (`tts_sentence` 以内) である。
- Director は、起動時に `TtsClient.warmup` で 1 回空合成してから待ち受ける。
  - 初回の合成は、GPU (DirectML) の初期化で約 14 秒かかる。`tts_sentence` (6s) を超えるためである。
  - タイムアウトは `WARMUP_TIMEOUT_S` (60s) である。
  - 失敗しても警告ログだけ出し、起動を続ける。

## 履歴 (設計書 §5.2)

- AI 発話の履歴には、ブラウザが `finished` を返したチャンクの本文だけを確定する。
- 割り込まれた発話は `completed=0` とし、停止位置 `stop_position_ms` を記録する。
- LLM に渡す履歴は、直近 `N_TURNS` (8) ターンである。
- 履歴を切り詰めたときは、ログを 1 件残す。

## 記憶 (設計書 §3.4)

抽出のタイミングと内容:

- 応答の再生が完了して IDLE に戻ったとき、Director は記憶を抽出する。
- 対象は、未処理の利用者発話の直近 `MEM_BATCH`=4 件である。
- `MIN_UTTERANCE_CHARS`=6 文字未満の発話は原則として新規保存の対象外である。ただし訂正可能な記憶・共有知識がある場合は、「猫は嫌い」のような短い明確な訂正を抽出に渡す。居住地を尋ねた直後の本人の地名の返事は例外として保存する (「居住地の聞き方」節)。
- LLM は、本人が明言した住んでいる地域・好きなもの・嫌いなもの・趣味・習慣・予定・続いている出来事を話者の記憶 (`speaker`) として抜き出す。出身地・旅行先と居住地を区別する。
- 利用者が事実として教えた仕事・作品・用語・仕組みなど、人に属さない知識は共有知識 (`shared`) として別の `knowledge` テーブルに保存する。全話者・全ペルソナで共有し、個人の好み・予定・私的情報・他人の個人情報は含めないよう指示する。
- 引用・質問・推測・仮定・AI の発言は保存しないよう指示する。分類と訂正の意味判断は LLM に依存し、外部での真偽検証は行わない。
- 例えば「横浜に住んでいて、猫が好き」から「利用者は横浜に住んでいる。」「利用者は猫が好き。」を、その声の記憶として保存する。名前の登録前でも、声の登録が済んでいれば対象になる。
- 話者識別が有効な間、未登録・判定できない声からは保存しない。短い発話では従来どおり直前の話者を引き継ぐため、記憶の紐づけもその識別結果に従う。
- 抽出結果は 1 行 1 JSON、キーは `kind` (`speaker` / `shared`)、`id` (新規なら NULL)、`content`、`evidence`。話者の記憶の本文は「利用者は〜」の 1 文。旧形式の「利用者は〜」行も新規の話者記憶として受け付ける。

保存の規則:

- 話者の記憶は「利用者」で始まる本文だけを採用する。共有知識はその形式を受け付けない。
- 1 回に訂正・撤回・新規保存を合わせて `MAX_PER_UTTERANCE`=3 件までである。
- 1 件は `MAX_CHARS`=60 文字までである。
- 同じ話者・ペルソナで句読点・空白を除いて同じ内容なら、更新時刻と根拠を更新する。
- 抽出待ちの発話は受信時の話者ごとに分け、別の人の発話をまとめて LLM に渡さない。旧形式の抽出結果に限り、根拠はその話者のバッチの最後の発話の utterance_id とする。
- 保存は話者・ペルソナの組み合わせごとに `MAX_MEMORIES`=30 件までである。
- 同名の声を統合すると、保存済み・抽出待ちの記憶も残る声の ID へ移す。
- 超えたら、更新時刻が古い `deletable=1` の行から消す。
- 共有知識は独立した `MAX_KNOWLEDGE`=30 件の枠を持ち、同じ内容の再確認と上限超過時の削除は話者の記憶と同じ規則とする。
- JSON の `evidence` は今回の利用者発話に実在する引用であることを照合し、その発話の `utterance_id` を根拠として保存する。
- DB v6 で `knowledge` を作成する。既存の記憶を自動で共有知識に再分類せず、話者・ペルソナとの紐づけを保持する。

会話中の訂正・撤回:

- 抽出時に、今の話者・ペルソナの訂正可能な記憶 (同じ話者の persona NULL の共通行を含む) と共有知識を、種別・ID・本文つきで LLM に渡す。固定行 (`deletable=0`) や別の話者・ペルソナの記憶は対象外。
- 「横浜じゃなく大阪に住んでいる」のような明確な訂正では、対象行を訂正後の本文・根拠・更新時刻で上書きする。新しい事実が不明な単なる撤回では対象行を削除する。「違う」など対象の曖昧な否定は変更しないよう指示する。
- 共有知識の訂正は全員に反映する。話者の訂正では、別の話者・ペルソナの記憶や共有知識を変更しない。同じ番号でも `kind` を照合する。
- 提示していない ID、不正な型・長さ・引用、同じ行への重複した変更案は採用しない。本文・根拠・更新時刻・所属・削除可能フラグが抽出時の版と一致するときだけ SQL で更新・削除し、途中の手動削除・変更を上書きしない。
- 訂正案と一緒に新旧の文が新規保存案として出ても再追加しない。抽出の取消時には変更せず、次回の応答完了後に再試行する。

取消と失敗:

- 抽出中に利用者が話し始めたら、抽出を取り消して LLM の受信を打ち切る。
- 抽出中に休止に入ったときも、同じく取り消す。
- 未処理分は、次の応答の完了後に再試行する。
- 抽出中は、自発発話を発火しない。LLM を取り合わないためである。
- 抽出に失敗しても、ログだけ残して会話を続ける。

プロンプトへの使い方:

- 通常応答と自発発話の system プロンプトに、記憶を箇条で添える。
- 今の話者に紐づく記憶だけを使う。話者識別が有効で話者未判定なら記憶を添えない。これは長期記憶の選別であり、同じ会話の直近履歴を話者別に分割するものではない。
- 既存の `speaker_id` が NULL の記憶は保持するが、誰の話か確定できないため自動で人に割り当てず、話者識別が無効のときだけ使う。
- 記憶は更新が新しい順に並べる。
- LLM には「関係するときだけ触れる」「無いことを覚えているふりはしない」と指示する。
- `idle-talk memories` で一覧を見る。`--delete ID` / `--clear` で削除する (`deletable=1` のみ)。
- 共有知識はプロンプト内で話者の属性と節を分け、会話で教わった未検証の情報として提示する。話者未識別でも共有知識は参照できる。`idle-talk knowledge` で一覧、`--delete ID` / `--clear` で共有知識だけを削除する。
- 訂正の反映は従来の保存と同じく応答の再生完了後。元の会話履歴やログは書き換えない。

## 終話判定と AI の相槌

終話判定:

- 既定の終話判定は、固定無音 (`FixedSilence`) である。
- Smart Turn v3.2 相当のアダプタに差し替えられる。
- 早切りの件数で G4 を比べる。

AI の相槌 (§6.1):

- 相槌は、内容に依存しない事前合成のクリップを使う。
- 無音が `SIL_BACKCHANNEL` (300ms) 続いたら、相槌を再生する。
- 相槌は 1 発話につき最大 1 回である。
- 相槌の間隔は `BC_COOLDOWN` (5s) 空ける。
- 無音が `T_silence` に達した時点で相槌が未完了なら、取り消す。このとき `backchannel_misfire` を記録する。
- 相槌は、G1 の遅延集計から除外する。

## 自発発話

```mermaid
flowchart TD
  A["IDLE の沈黙が<br/>interval_s 続いた"] --> B{"休止時間帯?<br/>記憶抽出中?"}
  B -- はい --> Z["話さない"]
  B -- いいえ --> W{"居住地の天気を話す?<br/>(10%・3時間以上)"}
  W -- 取得成功 --> T["当日の予報を短くつぶやく"]
  W -- 対象外・取得失敗 --> C{"未使用の<br/>話題カードがある?"}
  C -- はい --> D["最新のカードで話す<br/>(履歴は 2 件に絞る)"]
  C -- いいえ --> E["SPONT_TOPICS から<br/>話題を選んで話す"]
  D --> F{"利用者が反応した?"}
  E --> F
  T --> F
  F -- いいえ --> G["待ち時間を 2 倍に"]
  F -- はい --> H["待ち時間を基本値に"]
```

設定:

- 自発発話の既定はオフである。
- 自発発話は雑談モードのときだけ動く (要確認: 用語集を参照)。
- `idle_talk.toml` の `[spontaneous]` が、起動時の値を決める (`config.load_spontaneous`)。
  - キーは `on` / `interval_s` / `quiet_start` / `quiet_end` / `radio` である。
- 画面の設定欄の初期値は、`/config.json` の `ui` で同じ値が渡る。
- ページは接続時に、その値を `ui` メッセージで送り返す。

いつ話すか:

- IDLE の沈黙が `interval_s` 秒続いたら、AI が話しかける。
  - `interval_s` の既定は 1200 で、範囲は 10〜3600 である。
- 沈黙は、IDLE になった時刻から測る。応答の再生終了と、自発発話の再生終了がその時刻にあたる。
- `main.spontaneous_loop` は、`SPONT_TICK_S`=1 秒ごとに `director.spontaneous_tick` を呼ぶ。
- 無操作休止 `IDLE_TIMEOUT` の判定も、同じ呼び出しで行う。
- 休止時間帯 (既定 22:00〜07:00) は話さない。
- 無反応が続くたびに、待ち時間を 2 倍に延ばす。30 秒なら 30, 60, 120… と延びる。
- 利用者が話すと、待ち時間を基本値に戻す。
- 沈黙を同意とはみなさない。

何を話すか:

- `[search].on` かつ話者識別を使っていて、現在の話者の記憶に現在の居住地がある場合は、10% の確率で天気予報を話題にする (`weather.WeatherTopics`)。自発発話・ラジオの既存の発火条件と休止時間帯に従う。
- 同じ話者・居住地の天気は最短 3 時間おき。取得失敗・地域不明時は 15 分間再取得せず、普段の話題を使う。間隔の記録は起動中だけ保持する。
- 居住地は現在の話者・ペルソナ (共通の記憶も含む) に紐づくものだけを使う。出身地・旅行先・過去や否定の居住情報・他人の居住地は使わない。居住地の記憶は市区町村までの『利用者は〇〇に住んでいる。』として抽出する。
- Open-Meteo の [Geocoding API](https://open-meteo.com/en/docs/geocoding-api) で地名を照合し、[Forecast API](https://open-meteo.com/en/docs) から現地日付の当日予報 (天気・最高/最低気温・最大降水確率) を取得する。同名の地域を一つに絞れない場合や、欠損・古い日付の予報は使わない。
- 取得は別スレッドで行う。割り込みで取消された場合、取得中に話者・ペルソナ・居住地が変わった場合はその予報を話さない。天気予報は質問をせず 1〜2 文でつぶやき、取得できた予報以外の天気は足さない。出典へのリンクは画面に表示する。
- 自発発話の指示には、話題の種を 1 つ添える。前の会話と違う話題を振らせるためである (`director._pick_topic`)。
- 未使用・期限内の話題カードがあれば、明るい記事を優先して 1 枚使う (2026-10-28)。
  - Director は、カードを語の点数 (`topics.card_tone`) の高い順、同じなら公開日時の新しい順に並べる。
  - 語の点数は、見出しと概要に含まれる `POSITIVE_WORDS` の語の数から、`NEGATIVE_WORDS` (事故・死亡・災害等) の語の数の 2 倍を引いたものである。
  - 候補が 2 枚以上なら、上位 `topics.PICK_MAX`=8 件の見出しを LLM に渡し、一番明るいものを番号で答えさせる (`topics.pick_messages`)。
  - 答えに範囲内の番号が無い・呼び出しが失敗したら、語の点数の 1 位を使う。
  - 選んでいる最中に利用者が話し始めたら、LLM を止める。カードは使用済みにしない。
  - 暗い記事は捨てない。他のカードが尽きたときに使う。
  - 使うのは、見出しと概要である。
  - 概要は、タグを除いて `CARD_FACTS_MAX`=200 字に切る。
  - 使ったカードには、その場で `used_at` を記録する。再利用しない。
- カードが無ければ、`director.SPONT_TOPICS` から無作為に話題を選ぶ。
- どの話題でも、指示の末尾に `SPONT_AGE_NOTE` (自分の年齢や、何年生きてきたかは口にしない) を足す。通常応答には足さないので、聞かれれば答える (`docs/research/2026-12-30-persona-age.md`)。
- カードで話すときは、履歴を直近 `CARD_TURNS`=2 件に絞る。
- カードで話すときは、`CARD_PROMPT` / `RADIO_CARD_PROMPT` で次のように指示する。
  - 前の話の情景や言い回し (天気・音など) を繰り返さない。
  - 概要に無い事実を付け足さない。
- この指示は、独り語りが続くと自分の言い回しを真似て同じ情景を繰り返すためにある。

休止と取消:

- 利用者の操作 (発話・応答・設定変更) が `IDLE_TIMEOUT`=1800 秒無いと、休止 (`rest`) に入る。
- 休止中は、自発発話も止まる。
- ミュートなしの `ui` で待機に戻る。画面の接続トグルによる接続と、設定変更がこれにあたる。
- 無操作・連続失敗による休止も、同じく `ui` で待機に戻る。
- 準備中・再生中に利用者の発話を検知したら、`duck` する。
  - 認識で語が出たら、取り消す。反応ありとみなし、待ち時間を基本値に戻す。
  - 語が出なければ、`resume` して最後まで話す。
- 保留中に再生し終えた場合は、保留を解除したときに完了とする。

### ラジオモード

- ラジオモード (`radio`) は、返事を期待しない独り語りである。
- 既定はオフである。画面の「ラジオ」チェックで切り替える。
- ラジオモードは、`on` がオフでも動く。
- 1 本話し終えたら、`spontaneous.RADIO_GAP_S`=3 秒の沈黙で次を話す。
- ラジオモードは、`interval_s` と無反応による倍増を使わない。
- 指示は `director.RADIO_PROMPT` である。
  - ラジオのパーソナリティとして 3〜5 文話す。
  - 話題は、直前の続きか、話題カード / `SPONT_TOPICS` の話題である。
  - 質問・呼びかけをしない。
- ラジオモードは、記憶抽出中でも待たずに発火する。llama-server は 4 スロットで並行処理するためである。
- ラジオモードは、無操作休止 (`IDLE_TIMEOUT`) に入らない。聞き流し前提のためである。
- ラジオモードでも、休止時間帯は守る。
- 利用者が話せば、通常どおり取り消して応答する。応答の後で再開する。

### 今のモードの説明

- 通常応答・自発発話の system に、今のモードの説明 (`director._mode_section`) を足す。ドラマ (`MODE_DRAMA_PROMPT`)・カメラ (`MODE_CAMERA_PROMPT`、cameras.toml の label を並べる)・画面 (`MODE_SCREEN_PROMPT`、前に見たウィンドウのタイトルを添える)・ブラウザ補正なし (`MODE_PC_PROMPT`) の順に 1 つだけ選ぶ。
- 画面・カメラは「この返答には画像を添えていないので、前に見たときの様子として答える」と伝える。説明が無いと、画面モード中に「画面見えてる？」と聞かれても AI はモードを知らず、自分の一言の出どころも分からなかった (2026-10-27)。

### 質問率

- 質問率 `RATIO_Q` は、3 応答に 1 回以下である。
- 直近 2 回の再生済み AI 発話のどれかが質問 (末尾が「？」、または「教えて」「聞かせて」) で終わっていれば、次の LLM 呼び出しに「今回は質問で終えず、感想・共感・連想で言い切る」指示 (`director.NO_QUESTION_NOTE`) を足す。通常応答・自発発話は system の末尾、画面・カメラの一言はプロンプトの末尾に足す (`topics.QuestionRatio.from_texts`)。
- 割り込みで途中までしか聞こえなかった発話は、聞こえた部分の末尾で判定する。

## Nature Remo mini の LAN 操作

- 起動ログに音声操作の有効・無効と登録信号数を出す。操作時は分類結果・未登録・送信しなかった理由を記録する。登録時に音声操作が無効なら `on = true` と再起動を案内する。
- 「照明を暗くできる？」など質問形の操作依頼も分類する。絶対明るさの次段階がなくても、1段階の操作は `light:up/down` へフォールバックする。登録信号がない場合は登録名を案内する。

- `remo.py` が Local API の `GET /messages` で直近の受信赤外線を取得し、`POST /messages` で登録済み信号を再送する。`X-Requested-With` を付ける。クラウドAPI・トークンは使用しない。
- `idle_talk.toml` と同じフォルダの `remo.toml` を起動時に読む。ファイルなし・`on = false` は無効。`host` はLAN内IPv4リテラル、`state_ttl_s` は推定状態の有効秒数（既定900、1〜3600）。HTTPプロキシ・リダイレクト・自動再送は使用しない。
- 信号は同じフォルダの `remo-signals.json` に保存する。`light:on/off/up/down/level:1〜100`、`ac:on/off/cool:16〜32/heat:16〜32`（温度は0.5度刻み）が登録名。`freq`（30〜80）、`format = us`、整数配列 `data` を検査する。
- `python -m idle_talk.remo learn <登録名>` は先に受信信号を読み、リモコン操作後に違う信号を取得できた場合だけ追加する。既存名を上書きしない。登録コマンドは送信しない。`send <登録名>` は一度送信し、`status` は設定・登録名だけを表示する。
- Director の利用者への通常応答からだけ `pipeline.respond(control=...)` を渡す。ドラマ・ブラウザ補正なしモード・自発発話には渡さない。文字起こしは通常応答を通らない。
- 家電や温度・明るさに関する直近の利用者発話だけを、既存ローカルLLMで `device/action/value/mode/unit` のJSONへ分類する。会話履歴・Web本文・画面画像は分類へ渡さない。モデルに生の赤外線や接続先を決めさせない。JSONのキー・列挙値・数値を検査し、曖昧な解釈は送信しない。
- 対応する登録信号がある場合だけ送る。未登録の温度・明るさに近い信号で代用しない。「暑いから温度下げて」は最後の送信設定から1度下げる。「少し暗くして」は登録した絶対明るさの一段階下、基準不明なら登録した `light:down` を一度送る。パーセントの増減は絶対明るさの推定値が必要。
- エアコンのモード不明・相対指定の基準不明・登録範囲外は、モードと絶対値の指定を促す。エアコンの信号は風量・風向なども含むため、温度変更時も登録時の設定を送る。
- 推定状態はプロセス内の最終送信設定だけで、実物から取得した状態ではない。再起動・期限切れ・該当機器への送信失敗で基準を失う。ほかのリモコンからの変更は追跡しない。
- 取消された世代は分類後・送信直前に再検査して送信しない。送信開始後の取消では実機操作を取り消せない。操作はロックで直列化し、送信中に取り消されても成功した最終送信設定は保持する。
- 成功の返答は送信を受け付けたことだけを示す。家電の動作は未確認。タイムアウトは到達不明として通知し、自動再送しない。信号データはログに出さない。
- 利用手順と信号登録の例は `README.md`「Nature Remo mini を LAN 内で操作する」に記載。公式仕様: [API概要](https://developer.nature.global/) / [Local API](https://local-swagger.nature.global/)。

## Web 検索 (設計書 §6.3)

```mermaid
flowchart TD
  A["LLM の返答に<br/>「検索: 語」"] --> B["「ちょっと調べてみるね。」<br/>search(active=true)"]
  B --> C["DuckDuckGo lite"]
  C -- "失敗・0 件" --> D["Bing"]
  C -- 結果あり --> E["上位 1 件の本文を<br/>r.jina.ai で読む"]
  D -- 結果あり --> E
  D -- "失敗・0 件" --> F["検索履歴と資料を添えて<br/>LLM が不足を判断"]
  E --> F
  F -- "不足・残り回数あり" --> G["問いを分解・言い換え<br/>別の検索語"]
  G --> C
  F -- "根拠が揃った / 上限" --> X["回答 / 判明した内容と未確認点"]
```

検索の指示:

- `[search].on` のとき、通常応答の system に検索の指示を足す。
  - 今日の日付を添える。
  - 「調べないと答えられない質問・『もっと詳しく』には、1 行で『検索: 検索語』とだけ出力」と指示する。
- 自発発話とドラマの一言では、検索しない。

深掘り検索:

- 検索後は `src/idle_talk/skills/search-deeper/SKILL.md` を読み込み、元の質問と各回の検索結果を渡す。為替などの特定分野には限定しない。
- 不足情報の特定、問いの分解、同義語・正式名称への言い換え、固有名詞・日時・条件の追加、一次情報での確認から次の検索を選ぶ。
- LLM が再び「検索: 語」を出したら、その指示を読み上げずに追加検索する。十分な根拠が揃えばその時点で回答する。
- `SEARCH_MAX_ROUNDS = 3` (初回を含む)。空の追加検索語、同じ語の再検索 (空白・英字大小を正規化)、上限超過は実行しない。
- 各回の資料は `RESEARCH_ROUND_MAX_CHARS = 1000` 字まで。最後の利用者発話と短い会話履歴を保持し、検索履歴を丸ごと会話に積み増さない。
- 最終回は残り0回を明示し、判明した内容と未確認点を答えさせる。なお検索指示が続く場合は定型文で終了する。
- 検索開始の声は一連の調査で1回、待機の声も最大1回。検索表示は各回で開始・終了を通知する。
- 割り込み後は追加検索・回答生成を進めない。取得済みのリンクは各回の分を重複なく残す。

返答から指示を見つける:

- 「検索:」「リンク:」は、返答の先頭にあるとは限らない。
- そのため、節ごとに探す (`web_search.find_mark`)。
- 指示より前の文だけを読み上げる。
- 指示以降は読まずに、LLM の受信を閉じる。
- 検索語は、指示の後ろ (その節の残り) である。

検索中の声と表示:

- 検索を始めたら、`SEARCH_NOTICE`「ちょっと調べてみるね。」を流す。通常の再生経路を通る。
- 同時に `search` (active=true) を送る。
- `SEARCH_WAIT_S`=5 秒を超えたら、`SEARCH_WAIT_NOTICE`「もう少し待ってね。」を 1 回だけ流す。

取得:

- `engines` の順に試す。既定は DuckDuckGo lite (`lite.duckduckgo.com/lite/`) → Bing の HTML である。
- 失敗・0 件なら、次のエンジンへ進む。
- 1 回の取得は `FETCH_TIMEOUT_S`=8 秒までである。
- 取得にはブラウザの User-Agent を付ける。
- Bing のリンク (`/ck/a?...&u=a1<base64url>`) は、元の URL に戻す。
- `read_page` なら、上位 1 件の本文を r.jina.ai (テキスト形式) で読む。
- 本文が読めなければ、抜粋だけで答える。
- 全エンジンが失敗したら、「調べられなかった」と答える。
- `realtime` なら、Yahoo! リアルタイム検索 (`search.yahoo.co.jp/realtime/search`) で X の投稿も新しい順に `POSTS_MAX`=3 件取る (`web_search.realtime_search`)。
  - ログイン不要。結果はページに埋め込まれた `__NEXT_DATA__` の JSON (`pageData.timeline.entry`) から読む。
  - センシティブ指定・本文なし・同じ本文 (リポスト) は除く。検索語の強調 (タブで囲んだ START / END) と先頭の返信先 @ を除く。
  - 投稿は Web の結果とは別枠で、`[X の投稿 (新しい順)]` の下に日時つきで計 `POSTS_MAX_CHARS`=400 字まで添える。
  - 投稿があれば「個人の発言なので『〜という声がある』と伝える」と指示する。
  - 取得に失敗しても Web の結果だけで答える。X の投稿の本文は r.jina.ai で読まない。

答え直し:

- 検索結果を、最後の利用者発話に添える (深掘り時は各回の資料を上記の上限で残す)。
  - 上位 `MAX_RESULTS`=5 件の見出しと抜粋。計 `RESULTS_MAX_CHARS`=800 字まで
  - 本文の抜粋。`PAGE_MAX_CHARS`=800 字まで
- 履歴は直近 `ANSWER_TURNS`=4 ターンに絞る。
- 未確認の事実は作らず、資料からの推論と確認済みの内容を区別させる。
- 検索中に割り込みで epoch が変わっていたら、次の LLM は呼ばない。
- このとき、HTTP は打ち切らない。取得したリンクを残し、回答生成は止める。

リンク:

- 「ページや URL を求められたら、1 行で『リンク:』とだけ出力」という指示も足す。
- この指示を足すのは、次のどちらかがある間だけである (http(s) の URL のみ)。
  - 直近の検索結果
  - 自発発話で使った話題カードの記事
- 返答が「リンク:」なら、URL は読み上げない。「画面に表示するね。」と言う。
- 同時に、`links` で URL を送る。
- LLM が書いた URL は使わない。
- 話題カードで話すときは、聞かれる前に記事の URL を送る。

### 見ているページ (`[search].read_window`)

```mermaid
flowchart TD
  A["「このページどう思う？」<br/>(wants_page)"] --> B{"要約・まとめ?<br/>(wants_summary)"}
  B -- はい --> S["ChatGPT のページを<br/>新しいタブで開く"]
  B -- いいえ --> C["「ちょっと読んでみるね。」<br/>アドレスバーの URL を読む"]
  C --> D{"本文が読めた?"}
  D -- はい --> E["本文を添えて答える"]
  D -- いいえ --> F{"LLM が画像を読める?"}
  F -- はい --> G["前面のウィンドウを撮り<br/>画像で答える"]
  F -- いいえ --> H["「見ているページが<br/>分からなかった」"]
```

- `read_window` は既定オンで、Windows だけで動く (`browser_page`)。
- Director は、LLM の指示ではなく発話の文字で頼みを判定する (`wants_page`)。
  - 「この (その・今見てる) ページ / 記事 / サイト」等と、意見・感想・要約の語を含めば頼みとみなす。
  - 「見れる」「読める」も頼む語に含む。
- 頼まれたら、`PAGE_NOTICE`「ちょっと読んでみるね。」を流す。
- 前面から Z 順 (`EnumWindows`) で最初のブラウザを探す。
  - ウィンドウクラスは `Chrome_WidgetWin_1` である。VS Code・Obsidian も同じクラスなので、タイトル末尾の「- Google Chrome」「- Microsoft Edge」で見分ける。
  - idle-talk 自身と、`[screen].exclude` の語を含むウィンドウは読まない。
- アドレスバーの値は、PowerShell の UI Automation で読む。値は `https://` が省かれる。
- 読み取った URL は、すぐ `links` で画面の URL 欄に出す。
- 本文は r.jina.ai (テキスト形式) で読む。上限は 15 秒である。
  - 20 字未満の行 (メニュー等) を除く。
  - ページのタイトルが出る位置から 1500 字を、最後の利用者発話に添える。
  - 履歴は直近 4 ターンに絞る。答えは 3〜5 文にする (「返答の長さ」)。
- 本文が読めなければ、LLM が画像を読めるときだけ前面のウィンドウを撮って画像で答える (`wincap.WindowCapture`)。
- どちらも無ければ「見ているページが分からなかった」と言う。
- 外部に出るのは、読むページの URL だけである。画面は外部に送らない。

要約 (`wants_summary`、2026-10-21):

- 頼みの発話が「要約」「まとめ」を含めば、本文を読まず、LLM も呼ばない。
- 既定のブラウザの新しいタブで `https://chatgpt.com/?q=<URL> を日本語、小学生にも分かるように箇条書きで要約して` (URL エンコード) を開く (`webbrowser.open`)。
- AI は「ChatGPT で要約を開いたよ。」と言う。
- URL が取れなければ「見ているページが分からなかった」と言う。画面では答えない。

### 話題カードの補充

```mermaid
flowchart LR
  A["最後の未使用カードを<br/>自発発話で使った"] --> B["Topic Worker を起こす<br/>(worker.wake)"]
  B --> C["フィードを取り直す"]
  C --> D{"新着がある?"}
  D -- はい --> E["カードに保存"]
  D -- "いいえ<br/>([search].on)" --> F["Bing ニュースを<br/>1 ジャンル検索"]
  F --> E
```

- 自発発話で最後の未使用カードを使ったら、Director が Topic Worker に補充を要求する (`worker.wake`)。
- Worker は、定期取得を待たずにフィードを取り直す。
- 新着が無く `[search].on` なら、Worker は Bing ニュース (新しい順) を検索する。
  - `NEWS_QUERIES` のジャンル順に、1 回に 1 ジャンルを検索する。
  - 概要の無い記事は除く。
  - トップや一覧のページは除く。
  - 重複は URL で除く。
- 補充は `REFILL_MIN_S`=300 秒に 1 回までである。
- 休止中の補充要求は無視する。
- `[topics].feeds` が空でも、`[search].on` なら Worker を作る。

## 話者識別 (設計書 §6.4)

```mermaid
flowchart TD
  A["採用した発話<br/>(1.5 秒以上)"] --> B["声の特徴を計算"]
  B --> C{"保存済みの声と<br/>似ている?"}
  C -- はい --> D["その人とする<br/>声の平均を更新"]
  C -- いいえ --> E{"2 回続けて<br/>同じ知らない声?"}
  E -- はい --> F["名前なしで登録"]
  E -- いいえ --> G["まだ登録しない"]
  F --> H["応答の後に<br/>「なんて呼べばいい？」"]
```

声の特徴の計算:

- 話者識別は、`[voice_id].on` でモデルが読めたときだけ有効である。
- 対象は、区間が `MIN_VOICE_MS`=1500ms 以上の発話である。
- 声の特徴 (話者埋め込み) は、WeSpeaker ResNet34 (ONNX) で計算する。
- モデルの入力は、Kaldi 互換 80 次元 fbank から時間平均を引いたものである。
- 計算は CPU の 2 スレッドで行う。
- 計算は ASR と並行に、別スレッドで行う。応答遅延には足さない。

照合と登録:

- 照合するのは、認識結果を採用した発話だけである。語なし・幻聴・自声で捨てた発話は除く。
- 保存済みの声とのコサイン類似度の最大値が `threshold` 以上なら、その人とみなす。
- 一致したら、その人の声の平均を更新する。
- 過去分の重みは `MAX_WEIGHT`=20 で頭打ちにする。
- 短い発話は判定しない。直前の相手を引き継ぐ。
- 名前の無い登録済みの声への切り替えは、2 回続けて一致したときだけ行う (`director._switch_cand`)。1 回目は直前の相手のままにする。
  - 利用者の声が 1 回だけ、テレビの名前なしの声に 0.67 で一致し、名前をまた尋ねたためである (2026-10-19 / 10-26)。
  - 今回登録した声は既に `ENROLL_N` 回一致しているので、すぐ切り替える。
- 知らない声が `ENROLL_N`=2 回続けて互いに一致したら、名前なしで `speakers` に登録する。
- 物音やテレビの 1 回では登録しない。

古い声の削除:

- Director は起動時に、名前の無い古い声を消す。
  - 最後に一致してから `forget_days` (既定 3) 日経った声
  - 一致が `FEW_N`=3 回以下で、`forget_few_days` (既定 1) 日経った声 (物音・テレビの一言)
- どちらも 0 なら消さない。
- よく聞く声は、一致のたびに `updated_at` が新しくなるので残る。文字起こしの仮名も保たれる。

名前の聞き方:

- 名前の分からない相手には、通常応答の後に定型の質問「なんて呼べばいい？」を読む (`pipeline.respond(tail=...)`)。
- LLM には「名前は知らない。最後に質問しない」とだけ指示する。
- 尋ねた扱いは、質問を最後まで再生したとき (`_act_commit_history`) に確定する。
- 割り込まれたら、次の応答で尋ね直す。
- 尋ねるのは、1 人につき起動中 `ASK_MAX`=2 回までである。
- 自発発話では尋ねない。

居住地の聞き方:

- 名前が分かった話者の現在の居住地が未登録なら、通常応答・自発発話の約 10 回に 1 回を候補に、身近な話に添えて市や町の辺りを軽く尋ねる (`residence.ResidenceQuestions`)。詳しい住所は尋ねない。
- 同じ話者には最短 24 時間おき。質問を最後まで再生できた場合だけ `events(kind='residence_asked')` に話者 ID と時刻を記録し、再起動後も間隔を守る。質問の途中で割り込まれた場合や TTS の失敗で質問が再生されなかった場合は記録しない。
- 名前の質問と重ねず、直近の質問率制限も守る。ドラマ・画面・文字起こし・ブラウザ補正なし・ChatGPT 引き渡し・ラジオでは居住地を尋ねない。居住地を明言した返答でも聞き返さない。
- 質問を聞いた話者・ペルソナの次の発話を、5 分以内に限り居住地への返事として扱う。『横浜』など 6 文字未満の返事でも、地名が本人の発話の引用に含まれる場合だけ、通常の記憶として話者 ID・ペルソナ・根拠発話 ID とともに DB に保存する。抽出が取り消された場合は文脈を保持して再試行する。
- 質問への返事でなくても、会話中に本人が現在の居住地を明言したら『利用者は〇〇に住んでいる。』として記録し、天気予報にも使う。出身地・旅行先・他人の居住地・地名だけの無関係な発話からは推測しない。相づちや回答拒否だけでは居住地を記録せず、続けて聞き直さない。

名前の覚え方:

- 尋ねた後、その人の発話への応答には「名乗っていればその名前で挨拶」という指示を足す。
- 再生完了後の背景処理で、LLM に名前だけを抜き出させる。記憶抽出の前に行う。
- `voice_id.parse_name` は、次の結果を採用しない。
  - 「なし」
  - `NAME_MAX`=12 字を超えるもの
  - 語の無いもの
- `voice_id.parse_name` は、敬称と「です」などの語尾を除く。
- 名前の分かった相手については、system に「今話している相手は〇〇さん」と添える。
- 同じ名前を名乗った登録は、声の平均をまとめて 1 件にする。
- 名前を覚えた後の明確な訂正も、応答の再生完了後に記憶抽出と一緒に処理し、`speakers.name` と声の照合に使う登録名を更新する。短い訂正も対象にする。
- 訂正は受信時の話者 ID に限定し、訂正後の名前を含む本人の発話の引用が必要である。取消済みの抽出や、抽出中に削除・改名された登録には適用しない。
- 訂正後の名前が別の登録と同じなら既存の統合処理を使い、その声に紐づく記憶と抽出待ちの話者 ID も引き継ぐ。保存した名前は再起動後も使う。

失敗と限界:

- 声の特徴の計算に失敗したら、識別だけを諦める。認識結果は通常どおり使う。
- 声の似た人は、取り違えることがある。

## ドラマモード (設計書 §6.5)

全体の流れ:

```mermaid
flowchart LR
  A["タブを共有<br/>(getDisplayMedia)"] --> B["タブの音<br/>DRAMA_FLAG 付き"]
  B --> C["ドラマ用 VAD<br/>で区間化"]
  C --> D["ドラマ用 ASR<br/>(別ワーカー)"]
  D --> E["台詞<br/>(メモリのみ)"]
  E --> F["一言 / 感想"]
  E --> G["通常応答の<br/>system に添える"]
  E --> H["あらすじメモ"]
```

音の取り込み:

- 画面の「ドラマを一緒に見る」で、`getDisplayMedia` によりタブを共有する。
- ブラウザは、音声だけを別の AudioWorklet で 16kHz に落とす。
- ブラウザは、その音声を `DRAMA_FLAG` 付きで送る。
- 映像トラックは、すぐに停止する。ただし、LLM が画像を読めるとき (`/config.json` の `vision`) は残す (下記「画面」)。
  - `vision` は共有の操作の後で待つ。共有ダイアログを待たせないためである。
- 音声が共有されていなければ、「タブの音声も共有する」をオンにするよう画面に出す。
- 共有中は `ui.drama=true` である。
- ブラウザの「共有を停止」でも、ドラマモードは終わる。

台詞の認識:

- Director は、ドラマの音を専用の `EnergyVad` で区間化する。
  - この VAD は自動校正で動く。
  - `[vad]` の `ratio` / `onset_ms` / `min_threshold` を流用する。
  - 区間は `max_seg_s` で強制的に切る。
  - `MIN_SEG` 未満の区間は捨てる。
- 区間は、マイクとは別の単一ワーカーで ASR にかける。
- 台詞は、直近 `window_s` 秒だけメモリに置く (`drama.DramaListener`)。
- 台詞は、FSM・相槌・E6 には入れない。

一言:

```mermaid
flowchart TD
  A{"IDLE かつ<br/>台詞が gap_ms 途切れた?"} -- はい --> B{"前の一言から<br/>interval_s 経った?"}
  B -- はい --> C{"新しい台詞が<br/>min_chars 字以上?"}
  C -- はい --> D["LLM に一言を求める"]
  D --> E{"「なし」や<br/>「聞こえない」系?"}
  E -- はい --> F["黙る"]
  E -- いいえ --> G{"生成中に<br/>台詞が再開した?"}
  G -- いいえ --> H["言う"]
  G -- はい --> I["次の切れ目を<br/>8 秒まで待つ"]
```

- 一言の発火条件は、次のすべてである。
  - 状態が IDLE である。
  - 台詞が `gap_ms` 以上途切れている。
  - 前の一言から `interval_s` 以上経っている。
  - 前の一言以降の台詞が `min_chars` 字以上溜まっている。
- 一言は、自発発話と同じ経路で LLM に求める。
- 一言は 25 字以内である。
- LLM には、会話履歴と前の一言を渡さない。
- LLM には、前の一言以降の台詞 (`scene_text`) だけを見せる。
- Director は、全文を受け取ってから言うかどうかを決める。
- 「なし」なら黙る。
- 「聞こえない・分からない」系 (`DRAMA_UNHEARD`) も黙る。
- 生成中に台詞が再開していたら、次の切れ目を `DRAMA_HOLD_S`=8 秒まで待つ。
  - 切れ目が来たら、1 行目だけを言う。
  - 来なければ黙る。このとき `drama_skip` を記録する。
- 黙った場合も、次の一言までの間隔は空ける。

総合的な感想:

- 感想の発火条件は、次の両方である。
  - 台詞が `finale_gap_s` 聞こえない。
  - 前の感想 (または開始) から `finale_min_chars` 字以上聞いている。
- 感想は 2〜4 文である。
- 感想は一言より優先する。
- 台詞が `digest_chars` 字溜まるたびに、裏で LLM にあらすじメモを作らせる。
  - メモは 1 件 60 字以内である。
  - メモは計 `NOTES_MAX_CHARS`=1200 字までである。超えたら古い方から捨てる。
  - 利用者が話したら、要約を取り消す。台詞は残して再試行する。
- 感想には、メモと、まだ要約していない台詞を渡す。
- 感想を話したら、メモを捨てる。

通常応答と回り込み:

- 通常応答の system には、直近の台詞を `DRAMA_CONTEXT_PROMPT` で添える。上限は `ctx_chars` 字である。
- マイクの認識結果が直近の台詞と連続一致したら、拾ったドラマの台詞とみなして捨てる。
  - 条件は、認識結果の `ECHO_RATIO`=6 割以上が一致することである。
  - 一致は `ECHO_MIN_CHARS`=4 字以上でなければならない。
  - 捨てたときは `drama_echo_suppressed` を記録する。payload の `by` は判定の方法 (`level` / `text` / `voice`) である。
- マイクの発話がタブの音と重なっていたら (`sounding()` の間に発話中だった)、Director はドラマ側の認識を待ってから比べる (`director._after_drama`)。
  - 待つのは、重なった台詞の区間が閉じて認識が出るまでである。上限は `max_seg_s`×2+2 秒である。
  - 待つ間は、利用者への応答もその分遅れる。
  - 2〜3 字の結果でも、台詞にそのまま含まれれば捨てる。
  - Chrome の外のアプリ (動画ビュワー等) の音はブラウザの AEC で消えず、マイクの認識が先に出るためである (2026-10-19)。
- 重なった発話は、文字より先に音量の比で見る (`drama.BleedMeter`)。
  - 回り込みの比は、タブの音が鳴っている間の「マイクの音量 − タブの音量」(dB) の中央値である。タブの音量は直近 0.3 秒の最大を使う。
  - 発話のうち「タブの音量 + 比 + 6dB」を超えるフレームが 3 割未満なら、待たずに捨てる。
- 1.5 秒以上の重なった発話は、名前の分かった相手の声との類似度が `DRAMA_VOICE_MIN` (暫定 0.45) 未満でも捨てる。
- 重なった発話からは、新しい声を登録しない。
- ドラマモード中は、名前を尋ねない。
- タブの音が鳴っている間は、マイクの VAD の閾値も上げる (「発話検出」節の `vad.bleed`)。

AI の声の混入 (2026-10-17):

- 画面全体をシステム音声つきで共有すると、idle-talk のタブが鳴らす AI の声もドラマの音に入る。
- ブラウザは、共有の音声に `restrictOwnAudio` (Chrome 141+) を付けて、自分のタブの音を除く。
- Director は、ドラマの認識結果が直近 2 回の AI 発話の本文と 6 割以上一致したら、台詞に足さない (`drama.is_ai_voice`)。
  - 一致は 3 字以上の一致の合計で数える。対象は 4 字以上の結果だけである。
  - 捨てたときは `drama_self_suppressed` を記録する。

画面:

```mermaid
flowchart TD
  A["一言・感想の直前"] --> B{"drama_vision かつ<br/>接続中?"}
  B -- いいえ --> N["画像なしで言う"]
  B -- はい --> C["snap を送り<br/>2 秒待つ"]
  C -- "時間切れ・jpeg なし" --> N
  C -- "jpeg あり" --> D["文章 + 画像で<br/>LLM を呼ぶ"]
  D -- 失敗 --> N
  D -- 成功 --> E["言う"]
```

- 画面を使うのは、`director.drama_vision` が真のときだけである (「LLM の停止と再起動」の `has_vision`)。
- Director は、一言・感想の直前に `snap` を送る。返事を `SNAP_TIMEOUT_S`=2 秒待つ。
- ブラウザは、映像トラックの今の 1 コマを返す。
  - 縦横比を保って 640×360 (`SNAP_W` / `SNAP_H`) に収める。拡大はしない。
  - 形式は JPEG (品質 `SNAP_QUALITY`=0.7) の base64 である。
  - 32×18 の縮小画像 `thumb` も添える (画面モードで使う)。
  - 描けなければ `jpeg` を省き、理由を `reason` に入れる。例は「no video track」「capture stopped」「video track ended」である。
- 画像が届けば、user の `content` を「文章 + `DRAMA_VISION_NOTE`」と画像にする。`DRAMA_VISION_NOTE` は「映っている様子 (人物・表情・場所) も踏まえて」という指示である。
- 次のときは、画像なしで言う。
  - `drama_vision` が偽、または未接続 (ログに `skipped (not connected)`)
  - 時間切れ (ログに `timed out`)
  - `jpeg` が無い (ログに `reason`)
- 画像つきの呼び出しが失敗したら、画像なしで 1 回だけ呼び直す (`director._collect_vision`)。mmproj の無い llama-server が先に動いていた場合などである。
- 感想では、画像を待つ間に取り消されていたら LLM を呼ばない。
- あらすじメモの要約と通常応答には、画像を使わない (G1 に足さない)。
- ログには画像の大きさ (KB) だけを残す。
- `[drama].keep_snaps` が 1 以上なら、使った画面を `data/snaps/snap-<日時>-<id>.jpg` に保存する。
  - 新しい方から `keep_snaps` 枚だけ残し、古いものを消す。
  - 保存に失敗しても、ログだけ残して続ける。
- 使った画面は `vision` で画面の「AI が見た画像」にも出す (「ブラウザ」節)。

画面を撮る先 (2026-11-08 / 11-09):

```mermaid
flowchart TD
  A{"ui.drama_window<br/>が 0 以外?"} -- はい --> W["その番号のウィンドウ"]
  A -- いいえ --> B{"[drama].window<br/>がある?"}
  B -- はい --> T["タイトルに語を含む<br/>最初のウィンドウ"]
  B -- いいえ --> C{"[screen].follow_window?"}
  C -- はい --> F["前面のウィンドウ"]
  C -- いいえ --> S["ブラウザの共有 (snap)"]
```

- ウィンドウを共有したら、ブラウザは映像トラックの `label` (`window:<番号>:0`) から番号を取り、`ui.drama_window` で送る。番号は Windows のウィンドウハンドルである。
- 画面全体やタブの共有では、番号は 0 である (トラック名 `screen:0:0`)。ドラマモードは音のために画面全体を共有することが多い。
- `[drama].window` なら、`EnumWindows` の Z 順で、見えていてタイトルに語を含む最初のウィンドウを撮る。
- 番号・タイトルで指定したウィンドウは、`PrintWindow` (`PW_RENDERFULLCONTENT`) で描かせる。前面でなくても、他のウィンドウが重なっていても写る。
- 描いた画像が真っ黒 (描画に応じないアプリ) なら、画面から切り抜く。
- `follow_window` は、前面のウィンドウを `wincap` で撮る (PNG)。フォーカスを移すと、そのウィンドウが撮られる。
- ウィンドウが撮れなければ (除外・最小化・閉じた・失敗)、ブラウザの共有に `snap` で求める。
- TVTest の映像は、Chrome の共有ではアイコンだけの黒い画面になる。`wincap` では写る (2026-11-08)。
- 音は、どの場合もブラウザの共有から取る。
- ログには共有の種類 (snap の `reason`、`drama window: none (screen or tab shared)`) を出す。

プロンプトの記録 (`[drama].log_prompt`):

- `log_prompt` が真なら、LLM に渡した台詞とメモを `data/talk.log` に `DRAMA(<種類>): …` 行で残す (`director._log_drama`)。
- 種類は「一言」「感想・メモ」「感想・台詞」「要約・台詞」「要約・メモ」である。
  - 「要約・メモ」は、要約の結果のメモである。
- 複数行は「 / 」でつなぐ。空なら「(なし)」と書く。
- 画像は「[画像あり N KB]」と大きさだけを書く。
- 何を見て一言を言ったかを、後で確かめるためにある。
- `log_prompt` が偽なら、台詞を保存しない。

モードの切り替え:

- ドラマモード中は、普段の自発発話と `IDLE_TIMEOUT` 休止を止める。
- オフにしたら、作りかけ・再生中の一言と感想を取り消す。
- オフにしたら、台詞とメモを捨てる。
- 台詞・メモ・画面は、外部に送らない。
- 台詞とメモは、`log_prompt` が偽なら保存しない。画面は、`keep_snaps` が 0 なら保存しない。

## 画面モード (設計書 §6.7)

```mermaid
flowchart TD
  A{"IDLE・接続中で<br/>interval_s 経った?"} -- はい --> B["画面を 1 枚取る"]
  B --> C{"画像が取れた かつ<br/>差 ≥ min_diff?"}
  C -- いいえ --> Z["黙る<br/>(screen_skip)"]
  C -- はい --> D["LLM に一言を求める<br/>(履歴なし)"]
  D --> E{"「なし」・空?"}
  E -- はい --> Z
  E -- いいえ --> F["1 行目を言う"]
```

開始と終了:

- 画面の「画面を一緒に見る」で始める。押すと `ui.screen=true` を送る。
- 使えるのは、LLM が画像を読めるとき (`/config.json` の `vision`) だけである。
  - 読めなければ、共有を止めて「LLM が画像を読めないため使えません」と出す。
- `follow_window` が偽なら、`getDisplayMedia({video: true, audio: false})` で画面を共有する (`startScreenCapture`)。音声トラックは止める。
- `follow_window` が真なら、ブラウザは共有しない。オン・オフだけを送る (`startWindowWatch`)。
- ドラマモードとは同時に使わない。画面は、片方の使用中にもう片方のボタンを無効にする。
- Director は、両方がオンならドラマモードを優先する。
- 画面モード中は、普段の自発発話と `IDLE_TIMEOUT` 休止を止める。
- オフにしたら、作りかけ・再生中の一言を取り消す。比較の基準も捨てる。
- オン・オフで、`events` に `screen_mode` (`{on}`) を記録する。

いつ見るか (`screen.ScreenWatcher`):

- 次のすべてを満たしたら、画面を見に行く。
  - WS が接続済みで、hello を受けている。
  - 状態が IDLE で、自発発話の準備中・再生中でない。
  - 前に見に行ってから `[screen].interval_s` 経っている。開始時刻からも数える。
- 見に行った時刻は、話さなかった場合も更新する。
- 一言は、自発発話と同じ経路 (pending・保留・取消・再生完了) を通る。

画面の取り方:

- `follow_window` が偽なら、ドラマモードと同じ `snap` で 1 枚求める。JPEG と縮小画像 `thumb` を受け取る。
- `follow_window` が真なら、Director が前面のウィンドウを撮る (下記)。
- 撮った画面は、`[drama].keep_snaps` に従って `data/snaps` に残す (前面のウィンドウは `.png`)。

変化の判定:

- 差は、前に LLM に見せた画面の `thumb` との明るさの平均差 (0〜100%) である (`screen.thumb_diff`)。
- 縮小画像は 32×18 (`THUMB_W` / `THUMB_H`) の明るさ 1 バイトずつである。大きさが違う・壊れていれば無いものとする。
- 次のときは、差を 100 とする。
  - 初回 (比べる相手が無い)
  - `thumb` が無い
  - ウィンドウのタイトルが前と違う (`follow_window` のとき)
- 差が `[screen].min_diff` 未満なら、LLM を呼ばずに黙る。
- 画像が取れなければ、黙る。
- 黙ったときは、`events` に `screen_skip` を記録する。ログには `screen skipped: diff N%` を出す。調整に使うためである。
- 比べる相手は「前に LLM に見せた画面」である。そのため、少しずつのスクロールも溜まれば話す。

一言:

- LLM には、ペルソナの system と、画像つきの user (`SCREEN_PROMPT`) だけを渡す。会話履歴は渡さない。
- `SCREEN_PROMPT` の指示:
  - 40 字以内、1〜2 文で感想を言う。
  - 画面の説明や文字の読み上げはしない。
  - 何が映っているのか分からないときだけ「なし」と出力する。
- `follow_window` なら、ウィンドウのタイトルも添える (`SCREEN_TITLE_NOTE`)。
- LLM に渡した画面は、「なし」で黙った場合も次の比較の相手にする。
- 返答の 1 行目を、括弧を外して言う。「なし」・空なら黙る (`screen_skip`)。
- LLM の呼び出しに失敗したら、黙る。ログに warn を出す。
- 生成中に利用者が話し始めたら、LLM の受信を打ち切る。

前面のウィンドウ (`wincap.WindowCapture`、Windows のみ):

- ctypes で `GetForegroundWindow` を呼び、前面のウィンドウを撮る。
- 画面の DC から `StretchBlt` (HALFTONE) で切り抜く。DRM 付きの動画などは黒く写る。
- 範囲は、影を除いたウィンドウの枠を仮想画面に収めたものである。
- DPI は per-monitor v2 で扱う。拡大表示でも実際の画素で撮る。
- `[screen].width` × 16:9 の枠に、縦横比を保って縮める。拡大はしない。
- 各色を `color_bits` ビットに減らし、標準の zlib で PNG にする。
  - 1280×720 の 5 ビットで、約 128KB が約 66KB になる。文字は読めたままである。
  - llama-server は WebP を読めない。JPEG は標準ライブラリで作れない。そのため PNG にする。
- `width` の上限 1280 は、1280×720 が約 370〜410 トークンで、llama-server の 1 枚の上限 (`n_ubatch` 既定 512) に収まるためである。
- ウィンドウのタイトル (100 字まで) も返す。
- 次のウィンドウは撮らない。
  - 最小化中のウィンドウ
  - タイトルが空 (デスクトップなど)
  - タイトルが `idle-talk` で始まる (idle-talk 自身の画面)。VS Code 等はフォルダ名を含むので、部分一致にしない
  - タイトルに `exclude` の語を含む (大文字小文字を区別しない)
- 除外したときは、ログにタイトルを残さない。
- 撮影に失敗したら、黙る。
- Windows 以外で `follow_window` を指定すると、warn してブラウザの共有に戻る。
- 既定はオフである。共有画面での確認が無く、何でも撮るためである。

限界:

- ブラウザの共有は 640×360 の 1 コマなので、小さい文字は読めない。前面のウィンドウは 1280×720 なら読める。
- 差は明るさの平均なので、配色の似たページ間の移動は小さく出る。
- 通常応答には画面を添えない (G1 に足さない)。

## カメラモード (設計書 §6.9)

開始と終了:

- 画面の「カメラで見てもらう」で始める。押すと `ui.camera=true` を送る。
- 使えるのは、LLM が画像を読めるとき (`/config.json` の `vision`) だけである。読めなければカメラを開かずにエラーを出す。
- ブラウザは、`cameras.toml` に `url = "browser"` のソースがあるとき (`camera_browser`) だけ、`getUserMedia` (映像のみ、640×360 を希望) で Web カメラを開く。
- カメラモードは、ドラマ・画面・ブラウザ補正なし・文字起こしの各モードと同時に使えない。画面は他のボタンを無効にする。
- 画面モードとカメラモードを切り替えたら、比べる相手の画像を捨てて見直す。

見る流れ:

- Director は画面モードと同じ経路で動く (`screen_on` と `camera_on` が立つ)。間隔・変化の判定は `[screen]` の `interval_s`・`min_diff` を使う。
- 一言のプロンプトは `CAMERA_PROMPT` である。40 字以内・1〜2 文で、映像の説明と容姿の評価はしない。誰も映っていない・暗いときは「なし」と答えさせる。
- `[screen].follow_window` がオンでも、カメラモードでは前面のウィンドウを撮らない。

ソース (`cameras.toml`、2026-10-27):

- `cameras.toml` は設定ファイルと同じフォルダに置く。パスワードを含むので git に入れない (書き方は `cameras.example.toml`)。
- `[[source]]` ごとに 1 つのソースを書く。
  - `label`: LLM に伝える名前 (40 字まで)。「このカメラ: 駐車場」のように添える
  - `url`: `"browser"` ならブラウザの Web カメラ。それ以外は ffmpeg が読める URL (rtsp は TCP)
  - `device`: この PC のカメラの DirectShow の機器名。idle-talk が直接撮る
  - `url` と `device` は、どちらか 1 つだけを書く。
- トップレベルの `ffmpeg` で、ffmpeg の実行ファイルを指定できる。
- Director は `interval_s` ごとに、上から 1 つずつ順に見る。
- 変化の判定は、ソースごとに、前に LLM に見せたそのソースの画像と比べる。
- ブラウザ以外のソースは、`camera.grab` が ffmpeg で 1 コマを 640×360 の JPEG にする。その JPEG から 32×18 の縮小画像を作る。
  - RTSP は 1 回 3〜4 秒かかる。上限は `GRAB_TIMEOUT_S`=15 秒である。取れなければ黙る。
- ファイルが無ければ、ブラウザの Web カメラだけを見る。
- URL のパスワードはログに出さない (`camera.mask_url`)。

限界:

- カメラの自動露出・ノイズで、縮小画像の差が出やすい。`min_diff` は画面モードと共通である。
- 映像は外部に送らない。`keep_snaps` 以外では保存しない。

## ブラウザ補正なしモード (設計書 §6.8)

- スピーカーで鳴る別の音声 AI (ブラウザの ChatGPT 等) と、マイクとスピーカーで話すモードである。旧称は「PC と話す」である。
- 画面の「ブラウザ補正なし」で `ui.pc=true` を送る。共有はしない。
- 相手の声は、利用者の声と同じくマイクで聞く。

音の出口と入口:

- AI の声は、ブラウザではなく Director がスピーカーに鳴らす (`monitor.Monitor`、`sounddevice`)。
  - 出力機器は `[pc].monitor` で選ぶ。空なら Windows の既定の再生機器である。
  - ブラウザの ChatGPT のエコー除去は、Chrome の別のタブが鳴らした声も消す。Chrome の外から鳴らした声は消さない (2026-10-18)。
  - モニターは、再生の報告をブラウザと同じ形で返す。履歴の確定は通常と同じ経路を通る。
  - ブラウザには文字だけを送る。
- マイクも Director が録る (`monitor.MicCapture`)。
  - 入力機器は `[pc].mic` で選ぶ。空なら Windows の既定の録音機器である。
  - モード中は、ブラウザの上りのマイクを捨てる。Chrome のエコー除去は、ブラウザの ChatGPT の声をほぼ消したためである (2026-10-19)。
  - Python で録る音は、エコー除去も雑音抑制も通らない。
  - モード中の E6 は、無音ではなく読み取りの失敗で判定する。静かな部屋の生の音は RMS 0.5 程度で、無音判定を誤って起こしたためである。
- 機器が開けないとき (sounddevice が無い場合も含む)、Director はモードを始めず 5006 を返す。

割り込みと回り込み:

- モード中は、`duck` をモニターに渡さない。拾った AI の声で毎回音量が下がったためである。
- AI の声の最中に始まった発話は、`STOP_WORDS` を含むときだけ割り込みにする。それ以外は捨てる (`pc_echo_suppressed`)。
  - 拾った AI の声は「嬉しいわ」→「うれしい」のように聞き違えられ、文字の一致では捨てられなかったためである。

記録と止める機能:

- マイクの認識結果は、`turns` に role `pc`、talk.log に `PC:` で残す。LLM には user として渡す。
- モード中は、普段の自発発話・`IDLE_TIMEOUT` 休止・相槌・名前の質問・記憶の抽出を止める。
- 切り替えるときは、鳴っている途中の声を取り消す。前の出口から再生の報告が来ないためである。
- events に `pc_mode` を残す。

限界:

- スピーカーでしか使えない。
- AI の声の最中の発言は、停止語以外を聞き捨てる。止まるのは認識結果が出てからである。
- 利用者と相手の声は区別しない。

## 文字起こしモード (設計書 §6.10)

```mermaid
flowchart LR
  M["マイク (補正なし)"] --> V["Silero VAD で区間化<br/>8 秒で静かな所で切る"]
  V --> P["1 秒ごとに仮の文字<br/>(partial)"]
  V --> F["区間を確定して認識"]
  F --> G["仮の文字と合わせる<br/>(merge_final)"]
  G --> T["話者つきで<br/>画面・talk.log・turns"]
```

開始と終了:

- 画面の「文字起こし」で `ui.transcribe=true` を送る。共有はしない。
- ドラマ・画面・カメラ・ブラウザ補正なしモードとは同時に使えない。
- オンにしたら、鳴っている途中の声と作りかけの自発発話を取り消す。
- AI は話さない。認識結果を LLM に渡さず、待機に戻る (`_on_transcript` が False を返す)。
  - 応答・相槌・自発発話・名前の質問・記憶の抽出・`IDLE_TIMEOUT` 休止をしない。
- events に `transcribe_mode` を残す。

マイクと発話検出:

- ブラウザは、モード中だけマイクをエコー除去・雑音抑制なしで開き直す (`micConstraints(raw)`)。Chrome のエコー除去は、別のタブの動画の声も消すためである。
- モード中は、E6 の無音判定を切る。
- 音量の VAD を Silero VAD (`silero_vad.SileroVad`、`data/models/silero_vad_v6.onnx`) に差し替える (`Ingress.set_vad`)。
  - 声らしさ 0.5 以上で開始し、0.35 未満が 300ms 続いたら終える。
  - 発話区間の外で 0.35 未満の判定が 32 ms × 62 ブロック連続したら、Silero の再帰状態を初期化する。直前の64サンプルと未処理の音は保持し、次の判定から初期状態を使う。`[transcribe].silero_idle_reset = false` と再起動で無効にできる。
  - 初期化直後の5ブロック（160 ms）だけ、別々の2回の判定が連続で0.5以上になれば開始する。初期化直後にBGMだけで一時的に閾値を超えるケースを防ぐ。
  - モデルが無ければ音量の VAD を使う。そのときは雑音の推定を直近 10 秒の下位 5% で頭打ちにする (`EnergyVad.floor_track`)。閾値の倍率は `[transcribe].vad_ratio` である。
- モード中は、文脈の無い短い認識結果を捨てない。
- 5 秒ごとに、閾値・雑音の推定・音量の最大・閾値を超えた割合を idle_talk.log に `transcribe level` で出す。`state_resets` は現在の Silero の再帰状態を初期化した累計（音量 VAD では `-`）、`asr_pending_max` はその区間の入力フレーム処理中に観測した確定認識の最大待ち件数（実行中を含む）。

区間の切り方:

- 溜めた音が `TRANSCRIBE_SPLIT_MS`=8 秒に達したら、直近 2 秒 (`ingress.SPLIT_LOOK_MS`) で一番静かなフレームの後で切って確定する (`Ingress._split`)。残りは次の区間の頭にする。
- 話者の切り替わり (下記の SPEAKER 行) が出たら、溜めている区間をその時刻の前後 0.5 秒で一番静かな所で切る (`Ingress.split_at`)。前後が 1 秒未満なら切らない。

仮の文字と確定:

- 溜めている間も `PARTIAL_MS`=1 秒ごとに、そこまでの音を認識し直して `partial` で画面に出す。前の分の認識が終わっていなければ飛ばす。
- 確定の `transcript` には `uid` を付ける。画面は `uid` 以下の仮の文字を消す。
- 確定の文字は、同じ区間の最後の仮の文字と合わせる (`merge_final`)。
  - 確定が仮の 9 割 (`PARTIAL_KEEP_RATIO`) 以上の長さなら、確定を使う。
  - 確定が短く、その 6 割 (`PARTIAL_COVER`) 以上が仮に順に含まれれば、仮を使う。
  - 含まれなければ「仮 確定」とつなぐ。
  - ReazonSpeech は、話者が交代する区間を全体で認識すると前の部分を落としたためである (2026-10-28)。
- 確定が認識の失敗・幻聴・語なしで捨てられたときも、仮の文字を確定にする (`Ingress.on_discard`)。
- 仮の文字は、talk.log・`turns` に残さない。

話者:

- 話者は「話者識別」節の仕組みで見分ける (`[voice_id].on` が要る)。無ければ「不明」とする。
- 照合の閾値は `[transcribe].threshold` (既定 0.45) である。スピーカー越しの動画の声は、同じ人でも類似度が 0.4〜0.5 に下がったためである。
- 知らない声は `ENROLL_N` 回続けて一致したら登録する。それまでは「不明」とする。
- 声の特徴は、発話の頭から `[transcribe].voice_max_s` (既定 8 秒) までで測る。認識は区間全体で行う。
- 1.5 秒未満の発話は、直前の話者を引き継ぐ。
- 話者の切り替わりは、区間とは別に追う (`speaker_track.SpeakerTrack`)。
  - マイクの音を 1.5 秒の窓で 0.5 秒ずつずらし、声の特徴を別スレッドで計算する。
  - 声らしいフレームが半分以上の窓だけを照合する。窓では登録しない。
  - 別の話者が 2 窓続いたら、talk.log に `SPEAKER(時刻): 前の話者 → 新しい話者` を出す。
- 表示名は、名前があれば名前、無ければ仮名 (`speakers.alias`) である。
  - 仮名の無い声には、初めて聞いた発話の音から「言葉 + 通し番号」を付けて保存する (例「低く落ち着いた声1」)。
  - 言葉は、声の高さ (有声フレームの F0 の中央値) と抑揚 (F0 の標準偏差、半音) から選ぶ。
  - 高さの区切りは 125Hz・165Hz・220Hz、抑揚の区切りは 2.0・3.5 半音である (暫定)。
  - 有声部分が 0.2 秒未満なら「声」とする。番号は、これまでの仮名の最大 + 1 である。

記録:

- 1 発話ごとに `transcript` (話者・本文・時刻) を画面に送る。
- talk.log に `TEXT(始まり-終わり): 本文` を書く。話者は書かない。
- `turns` に role `transcript`、本文 `話者: 本文` で残す。この行は会話の履歴に入れない。

## ChatGPT への引き渡し (設計書 §6.11)

```mermaid
stateDiagram-v2
  [*] --> 待機
  待機 --> 休止: 呼びかけ (Ev.HANDOFF)
  休止 --> 会話中: 音声ボタンを押せた
  休止 --> 待機: 始められない (login など)
  会話中 --> 待機: 無操作・ChatGPT 側で終了・max_s・タブ喪失 (Ev.WAKE)
```

- `[chatgpt].on` のときだけ有効である (`chatgpt_voice.py`)。
- 利用者が「チャッピー」と呼ぶと、AI は応答せず、ChatGPT の音声会話を始める。

呼びかけの判定 (`wake_match`):

- 対象は、自声・ドラマの回り込み・文脈の無い短い結果を除いた認識結果である。
- 文字起こし・ブラウザ補正なしモードでは見ない。
- 発話と `phrases` を正規化して比べる。NFKC、カタカナ→ひらがな、英字は小文字、空白・句読点・長音を除く。
- 発話が呼びかけを含み、前後の言葉を除いた残りが `WAKE_EXTRA`=2 字以下なら一致とする。
  - 前の呼びかけ語 (`WAKE_LEADS`: おーい・ねえ・ちょっと等) と、後ろの頼む語 (`WAKE_TAILS`: を起動して・呼んで・お願い・さん等) を、それぞれ 2 つまで除く。
  - 「おーいチャッピー」「チャッピーを起動して」は一致する。「チャッピーさんがいます」は一致しない。
- あいまい一致はしない。長音を除いた「ちゃっぴ」の 1 字違いを許すと「〜ちゃった」が当たったためである。聞き違いは `phrases` に足す。
- 一致しないが呼びかけらしい発話は、起こさずに記録する (`wake_near`)。
  - 呼びかけを含むが余りが多い、または呼びかけと 3/4 以上同じ字並びでパ行・バ行を含むものである。
  - idle_talk.log に `wake near-miss`、talk.log に `HANDOFF?:`、events に `handoff` (phase `near`) を残す。
  - 画面には `wake` (matched 偽) を送る。`phrases` の調整に使う。

引き渡しと会話中:

- 一致したら応答しない。履歴・turns にも残さない。
- `wake` (matched 真) と `handoff` (active 真) を送り、`Ev.HANDOFF` で休止に入る。鳴っている声と作りかけの生成は取り消す。
- ブラウザは、上がる 2 音を鳴らす。
- 会話中は、上りの音 (マイク・タブ) を VAD にも ASR にも入れずに捨てる。ChatGPT の声を拾えば、利用者の発話になるためである。
- マイクの音量だけを見て、閾値以上が 200ms 続けば、無操作の締め切りを延ばす。
- 再接続とミュート解除では、休止から戻さない。自発発話・無操作休止もしない。

ChatGPT の操作:

- 専用プロファイル (`data/chatgpt-chrome`) の Chrome を、`--remote-debugging-port` (127.0.0.1、`[chatgpt].port`) と `--app=<url>` で起動しておく。
- CDP で chatgpt.com のタブの状態を判定する (`PROBE_JS`)。状態は Ready・Active・Login・NeedsAction・Unsupported・Loading である。
  - 読み込みの途中は一瞬 NeedsAction になる。Login・NeedsAction・Unsupported は 2 秒続いたときだけ確定する。
  - 案内の吹き出し (`[data-radix-popper-content-wrapper]` の中の dialog) は、操作を妨げないので除く。
- Ready なら、音声ボタンを `Input.dispatchMouseEvent` で押す。マイクは `Browser.grantPermissions` で許可しておく。
- 開始ボタンが `RELOAD_S`=4 秒出なければ、ページを 1 回開き直す。
- 開始の結果は、talk.log の `HANDOFF: start (結果)`、events の `handoff` (phase `started`)、画面の `handoff` (active 真、reason に結果) で出す。

終わり:

- 0.5 秒ごとに状態を見る。
- 声も応答の更新も無いまま、最初は `first_timeout_s`、声を聞いた後は `idle_timeout_s` 経ったら、終了ボタンを押す。
  - 応答の更新は、生成中の表示と、全ターンの文字数の合計 (応答の版) で見る。タスクの作業中の表示が増えても更新とみなす。
  - 開始ボタンに 0.5 秒戻ったのを確かめる。押せなければページを開き直してマイクを切る。
- 音声の画面が 2 秒続けて無ければ、ChatGPT 側で終えたとみなす。
- `max_s` で終了ボタンを押す。タブが失われたら (`lost`)、すぐ戻る。
- 戻るときは `handoff` (active 偽と理由) を送り、`Ev.WAKE` で待機に戻る。
  - 直後の `HANDOFF_TAIL_S`=2 秒も、上りの音を捨てる。
  - ブラウザは下がる 2 音、始められなかったときは低い 2 音を鳴らし、理由を文字起こし欄に出す。
- 終わりの理由は idle / closed / max / lost、始められなかった理由は login / needs_action / unsupported / timeout / no_browser / error である。

限界:

- 呼びかけは、発話の終わり (`T_silence`) の後に判定する。
- 呼びかけに続けて言った用件は、ChatGPT に届かない。
- ChatGPT の画面が変わると、`PROBE_JS` の判定が外れる。始められないときは、音声らしいボタンの名前を warn に出す。
- ヘッドホンでは ChatGPT の声をマイクで拾えない。そのとき延長は ChatGPT の画面の更新だけに頼る。
- Chrome の remote debugging のポートは、同じ PC の他のプロセスからも操作できる。

## データモデル (SQLite, 設計書 §3.4)

- DB は `<data-dir>/idle_talk.db` である。
- DB は WAL / synchronous=NORMAL で動く。
- 書き込みは、専用スレッドで直列化する。

| テーブル | 列 |
|---|---|
| `events` | id, ts, epoch, kind, payload_json |
| `turns` | id, ts, role, text, completed(0/1), stop_position_ms, utterance_id |
| `topic_cards` | id, hook, facts, source_url, published_at, expires_at, angle, used_at, user_reaction |
| `memories` | id, content, evidence_utterance_id, updated_at, deletable, persona (ペルソナの id。NULL は共通、スキーマ v3), speaker_id (speakers.id。NULL は話者未割当、スキーマ v5。声の削除で連動削除) |
| `knowledge` | id, content, evidence_utterance_id, updated_at, deletable (0/1) (全話者・全ペルソナ共通の知識、スキーマ v6。声の削除では消えない) |
| `speakers` | id, name (NULL = 名前未登録), embedding (float32 単位ベクトルの BLOB), n (平均に使った発話数), updated_at, alias (文字起こしの仮名、スキーマ v4) |

- スキーマ版は `PRAGMA user_version` = 6 である。版 2 で `speakers`、版 3 で `memories.persona`、版 4 で `speakers.alias`、版 5 で `memories.speaker_id`、版 6 で `knowledge` を追加した。
- 古い版の DB は、起動時に列を足して移行する。
- `turns` の role は `user` / `ai` のほか、`pc` (ブラウザ補正なしモードのマイク) と `transcript` (文字起こし) がある。`transcript` の行は会話の履歴に入れない。
- 全削除 (`delete_all`) は `speakers` も消す。

### 起動時の検査と復元

```mermaid
flowchart LR
  A["起動"] --> B{"integrity_check<br/>は正常?"}
  B -- はい --> C[".bak に<br/>1 世代バックアップ"]
  B -- いいえ --> D{".bak がある?"}
  D -- はい --> E[".bak から復元"]
  D -- いいえ --> F["破損ファイルを .corrupt に退避<br/>新規作成"]
```

- 破損を検出したときは、5004 を記録する。

### 記憶

- 根拠となる発話が無い記憶は、保存を拒否する。
- 個別に削除できるのは、`deletable=1` の行だけである。

### 話題カード (RSS Topic Worker)

- 話題カードを取得するのは、RSS Topic Worker だけである。
- Worker の停止中は、一切ネットワークに接続しない。
- `idle_talk.toml` の `[topics]` で設定する (`config.load_topics`)。
  - `feeds`: http(s) URL の配列。既定は空
  - `interval_min`: 取得間隔 (分)。既定 30
  - `x_trends`: 取得のたびに X のトレンドもカードにする。既定 false
- `feeds` が空で、`x_trends` でも `[search].on` でもなければ、Worker を作らない。
- `x_trends` なら、`poll_once` のフィードの後に Yahoo! リアルタイム検索のトップ (`pageData.buzzTrend`) から上位 `TRENDS_MAX`=3 件のトレンドを取る (`web_search.x_trends`)。
  - トレンドごとに検索ページを読み、新しい投稿 `TREND_POSTS`=3 件 (各 `TREND_POST_CHARS`=60 字) を概要にする。投稿が取れないトレンドは除く。
  - 見出しはトレンドの語、URL はその語のリアルタイム検索ページ、`angle` は `x_trend`。
  - 有効期間は `TREND_TTL_MS`=6 時間。同じ語は URL で照合して 1 回だけ保存する。
  - 自発発話では「最近見かけたニュース」ではなく「X で話題になっている」として渡す。
- `main.topic_loop` は、起動直後と `interval_min` ごとに `TopicWorker.poll_once` を別スレッドで呼ぶ。
- 補充要求 (`worker.wake`) があれば、待たずに補充 (`refill`) する。
- 見出しを `hook` に、概要を `facts` に保存する。
- 概要がタグ除去後 `SUMMARY_MIN_CHARS`=30 字未満なら、リンク先のページを読む (`topic_worker.page_description`)。
  - `og:description` で概要を置き換える。無ければ `description` を使う。
  - charset は `<meta>` の指定で復号する。指定が無ければ UTF-8 で読む。
  - 取得・解析に失敗したら、元の概要のまま保存する。
- Google ニュースのリンクは使わない。記事へ HTTP リダイレクトせず、定型の説明文しか取れないためである。
- `expires_at` は、公開から 24 時間 (`TOPIC_TTL_MS`) である。
- 同じ記事は 1 回だけ保存する。
  - URL で DB を照合する。URL が無ければ見出しで照合する (`topics.has_card`)。
  - 再起動をまたいでも重複しない。
- Director は、状態の変化を `TopicWorker.on_state` に伝える。
  - `rest` に入ると、取得を止める。
  - `rest` から戻ると、取得を再開する。
  - `user_speaking` に入ると、処理中の取得を打ち切る。

### events の kind

| kind | payload | 用途 |
|---|---|---|
| `eot_wait` / `asr_done` / `llm_first_clause` / `tts_first` / `play_start` | `{turn, gpu1_load}` | 段階計測。1 ターン 5 行。G1 = play_start − eot_wait |
| `playback` | `{epoch, utterance_id, chunk_id, state, position_ms}` | G3・履歴整合 (相槌クリップは除外) |
| `cancel` | — | 割り込みによる取消 1 回につき 1 行 (`rest` への遷移による取消は含まない) |
| `echo_chain` | — | 自声起因の応答連鎖 1 回につき 1 行。自声除外の導入後、Director は書かない |
| `echo_suppressed` | `{utterance_id, text}` | 自声として捨てた認識結果 1 件につき 1 行 (M1 計測が有効なときのみ) |
| `g2_sample` | `{latency_ms}` | 発話開始 → duck / 停止開始 |
| `soak_sample` | `{rss_mib, vram_mib}` | 常駐試験 |
| `backchannel` / `backchannel_misfire` | — | 相槌の再生 / 誤発火 |
| `user_backchannel` | `{utterance_id, text}` | 利用者の相槌で止めずに話し続けた 1 回につき 1 行 |
| `spontaneous_fire` / `spontaneous_cancel` | — | 自発発話の発火 / 取消 |
| `drama_mode` | `{on}` | ドラマモードのオン / オフ |
| `drama_react` / `drama_finale` | `{}` / `{notes, rest}` | 一言 / 総合的な感想の発火 |
| `drama_skip` | `{text, held_s}` | 生成した一言を、台詞の再開で言わずに捨てた |
| `drama_echo_suppressed` | `{by, ...}` | マイクが拾ったドラマの台詞を捨てた 1 回につき 1 行。`by` は `level` / `text` / `voice` |
| `drama_self_suppressed` | — | ドラマの音に入った AI の声を台詞から捨てた 1 回につき 1 行 |
| `short_discarded` | `{utterance_id, text}` | 文脈の無い短い認識結果を捨てた 1 回につき 1 行 |
| `screen_mode` | `{on, camera}` | 画面モード・カメラモードのオン / オフ |
| `pc_mode` | `{on}` | ブラウザ補正なしモードのオン / オフ |
| `pc_echo_suppressed` | — | ブラウザ補正なしモードで、AI の声の最中に始まった発話を捨てた 1 回につき 1 行 |
| `transcribe_mode` | `{on}` | 文字起こしモードのオン / オフ |
| `handoff` | `{phase, ...}` | ChatGPT への引き渡し。phase は `near` / `start` / `started` / `end` |
| `screen_skip` | `{diff, image}` / `{diff, text}` | 画面モードで話さなかった (変化が小さい・画像なし / LLM が「なし」) |
| `run_meta` | `{host, started_at, ended_at, app_commit, sample_count}` | 終了時に 1 行。記録の出所を検証するのに使う |

- 以前は、自声の認識を `echo_chain` として記録するだけで応答していた。
- 今は、同じ一致則で自声を捨てる (`echo_suppressed`)。
- そのため、`evaluate_echo_chain` (M5) の連鎖数は常に 0 になる。
- 一致則で検出できない言い換えの連鎖は、測れない (要確認: M5 の判定方法の見直し)。

## 計測と合否判定 (設計書 §1.2 / §11.1)

| ゲート | 判定 |
|---|---|
| G1 応答遅延 | 50 ターンで p50 ≤ 1200ms かつ p95 ≤ 2000ms。`gpu1_load=true` の標本は別集計 (E9: GPU1 負荷下で p50 ≤ 1200ms) |
| G2 割り込み反応 | p95 ≤ 250ms |
| G3 旧世代音声 | 旧 epoch の再生 0 件 |
| 履歴整合 | turns と playback の照合で不整合 0 件 |
| G5 常駐 | 8 時間・1 分ごとの記録で、RSS の回帰傾きが 1.0 MiB/h 以下 (`analyze_soak`) |
| E10 / M5 | 20 分の記録で自声起因の応答連鎖 0 回、cancel 1 件以上 (`evaluate_echo_chain`) |

- `validate_run_meta` は次を検査する。不備があれば `ProvenanceError` を投げる。
  - run_meta の 5 キー
  - 期間の下限
  - ts の単調性
  - `sample_count` と実際の行数の一致
- 常駐試験の間隔検査 (`interval_ms=60000`) は、run_meta 以外の全行の隣接 ts 間隔にかかる。`soak_sample` の行だけではない。
- この点は運用フェーズで確認する (README「運用フェーズでの確認事項」)。

## 設定既定値 (`config.Config`, 設計書 §8.1)

時間は、特記なき限り ms である。

| 分類 | 値 |
|---|---|
| 発話区間と割り込み | `T_silence`=400、`MIN_SEG`=200、`T_confirm`=400 (300〜500)、`OVERLAP_MAX`=300、`DUCK_GAIN`=0.2 |
| 相槌と自発発話 | `SIL_BACKCHANNEL`=300 (250〜350 かつ `T_silence` 未満)、`BC_COOLDOWN`=5s、`spont_interval_s` 10〜3600 (既定 1200) |
| 通信と休止 | `PING_INTERVAL`=5s、`IDLE_TIMEOUT`=1800s |
| 遅延予算と試験 | `VAR_SUM`=750、`G2_SUM`=130、`TTS_RATIO_MAX`=0.7、`TTS_GPU_THRESH`=300、`TEST_N`=20、`N_TURNS`=8、`DB_BACKUP`=1 |

- 範囲外の値は、`Config` を生成した時点で `ValueError` になる。

## ブラウザ (web/)

画面 (`index.html` + `client.js`):

- 画面は WS の接続・再接続を行い、state と error を表示する。
- 設定欄の項目: ミュート・自発発話・ラジオ・間隔・休止時間帯・声・ペルソナ・音量。
- 接続先ポートは `?port=` で決める。無ければ配信元の `/config.json` の `ws_port` を使う。
- 画面の右上の接続トグルで、接続と停止を切り替える (2026-10-19 に「開始」ボタンから変えた)。
  - 接続にすると、マイクを開いて WS をつなぐ。操作中はトグルを押せない。マイク取り込みと接続が二重になるためである。
  - 停止にすると、WS を閉じ、録音・共有・再生を解放する。停止後は送信も再接続もしない。
  - 停止は休止 (ミュート) と違う。休止は接続したまま背景処理を止める。
- モードのボタン (ドラマ・画面・カメラ・ブラウザ補正なし・文字起こし) は、hello を済ませた間 (`linked`) だけ押せる (2026-11-20)。
  - 起動中の `/config.json` は `vision` を偽で返すことがある。その間に共有を始めると、映像トラックを止めてしまうためである。
  - 使用中のモードがあれば、他のモードのボタンは押せない。
- 状態欄の下に、「ドラマ視聴中」「画面を見ています」「前面のウィンドウを見ています」等を出す。
- `snap` を受けたら、共有中のドラマか画面から 1 枚を返す。どちらも無ければ `reason`「not sharing」を返す。
- WS が切れた・つながらなかったときは、状態を「再接続中…」にし、2 秒 (`RECONNECT_MS`) ごとにつなぎ直す。マイクと共有中のタブの音はそのまま使い続ける。
- 切断中と hello 前は、マイクのフレームも JSON も送らない。
- 切断時に、再生キューを報告なしで捨て、epoch を 0 から受け直す (`player.reset`)。サーバを再起動すると epoch が 0 に戻るため、前の接続の epoch を覚えていると新しい音声をすべて旧世代として捨ててしまう。
- エラー表示:
  - 一時的な失敗 (5001 LLM・5002 TTS・5003 ASR) の表示は、次に再生が始まった (`playback` の `started` を送った) ときに消す (`errorResolved`)。
  - 接続できたとき・共有を始めたときも、エラー表示を消す。
- ミュート中は、状態表示に「(休止)」と添える。状態が `rest` になったら重ねて書かない。
- 検索中は、状態欄に検索語を出す (`search`)。

URL 欄:

- `links` の URL を、画面の URL 欄に出す。
- URL 自体をリンクにする。タイトルは添え書きにする。クリックで別タブに開く。
- 新しいものを先頭に積む。
- 100 行を超えたら、古い順に消す。
- 同じ URL は、先頭へ付け直す。

文字起こし欄 (URL 欄の下):

- `transcript` の発話を、話者のラベルつきで出す。
- 新しいものを先頭に積む (2026-12-15。以前は末尾)。500 行を超えたら古い順 (末尾) から消す。先頭を見ている間だけ先頭にスクロールを保ち、下へ遡って読んでいる間は動かさない。
- AI の発話本文 (`text`) も「AI」で出す。同じ `epoch`・`utterance_id` の文節は 1 行に追記し、再接続後は別の行にする。音声の送出時点の本文であり、割り込みで再生されなかった分も含み得る。
- 文字起こしモード以外でも、Director は応答に使った認識結果を送る (`_show_heard`、2026-11-04)。会話中に何と聞き取られたかを確かめるためである。
  - 話者は名前、無ければ「あなた」、ブラウザ補正なしモードでは「PC」である。
  - ドラマモードでは、タブの台詞も「ドラマ」で送る。AI の声として捨てた分は除く。
  - これらは画面に出すだけで、turns・talk.log は従来どおりである。
- 文字起こしモードの `partial` は、灰色の破線の 1 行で先頭に出す。確定の `uid` 以下の仮の文字を消す。
- `wake` と `handoff` の結果も、「呼びかけ」「ChatGPT」の話者でこの欄に出す。

AI が見た画像 (2026-11-20):

- `vision` を受けたら、画面の「AI が見た画像」に最新の 1 枚だけを出す。保存はしない。
- Director が送るのは、LLM に見せた画像である。
  - ドラマの一言・感想に使った画面
  - 画面・カメラモードで、変化ありと判定した 1 枚
  - 見ているページの代わりに撮った画面

マイク:

- マイクは次の設定で取る: `echoCancellation: true`・`noiseSuppression: true`・`autoGainControl: false`・モノラル。
- AGC を切るのは、VAD の自動校正の雑音推定を乱すためである。

取り込み (`worklet.js`):

- `worklet.js` は、AudioWorklet で 16kHz mono s16le の 20ms フレームに区切る。
- 各フレームに u32 の連番を付ける。
- 実際のサンプルレートが 16kHz でなければ、変換する。

再生 (`player.js`):

- `player.js` は epoch ごとに再生する。
- `duck` / `cancel` / `resume` を処理し、`playback` を通知する。
- 旧 epoch のチャンクは再生しない。
- PCM は 24kHz として再生する (`DEFAULT_PCM_RATE`)。`clients.TTS_RATE` と一致させる。
- 再生中 1 + 先読み `MAX_LOOKAHEAD`=1 チャンクを超えて届いたチャンクは、`dropped` で捨てる。
- 音量:
  - 画面の音量欄 (0〜200%、5% 刻み) は、ブラウザ内だけで掛ける。サーバには送らない。
  - duck 用の gain とは別の GainNode で掛ける (`createWebAudioSink` の `setVolume`)。
  - 値は 0〜`MAX_VOLUME`=2 に収める。数値でなければ 1 とする (`clampVolume`)。
  - 開始前でも変えられる。`localStorage` の `idle-talk.volume` に残す。
  - `[tts].volume` (AivisSpeech の `volumeScale`) とは別である。

下りのフロー制御:

```mermaid
flowchart LR
  A["Director<br/>(_flush_down)"] -- "最大 2 チャンク<br/>(再生中 1 + 先読み 1)" --> B["player.js"]
  B -- "finished / dropped" --> A
```

- Director は、送出済みで報告の無いチャンクを、再生中 1 + `DOWN_LOOKAHEAD`=1 までに抑える。
- 報告を待ってから、次のチャンクを送る (`director._flush_down`)。
- `dropped` も再生終了として扱う。待ち続けると完了判定が来ず、応答・自発発話が止まるためである。

その他のファイル:

- `web/*.js` は、ブラウザでは classic script として同じグローバルスコープに読まれる。そのため各ファイルを IIFE で閉じる。
- `web/tests/browser_globals.test.js` が、同時読込を検査する。
- `capture_check.html` / `capture_check.js` は、取り込みの実現性 C1〜C4 を判定する。結果 JSON を保存する。
  - C1: echoCancellation 制約
  - C2: フレームの配信
  - C3: 連番の連続性
  - C4: フレーム長
- `aec_probe.js` は、AEC の実測プローブである。`getUserMedia({echoCancellation:true})` を使う。
- `partner_probe.html` は、相手の AI のマイクに AI の声が届くかを測るページである。ボタンは利用者の操作で押す。

## Agent Plugins (`agent-plugins/idle-talk/`)

- `agent-plugins/idle-talk/` は、エージェントに idle-talk を使わせるためのパッケージである。
- `plugin.json` が、導入スキルを指定する。
- `skills/idle-talk/SKILL.md` が、接続・モード選択・取消・権限の境界を定める。
- `tests/test_agent_plugin_manifest.py` が manifest とパスの境界を、`tests/test_agent_plugin_skill.py` がスキルの約束事を検査する。
- 設計の案は `docs/plans/2026-10-20-agent-plugins.md` (status: draft) にある。

## テスト

- 既定のテスト: `pytest` (`-m 'not integration'`) と `node --test web/tests/*.test.js`。実サービスは不要である。
- 実機のテスト: `pytest -m integration` と `web/tests/capture_record_live.js`。
- 実機のテストは、運用フェーズで実施する。手順と合格条件は README にある。
- 実機のテストは skip を使わない。前提が欠けていれば失敗する。

## 用語集

| 用語 | 意味 |
|---|---|
| Director | 状態機械を持ち、ブラウザ・ASR・LLM・TTS・DB をつなぐ Python の本体プロセス |
| epoch | 取消の世代番号。取消が確定するたびに +1 し、古い世代の生成物を捨てる |
| チャンク | 下りで送る音声の単位。`epoch/utterance_id/chunk_id` で識別する |
| 節 | LLM の出力を句点・読点などで区切った、合成できる最小のまとまり |
| duck | AI の音量を下げること (`DUCK_GAIN`) |
| 停止語 | 言うと AI の発話を即止める語 (`STOP_WORDS`) |
| 相槌語 | AI の話の途中に言っても発話を止めない語 (うん・へえ・なるほど 等) |
| 自声除外 | スピーカーから回り込んだ AI 自身の声の認識結果を捨てること |
| 回り込み | スピーカーの音をマイクが拾うこと |
| 幻聴 | 音声認識が無音や雑音から出した偽の文字列 |
| 語なし | 認識結果に英数字・かな漢字が無い、または 1 音だけであること |
| 自発発話 | 沈黙が続いたときに AI から話しかけること |
| 雑談モード | 自発発話が動く前提のモード。コード上に切り替えは無く、`spontaneous.py` の説明にだけ現れる (要確認) |
| ラジオモード | 返事を求めず、AI が数秒おきに独り語りを続けるモード |
| 休止 (`rest`) | ミュート・無操作・連続失敗で入る状態。背景処理を止める |
| 休止時間帯 | 自発発話をしない時刻の範囲 (`quiet_start`〜`quiet_end`) |
| 話題カード | ニュース記事から作る、自発発話の話題 (`topic_cards`) |
| 記憶 | 利用者の好み・習慣などを「利用者は〜」の 1 文で保存したもの (`memories`) |
| ペルソナ | AI の人物設定 (名前・性格・口調)。声とは別に選ぶ |
| 話者埋め込み | 声の特徴を表すベクトル。話者識別に使う |
| ドラマモード | 共有したタブの音を聞き、一言や感想を言うモード |
| 一言 | ドラマの場面の切れ目に AI が言う 25 字以内の短い感想 |
| 総合的な感想 | ドラマの台詞が長く途切れたときに話す、2〜4 文の感想 |
| あらすじメモ | ドラマの台詞を裏で要約した 60 字以内のメモ。感想の材料にする |
| 画面モード | 共有した画面か前面のウィンドウをときどき見て、変化があれば一言話しかけるモード |
| 画面 1 枚 (`snap`) | 一言・感想の直前に Director がブラウザに求める、今の 1 コマの JPEG |
| 縮小画像 (`thumb`) | 画面を 32×18 の明るさ 1 バイトずつに縮めたもの。画面モードの変化の判定に使う |
| タブの音の回り込み | ドラマモードで、スピーカーから出たタブの音をマイクが拾うこと。AEC で消えないので、閾値を上げて抑える |
| 文脈の無い短い認識結果 | AI の声と関係の無い時点の、`short_chars` 字以下の認識結果。物音の聞き違いとして捨てる |
| カメラモード | Web カメラ・ネットワークカメラの映像をときどき見て、変化があれば一言話しかけるモード |
| ソース | カメラモードで見る 1 つのカメラ。`cameras.toml` の `[[source]]` |
| 見ているページ | 前面のブラウザで開いているページ。頼まれたら本文を読んで答える |
| ブラウザ補正なしモード | スピーカーで鳴る別の音声 AI と話すモード。AI の声とマイクを Director が扱う。旧称「PC と話す」 |
| モニター | ブラウザ補正なしモードで、AI の声を Chrome の外からスピーカーに鳴らす仕組み (`monitor.Monitor`) |
| 文字起こしモード | AI が話さず、聞こえた声を話者のラベルつきで文字にするモード |
| 仮の文字 (`partial`) | 文字起こしモードで、区間を確定する前に 1 秒ごとに出す途中の認識結果 |
| 仮名 (`alias`) | 名前の無い声に、声の高さと抑揚から付ける「低く落ち着いた声1」のような呼び名 |
| 呼びかけ | ChatGPT の音声会話を始める言葉 (`[chatgpt].phrases`、既定「チャッピー」) |
| 引き渡し (handoff) | 呼びかけで idle-talk が休止し、ChatGPT の音声会話に代わること |
| 接続トグル | 画面の右上で、マイクと WS の接続・停止を切り替える操作 |
