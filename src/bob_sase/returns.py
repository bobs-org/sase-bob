"""The ``bob-return`` block a ``#bob``-bound agent ends its response with.

The block is a fenced YAML mapping::

    ```bob-return
    outcome: done            # done | partial | declined
    summary: Pictures copy into img/
    verify: Run bob gkeep pull on a note with a picture
    evidence:
      - abc1234
      - https://github.com/bobs-org/bob-cli/pull/7
    ```

``evidence`` may instead be ``no_evidence: <reason>``. The last block in the
response wins. Reading never raises: a missing or malformed block is a
:class:`ReturnReading` whose ``problem`` says why, and :func:`settle` maps it
to an agent-note state:

==========================================  ===============
Return                                      State
==========================================  ===============
``done`` or ``partial`` with evidence       ``review``
``done`` or ``partial`` without evidence    ``review_thin``
``declined``                                ``declined``
missing or invalid block                    ``review_thin``
==========================================  ===============

Everything here is agent-authored text. bob renders it inert when it writes
the agent note, so this module only shapes it (one line, length caps).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

import yaml

FENCE_INFO: Final = "bob-return"
OUTCOMES: Final = ("done", "partial", "declined")
SUMMARY_MAX: Final = 160
VERIFY_MAX: Final = 240
EVIDENCE_MAX_ITEMS: Final = 20
EVIDENCE_ITEM_MAX: Final = 300
#: Post-steps receive only this many trailing characters of the response:
#: the block ends the response, and SASE passes step code through argv.
RESPONSE_TAIL: Final = 8000

Outcome = Literal["done", "partial", "declined"]
ReturnState = Literal["review", "review_thin", "declined"]

_OPEN = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})[ \t]*bob-return[ \t]*$")


@dataclass(frozen=True)
class ReturnBlock:
    """One parsed, validated ``bob-return`` block."""

    outcome: Outcome
    summary: str | None
    verify: str | None
    evidence: tuple[str, ...]
    no_evidence: str | None

    def evidence_payload(self) -> object | None:
        """The ``bob agents update --evidence-json`` payload, or ``None``."""
        if self.evidence:
            return list(self.evidence)
        if self.no_evidence:
            return {"no_evidence": self.no_evidence}
        return None


@dataclass(frozen=True)
class ReturnReading:
    """What :func:`read_return` found in one response."""

    block: ReturnBlock | None
    problem: str | None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settlement:
    """The agent-note update one reading maps to."""

    state: ReturnState
    block: ReturnBlock | None
    event: str | None


def find_blocks(response: str) -> list[str]:
    """Bodies of every ``bob-return`` fence, in order (unclosed ones included).

    Only ``bob-return`` openers are tracked, so a response that starts in the
    middle of some other code block still finds its return block.
    """
    lines = response.splitlines()
    bodies: list[str] = []
    index = 0
    while index < len(lines):
        opened = _OPEN.match(lines[index])
        if opened is None:
            index += 1
            continue
        fence = opened.group("fence")
        close = re.compile(rf"^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
        body: list[str] = []
        index += 1
        while index < len(lines) and not close.match(lines[index]):
            body.append(lines[index])
            index += 1
        bodies.append("\n".join(body))
        index += 1
    return bodies


def read_return(response: str | None) -> ReturnReading:
    """Find and validate the last ``bob-return`` block in ``response``."""
    bodies = find_blocks(response or "")
    if not bodies:
        return ReturnReading(None, "no return block")
    notes: list[str] = []
    if len(bodies) > 1:
        notes.append(f"{len(bodies)} return blocks; read the last")
    try:
        data = yaml.safe_load(bodies[-1])
    except yaml.YAMLError as exc:
        reason = getattr(exc, "problem", None) or "not YAML"
        return ReturnReading(None, f"invalid return block: {reason}", tuple(notes))
    if not isinstance(data, Mapping):
        return ReturnReading(
            None, "invalid return block: expected a YAML mapping", tuple(notes)
        )

    outcome = _scalar(data.get("outcome"))
    if outcome is None or outcome.lower() not in OUTCOMES:
        return ReturnReading(
            None,
            f"invalid return block: outcome must be one of {', '.join(OUTCOMES)}",
            tuple(notes),
        )
    summary = _capped(data.get("summary"), SUMMARY_MAX, "summary", notes)
    verify = _capped(data.get("verify"), VERIFY_MAX, "verify", notes)
    evidence = _evidence(data.get("evidence"), notes)
    no_evidence = _capped(data.get("no_evidence"), VERIFY_MAX, "no_evidence", notes)
    if evidence and no_evidence:
        notes.append("evidence given; ignored no_evidence")
        no_evidence = None
    block = ReturnBlock(
        outcome=outcome.lower(),  # type: ignore[arg-type]
        summary=summary,
        verify=verify,
        evidence=evidence,
        no_evidence=no_evidence,
    )
    return ReturnReading(block, None, tuple(notes))


def settle(reading: ReturnReading) -> Settlement:
    """Map a reading to the agent-note state and timeline event to record."""
    block = reading.block
    events = list(reading.notes)
    if block is None:
        events.insert(0, reading.problem or "no return block")
        return Settlement("review_thin", None, _event(events))
    if block.outcome == "declined":
        state: ReturnState = "declined"
    elif block.evidence:
        state = "review"
    else:
        state = "review_thin"
    return Settlement(state, block, _event(events))


def response_tail(response: str) -> str:
    """The part of a response post-steps read (see :data:`RESPONSE_TAIL`)."""
    return response[-RESPONSE_TAIL:]


def _event(parts: list[str]) -> str | None:
    return "; ".join(parts) if parts else None


def _scalar(value: Any) -> str | None:
    if value is None or isinstance(value, (Mapping, list)):
        return None
    text = " ".join(str(value).split())
    return text or None


def _capped(value: Any, limit: int, key: str, notes: list[str]) -> str | None:
    text = _scalar(value)
    if text is None:
        if value is not None:
            notes.append(f"{key} ignored: expected one line of text")
        return None
    if len(text) > limit:
        notes.append(f"{key} cut to {limit} characters")
        return text[: limit - 1].rstrip() + "…"
    return text


def _evidence(value: Any, notes: list[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    raw = value if isinstance(value, list) else [value]
    items: list[str] = []
    skipped = 0
    for item in raw:
        text = _scalar(item)
        if text is None:
            skipped += 1
            continue
        items.append(text[:EVIDENCE_ITEM_MAX])
    if skipped:
        notes.append(f"{skipped} evidence item(s) ignored: expected text")
    if len(items) > EVIDENCE_MAX_ITEMS:
        notes.append(f"evidence cut to {EVIDENCE_MAX_ITEMS} items")
        items = items[:EVIDENCE_MAX_ITEMS]
    return tuple(dict.fromkeys(items))


__all__ = [
    "EVIDENCE_MAX_ITEMS",
    "FENCE_INFO",
    "OUTCOMES",
    "RESPONSE_TAIL",
    "SUMMARY_MAX",
    "VERIFY_MAX",
    "ReturnBlock",
    "ReturnReading",
    "Settlement",
    "find_blocks",
    "read_return",
    "response_tail",
    "settle",
]
