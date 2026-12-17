"""Execution-side append-only JSONL display record."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

from ...json_codec import canonical_json
from ...private_dirs import ensure_private_dir, open_regular_fd
from ...protocol.reasons import reason
from ...protocol.session_content import SESSION_FORMAT, SessionNotification, SessionUpdate
from .run_contract import SessionRecordFailure


class SessionRecord:
    """One attempt's lazy writer; a failed write disables only this record."""

    def __init__(self, path: Path, attempt_id: str, *, failure: dict | None = None, redactor=None):
        self.path = Path(path).absolute()
        self.session_id = attempt_id
        self._fd: int | None = None
        self.failure = failure
        self.redactor = redactor

    def project(self, method, *args, **kwargs):
        """Isolate display projection from the native facts it observes."""
        if self.failure is not None:
            return None
        try:
            return method(*args, **kwargs)
        except Exception as error:
            self._failed(error)
            return None

    @contextmanager
    def protect(self):
        """Carry the display reason if the native run itself raises."""
        try:
            yield
        except Exception as error:
            self.project(self.close)
            if self.failure is not None:
                error.session_record_failure = SessionRecordFailure(**self.failure)
            raise

    def _line(self, value) -> bytes:
        payload = value.model_dump(mode="json", by_alias=True, exclude_none=True)
        if self.redactor is not None:
            payload = self.redactor.redact_value(payload)
        return (canonical_json(payload) + "\n").encode("utf-8")

    @staticmethod
    def _write(fd: int, line: bytes) -> None:
        while line:
            written = os.write(fd, line)
            if written == 0:
                raise OSError("Session record write made no progress")
            line = line[written:]

    def _open(self) -> int:
        ensure_private_dir(self.path.parent)
        fd = open_regular_fd(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND)
        self._fd = fd
        # Trim an interrupted final line on the same descriptor used to append.
        size = os.fstat(fd).st_size
        end = size
        complete = 0
        while end > 0:
            start = max(0, end - 8192)
            os.lseek(fd, start, os.SEEK_SET)
            chunk = os.read(fd, end - start)
            newline = chunk.rfind(b"\n")
            if newline >= 0:
                complete = start + newline + 1
                break
            end = start
        if complete != size:
            os.ftruncate(fd, complete)
        if complete == 0:
            self._write(fd, self._line(SESSION_FORMAT))
        return fd

    def _diagnostic(self, error: Exception) -> dict:
        if (self.redactor is not None and isinstance(error, OSError)
                and (error.errno is not None or error.filename is not None)):
            errno = f" [Errno {error.errno}]" if error.errno is not None else ""
            message = f"{type(error).__name__}{errno}: {error.strerror or 'I/O error'}"
        else:
            message = str(error)
        if self.redactor is not None:
            message = self.redactor.redact_text(message)
        encoded = message.encode("utf-8", errors="backslashreplace")
        category = type(error).__name__.encode("utf-8", errors="backslashreplace")
        return {"category": category[:128].decode("utf-8", errors="ignore"),
                "message": encoded[:8192].decode("utf-8", errors="ignore"),
                "truncated": len(encoded) > 8192}

    def _failed(self, error: Exception) -> None:
        if self.failure is None:
            diagnostic = self._diagnostic(error)
            self.failure = reason("session-record-write-failed",
                                  category=diagnostic["category"],
                                  message=diagnostic["message"],
                                  truncated=diagnostic["truncated"])
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except Exception as close_error:
                self.failure["params"]["closeFailure"] = self._diagnostic(close_error)

    def append(self, update: SessionUpdate) -> None:
        if self.failure is not None:
            return
        try:
            notification = SessionNotification(session_id=self.session_id, update=update)
            self._write(self._fd if self._fd is not None else self._open(), self._line(notification))
        except Exception as error:
            self._failed(error)

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except Exception as error:
                self._failed(error)
