"""The one reader of DSH's private session records, whole or resumed.

The current-generation rollout a DSH process writes under the pinned sessions
root is this harness's only source of the observed model identity, the
per-step usage and the retained root assistant text. A session's records sit
in the directory named for it under one encoded working-directory component;
the lookup selects the largest generation there — DSH migrates older
generations only beside newer ones and uses the largest itself — reads it
only when its generation is one the reader knows, and requires the header's
version to equal the generation of the file's own name. Everything here is
streaming — the project's pinned ``zstandard`` library for the
compressed variant, proportionate total/line caps, a bound stop marks the
read truncated instead of pretending the file ended — and every failure mode
keeps the known facts standing: a missing, foreign, malformed or truncated
record is an unknown or partial fact, never a zero and never a run failure.

A resumed turn cannot read the rollout the way a fresh session does: the file
already carries the previous turns' records, and their usage, assistant text,
model identity and turn ends are not this turn's facts. The reader therefore
freezes the target session's existing record lines — order and content, as
per-line digests — after the native resume answer and before the prompt, and
after the turn it projects only the provably appended segment: the frozen
prefix must still stand there byte-for-byte, the matching file set must be
unchanged, and an appended line that repeats a frozen line is a replay, not a
new record. Anything else — a missing or rewritten file, a shortened prefix, a
duplicated line, an extra matching file, an unreliable freeze — leaves the
whole projection unknown; the boundary is never guessed by subtracting
cumulative counters.
"""
from __future__ import annotations

import dataclasses
import hashlib
from pathlib import Path
from typing import Iterator
import zstandard

from ....paths import native_path
from ....private_files import open_read

from ....json_codec import decode_strict_json

#: The record generations the reader accepts; the fields it folds are the
#: same in both. A larger generation on disk leaves the session without a
#: readable record, an unknown like any other.
_RECORD_GENERATIONS = (3, 4)
#: Decompressed proportionate bounds: a record is read streaming, never wholly
#: into memory, and a bound stop is an honestly partial fact, never a guess.
_MAX_RECORD_TOTAL_BYTES = 64 * 1024 * 1024
_MAX_RECORD_LINE_BYTES = 4 * 1024 * 1024
_RECORD_USAGE_FIELDS = ("inputTokens", "outputTokens", "totalTokens",
                        "cacheReadTokens", "cacheWriteTokens", "reasoningTokens")


class RecordStream:
    """Bounded streaming lines of one record file, compressed or plain.

    The ``.zstd`` variant streams through the project's pinned ``zstandard``
    library — never a system ``zstd`` command, never a whole-record buffer —
    and a missing library surfaces as the read fault it is. Every read stops
    at its proportionate bound; a bound stop marks the record truncated
    instead of pretending the file ended cleanly.
    """

    def __init__(self, path: Path):
        self.path = path
        self.truncated = False

    def lines(self) -> Iterator[bytes]:
        source = self._decompressed if self.path.name.endswith(".zstd") else self._plain
        pending = b""
        total = 0
        try:
            for chunk in source():
                total += len(chunk)
                if total > _MAX_RECORD_TOTAL_BYTES:
                    self.truncated = True
                    return
                pending += chunk
                while True:
                    index = pending.find(b"\n")
                    if index < 0:
                        break
                    line, pending = pending[:index], pending[index + 1:]
                    if len(line) > _MAX_RECORD_LINE_BYTES:
                        self.truncated = True
                        continue
                    yield line
                if len(pending) > _MAX_RECORD_LINE_BYTES:
                    self.truncated = True
                    pending = b""
            if pending.strip():
                yield pending
        except (OSError, zstandard.ZstdError):
            self.truncated = True

    def _plain(self) -> Iterator[bytes]:
        with open_read(self.path) as handle:
            while chunk := handle.read(262144):
                yield chunk

    def _decompressed(self) -> Iterator[bytes]:
        with open_read(self.path) as handle:
            reader = zstandard.ZstdDecompressor().stream_reader(handle)
            while chunk := reader.read(262144):
                yield chunk


class RecordAccumulator:
    """The fold of this projection's matched session records.

    The projection rules are the existing usage observer's, applied to the
    private record instead of the in-process events: per-field sums over
    non-negative safe integers, a field a contributing record lacked is
    omitted instead of read as zero, cached input derives from the record's
    own counters, and only a seen, completed turn end with no missing usage
    and an untruncated read is complete. Everything else stays partial.
    """

    def __init__(self) -> None:
        self.sums: dict[str, int] = {field: 0 for field in _RECORD_USAGE_FIELDS}
        self.missed: set[str] = set()
        self.records = 0
        self.missing_usage = False
        self.turn_end_seen = False
        self.turn_end_completed = False
        self.truncated = False
        self.failure: dict | None = None
        self.model_activity = False
        self.last_assistant: str | None = None
        self.last_assistant_id: str | None = None
        self.model: dict | None = None
        self.steps: list[dict] = []
        self.sessions: list[str] = []

    def complete_field(self, field: str) -> bool:
        return self.records > 0 and field not in self.missed

    def fold_usage(self, usage: object, step: dict) -> None:
        usable = False
        if isinstance(usage, dict):
            entry = dict(step)
            for field in _RECORD_USAGE_FIELDS:
                value = usage.get(field)
                if type(value) is int and value >= 0:
                    self.sums[field] += value
                    entry[field] = value
                    usable = True
                else:
                    self.missed.add(field)
            if usable:
                self.records += 1
                self.steps.append(entry)
                return
        self.missing_usage = True

    def cached_input(self) -> int | None:
        if all(self.complete_field(field) for field in
               ("totalTokens", "inputTokens", "outputTokens")):
            derived = self.sums["totalTokens"] - self.sums["inputTokens"] - self.sums["outputTokens"]
            if derived >= 0:
                return derived
        if self.complete_field("cacheReadTokens") and self.complete_field("cacheWriteTokens"):
            return self.sums["cacheReadTokens"] + self.sums["cacheWriteTokens"]
        return None

    def usage(self) -> dict | None:
        if not self.records:
            return None
        complete = (not self.missing_usage and self.turn_end_seen
                    and self.turn_end_completed and not self.truncated)
        projected: dict = {"source": "dsh/session-record", "inputBasis": "excludes-cached",
                           "nativeRecords": self.records,
                           "completeness": "complete" if complete else "partial"}
        for field in ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens"):
            if self.complete_field(field):
                projected[field] = self.sums[field]
        cached = self.cached_input()
        if cached is not None:
            projected["cachedInputTokens"] = cached
        if self.complete_field("reasoningTokens"):
            projected["reasoningOutputTokens"] = self.sums["reasoningTokens"]
        return projected


def _record_generation(name: str) -> int | None:
    """The generation a record file's own name carries, or ``None`` for any other name.

    Generation 0 is named ``session``, every later one ``session.vN`` with N
    decimal and without leading zeros, each optionally zstandard-compressed.
    A migration's temporary file carries no generation and is not a record.
    """
    for suffix in (".jsonl.zstd", ".jsonl"):
        if not name.endswith(suffix):
            continue
        stem = name[: -len(suffix)]
        if stem == "session":
            return 0
        digits = stem[len("session.v"):] if stem.startswith("session.v") else None
        if digits and digits.isascii() and digits.isdigit() and not digits.startswith("0"):
            return int(digits)
        return None
    return None


def record_candidates(root: Path, session_id: str) -> list[Path]:
    """Locate this session's current rollout files in the pinned root.

    A session's records sit exactly two levels under the root, in the
    directory named for the session inside one encoded working-directory
    component; files anywhere else are not records. A directory can hold
    several generations beside each other, and only its largest one is a
    candidate, kept when its generation is one the reader knows.
    """
    if not session_id or session_id in (".", "..") or "/" in session_id or "\\" in session_id:
        return []
    paths: list[Path] = []
    for name in sorted(path.name for path in native_path(root).iterdir()):
        work_dir = root / name
        if native_path(work_dir).is_symlink() or not native_path(work_dir).is_dir():
            continue
        session_dir = work_dir / session_id
        if native_path(session_dir).is_symlink() or not native_path(session_dir).is_dir():
            continue
        selected: tuple[int, Path] | None = None
        for entry in sorted(item.name for item in native_path(session_dir).iterdir()):
            generation = _record_generation(entry)
            if generation is not None and (selected is None or generation > selected[0]):
                selected = (generation, session_dir / entry)
        if selected is None or selected[0] not in _RECORD_GENERATIONS:
            continue
        path = selected[1]
        if not native_path(path).is_symlink() and native_path(path).is_file():
            paths.append(path)
    return sorted(paths)


def _record_text(value: object) -> str:
    """The plain text blocks of a record message's content array, concatenated."""
    blocks = value if isinstance(value, list) else []
    return "".join(block["text"] for block in blocks
                   if isinstance(block, dict) and block.get("type") == "text"
                   and isinstance(block.get("text"), str))


def _fold_event(event: dict, session: str, acc: RecordAccumulator) -> None:
    """Fold one already-attributed record event line into the accumulator."""
    kind = event.get("type")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    if kind in ("turn/start", "user/message"):
        # A previous turn/end does not close a later, unfinished prompt.
        acc.turn_end_seen = False
        acc.turn_end_completed = False
        acc.failure = None
        acc.model_activity = False
    elif kind == "assistant/message":
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        source = message.get("source") if isinstance(message.get("source"), dict) else {}
        acc.fold_usage(data.get("usage"), {
            "session": session,
            "turn": data.get("turn") if type(data.get("turn")) is int else None,
            "step": data.get("step") if type(data.get("step")) is int else None})
        if source.get("kind") == "model":
            text = _record_text(message.get("content"))
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            if text.strip() or any(type(usage.get(key)) is int and usage[key] > 0
                                   for key in ("outputTokens", "reasoningTokens")):
                acc.model_activity = True
            if text.strip():
                acc.last_assistant = text
                acc.last_assistant_id = message.get("id") if isinstance(message.get("id"), str) else None
            if isinstance(source.get("provider"), str) and isinstance(source.get("model"), str):
                acc.model = {"provider": source["provider"], "model": source["model"]}
    elif kind == "turn/end":
        reason = data.get("reason") if isinstance(data.get("reason"), dict) else {}
        # The last turn end is this projection's terminal reason.
        acc.turn_end_seen = True
        acc.turn_end_completed = reason.get("kind") == "completed"
        acc.failure = None
        if reason.get("kind") == "error":
            error = reason.get("error") if isinstance(reason.get("error"), dict) else {}
            code = error.get("code")
            # Only the machine classification: a provider message can carry
            # credentials and is never copied anywhere.
            acc.failure = {"kind": "error",
                           "code": code if type(code) is str and 0 < len(code) <= 64 else None}


def fold_record(path: Path, session_ids: frozenset, acc: RecordAccumulator) -> bool:
    """Fold one record file in; return whether its header named one of the run's sessions.

    The header's own session id is the only attribution: a foreign session's
    record is skipped, never folded into this attempt's facts. The header must
    also name the generation of the file's own name. A malformed event line
    marks the read partial and the fold continues with the rest.
    """
    generation = _record_generation(path.name)
    stream = RecordStream(path)
    session = None
    for raw in stream.lines():
        try:
            event = decode_strict_json(raw)
        except (ValueError, RecursionError):
            acc.truncated = True
            continue
        if not isinstance(event, dict):
            continue
        if session is None:
            if (event.get("type") != "session" or event.get("version") != generation
                    or not isinstance(event.get("id"), str)):
                continue
            if event["id"] not in session_ids:
                return False
            session = event["id"]
            acc.sessions.append(session)
            continue
        _fold_event(event, session, acc)
    if stream.truncated:
        acc.truncated = True
    return session is not None


def session_record_facts(sessions_root: Path, session_ids) -> dict | None:
    """This run's private session-record facts, or ``None`` when none matched.

    The record is the optional source of the observed model identity, the
    per-step usage and the retained root assistant text. Every failure mode —
    a missing directory, a missing decompression library, a foreign or
    malformed record, a bound stop — keeps the known facts standing, reports
    the partial marker, and never raises into the run; an absent record is an
    unknown, never a zero.
    """
    sessions = frozenset(s for s in session_ids if isinstance(s, str) and s)
    root = Path(sessions_root)
    if not sessions or not native_path(root).is_dir():
        return None
    acc = RecordAccumulator()
    try:
        candidates = sorted({path for session in sessions
                             for path in record_candidates(root, session)})
    except OSError:
        return None
    try:
        for path in candidates:
            fold_record(path, sessions, acc)
    except OSError:
        acc.truncated = True
    usage = acc.usage()
    if usage is None and acc.model is None and acc.last_assistant is None and acc.failure is None and not acc.turn_end_seen:
        return None
    return {"usage": usage, "model": acc.model, "lastAssistant": acc.last_assistant,
            "lastAssistantSourceId": acc.last_assistant_id,
            "failure": acc.failure, "modelActivity": acc.model_activity,
            "steps": acc.steps, "sessions": acc.sessions,
            "recordsRead": len(candidates), "truncated": acc.truncated,
            "turnEndSeen": acc.turn_end_seen, "turnEndCompleted": acc.turn_end_completed}


# -- the resumed-turn boundary -------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class FrozenRecord:
    """One frozen record file: its path and the ordered digests of its lines."""

    path: str
    digests: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class RecordBaseline:
    """The pre-prompt freeze of one session's existing record files.

    ``reliable`` is false when the freeze read itself hit a bound or an
    unreadable file: the boundary could not be established, and the post-turn
    projection must stay unknown instead of guessing a prefix.
    """

    session_id: str
    files: tuple[FrozenRecord, ...]
    reliable: bool


def _matching_lines(path: Path, session_id: str) -> tuple[tuple[str, ...], bool]:
    """The ordered line digests of one matching record file, and its reliability.

    A file matches when its header names the target session and the
    generation of the file's own name. Reading stops at the header when the
    file belongs to another session, so a foreign record costs one header
    read, never a full scan: a confirmed foreign file is skipped whole and
    never makes the read unreliable, however its own lines continue. A file
    whose header cannot be read — empty, malformed, or a read that stopped
    before any header line — cannot be attributed to any session, so it keeps
    the boundary honestly unreliable instead of being assumed absent or
    foreign.
    """
    generation = _record_generation(path.name)
    stream = RecordStream(path)
    digests: list[str] = []
    matched = False
    for raw in stream.lines():
        try:
            event = decode_strict_json(raw)
        except (ValueError, RecursionError):
            digests.append(hashlib.sha256(raw).hexdigest())
            continue
        if not isinstance(event, dict):
            digests.append(hashlib.sha256(raw).hexdigest())
            continue
        if not matched:
            if (event.get("type") != "session" or event.get("version") != generation
                    or not isinstance(event.get("id"), str)):
                return (), False
            if event["id"] != session_id:
                return (), True
            matched = True
        digests.append(hashlib.sha256(raw).hexdigest())
    if not matched:
        return (), False
    return tuple(digests), not stream.truncated


def _matching_files(root: Path, session_id: str) -> tuple[list[tuple[Path, tuple[str, ...]]], bool]:
    """Every matching record file under the root, with an overall reliability fact."""
    try:
        candidates = record_candidates(root, session_id)
    except OSError:
        return [], False
    matched: list[tuple[Path, tuple[str, ...]]] = []
    reliable = True
    for path in candidates:
        try:
            digests, clean = _matching_lines(path, session_id)
        except OSError:
            reliable = False
            continue
        if not clean:
            reliable = False
        if digests:
            matched.append((path, digests))
    return matched, reliable


def freeze_session_records(sessions_root: Path, session_id: str) -> RecordBaseline:
    """Freeze the target session's existing record lines before the prompt.

    The freeze is taken after the native resume answer and before this turn's
    prompt, so resume-triggered loading has already settled and everything
    appended after it is this turn's. A missing root or a session with no
    record yet is a valid empty boundary; only an unreadable or bound-stopped
    read makes the baseline unreliable.
    """
    root = Path(sessions_root)
    if not native_path(root).is_dir():
        return RecordBaseline(session_id=session_id, files=(), reliable=True)
    matched, reliable = _matching_files(root, session_id)
    return RecordBaseline(
        session_id=session_id,
        files=tuple(FrozenRecord(path=str(path), digests=digests) for path, digests in matched),
        reliable=reliable)


def _unknown_resumed_facts(baseline: RecordBaseline, reason: str, records_read: int) -> dict:
    """The honest unknown projection: no usage, no old facts, and the reason."""
    return {"usage": None, "model": None, "lastAssistant": None, "lastAssistantSourceId": None,
            "failure": None, "modelActivity": False, "steps": [], "sessions": [baseline.session_id],
            "recordsRead": records_read, "truncated": False,
            "turnEndSeen": False, "turnEndCompleted": False,
            "resumeBoundary": {"proven": False, "reason": reason,
                               "baselineFiles": len(baseline.files),
                               "baselineLines": sum(len(frozen.digests) for frozen in baseline.files)}}


def resumed_session_record_facts(sessions_root: Path, baseline: RecordBaseline) -> dict | None:
    """This resumed turn's record facts: only the provably appended segment.

    The frozen prefix must still stand in the same file, unchanged and in
    order; the file set that matches the session must be exactly the frozen
    one; no appended line may repeat a frozen line. Only then are the
    appended lines folded — with the previous turns' usage, assistant text,
    model identity and turn ends left out of this turn's facts. Any other
    shape, and a baseline that could not be read reliably, keeps the whole
    projection unknown with its reason; nothing is ever derived by
    subtracting cumulative counters.
    """
    root = Path(sessions_root)
    if not native_path(root).is_dir():
        return _unknown_resumed_facts(baseline, "sessions-root-missing", 0)
    try:
        records_read = len(record_candidates(root, baseline.session_id))
    except OSError:
        records_read = 0
    matched, final_clean = _matching_files(root, baseline.session_id)
    if not baseline.reliable:
        return _unknown_resumed_facts(baseline, "baseline-unreadable", records_read)
    frozen_paths = [frozen.path for frozen in baseline.files]
    if sorted(str(path) for path, _ in matched) != sorted(frozen_paths):
        return _unknown_resumed_facts(
            baseline, "matching-record-set-changed", records_read)
    acc = RecordAccumulator()
    acc.sessions.append(baseline.session_id)
    frozen_by_path = {frozen.path: frozen for frozen in baseline.files}
    frozen_digests = frozenset(digest for frozen in baseline.files for digest in frozen.digests)
    baseline_lines = 0
    appended = 0
    for path, digests in matched:
        frozen = frozen_by_path[str(path)]
        baseline_lines += len(frozen.digests)
        if len(digests) < len(frozen.digests):
            # A read that stopped inside the frozen prefix is an unreadable
            # boundary; a clean file that no longer carries the prefix was
            # genuinely shortened. Neither is ever read as a partial guess.
            return _unknown_resumed_facts(
                baseline, "final-read-unreadable" if not final_clean else "record-shortened",
                records_read)
        for index, digest in enumerate(frozen.digests):
            if digests[index] != digest:
                return _unknown_resumed_facts(baseline, "frozen-prefix-rewritten", records_read)
        new_digests = digests[len(frozen.digests):]
        if any(digest in frozen_digests for digest in new_digests):
            return _unknown_resumed_facts(baseline, "appended-line-replays-frozen-record",
                                          records_read)
        appended += len(new_digests)
    # The boundary is proven: fold only the appended lines of each file, as
    # raw events — the header is already established by the match above.
    for path, digests in matched:
        frozen = frozen_by_path[str(path)]
        stream = RecordStream(path)
        index = 0
        for raw in stream.lines():
            if index >= len(frozen.digests):
                try:
                    event = decode_strict_json(raw)
                except (ValueError, RecursionError):
                    acc.truncated = True
                    continue
                if isinstance(event, dict):
                    _fold_event(event, baseline.session_id, acc)
            index += 1
        if stream.truncated:
            acc.truncated = True
    usage = acc.usage()
    if usage is None and acc.model is None and acc.last_assistant is None and acc.failure is None and not acc.turn_end_seen:
        facts = _unknown_resumed_facts(baseline, "no-appendable-records", records_read)
    else:
        facts = {"usage": usage, "model": acc.model, "lastAssistant": acc.last_assistant,
                 "lastAssistantSourceId": acc.last_assistant_id,
                 "failure": acc.failure, "modelActivity": acc.model_activity, "steps": acc.steps,
                 "sessions": acc.sessions, "recordsRead": records_read,
                 "truncated": acc.truncated,
                 "turnEndSeen": acc.turn_end_seen, "turnEndCompleted": acc.turn_end_completed,
                 "resumeBoundary": {"proven": True, "reason": None,
                                    "baselineFiles": len(baseline.files),
                                    "baselineLines": baseline_lines,
                                    "appendedLines": appended}}
    return facts


__all__ = [
    "RecordAccumulator", "RecordBaseline", "RecordStream", "fold_record", "freeze_session_records",
    "record_candidates", "resumed_session_record_facts", "session_record_facts",
]
