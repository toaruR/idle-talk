"""起動・停止ラッパー: python -m idle_talk.ctl start|stop|restart|status|memories|knowledge|speakers|asr。

asr_worker と main をバックグラウンドで起動し、出力は data_dir の asr_worker.log / idle_talk.log に追記する。
[aivis].engine があれば、その前に AivisSpeech Engine を起動して応答を待つ (main の起動時の空合成と声の一覧取得に間に合わせる)。
既に [ports].tts で応答していれば起動せず、stop でも止めない (ctl が起動したもの = aivisspeech.pid だけ止める)。
二重起動は各プロセスが書く PID ファイル (idle_talk.pid / asr_worker.pid) の生存確認で拒否する。
停止は main に停止ファイルを置いて正常終了 (run_meta 記録・llama-server 停止) を待ち、
STOP_TIMEOUT_S 内に終わらなければ強制終了する。asr_worker は保存する状態が無いので即終了する。
memories は話者の記憶、knowledge は全員の共有知識の一覧表示と削除 (--delete ID / --clear)。起動中でも使える (WAL)。
speakers は覚えた声 (話者識別、設計書 6.4) の一覧表示と削除 (--delete ID / --clear)。起動中の削除は再起動後に効く。
asr は音声認識のエンジンの表示と切り換え (asr reazon / asr kanaria / asr haas / asr haas15 / asr haas15-cpu)。設定ファイルの [asr].engine を書き換え、
asr_worker だけを再起動する (会話・LLM は止めない。再起動中の数秒は認識できない)。
asr haas15 --fallback kanaria は特殊モード ([asr].fallback。haas15 が空なら声の多い区間だけ kanaria で認識し直す)。
--fallback を付けずに asr <エンジン> とすれば通常のモード (fallback = "") に戻る。
"""
from __future__ import annotations

import argparse
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from .config import (ASR_ENGINES, ASR_FALLBACKS, FALLBACK_ENGINES, SETTINGS_FILE, load_aivis_launch, load_asr,
                     load_chibi, load_ports)
from .errors import EXIT_DUPLICATE_LAUNCH
from .main import DB_FILE, PID_FILE, STOP_FILE
from .portlock import pid_alive

ASR_PID_FILE = "asr_worker.pid"
AIVIS_PID_FILE = "aivisspeech.pid"  # ctl が起動した TTS (AivisSpeech Engine か chibi_server。エンジン自身は書かない)
AIVIS_READY_TIMEOUT_S = 90.0  # AivisSpeech Engine の起動 (モデル読込) 待ち上限。超えても main は起動する
START_CHECK_S = 5.0  # 起動直後の失敗 (import エラー・ポート使用中など) を待つ時間
STOP_TIMEOUT_S = 20.0  # 正常終了の待ち上限。超えたら強制終了
POLL_S = 0.2


def read_pid(path: Path) -> int | None:
    """PID ファイルの PID が生存していれば返す。無い・壊れている・死んでいれば None。"""
    try:
        pid = int(path.read_text().strip())
    except (ValueError, OSError):
        return None
    return pid if pid_alive(pid) else None


def wait_until(cond: Callable[[], bool], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(POLL_S)
    return cond()


def spawn(module: str, args: list[str], log_path: Path, python: str = "") -> subprocess.Popen:
    """端末から切り離して python -m module を起動する (端末を閉じても・Ctrl+C でも止まらない)。

    python を指定すればその Python で起動する (asr_worker を torch の入った venv で動かす [asr].python)。"""
    return spawn_exe([python or sys.executable, "-m", module, *args], log_path)


def spawn_exe(argv: list[str], log_path: Path) -> subprocess.Popen:
    """端末から切り離して argv を起動し、出力を log_path に追記する。"""
    kw: dict = {}
    if sys.platform == "win32":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True
    with log_path.open("ab") as out:
        return subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kw)


def asr_python(config: str | Path) -> str:
    """[asr].python (asr_worker を動かす Python)。相対パスは設定ファイルのフォルダから解決する。空なら空。"""
    py = load_asr(config).python
    if not py or Path(py).is_absolute():
        return py
    return str(Path(config).resolve().parent / py)


def start_one(name: str, module: str, args: list[str], pid_file: Path, log_path: Path,
              python: str = "") -> int | None:
    """起動して PID ファイルが書かれるのを待つ。起動直後に終了したら None。"""
    proc = spawn(module, args, log_path, python) if python else spawn(module, args, log_path)
    if wait_until(lambda: read_pid(pid_file) is not None or proc.poll() is not None, START_CHECK_S) \
            and proc.poll() is not None:
        print(f"{name}: failed to start (exit {proc.returncode}). see {log_path}")
        return None
    pid = read_pid(pid_file)
    print(f"{name}: started (pid {pid or proc.pid})")
    return pid or proc.pid


def kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)  # Windows では TerminateProcess
    except OSError:
        pass


def kill_tree(pid: int) -> None:
    """子プロセスごと終了する (AivisSpeech Engine は子プロセスを持ちうる)。"""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:
        kill(pid)


def tts_ready(base_url: str, timeout: float = 1.0) -> bool:
    """AivisSpeech Engine の /version が 200 なら True (起動中・接続不能は False)。"""
    try:
        with urllib.request.urlopen(f"{base_url}/version", timeout=timeout) as r:
            return r.status == 200
    except OSError:
        return False


def tts_name(config: str | Path) -> str:
    """ctl の表示に使う TTS の名前 ([chibi].on なら chibi-tts)。"""
    return "chibi-tts" if load_chibi(config).on else "aivisspeech"


def chibi_python(config: str | Path) -> str:
    """[chibi].python。相対パスは設定ファイルのフォルダから解決する。空なら idle-talk と同じ Python。

    engine = "runtime" は torch が要らないので、python によらず idle-talk と同じ Python で動かす。"""
    c = load_chibi(config)
    py = c.python
    if not py or c.engine == "runtime":
        return sys.executable
    return py if Path(py).is_absolute() else str(Path(config).resolve().parent / py)


def start_aivis(args: argparse.Namespace, data_dir: Path) -> None:
    """[aivis].engine があれば AivisSpeech Engine を起動して応答を待つ。失敗しても main は起動する (声なしで動く)。

    [chibi].on なら AivisSpeech の代わりに chibi_server (同じ API の chibi-tts) を起動する。"""
    port = load_ports(args.config).tts
    url = f"http://127.0.0.1:{port}"
    name = tts_name(args.config)
    if tts_ready(url):
        print(f"{name}: already running")
        return
    if name == "chibi-tts":
        log_path = data_dir / "chibi_tts.log"
        argv = [chibi_python(args.config), "-m", "idle_talk.chibi_server", "--config", str(args.config),
                "--port", str(port)]
    else:
        launch = load_aivis_launch(args.config)
        if not launch.engine:
            print(f"aivisspeech: not running on port {port} (start it manually, or set [aivis].engine)")
            return
        log_path = data_dir / "aivisspeech.log"
        argv = [launch.engine, "--host", "127.0.0.1", "--port", str(port),
                "--use_gpu" if launch.use_gpu else "--no-use_gpu", "--output_log_utf8"]
    try:
        proc = spawn_exe(argv, log_path)
    except OSError as e:
        print(f"{name}: failed to start ({e})")
        return
    (data_dir / AIVIS_PID_FILE).write_text(str(proc.pid))
    if wait_until(lambda: tts_ready(url) or proc.poll() is not None, AIVIS_READY_TIMEOUT_S) and proc.poll() is None:
        print(f"{name}: started (pid {proc.pid})")
    elif proc.poll() is not None:
        (data_dir / AIVIS_PID_FILE).unlink(missing_ok=True)
        print(f"{name}: failed to start (exit {proc.returncode}). see {log_path}")
    else:
        print(f"{name}: not ready within {AIVIS_READY_TIMEOUT_S:.0f}s (pid {proc.pid}). see {log_path}")


def cmd_start(args: argparse.Namespace, data_dir: Path) -> int:
    pid = read_pid(data_dir / PID_FILE)
    if pid is not None:
        print(f"idle-talk: already running (pid {pid})")
        return EXIT_DUPLICATE_LAUNCH
    data_dir.mkdir(parents=True, exist_ok=True)
    start_aivis(args, data_dir)
    common = ["--config", str(args.config)]
    asr_pid = read_pid(data_dir / ASR_PID_FILE)
    if asr_pid is not None:
        print(f"asr_worker: already running (pid {asr_pid})")
    elif start_one("asr_worker", "idle_talk.asr_worker", [*common, "--pid-file", str(data_dir / ASR_PID_FILE)],
                   data_dir / ASR_PID_FILE, data_dir / "asr_worker.log",
                   python=asr_python(args.config)) is None:
        return 1
    if start_one("idle-talk", "idle_talk.main", [*common, "--data-dir", str(data_dir)],
                 data_dir / PID_FILE, data_dir / "idle_talk.log") is None:
        return 1
    print(f"open http://127.0.0.1:{load_ports(args.config).web}/")
    return 0


def cmd_stop(args: argparse.Namespace, data_dir: Path) -> int:
    pid = read_pid(data_dir / PID_FILE)
    stop_file = data_dir / STOP_FILE
    if pid is None:
        print("idle-talk: not running")
    else:
        stop_file.write_text("")
        if wait_until(lambda: not pid_alive(pid), STOP_TIMEOUT_S):
            print(f"idle-talk: stopped (pid {pid})")
        else:
            kill(pid)
            print(f"idle-talk: killed after {STOP_TIMEOUT_S:.0f}s (pid {pid}); llama-server may be left running")
    stop_file.unlink(missing_ok=True)
    if read_pid(data_dir / ASR_PID_FILE) is None:
        print("asr_worker: not running")
    else:
        stop_asr_worker(data_dir)
    aivis_pid = read_pid(data_dir / AIVIS_PID_FILE)
    if aivis_pid is not None:
        kill_tree(aivis_pid)
        wait_until(lambda: not pid_alive(aivis_pid), STOP_TIMEOUT_S)
        print(f"{tts_name(args.config)}: stopped (pid {aivis_pid})")
    (data_dir / AIVIS_PID_FILE).unlink(missing_ok=True)
    return 0


def set_asr_engine(path: Path, engine: str) -> None:
    """設定ファイルの [asr].engine を書き換える (他の行・コメントはそのまま)。無ければ [asr] に足す。"""
    set_asr_value(path, "engine", engine)


def set_asr_value(path: Path, key: str, value: str) -> None:
    """設定ファイルの [asr] の文字列の値 key を書き換える (他の行・コメントはそのまま)。無ければ [asr] に足す。"""
    raw = path.read_bytes() if path.is_file() else b""
    newline = "\r\n" if b"\r\n" in raw else "\n"  # 元の改行 (Windows のメモ帳なら CRLF) を保つ
    text = raw.decode("utf-8").replace("\r\n", "\n")
    line = f'{key} = "{value}"'
    m = re.search(r"(?m)^\[asr\][ \t]*(#.*)?$", text)
    if m is None:
        text = text + ("" if text.endswith("\n") or not text else "\n") + f"\n[asr]\n{line}\n"
    else:
        nxt = re.search(r"(?m)^\[", text[m.end():])
        body_end = m.end() + (nxt.start() if nxt else len(text) - m.end())
        body = text[m.end():body_end]
        new_body, n = re.subn(rf'(?m)^{key}[ \t]*=[ \t]*"[^"\n]*"', line, body, count=1)
        if n == 0:
            new_body = "\n" + line + body
        text = text[:m.end()] + new_body + text[body_end:]
    path.write_bytes(text.replace("\n", newline).encode("utf-8"))


def stop_asr_worker(data_dir: Path) -> None:
    asr_pid = read_pid(data_dir / ASR_PID_FILE)
    if asr_pid is None:
        return
    kill(asr_pid)
    wait_until(lambda: not pid_alive(asr_pid), STOP_TIMEOUT_S)
    (data_dir / ASR_PID_FILE).unlink(missing_ok=True)
    print(f"asr_worker: stopped (pid {asr_pid})")


def cmd_asr(args: argparse.Namespace, data_dir: Path) -> int:
    """引数なしなら今のエンジンを表示。エンジンを指定したら設定を書き換え、起動中の asr_worker を入れ替える。

    --fallback を付けると特殊モード ([asr].fallback)。付けなければ通常のモード (fallback = "") にする。"""
    cur = load_asr(args.config)
    current = cur.engine
    fallback = getattr(args, "fallback", None) or ""
    if args.engine is None:
        if fallback:
            print("asr: --fallback はエンジンと一緒に指定する (例: idle-talk.cmd asr haas15 --fallback kanaria)")
            return 2
        running = read_pid(data_dir / ASR_PID_FILE)
        mode = f", 特殊モード: 空なら {cur.fallback} で認識し直す" if cur.fallback else ""
        print(f"asr: {current}{mode} (asr_worker {'running' if running else 'stopped'})")
        print(f"切り換え: idle-talk.cmd asr {'|'.join(ASR_ENGINES)}")
        print(f"特殊モード: idle-talk.cmd asr {'|'.join(FALLBACK_ENGINES)} --fallback {'|'.join(x for x in ASR_FALLBACKS if x)}"
              " (--fallback なしで通常のモード)")
        return 0
    if fallback and args.engine not in FALLBACK_ENGINES:
        print(f"asr: --fallback は {'/'.join(FALLBACK_ENGINES)} だけで使える ({args.engine})")
        return 2
    if args.engine != current:
        set_asr_engine(args.config, args.engine)
        print(f"asr: {current} -> {args.engine} ({args.config})")
    else:
        print(f"asr: {current}")
    if fallback != cur.fallback:
        set_asr_value(args.config, "fallback", fallback)
        print(f"asr: fallback {cur.fallback or 'off'} -> {fallback or 'off'}"
              + (" (特殊モード)" if fallback else " (通常のモード)"))
    load_asr(args.config)  # 書き換えた設定を検証する
    if read_pid(data_dir / PID_FILE) is None and read_pid(data_dir / ASR_PID_FILE) is None:
        return 0  # 止まっていれば次の start で効く
    stop_asr_worker(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    pid = start_one("asr_worker", "idle_talk.asr_worker",
                    ["--config", str(args.config), "--pid-file", str(data_dir / ASR_PID_FILE)],
                    data_dir / ASR_PID_FILE, data_dir / "asr_worker.log",
                    python=asr_python(args.config))
    return 0 if pid is not None else 1


def cmd_status(args: argparse.Namespace, data_dir: Path) -> int:
    pid = read_pid(data_dir / PID_FILE)
    asr_pid = read_pid(data_dir / ASR_PID_FILE)
    print(f"idle-talk: {f'running (pid {pid})' if pid else 'stopped'}")
    asr = load_asr(args.config)
    mode = f" + fallback {asr.fallback}" if asr.fallback else ""
    print(f"asr_worker: {f'running (pid {asr_pid})' if asr_pid else 'stopped'} ({asr.engine}{mode})")
    aivis = tts_ready(f"http://127.0.0.1:{load_ports(args.config).tts}")
    print(f"{tts_name(args.config)}: {'running' if aivis else 'stopped'}")
    if pid:
        print(f"open http://127.0.0.1:{load_ports(args.config).web}/")
    return 0 if pid else 3


def cmd_memories(args: argparse.Namespace, data_dir: Path) -> int:
    """記憶の確認・削除 (設計書 3.4: 利用者が確認・削除できる)。削除できるのは deletable=1 の行だけ。"""
    db = data_dir / DB_FILE
    if not db.exists():
        print(f"no database: {db}")
        return 1
    con = sqlite3.connect(str(db), isolation_level=None)
    try:
        if args.clear:
            n = con.execute("DELETE FROM memories WHERE deletable=1").rowcount
            print(f"deleted {n} memories")
        elif args.delete is not None:
            n = con.execute("DELETE FROM memories WHERE id=? AND deletable=1", (args.delete,)).rowcount
            print(f"deleted memory {args.delete}" if n else f"memory {args.delete}: not found or not deletable")
            return 0 if n else 1
        else:
            has_persona = "persona" in {r[1] for r in con.execute("PRAGMA table_info(memories)")}  # v2 以前の DB
            has_speaker = "speaker_id" in {r[1] for r in con.execute("PRAGMA table_info(memories)")}
            rows = con.execute(f"SELECT id, content, deletable, {'persona' if has_persona else 'NULL'}, "
                               f"{'speaker_id' if has_speaker else 'NULL'} FROM memories ORDER BY id").fetchall()
            for mid, content, deletable, persona, sid in rows:
                speaker = "話者未割当"
                if sid is not None:
                    row = con.execute("SELECT name FROM speakers WHERE id=?", (sid,)).fetchone()
                    speaker = f"声 {sid}: {row[0] if row and row[0] else '(名前未登録)'}"
                print(f"{mid:4d}{'' if deletable else ' (固定)'}  [{persona or '共通'}] [{speaker}]  {content}")
            if not rows:
                print("no memories")
    finally:
        con.close()
    return 0


def cmd_knowledge(args: argparse.Namespace, data_dir: Path) -> int:
    """全話者・全ペルソナ共通の知識の確認・削除。個人の記憶には触れない。"""
    db = data_dir / DB_FILE
    if not db.exists():
        print(f"no database: {db}")
        return 1
    con = sqlite3.connect(str(db), isolation_level=None)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge'").fetchone():
            print("no shared knowledge")
            return 1 if args.delete is not None else 0
        if args.clear:
            n = con.execute("DELETE FROM knowledge WHERE deletable=1").rowcount
            print(f"deleted {n} shared knowledge records")
        elif args.delete is not None:
            n = con.execute("DELETE FROM knowledge WHERE id=? AND deletable=1", (args.delete,)).rowcount
            print(f"deleted shared knowledge {args.delete}" if n else f"shared knowledge {args.delete}: not found or not deletable")
            return 0 if n else 1
        else:
            rows = con.execute("SELECT id, content, deletable FROM knowledge ORDER BY id").fetchall()
            for mid, content, deletable in rows:
                print(f"{mid:4d}{'' if deletable else ' (固定)'}  [全員共通]  {content}")
            if not rows:
                print("no shared knowledge")
    finally:
        con.close()
    return 0


def cmd_speakers(args: argparse.Namespace, data_dir: Path) -> int:
    """覚えた声と名前の確認・削除。声の特徴そのものは表示しない。"""
    db = data_dir / DB_FILE
    if not db.exists():
        print(f"no database: {db}")
        return 1
    con = sqlite3.connect(str(db), isolation_level=None)
    con.execute("PRAGMA foreign_keys=ON")
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='speakers'").fetchone():
            print("no speakers")
            return 0
        if args.clear:
            n = con.execute("DELETE FROM speakers").rowcount
            print(f"deleted {n} speakers")
        elif args.delete is not None:
            n = con.execute("DELETE FROM speakers WHERE id=?", (args.delete,)).rowcount
            print(f"deleted speaker {args.delete}" if n else f"speaker {args.delete}: not found")
            return 0 if n else 1
        else:
            has_alias = "alias" in {r[1] for r in con.execute("PRAGMA table_info(speakers)")}  # v3 以前の DB には無い
            rows = con.execute(f"SELECT id, name, n, {'alias' if has_alias else 'NULL'} FROM speakers ORDER BY id").fetchall()
            for sid, name, n, alias in rows:
                print(f"{sid:4d}  {name or '(名前未登録)'}  {n} 発話" + (f"  (仮名: {alias})" if alias else ""))
            if not rows:
                print("no speakers")
    finally:
        con.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "remo":
        from .remo import main as remo_main

        return remo_main(argv[1:])
    p = argparse.ArgumentParser(prog="idle-talk-ctl")
    p.add_argument("command", choices=("start", "stop", "restart", "status", "memories", "knowledge", "speakers", "asr", "remo"))
    p.add_argument("engine", nargs="?", choices=ASR_ENGINES, help="asr: 切り換え先の音声認識エンジン")
    p.add_argument("--fallback", choices=[x for x in ASR_FALLBACKS if x],
                   help="asr: 特殊モード。haas15 が空なら声の多い区間だけこのエンジンで認識し直す (付けなければ通常のモード)")
    p.add_argument("--config", default=SETTINGS_FILE)
    p.add_argument("--data-dir", default="data")
    p.add_argument("--delete", type=int, metavar="ID", help="memories / knowledge / speakers: 指定 id を削除")
    p.add_argument("--clear", action="store_true", help="memories / knowledge: 削除可能な行をすべて削除 / speakers: 覚えた声をすべて削除")
    args = p.parse_args(argv)
    args.config = Path(args.config).resolve()
    data_dir = Path(args.data_dir).resolve()
    if args.command == "restart":
        cmd_stop(args, data_dir)
        return cmd_start(args, data_dir)
    return {"start": cmd_start, "stop": cmd_stop, "status": cmd_status,
            "memories": cmd_memories, "knowledge": cmd_knowledge, "speakers": cmd_speakers, "asr": cmd_asr}[args.command](args, data_dir)


if __name__ == "__main__":
    raise SystemExit(main())
