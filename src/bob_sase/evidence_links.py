"""Host-resolved evidence links: enrich evidence strings before bob writes.

Every SASE reference or commit in an agent note's Evidence list that the
dispatch host can verify becomes a plain Markdown link stored in the note's
bytes. sase-bob never builds a URL itself: it asks the host's ``sase artifact
resolve`` (one read-only batch call per evidence write) and forwards only the
resolver's verified URLs to bob as ``{text, link}`` objects. Anything the
resolver cannot verify stays today's plain string.

Fail open, never block: any resolver error, timeout, missing subcommand (old
sase), or schema mismatch keeps the plain strings, and no run state ever
changes because of a link status. When bob itself refuses the objects
(``evidence_invalid`` from a bob without renderer-owned links), the write is
retried once with plain strings and the rest of the process stays plain.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

from bob_sase.errors import BobCommandError

#: Resolver statuses that become ``{text, link}`` objects. Every other status
#: (``local_only``, ``text``, or anything unknown) stays a plain string, so
#: the agent's exact text is never relabelled.
RESOLVABLE_STATUSES: Final = frozenset(
    {"linked", "linked_other", "unverified", "missing"}
)

#: One resolver call gets this long before the write falls back to strings.
DEFAULT_CALL_TIMEOUT_SECONDS: Final = 10.0

#: One harvest pass spends at most this long resolving, so harvest never
#: holds the ledger writer lock on the network. Notes past the budget stay
#: plain strings, and ``sase bob evidence relink`` repairs them later.
DEFAULT_TOTAL_BUDGET_SECONDS: Final = 30

#: bob's error code when its ``--evidence-json`` grammar rejects our objects.
EVIDENCE_INVALID_CODE: Final = "evidence_invalid"


class EvidenceResolver(Protocol):
    """What an evidence write resolves strings through (``SaseClient``)."""

    def resolve_evidence(
        self,
        project_key: str,
        items: Sequence[str],
        *,
        timeout: float,
    ) -> Mapping[str, Any] | None:
        """The resolver's batch answer, or ``None`` when it failed open."""
        ...


class EnrichmentBudget:
    """Wall-clock budget for one harvest pass's resolver calls."""

    def __init__(self, total_seconds: float = DEFAULT_TOTAL_BUDGET_SECONDS) -> None:
        self._total = max(float(total_seconds), 0.0)
        self._spent = 0.0

    @property
    def remaining(self) -> float:
        """Seconds left before the pass writes plain strings."""
        return max(self._total - self._spent, 0.0)

    @property
    def exhausted(self) -> bool:
        """True once the pass has spent its whole budget."""
        return self.remaining <= 0.0

    def spend(self, elapsed: float) -> None:
        """Charge one resolver call's wall time against the budget."""
        self._spent += max(float(elapsed), 0.0)

    def timeout_for(self, call_timeout: float) -> float:
        """Cap one call at both its own timeout and what is left."""
        return max(min(float(call_timeout), self.remaining), 0.0)


@dataclass(frozen=True)
class PreparedEvidence:
    """An evidence payload with its host-resolved form and its plain form.

    ``enriched`` is what the write sends; ``plain`` is today's payload for
    the one retry when bob refuses the objects. ``was_enriched`` is true only
    when at least one item became an object.
    """

    enriched: object | None
    plain: object | None
    was_enriched: bool


def prepare_evidence(
    payload: object | None,
    *,
    project_key: str | None,
    resolver: EvidenceResolver | None,
    enabled: bool = True,
    timeout: float = DEFAULT_CALL_TIMEOUT_SECONDS,
    budget: EnrichmentBudget | None = None,
) -> PreparedEvidence:
    """Pair ``payload`` with its enriched form, failing open to plain strings.

    ``{"no_evidence": …}`` payloads pass through untouched, and ``None``
    stays ``None``. ``resolver`` is the host's ``sase artifact resolve``;
    without one (or without a project key, a spent budget, a kill switch, or
    a process-wide bob downgrade) the enriched form is the plain strings.
    """
    if payload is None:
        return PreparedEvidence(None, None, False)
    if _is_no_evidence(payload):
        return PreparedEvidence(payload, payload, False)
    if not isinstance(payload, list):
        return PreparedEvidence(payload, payload, False)
    items = [item if isinstance(item, str) else str(item) for item in payload]
    plain: list[str | dict[str, object]] = list(items)
    if not enabled or downgraded() or resolver is None:
        return PreparedEvidence(plain, plain, False)
    key = project_key.strip() if isinstance(project_key, str) else ""
    if not key:
        return PreparedEvidence(plain, plain, False)
    if budget is not None and budget.exhausted:
        return PreparedEvidence(plain, plain, False)
    call_timeout = budget.timeout_for(timeout) if budget is not None else timeout
    start = time.monotonic()
    try:
        answer = resolver.resolve_evidence(key, items, timeout=call_timeout)
    except Exception:
        answer = None
    finally:
        if budget is not None:
            budget.spend(time.monotonic() - start)
    if answer is None:
        return PreparedEvidence(plain, plain, False)
    if answer.get("project", key) != key:
        return PreparedEvidence(plain, plain, False)
    enriched = _enrich_items(items, answer)
    changed = any(isinstance(item, dict) for item in enriched)
    return PreparedEvidence(enriched, plain, changed)


def is_evidence_invalid(exc: BaseException) -> bool:
    """True when bob refused our ``{text, link}`` objects (old bob)."""
    return isinstance(exc, BobCommandError) and exc.error_code == EVIDENCE_INVALID_CODE


_downgraded = False


def downgraded() -> bool:
    """True once this process saw bob refuse enriched evidence."""
    return _downgraded


def mark_downgraded() -> None:
    """Remember bob's refusal: the rest of the process writes plain strings."""
    global _downgraded
    _downgraded = True


def reset_downgraded() -> None:
    """Forget a remembered refusal (tests only)."""
    global _downgraded
    _downgraded = False


def _is_no_evidence(payload: object) -> bool:
    return isinstance(payload, Mapping) and isinstance(payload.get("no_evidence"), str)


def links_for_answer(
    items: Sequence[str], answer: Mapping[str, Any]
) -> list[dict[str, object] | None]:
    """The bob ``link`` object wanted for each input string, or ``None``.

    ``None`` keeps (or clears back to) the agent's plain text. This is the
    same per-item mapping :func:`prepare_evidence` sends on writes; relink
    reuses it to diff the stored ``evidence_links[]`` without touching text.
    """
    by_index: dict[int, Mapping[str, Any]] = {}
    raw_items = answer.get("items")
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, Mapping):
                continue
            index = entry.get("index")
            if isinstance(index, bool) or not isinstance(index, int):
                continue
            by_index.setdefault(index, entry)
    return [_link_for(by_index.get(position)) for position in range(len(items))]


def _enrich_items(
    items: Sequence[str], answer: Mapping[str, Any]
) -> list[str | dict[str, object]]:
    """Map one resolver answer onto the input strings, failing open per item."""
    enriched: list[str | dict[str, object]] = []
    for text, link in zip(items, links_for_answer(items, answer), strict=True):
        if link is None:
            enriched.append(text)
        else:
            enriched.append({"text": text, "link": link})
    return enriched


def _link_for(entry: Mapping[str, Any] | None) -> dict[str, object] | None:
    """The bob ``link`` object for one resolver item, or ``None`` to stay plain."""
    if entry is None:
        return None
    status = entry.get("status")
    if status not in RESOLVABLE_STATUSES:
        return None
    url = entry.get("url")
    if status == "missing":
        if url is not None:
            return None
    elif not isinstance(url, str) or not url:
        return None
    target = entry.get("target")
    project_label = entry.get("project_label")
    return {
        "url": url,
        "status": status,
        "target": target if target in ("document", "commit") else None,
        "project": project_label if isinstance(project_label, str) else None,
    }


__all__ = [
    "DEFAULT_CALL_TIMEOUT_SECONDS",
    "DEFAULT_TOTAL_BUDGET_SECONDS",
    "EVIDENCE_INVALID_CODE",
    "RESOLVABLE_STATUSES",
    "EnrichmentBudget",
    "EvidenceResolver",
    "PreparedEvidence",
    "downgraded",
    "is_evidence_invalid",
    "links_for_answer",
    "mark_downgraded",
    "prepare_evidence",
    "reset_downgraded",
]
