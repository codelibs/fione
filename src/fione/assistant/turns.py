"""Assistant turns (spec section 9): the rounds of one answer, and the pool that runs them.

A turn answers the user's latest message. Each round re-checks that the conversation's user
may still read the project, asks the model, and runs the tool calls it made through
``call_tool``, scoped to the conversation's project. Only the structured ``tool_calls`` of a
completion run anything, and only the read-only tools of the registry. A successful
``propose_training_config`` or ``propose_join`` result becomes a pending proposal that a
person confirms in Fione.

A message ends only through ``store.finish_message``, so whichever ending lands first (the
answer, a cancel, the deadline, a restart) wins. A row's error is a code; the provider's own
text goes to the log only.

Calls to the LLM server (the completion, ``/api/ps``, loading the model) run in threads that
the turn leaves at a cancel or its deadline. httpx's per-read timeouts do not bound a server
that sends one byte at a time, so such a thread, and its connection in the shared pool, can
outlive the turn until the server stops or Fione shuts down and closes its clients.
"""

import json
import logging
import re
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from fione import db
from fione.assistant import store
from fione.assistant.client import ChatClient, Completion, LlmClient, LlmError
from fione.assistant.prompt import (
    ContextTooSmall,
    budget_bytes,
    build_messages,
    note_request,
    size,
    system_prompt,
)
from fione.assistant.provider import LlmMonitor
from fione.assistant.store import Message
from fione.auth import service as auth
from fione.auth.roles import User, can_access_project
from fione.config import Settings
from fione.projects import service as projects
from fione.schema import clean_text
from fione.storage import Storage
from fione.tools import ToolContext, ToolError, call_tool, list_tools

log = logging.getLogger("fione.assistant")

MAX_CALLS_PER_ROUND = 4  # run; the others are refused
MAX_TURNS_PER_USER = 3  # running or waiting, across the user's conversations
MAX_NOTES_PER_USER = 1  # of those, the notes being written
MAX_WAITING_TURNS = 8  # waiting for a free slot of the pool, all users together
MAX_CALLS_KEPT = 16  # stored and answered; a reply with more loses the rest
MAX_CONTENT_CHARS = 20_000  # of an assistant message
MIN_RESULT_BYTES = 2_000  # a tool result may always take this much
MAX_ARGUMENT_CHARS = 8_000  # of one call's arguments
WRITE_INTERVAL_SECS = 0.3  # between writes of the text as it streams
_POLL_SECS = 0.05
ASK_SECS = 30.0  # what a tool may wait for the model's answer to its question
_CALL_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TOOL_NAME_CHARS = 64
PROPOSE = {
    "propose_training_config": "train",
    "propose_join": "join",
    "propose_first_join": "join",
}  # tool -> proposal kind
_DETAILS = ("warnings", "ignored_suggestions", "rationale")  # of a proposal, kept with it
TOO_MANY_CALLS = {"error": "too many tool calls in one step"}
BAD_ARGUMENTS = {"error": "arguments must be a JSON object"}
ONE_PROPOSAL = {"error": "one proposal per step"}

# What a failed or ended turn's ``error_code`` can be; the UI has a text for each.
ERROR_CODES = (
    "unavailable",
    "unreachable",
    "http",
    "protocol",
    "timeout",
    "unauthorized",
    "rate_limited",
    "overloaded",
    "truncated",
    "refused",
    "too_many_steps",
    "context_too_small",
    "forbidden",
    "interrupted",
    "cancelled",
    "failed",
)


class LlmUnavailable(Exception):
    """The provider is not ready (unreachable, pulling, waiting for consent...)."""


class TooManyTurns(Exception):
    """The user, or all users together, have as many answers running or waiting as allowed;
    the UI's code for it is ``too_many_turns``."""


@dataclass(frozen=True)
class NoteView:
    """A note as its readers see it: ``writing``, ``done`` with its ``text``, or ``failed``
    with the ``ERROR_CODES`` code of its turn."""

    state: str
    text: str
    error_code: str | None
    conversation_id: int


def _acknowledgement(kind: str, result: dict, args: dict | None = None) -> dict:
    """What the model is told of a proposal it made: that the user sees a card, and the warnings
    (the card has the settings, which the model needs no second copy of)."""
    config = result.get("config") or {}
    if kind == "join":
        summary = {
            k: config.get(k) for k in ("other_dataset_id", "key", "keys", "summarize", "columns")
        }
        summary = {k: v for k, v in summary.items() if k != "keys" or v}
        summary |= {k: config[k] for k in ("time", "other_time", "span") if k in config}
        summary["dataset_id"] = result.get("dataset_id") or (args or {}).get("dataset_id")
    else:
        summary = {
            k: config.get(k)
            for k in (
                "target",
                "task",
                "ignored_columns",
                "cv_group_column",
                "time_column",
                "base_column",
            )
        }
    warnings = [w["message"] for w in result.get("warnings") or [] if isinstance(w, dict)]
    return {
        "proposal": True,
        "kind": kind,
        "shown_to_the_user": "as a card they can confirm in Fione; nothing has started",
        "proposed": summary,
        "warnings": warnings,
    }


class _Made(Exception):
    """Another reader made the note first: there is no turn to start."""


class _Stop(Exception):
    """The turn's message was ended elsewhere, or its conversation is gone: stop quietly."""


class _Failed(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _arguments(text: str) -> dict | None:
    """A call's arguments as a JSON object, or None."""
    if len(text) > MAX_ARGUMENT_CHARS:
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _dumps(value) -> str | None:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except ValueError:  # NaN or infinity in what the model sent
        return None


class _Turn:
    def __init__(
        self,
        conn: sqlite3.Connection,
        storage: Storage,
        settings: Settings,
        client: LlmClient,
        monitor: LlmMonitor,
        conversation_id: int,
        cancel: threading.Event,
        deadline: float,
        language: str,
    ):
        self.conn = conn
        self.storage = storage
        self.settings = settings
        self.client = client
        self.monitor = monitor
        self.conversation_id = conversation_id
        self.cancel = cancel
        self.deadline = deadline
        self.language = language
        self.row = 0  # the assistant message being written
        self.partial = ""  # its text so far
        self._asked: dict[str, dict | None] = {}  # what the model answered to a tool's question

    def run(self, row: int) -> None:
        self.row = row
        try:
            self._rounds()
        except (_Stop, store.ConversationNotFound):
            pass
        except _Failed as e:
            self._end("failed", error_code=e.code)
        except ContextTooSmall:
            self._end("failed", error_code="context_too_small")
        except LlmError as e:
            # LlmError's message is cleaned and short already
            log.warning(
                "assistant turn of conversation %d: %s (%s)", self.conversation_id, e, e.code
            )
            if e.code == "cancelled":
                self._end("cancelled", content=self.partial)
            else:
                self._end("failed", content=self.partial, error_code=e.code)
        except Exception:
            log.exception("assistant turn of conversation %d failed", self.conversation_id)
            self._end("failed", error_code="failed")

    def _end(self, state: str, *, content: str | None = None, error_code: str | None = None):
        try:
            store.finish_message(
                self.conn, self.row, state, content=content or None, error_code=error_code
            )
        except sqlite3.Error:  # the row stays active until the next start marks it
            log.exception("ending assistant message %d failed", self.row)

    def _rounds(self) -> None:
        first = self.conn.execute(
            "SELECT MAX(id) FROM chat_messages WHERE conversation_id = ? AND role = 'user'"
            " AND id < ?",
            (self.conversation_id, self.row),
        ).fetchone()[0]
        if first is None:
            raise ValueError("the turn has no user message")
        kind = self.conn.execute(
            "SELECT kind FROM conversations WHERE id = ?", (self.conversation_id,)
        ).fetchone()
        note = kind is not None and kind["kind"] == "note"
        rounds = 0
        while True:
            self._check_stop()
            if rounds >= self.settings.llm_max_tool_rounds:
                raise _Failed("too_many_steps")
            project_id, _ = self._authorize()
            if not store.update_message(self.conn, self.row, state="running"):
                raise _Stop()
            completion = self._complete(project_id, first, refresh=rounds == 0)
            if completion.finish_reason == "refusal":  # Claude declined: nothing of it runs
                raise LlmError("refused", "the model declined to answer")
            if completion.finish_reason == "length" and not (
                completion.content or completion.tool_calls
            ):
                raise LlmError(
                    "truncated", "the reply reached FIONE_LLM_MAX_TOKENS before any text"
                )
            content = completion.content[:MAX_CONTENT_CHARS]
            if not completion.tool_calls:
                # A note is kept and shared, so an empty or cut-off one fails (and can be retried)
                if note and completion.finish_reason == "length":
                    raise _Failed("truncated")
                if note and not content.strip():
                    raise _Failed("failed")
                store.finish_message(self.conn, self.row, "done", content=content)
                return
            self.partial = content  # what a cancel or the deadline keeps from here on
            self._check_stop()
            self.row = self._run_tools(project_id, completion, content)
            self.partial = ""
            rounds += 1

    def _check_stop(self) -> None:
        if self.cancel.is_set():
            raise LlmError("cancelled", "the turn was cancelled")
        if time.monotonic() >= self.deadline:
            raise LlmError("timeout", "the turn took too long")

    def _authorize(self) -> tuple[str, User]:
        """The conversation's project and its user, who must still be able to read it."""
        row = self.conn.execute(
            "SELECT project_id, user_id FROM conversations WHERE id = ?", (self.conversation_id,)
        ).fetchone()
        if row is None:
            raise _Stop()
        user = auth.get_user(self.conn, row["user_id"])
        if user is None or not can_access_project(self.conn, user, row["project_id"], "read"):
            raise _Failed("forbidden")
        return row["project_id"], user

    def _result_bytes(self) -> int:
        """The most one tool result may take: a third of what the messages of a request may, so
        that a few results fit the context (a wide dataset's description is cut by columns
        instead of being dropped whole as too large)."""
        room = budget_bytes(
            self.monitor.effective_context(), self.settings.llm_max_tokens, list_tools()
        )
        return max(MIN_RESULT_BYTES, room // 3)

    def _complete(self, project_id: str, first: int, *, refresh: bool) -> Completion:
        rows = store.messages(self.conn, self.conversation_id)
        project = projects.require_project(self.conn, project_id)
        tools = list_tools()
        system = system_prompt(self.language, project_id, project.name)

        def build(context: int) -> list[dict]:
            return build_messages(
                system,
                [m for m in rows if m.id < first],
                [m for m in rows if m.id >= first],
                budget_bytes(context, self.settings.llm_max_tokens, tools),
            )

        if refresh or not self.monitor.context_known():  # the server may have restarted
            self._bounded(self.monitor.refresh_context)
        if not self.monitor.context_known():
            wanted = build(self.settings.llm_context_tokens)
            fallback = self.monitor.effective_context()
            if size(wanted) > budget_bytes(fallback, self.settings.llm_max_tokens, tools):
                # Ollama reports a model's context once it is loaded: load it, then ask
                self._bounded(lambda: self.monitor.load_model(self._abandoned))
                self._bounded(self.monitor.refresh_context)
                if not self.monitor.context_known():
                    log.warning(
                        "assistant request conversation=%d: the server's context is unknown,"
                        " so the request is sized for %d tokens and leaves out what does not fit",
                        self.conversation_id,
                        fallback,
                    )
        messages = build(self.monitor.effective_context())
        completion = self._stream(messages, tools)
        # for the next round; at a cancel or the deadline it is dropped, not the answer
        self._bounded(self.monitor.refresh_context, give_up=True)
        log.info(
            "assistant request conversation=%d request_bytes=%d prompt_tokens=%s",
            self.conversation_id,
            size(messages) + size(tools),
            completion.prompt_tokens,
        )
        return completion

    def _abandoned(self) -> bool:
        return self.cancel.is_set() or time.monotonic() >= self.deadline

    def _bounded(self, work, *, give_up: bool = False, until: float | None = None):
        """``work()`` in a thread of its own, left to end by itself at a cancel or the
        deadline (an HTTP call can stall past its timeouts): then the turn stops, or with
        ``give_up`` this returns None and the turn goes on to its own checks; so it does at
        ``until`` (a ``time.monotonic()`` value), with ``give_up``."""
        done = threading.Event()
        outcome: dict = {}

        def run() -> None:
            try:
                outcome["value"] = work()
            except BaseException as e:  # handed to the turn
                outcome["error"] = e
            finally:
                done.set()

        threading.Thread(target=run, name="llm-provider", daemon=True).start()
        while not done.wait(_POLL_SECS):
            if self._abandoned() or (give_up and until is not None and time.monotonic() >= until):
                if give_up:
                    return None
                self._check_stop()
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("value")

    def _stream(self, messages: list[dict], tools: list[dict]) -> Completion:
        """One completion, in a thread of its own: the client may not return at the deadline
        (a server can stall before the body), so at the deadline or a cancel the thread is left
        to end by itself. The text is written to the row as it arrives."""
        pieces: list[str] = []
        lock = threading.Lock()
        done = threading.Event()
        abandoned = threading.Event()
        outcome: dict = {}

        def on_text(text: str) -> None:
            with lock:
                pieces.append(text)

        def work() -> None:
            try:
                outcome["completion"] = self.client.complete(
                    messages,
                    tools,
                    deadline=self.deadline,
                    on_text=on_text,
                    cancelled=lambda: self.cancel.is_set() or abandoned.is_set(),
                )
            except BaseException as e:  # handed to the turn
                outcome["error"] = e
            finally:
                done.set()

        threading.Thread(target=work, name="llm-completion", daemon=True).start()
        written, last_write = "", 0.0
        try:
            while True:
                finished = done.wait(_POLL_SECS)
                with lock:
                    pieces[:] = ["".join(pieces)[:MAX_CONTENT_CHARS]]
                    self.partial = pieces[0]
                if finished:
                    break
                now = time.monotonic()
                if self.partial != written and now - last_write >= WRITE_INTERVAL_SECS:
                    if not store.update_message(self.conn, self.row, content=self.partial):
                        raise _Stop()
                    written, last_write = self.partial, now
                if self.cancel.is_set():
                    raise LlmError("cancelled", "the turn was cancelled")
                if now >= self.deadline:
                    raise LlmError("timeout", "the LLM server did not answer in time")
        finally:
            abandoned.set()
        if "error" in outcome:
            raise outcome["error"]
        return outcome["completion"]

    def _run_tools(self, project_id: str, completion: Completion, content: str) -> int:
        """Run the calls, store the round (the calls, their results, a proposal) and the next
        assistant row in one transaction; the next row's id. Before each call, the turn stops
        at a cancel or the deadline, and the user's access is checked again; then nothing of
        the round is stored."""
        calls: list[dict] = []
        runs: list[tuple[dict | None, dict]] = []
        for n, call in enumerate(completion.tool_calls[:MAX_CALLS_KEPT]):
            args = _arguments(call.arguments)
            arguments = None if args is None else _dumps(args)
            if arguments is None:
                args, arguments = None, "{}"  # the history must hold valid JSON objects
            used = {c["id"] for c in calls}
            id_ = call.id if _CALL_ID.fullmatch(call.id) and call.id not in used else ""
            calls.append(
                {
                    "id": id_ or f"call_{self.row}_{n}",
                    "name": clean_text(call.name, _TOOL_NAME_CHARS),
                    "arguments": arguments,
                }
            )
            if n >= MAX_CALLS_PER_ROUND:
                result = TOO_MANY_CALLS
            elif args is None:
                result = BAD_ARGUMENTS
            else:
                self._check_stop()
                _, user = self._authorize()
                ctx = ToolContext(
                    self.conn,
                    self.storage,
                    user,
                    project_id=project_id,
                    via="chat",
                    max_result_bytes=self._result_bytes(),
                    ask_model=self._ask_model,
                )
                try:
                    result = call_tool(call.name, args, ctx)
                except ToolError as e:
                    result = {"error": str(e)}
            runs.append((args, result))

        self._check_stop()  # a stop during the last call: store nothing of the round
        with db.immediate(self.conn):
            if not store.update_message(self.conn, self.row, content=content, tool_calls=calls):
                raise _Stop()
            proposed = False
            for call, (args, result) in zip(calls, runs, strict=True):
                if call["name"] in PROPOSE and result.get("proposal") is True:
                    result = (
                        ONE_PROPOSAL
                        if proposed
                        else self._propose(args, result, PROPOSE[call["name"]])
                    )
                    proposed = proposed or "error" not in result
                store.add_message(
                    self.conn,
                    self.conversation_id,
                    "tool",
                    json.dumps(result, ensure_ascii=False, allow_nan=False),
                    tool_call_id=call["id"],
                    tool_name=call["name"],
                )
            if not store.finish_message(self.conn, self.row, "done"):
                raise _Stop()
            following = store.add_message(
                self.conn, self.conversation_id, "assistant", "", state="running"
            )
        return following.id

    def _ask_model(self, question: str, tool: dict) -> dict | None:
        """The arguments of the call to ``tool`` that the model makes to answer ``question``,
        or None: no call, or no answer before the turn's deadline or a cancel. A tool asks
        this for what its data cannot say (find_table_links, for columns of another name that
        mean the same); the same question in a turn is asked once."""
        if question in self._asked:
            return self._asked[question]
        limit = min(self.deadline, time.monotonic() + ASK_SECS)  # a slow model costs the links
        try:  # of the model, not the turn
            completion = self._bounded(
                lambda: self.client.complete(
                    [{"role": "user", "content": question}],
                    [tool],
                    deadline=limit,
                    cancelled=self.cancel.is_set,
                ),
                give_up=True,
                until=limit,
            )
        except LlmError:
            self._asked[question] = None  # the turn's own next call tells why
            return None
        answer = None
        for call in completion.tool_calls if completion else []:
            if call.name == tool["function"]["name"]:
                answer = _arguments(call.arguments)
                break
        self._asked[question] = answer
        return answer

    def _propose(self, args: dict, result: dict, kind: str) -> dict:
        """Store the proposal of a ``propose_training_config`` or ``propose_join`` result; the
        result, or an error in its place."""
        try:
            store.add_proposal(
                self.conn,
                self.row,
                self.conversation_id,
                dataset_id=result.get("dataset_id") or args["dataset_id"],
                config=result["config"],
                details={k: result.get(k) for k in _DETAILS},
                kind=kind,
            )
        except ValueError as e:  # say, the dataset was deleted meanwhile
            return {"error": str(e)}
        return _acknowledgement(kind, result, args)


def run_turn(
    db_path: Path,
    storage: Storage,
    settings: Settings,
    client: LlmClient,
    monitor: LlmMonitor,
    conversation_id: int,
    assistant_id: int,
    cancel: threading.Event,
    *,
    language: str,
    deadline: float | None = None,
) -> None:
    """Answer the conversation's latest user message, starting in the ``queued`` assistant row
    ``assistant_id``. It always ends that row, or the one its rounds got to (``done``,
    ``cancelled`` or ``failed`` with an ``ERROR_CODES`` code), by ``deadline`` (a
    ``time.monotonic`` value; ``llm_turn_timeout_secs`` from now by default) and soon after
    ``cancel`` is set; it does not raise."""
    if deadline is None:
        deadline = time.monotonic() + settings.llm_turn_timeout_secs
    with closing(db.connect(db_path)) as conn:
        _Turn(
            conn, storage, settings, client, monitor, conversation_id, cancel, deadline, language
        ).run(assistant_id)


@dataclass(frozen=True)
class _Entry:
    cancel: threading.Event
    future: Future
    user_id: int
    assistant_id: int
    note: bool = False


class TurnManager:
    """Runs turns in a pool of ``llm_max_concurrent_turns`` threads, with one chat client for
    them all. ``store.start_turn`` keeps it to one turn at a time per conversation; a user has
    at most ``MAX_TURNS_PER_USER`` turns running or waiting, and at most ``MAX_WAITING_TURNS``
    wait for the pool. A turn's deadline counts from its submission, the wait included."""

    def __init__(
        self,
        db_path: Path,
        storage: Storage,
        settings: Settings,
        monitor: LlmMonitor,
        *,
        client_factory=ChatClient.from_settings,
    ):
        self._db_path = db_path
        self._storage = storage
        self._settings = settings
        self._monitor = monitor
        self._client: LlmClient = client_factory(settings)
        self._pool = ThreadPoolExecutor(
            settings.llm_max_concurrent_turns, thread_name_prefix="assistant-turn"
        )
        self._lock = threading.Lock()
        self._turns: dict[int, _Entry] = {}

    def submit(
        self,
        conn: sqlite3.Connection,
        user: User,
        project_id: str,
        conversation_id: int,
        text: str,
        *,
        language: str,
    ) -> Message:
        """Queue an answer to ``text``; the ``queued`` assistant message.

        ``ConversationNotFound`` unless it is the user's conversation in a project the user
        can read; ``LlmUnavailable`` unless the provider is ready; ``TooManyTurns`` past the
        limits; ``TurnBusy``, ``LimitReached`` and ``ValueError`` from ``store.start_turn``."""
        store.get_conversation(conn, user, project_id, conversation_id)
        return self._start(
            conn,
            user,
            language,
            lambda: (conversation_id, store.start_turn(conn, conversation_id, text)[1]),
        )

    def _start(
        self, conn: sqlite3.Connection, user: User, language: str, begin, *, note: bool = False
    ) -> Message:
        """Run a turn once the provider is ready and the limits allow it: ``begin()`` stores its
        rows and returns the conversation's id and the ``queued`` assistant message."""
        if self._monitor.snapshot().state != "ready":
            raise LlmUnavailable()
        with self._lock:  # held while the turn is created, so the counts stay true
            entries = [e for e in self._turns.values() if not e.future.done()]
            mine = [e for e in entries if e.user_id == user.id]
            if (
                len(mine) >= MAX_TURNS_PER_USER
                or (note and sum(e.note for e in mine) >= MAX_NOTES_PER_USER)
                or len(entries) >= self._settings.llm_max_concurrent_turns + MAX_WAITING_TURNS
            ):
                raise TooManyTurns()
            conversation_id, placeholder = begin()
            deadline = time.monotonic() + self._settings.llm_turn_timeout_secs
            cancel = threading.Event()
            try:
                future = self._pool.submit(
                    self._run, conversation_id, placeholder.id, cancel, language, deadline
                )
            except RuntimeError:  # shut down
                store.finish_message(conn, placeholder.id, "failed", error_code="unavailable")
                raise LlmUnavailable() from None
            self._turns[conversation_id] = _Entry(cancel, future, user.id, placeholder.id, note)
        return placeholder

    def explain(
        self,
        conn: sqlite3.Connection,
        user: User,
        project_id: str,
        kind: str,
        subject_id: str,
        language: str,
        *,
        facts: dict[str, int] | None = None,
    ) -> NoteView:
        """The note about the subject in ``language``, which a first call starts writing.

        ``facts`` are the integers the kind's request names (``prompt.NOTE_FACTS``). A written
        note is shown whatever the provider's state; a new one needs it ready
        (``LlmUnavailable``) and a free turn of the user, who writes one note at a time
        (``TooManyTurns``).
        ``ConversationNotFound`` unless the user can read the project; the caller checks that
        the subject belongs to it."""
        if not can_access_project(conn, user, project_id, "read"):
            raise store.ConversationNotFound(project_id)
        note = store.get_note(conn, project_id, kind, subject_id, language)
        if note is None:
            text = note_request(kind, subject_id, language, facts=facts)
            made: list[store.Note] = []

            def begin():
                note, placeholder = store.create_note(
                    conn, user, project_id, kind, subject_id, language, text
                )
                made.append(note)
                if placeholder is None:  # another reader made it first
                    raise _Made()
                return note.conversation_id, placeholder

            try:
                self._start(conn, user, language, begin, note=True)
            except _Made:
                pass
            except (LlmUnavailable, TooManyTurns):
                # another reader may have made it meanwhile: theirs is shown, not the refusal
                note = store.get_note(conn, project_id, kind, subject_id, language)
                if note is None:
                    raise
                return self._view(conn, note)
            note = made[0]
        return self._view(conn, note)

    def retry(
        self,
        conn: sqlite3.Connection,
        user: User,
        project_id: str,
        kind: str,
        subject_id: str,
        language: str,
        *,
        facts: dict[str, int] | None = None,
    ) -> NoteView:
        """``explain``, after removing the note if it failed."""
        if not can_access_project(conn, user, project_id, "read"):
            raise store.ConversationNotFound(project_id)
        note = store.get_note(conn, project_id, kind, subject_id, language)
        if note is not None and self._view(conn, note).state == "failed":
            store.delete_note(conn, note)
        return self.explain(conn, user, project_id, kind, subject_id, language, facts=facts)

    @staticmethod
    def _view(conn: sqlite3.Connection, note: store.Note) -> NoteView:
        answer = store.note_answer(conn, note.conversation_id)
        state, text, code = "failed", "", "failed"
        if answer is not None:
            text = (answer.content or "").lstrip("\r\n")
            if answer.state in ("queued", "running"):
                state, code = "writing", None
            elif answer.state == "done":
                state, code = "done", None
            elif answer.state == "cancelled":
                code = "cancelled"
            else:
                code = answer.error_code if answer.error_code in ERROR_CODES else "failed"
        return NoteView(state, text, code, note.conversation_id)

    def _run(self, conversation_id, assistant_id, cancel: threading.Event, language, deadline):
        try:
            run_turn(
                self._db_path,
                self._storage,
                self._settings,
                self._client,
                self._monitor,
                conversation_id,
                assistant_id,
                cancel,
                language=language,
                deadline=deadline,
            )
        except Exception:  # run_turn ends its rows itself; this is a database failure
            log.exception("assistant turn of conversation %d failed", conversation_id)
        finally:
            with self._lock:
                entry = self._turns.get(conversation_id)
                if entry is not None and entry.cancel is cancel:
                    del self._turns[conversation_id]

    def cancel(self, conversation_id: int) -> bool:
        """Stop the conversation's turn: a ``queued`` one ends ``cancelled`` at once, a running
        one at its next step with the text it has. False when no turn is active."""
        with self._lock:
            entry = self._turns.get(conversation_id)
            if entry is not None:
                entry.cancel.set()
                if entry.future.cancel():  # it never started, so it frees its place now
                    del self._turns[conversation_id]
        with closing(db.connect(self._db_path)) as conn:
            active = store.active_message(conn, conversation_id)
            if active is not None and active.state == "queued":
                store.finish_message(conn, active.id, "cancelled")
        return active is not None

    def shutdown(self, timeout: float = 5.0) -> None:
        """Cancel every turn and wait up to ``timeout`` seconds for them to end. A turn that
        never started ends ``interrupted``; the rows of turns still running are marked
        ``interrupted`` at the next start."""
        with self._lock:
            entries = list(self._turns.values())
        for entry in entries:
            entry.cancel.set()
        wait([entry.future for entry in entries], timeout=timeout)
        self._pool.shutdown(wait=False, cancel_futures=True)
        never_started = [e.assistant_id for e in entries if e.future.cancelled()]
        if never_started:
            with closing(db.connect(self._db_path)) as conn:
                for row in never_started:
                    store.finish_message(conn, row, "failed", error_code="interrupted")
        self._client.close()
