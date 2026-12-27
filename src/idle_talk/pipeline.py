"""応答パイプライン (設計書 3.3 / 4.3)。LLM 節分割 -> TTS 直列 -> 再生。cancel は LLM/ASR 完了を待たない。"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from collections.abc import Callable, Iterable
from typing import Any

from .browser_page import PAGE_FAIL, PAGE_NOTICE, SUMMARY_NOTICE, page_messages, wants_page, wants_summary
from .clause import ClauseSplitter, is_synthesizable
from .clients import ClientError
from .epoch import Epoch
from .errors import ERR_LLM_TIMEOUT, ERR_TTS_FAILED
from .now_note import with_now_note
from .persona import FALLBACK_END, FALLBACK_START
from .talk_length import with_chat_note
from .web_search import (ANSWER_TURNS, LINK_NOTICE, SEARCH_INCOMPLETE_NOTICE, SEARCH_MAX_ROUNDS, SEARCH_NOTICE,
                         SEARCH_WAIT_NOTICE, SEARCH_WAIT_S, find_mark, link_items, parse_query,
                         research_messages, with_link_rule, with_search_rule)

log = logging.getLogger("idle_talk.pipeline")
_END = object()
_NOTICES = frozenset({SEARCH_NOTICE, SEARCH_WAIT_NOTICE, PAGE_NOTICE})  # 返答の前のお知らせ (話したに数えない)


# 操作しなかった発話への普通の返答で、操作成功を作り話にしない。
CONTROL_NOTE = "\n今回は家電操作を実行していません。家電を操作したと答えないでください。"


def with_control_note(messages: list[dict]) -> list[dict]:
    if messages and messages[0]["role"] == "system":
        return [dict(messages[0], content=messages[0]["content"] + CONTROL_NOTE)] + messages[1:]
    return [{"role": "system", "content": CONTROL_NOTE}] + messages


class ResponsePipeline:
    """synthesize(text)->wav / llm_stream(messages)->tokens / cancel_tts() は同期ブロッキング関数。
    emit(msg) は WS 向けメッセージ、on_audio(epoch, utt_id, chunk_id, text, wav) は音声チャンク出力。"""

    def __init__(self, llm_stream: Callable[[list[dict]], Iterable[str]],
                 synthesize: Callable[[str], bytes], cancel_tts: Callable[[], None],
                 on_audio: Callable[[int, int, int, str, bytes], None],
                 emit: Callable[[dict], None], epoch: Epoch | None = None,
                 now_ms: Callable[[], int] = lambda: int(time.time() * 1000)) -> None:
        self._llm = llm_stream
        self._tts = synthesize
        self._cancel_tts = cancel_tts
        self._on_audio = on_audio
        self._emit = emit
        self._now_ms = now_ms
        self.epoch = epoch or Epoch()
        self._tts_lock = asyncio.Lock()
        self._utt = 0
        self.discarded = 0
        self.links: list[dict] = []  # 直近の検索結果の [{title, url}]。「URL を教えて」で画面に出す
        # LLM が失敗したときの一言 (引数は途中まで話したか)。Director がペルソナのものに差し替える
        self.fallback: Callable[[bool], str] = lambda spoke: random.choice(FALLBACK_END if spoke else FALLBACK_START)

    # ---- cancel (不変条件 1: LLM/ASR の完了を待たない) ----
    async def cancel(self) -> int:
        """TTS 中止を 1 回送り、epoch を +1 して cancel を通知する。進行中の LLM は await しない。"""
        self._cancel_tts()
        new = self.epoch.bump()
        self._emit({"t": "cancel", "new_epoch": new})
        return new

    # ---- 再生の唯一の入口 (不変条件 3) ----
    async def play_utterance(self, clauses: Iterable[str] | Any) -> int:
        """通常応答・自発発話・相槌クリップはすべてこの関数を通る。clauses は同期イテラブル (ブロッキング可)。"""
        ep = self.epoch.current
        self._utt += 1
        utt, chunk = self._utt, 0
        it = iter(clauses)
        while True:
            text = await asyncio.to_thread(next, it, _END)
            if text is _END:
                return utt
            if not self.epoch.is_current(ep):
                self._discard(ep, text)
                return utt
            async with self._tts_lock:  # TTS は直列 (E8)
                try:
                    wav = await asyncio.to_thread(self._tts, text)
                except ClientError as e:
                    if self.epoch.is_current(ep):
                        self._emit({"t": "error", "code": ERR_TTS_FAILED, "message": str(e)[:200]})
                        self._emit({"t": "text", "epoch": ep, "utterance_id": utt, "text": text})
                    continue
            if not self.epoch.is_current(ep):  # 遅れて返った結果は破棄
                self._discard(ep, text)
                return utt
            self._on_audio(ep, utt, chunk, text, wav)
            chunk += 1

    def _discard(self, ep: int, text: str) -> None:
        self.discarded += 1
        log.info("discard stale epoch=%d current=%d text=%r", ep, self.epoch.current, text)

    def _llm_clauses(self, messages: list[dict], search: Callable[[str], list[dict]] | None = None,
                     emit: Callable[[dict], None] | None = None, page: Callable[[], dict | None] | None = None,
                     shot: Callable[[], tuple[str, str] | None] | None = None, control=None, *,
                     length_hint: bool = False):
        """LLM 出力を節にする (別スレッドで回る)。emit はイベントループへ渡すメッセージ送出。
        LLM が失敗したら 5001 を送り、途中まで話したか (お知らせの定型文は数えない) で選んだ一言を読む。"""
        emit = emit or self._emit
        spoke = False
        try:
            for clause in self._llm_body(messages, search, emit, page, shot, control, length_hint=length_hint):
                spoke = spoke or clause not in _NOTICES
                yield clause
        except (ClientError, OSError, ValueError, TimeoutError) as e:  # LlmTimeout 等/接続断
            log.warning("llm failed: %s", e)
            emit({"t": "error", "code": ERR_LLM_TIMEOUT, "message": str(e)[:200]})
            yield self.fallback(spoke)

    def _llm_body(self, messages: list[dict], search: Callable[[str], list[dict]] | None,
                  emit: Callable[[dict], None], page: Callable[[], dict | None] | None,
                  shot: Callable[[], tuple[str, str] | None] | None, control=None, *, length_hint: bool = False):
        sp = ClauseSplitter()
        ep = self.epoch.current
        last = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        if control is not None and isinstance(last, str):
            answer = control(last, self._llm, lambda: self.epoch.is_current(ep))
            if answer is not None:
                if answer and self.epoch.is_current(ep):
                    yield answer
                return
            messages = with_control_note(messages)
        summarize = getattr(page, "summarize", None)
        if summarize is not None and isinstance(last, str) and wants_summary(last):
            yield from self._summary_clauses(summarize, ep, emit)
            return
        if page is not None and isinstance(last, str) and wants_page(last):
            yield from self._page_clauses(messages, page, shot, ep, emit)
            return
        links = list(self.links) if search is not None else []
        first = self._with_rules(messages, search is not None, links)
        if length_hint:
            # 目安は元の発話の字数で選び、時刻はその後ろに足す
            first = with_now_note(with_chat_note(first), self._now_ms())
        toks = iter(self._llm(first))
        if search is None:
            for tok in toks:
                yield from sp.feed(tok)
            yield from sp.flush()
            return
        # 「検索:」「リンク:」は返答の先頭とは限らない (末尾に書くこともある)。節ごとに探し、前の文だけ読み上げる
        for tok in toks:
            for clause in sp.feed(tok):
                kind, after = yield from self._before_mark(clause, links)
                if kind is not None:
                    getattr(toks, "close", lambda: None)()
                    yield from self._mark_clauses(kind, after, messages, links, search, ep, emit)
                    return
        for clause in sp.flush():
            kind, after = yield from self._before_mark(clause, links)
            if kind is not None:
                yield from self._mark_clauses(kind, after, messages, links, search, ep, emit)

    @staticmethod
    def _with_rules(messages: list[dict], search: bool, links: list[dict]) -> list[dict]:
        return with_search_rule(with_link_rule(messages) if links else messages) if search else messages

    def first_messages(self, messages: list[dict], search: bool, control: bool) -> list[dict]:
        """通常応答で最初に LLM へ渡す形 (system の注意・指示まで)。先読み (clients.LlmClient.prefill) が使う。
        長さの目安と現在時刻は最後の利用者発話に付くので含まない。"""
        if control:
            messages = with_control_note(messages)
        return self._with_rules(messages, search, list(self.links) if search else [])

    def _summary_clauses(self, summarize: Callable[[], dict | None], ep: int, emit: Callable[[dict], None]):
        """見ているページの要約は ChatGPT のタブで開く (LLM は呼ばない)。"""
        found = summarize()
        if not self.epoch.is_current(ep):
            return
        if found is None:
            yield PAGE_FAIL
            return
        self.links = link_items([found])
        emit({"t": "links", "items": self.links})
        yield SUMMARY_NOTICE

    def _page_clauses(self, messages: list[dict], page: Callable[[], dict | None],
                      shot: Callable[[], tuple[str, str] | None] | None, ep: int, emit: Callable[[dict], None]):
        """見ているページを読んで答える。URL が取れない・本文が読めなければ、shot (前面のウィンドウの
        (画像の data URL, タイトル)。LLM が画像を読めるときだけ渡る) の画面で答える。どちらも無ければ定型文。"""
        yield PAGE_NOTICE
        found = page()
        if not self.epoch.is_current(ep):  # 読む間に取り消された (HTTP は打ち切らず結果を捨てる)
            return
        if found is not None:
            self.links = link_items([found])  # 読んだページは画面の URL 欄に出す (「URL を教えて」でも出せる)
            emit({"t": "links", "items": self.links})
        image = None
        if found is None or not found["text"]:
            got = shot() if shot is not None else None
            if got is None or not self.epoch.is_current(ep):
                if self.epoch.is_current(ep):
                    yield PAGE_FAIL
                return
            image, title = got
            found = {"title": (found or {}).get("title") or title}
            log.info("page ask: read the screen instead")
        sp = ClauseSplitter()
        toks = iter(self._llm(page_messages(messages, found, ANSWER_TURNS, image)))
        try:
            for tok in toks:
                if not self.epoch.is_current(ep):
                    return
                yield from sp.feed(tok)
            yield from sp.flush()
        finally:
            getattr(toks, "close", lambda: None)()

    @staticmethod
    def _before_mark(clause: str, links: list[dict]):
        """節に指示があれば前の文を読み上げ (yield)、(種類, 指示以降) を返す。無ければ節を読み上げて (None, "")。"""
        before, kind, after = find_mark(clause, links=bool(links))
        if is_synthesizable(before):
            yield before
        return kind, after

    def _mark_clauses(self, kind: str, after: str, messages: list[dict], links: list[dict],
                      search: Callable[[str], list[dict]], ep: int, emit: Callable[[dict], None]):
        if kind == "links":  # 話したニュース・調べたページの URL は読み上げず画面の URL 欄に出す
            log.info("show links: %d", len(links))
            emit({"t": "links", "items": links})
            yield LINK_NOTICE
            return
        yield from self._search_clauses(messages, parse_query(after), search, ep, emit)

    def _search_clauses(self, messages: list[dict], query: str, search: Callable[[str], list[dict]], ep: int,
                        emit: Callable[[dict], None]):
        """結果が不足すれば skill に従って再検索。回数と重複を制限し、取消後は進めない。"""
        query = query or next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")[:100]
        searches: list[tuple[str, list[dict]]] = []
        seen: set[str] = set()
        links: dict[str, dict] = {}
        wait_notified = False
        while self.epoch.is_current(ep):
            key = " ".join(query.split()).casefold()
            if not key or key in seen or len(searches) >= SEARCH_MAX_ROUNDS:
                yield SEARCH_INCOMPLETE_NOTICE
                return
            seen.add(key)
            log.info("web search round=%d: %r", len(searches) + 1, query)
            emit({"t": "search", "query": query[:200], "active": True})
            try:
                if not searches:
                    yield SEARCH_NOTICE
                if not self.epoch.is_current(ep):
                    return
                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="search") as ex:
                    fut = ex.submit(search, query)
                    try:
                        results = fut.result(timeout=SEARCH_WAIT_S)
                    except FutureTimeout:
                        if self.epoch.is_current(ep) and not wait_notified:
                            wait_notified = True
                            yield SEARCH_WAIT_NOTICE
                        results = fut.result()
            finally:
                emit({"t": "search", "query": query[:200], "active": False})
            searches.append((query, results))
            for item in link_items(results):
                links[item["url"]] = item
            if links:  # 取消されても調べた結果は残す
                self.links = list(links.values())
            if not self.epoch.is_current(ep):
                return
            next_query = yield from self._research_answer(messages, searches, ep)
            if next_query is None:
                return
            query = next_query

    def _research_answer(self, messages: list[dict], searches: list[tuple[str, list[dict]]], ep: int):
        """追加検索のマーカーは読み上げず呼出元へ返す。通常の回答は逐次読み上げる。"""
        sp = ClauseSplitter()
        toks = iter(self._llm(research_messages(with_now_note(messages, self._now_ms()), searches, SEARCH_MAX_ROUNDS - len(searches))))
        try:
            for tok in toks:
                if not self.epoch.is_current(ep):
                    return None
                for clause in sp.feed(tok):
                    kind, after = yield from self._before_mark(clause, [])
                    if kind == "search":
                        return parse_query(after)
            for clause in sp.flush():
                if not self.epoch.is_current(ep):
                    return None
                kind, after = yield from self._before_mark(clause, [])
                if kind == "search":
                    return parse_query(after)
        finally:
            getattr(toks, "close", lambda: None)()
        return None

    async def respond(self, messages: list[dict], search: Callable[[str], list[dict]] | None = None,
                      tail: str = "", page: Callable[[], dict | None] | None = None,
                      shot: Callable[[], tuple[str, str] | None] | None = None, control=None, *,
                      length_hint: bool = False) -> int:
        """search を渡すと、LLM が「検索: 語」と答えたときに Web 検索してから答える。tail は返答の後に必ず読む定型文。
        page を渡すと、利用者が「このページどう思う？」等と頼んだときに見ているページを読んで答える。
        shot は本文が読めないときに代わりに見る前面のウィンドウの画面。
        length_hint なら最初の通常応答の LLM 入力に返答の長さの目安と、時刻を聞かれたときの日本の現在時刻を足す。"""
        loop = asyncio.get_running_loop()
        emit = lambda m: loop.call_soon_threadsafe(self._emit, m)  # noqa: E731  節の生成は別スレッドで回る
        # イテレータの初回実行より前に cancel されても、開始時の世代で判定する。
        ep = self.epoch.current
        guarded = None
        if control is not None:
            def guarded(text, llm, current):
                return control(text, llm, lambda: self.epoch.is_current(ep)) if self.epoch.is_current(ep) else ""
        clauses = self._llm_clauses(messages, search, emit, page, shot, guarded, length_hint=length_hint)
        if tail:
            clauses = _then(clauses, tail)
        return await self.play_utterance(clauses)


def _then(clauses, tail: str):
    yield from clauses
    yield tail
