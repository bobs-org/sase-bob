"""Typed errors raised by sase-bob.

Every error carries a one-line ``hint`` telling the reader what to do next,
so ``sase bob status`` and ``sase bob doctor`` can teach instead of dumping a
traceback.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


class BobSaseError(Exception):
    """Base class for every sase-bob failure."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        if self.hint:
            return f"{self.message}\nhint: {self.hint}"
        return self.message


class BobNotFoundError(BobSaseError):
    """The configured ``bob`` executable is not installed or not on PATH."""


class BobCommandError(BobSaseError):
    """A ``bob`` invocation failed (non-zero exit, timeout, or ``ok: false``)."""

    def __init__(
        self,
        message: str,
        *,
        argv: Sequence[str],
        returncode: int | None,
        stderr: str = "",
        payload: Mapping[str, Any] | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message, hint=hint)
        self.argv = tuple(argv)
        self.returncode = returncode
        self.stderr = stderr
        self.payload = dict(payload) if payload is not None else None

    @property
    def error_code(self) -> str | None:
        """The ``error.code`` from bob's JSON error envelope, when it sent one."""
        if not self.payload:
            return None
        error = self.payload.get("error")
        if isinstance(error, Mapping):
            code = error.get("code")
            return code if isinstance(code, str) else None
        return None


class BobAgentsUnavailableError(BobCommandError):
    """The installed ``bob`` predates the ``bob agents`` noun."""


class BobQuestionsUnavailableError(BobCommandError):
    """The installed ``bob`` predates ``bob questions``."""


class BobContractError(BobSaseError):
    """``bob`` answered, but its JSON does not match the contract sase-bob reads."""


class BobImageUnavailableError(BobSaseError):
    """This bob cannot export a task-owned attachment."""


class BobMailUnavailableError(BobSaseError):
    """This bob cannot report the emails a task links."""


class TaskCancelPendingError(BobSaseError):
    """The task reads canceled, but that has not settled, so nothing is decided."""

    def __init__(self) -> None:
        super().__init__("the task reads canceled, which may still change")


class BobSchemaVersionError(BobContractError):
    """``bob`` reported a ``schema_version`` this sase-bob does not understand."""

    def __init__(
        self,
        message: str,
        *,
        verb: str,
        got: int,
        supported: Sequence[int],
        hint: str | None = None,
    ) -> None:
        super().__init__(message, hint=hint)
        self.verb = verb
        self.got = got
        self.supported = tuple(supported)


__all__ = [
    "BobAgentsUnavailableError",
    "BobCommandError",
    "BobContractError",
    "BobImageUnavailableError",
    "BobMailUnavailableError",
    "BobNotFoundError",
    "BobQuestionsUnavailableError",
    "BobSaseError",
    "BobSchemaVersionError",
    "TaskCancelPendingError",
]
