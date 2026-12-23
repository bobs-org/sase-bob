"""``sase bob answer``: put a question bead's answer on its Bob task.

The worker of a question task runs this instead of ``sase bead return``. It
does three things in order:

1. finds the task through the bead's agent note, whose ``task`` link bob keeps
   right when the task moves;
2. writes the answer with ``bob questions answer``, which owns every rule about
   who may answer and what may be replaced;
3. records the bead's ``done`` return, which says where the answer is and
   carries its digest. sase refuses to close a question bead as ``done`` without
   that receipt.

The answer never enters the bead, because a bead page can be public. If step 3
fails, the same command finishes the job: bob reports the repeated answer as
unchanged, and the return is recorded again.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from bob_sase.errors import BobSaseError
from bob_sase.models import AgentNote, AnswerResult

#: The return's own words. They never hold the answer, the task's title, or its
#: locator.
ANSWER_SUMMARY: Final = "Answered in Bob"
ANSWER_VERIFY: Final = "Open the task in Bob and read its ANSWER bullet"
ANSWER_NO_EVIDENCE: Final = "The answer is on the Bob task"


class AnswerRefused(BobSaseError):
    """This bead has no Bob task to answer; nothing was written."""

    def __init__(self, code: str, message: str, *, hint: str | None = None) -> None:
        super().__init__(message, hint=hint)
        self.code = code


class ReturnNotRecorded(BobSaseError):
    """The answer is on the task, but the bead's return could not be recorded."""

    def __init__(self, result: AnswerResult, cause: BobSaseError) -> None:
        super().__init__(
            f"the answer is on the Bob task, but its return is not: {cause.message}",
            hint=(
                "fix that, then run the same command again; it records the return "
                "without writing the answer twice"
            ),
        )
        self.result = result


class AnswerBob(Protocol):
    """The ``bob`` verbs this needs (:class:`~bob_sase.bob_client.BobClient`)."""

    def show_agent(self, stem: str) -> AgentNote: ...

    def answer_question(
        self,
        *,
        task: str,
        text: str,
        notes: Sequence[str] = (),
        replace: str | None = None,
    ) -> AnswerResult: ...


class AnswerSase(Protocol):
    """The ``sase`` write this needs (:class:`~bob_sase.sase_client.SaseClient`)."""

    def record_return(
        self,
        bead_id: str,
        *,
        summary: str,
        verify: str,
        evidence: Sequence[str] = (),
        no_evidence: str = "",
        answer_digest: str | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class AnswerReport:
    """One finished ``sase bob answer``: the answer and its return are recorded."""

    bead_id: str
    result: AnswerResult


def answer_bead(
    bead_id: str,
    text: str,
    *,
    bob: AnswerBob,
    sase: AnswerSase,
    notes: Sequence[str] = (),
    evidence: Sequence[str] = (),
    replace: str | None = None,
) -> AnswerReport:
    """Answer ``bead_id``'s question task, then record the bead's return.

    Raises bob's own error when it refuses the answer, in which case no return
    is recorded either.
    """
    note = bob.show_agent(bead_id)
    if note.bead != bead_id:
        raise AnswerRefused(
            "not_a_task_bead",
            f"{bead_id} is an agent note in Bob, not the bead of a Bob task",
            hint="pass the ID of the bead this agent is working on",
        )
    if note.task is None:
        raise AnswerRefused(
            "no_task",
            f"{bead_id}'s agent note no longer names a Bob task",
            hint="ask Bryan where the task went, or record a partial return",
        )
    result = bob.answer_question(
        task=note.task, text=text, notes=notes, replace=replace
    )
    try:
        sase.record_return(
            bead_id,
            summary=ANSWER_SUMMARY,
            verify=ANSWER_VERIFY,
            evidence=evidence,
            no_evidence="" if evidence else ANSWER_NO_EVIDENCE,
            answer_digest=result.question.digest,
        )
    except BobSaseError as exc:
        raise ReturnNotRecorded(result, exc) from exc
    return AnswerReport(bead_id=bead_id, result=result)


__all__ = [
    "ANSWER_NO_EVIDENCE",
    "ANSWER_SUMMARY",
    "ANSWER_VERIFY",
    "AnswerBob",
    "AnswerRefused",
    "AnswerReport",
    "AnswerSase",
    "ReturnNotRecorded",
    "answer_bead",
]
