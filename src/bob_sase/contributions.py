"""Contributions: what the other agents of a swarm did, copied to the agent note.

One agent returns a task. SASE lists the others as followers of its bead, with the
outcome, sentence and references of each (``sase bead show``). Harvest copies that to
the agent note, where bob shows it in a folded callout below the evidence.

Every write is a vault commit, so there are two at most: one with the return, and one
when the last follower has ended, if that changed anything. This module only builds
what is written. :mod:`bob_sase.harvest` decides when.

**Links.** References resolve as evidence does (:mod:`bob_sase.evidence_links`). The
lead of a research swarm moves each researcher's report next to its own, so the
reference an agent registered can point nowhere. Then the file of the same name in that
folder is tried. The lead can also name all reports alike, so ``idea__cdx.md`` is looked
for as ``demo__cdx.md`` next to ``demo__final.md``. A reference that cannot be resolved
stays plain text.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from bob_sase.evidence_links import links_for_answer
from bob_sase.mirror import leaks_links
from bob_sase.sase_api import FollowerRecord

#: Resolves references together. ``None`` when the host gave no answer.
Resolve = Callable[[Sequence[str]], Mapping[str, Any] | None]

#: How bob's errors about ``--contributions-json`` start.
CONTRIBUTIONS_INVALID: Final = "contributions_invalid"

#: A document in a repository, such as ``research:202612/demo/demo__cdx.md``.
_DOCUMENT: Final = re.compile(
    r"(?P<kind>[a-z][a-z0-9_-]*):(?P<folder>[^\s:]+)/(?P<name>[^\s:/]+\.[a-z0-9]+)"
)


@dataclass(frozen=True)
class Shared:
    """One ``--contributions-json`` payload, and how to tell it from the last one."""

    payload: Mapping[str, object]
    #: What the agents said and did, before any link was looked up.
    facts_digest: str
    #: The same with what became of each link. ``None`` when the host could not say.
    links_digest: str | None

    @property
    def digest(self) -> str:
        return f"{self.facts_digest}:{self.links_digest or ''}"

    def says_more_than(self, written: str | None) -> bool:
        """Whether the note would change, given the digest of its last write.

        Without an answer about links, only what the agents did counts. Otherwise an
        outage would take the links away that the note has.
        """
        if written is None:
            return bool(self.payload["contributions"])
        facts, _, links = written.partition(":")
        if self.links_digest is None:
            return self.facts_digest != facts
        return self.links_digest != links


def share(
    bead_id: str,
    followers: Sequence[FollowerRecord],
    *,
    resolve: Resolve,
    final_reports: Iterable[str] = (),
) -> Shared:
    """What the note says about ``followers``: those that ended, and how many there are.

    ``final_reports`` are references to the swarm's own result.
    """
    ended = [_entry(bead_id, each) for each in followers if each.ended]
    # The owner is one of the agents, and so is a follower that still works.
    count = len(followers) + 1
    facts = _digest([count, ended])
    refs = list(dict.fromkeys(ref for entry in ended for ref in entry["refs"]))
    found = _resolved(refs, resolve, final_reports)
    if found is not None:
        for entry in ended:
            entry["refs"] = [found[ref] for ref in entry["refs"]]
    payload = {"agent_count": count, "contributions": ended}
    links = None
    if found is not None:
        # A verified URL names a revision, so it can change while the link stays good.
        links = _digest([facts, [_kind_of_link(found[ref]) for ref in refs]])
    return Shared(payload, facts, links)


def _entry(bead_id: str, follower: FollowerRecord) -> dict[str, Any]:
    refs = [ref for ref in follower.refs if not leaks_links(ref)]
    summary = follower.summary
    return {
        "name": follower.name.removeprefix(f"{bead_id}.") or follower.name,
        "model": follower.model,
        "outcome": follower.state,
        "duration": _duration(follower),
        "tries": follower.tries,
        # A bead can be public. A link into the vault must not spread from there.
        "summary": None if summary is None or leaks_links(summary) else summary,
        "refs": refs,
        "more_refs": follower.more_refs + len(follower.refs) - len(refs),
    }


def _duration(follower: FollowerRecord) -> str | None:
    """How long the agent took, as ``sase bead show`` says it."""
    if follower.started_at is None or follower.finished_at is None:
        return None
    try:
        started = datetime.fromisoformat(follower.started_at)
        minutes = int(
            (datetime.fromisoformat(follower.finished_at) - started).total_seconds()
            // 60
        )
    except (TypeError, ValueError):
        return None
    if minutes < 1:
        return "<1m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def _resolved(
    refs: Sequence[str], resolve: Resolve, final_reports: Iterable[str]
) -> dict[str, str | dict[str, object]] | None:
    """Each reference as bob takes it: with a link, or as plain text.

    ``None`` when the host did not answer, which says nothing about any of them.
    """
    if not refs:
        return {}
    answer = resolve(refs)
    if answer is None:
        return None
    links = dict(zip(refs, links_for_answer(refs, answer), strict=True))
    lost = [ref for ref, link in links.items() if not _points_somewhere(link)]
    # The final report can also be one of theirs, when another agent returns the task.
    near = [*final_reports, *(ref for ref in refs if ref not in lost)] if lost else []
    moved = {ref: _moved_to(ref, near) for ref in lost}
    places = list(dict.fromkeys(place for found in moved.values() for place in found))
    there: dict[str, dict[str, object] | None] = {}
    if places:
        answer = resolve(places)
        if answer is None:
            return None
        there = dict(zip(places, links_for_answer(places, answer), strict=True))
    found: dict[str, str | dict[str, object]] = {}
    for ref, link in links.items():
        text = ref
        if not _points_somewhere(link):
            # The old reference leads nowhere, so the text names the new one.
            text = next(
                (place for place in moved[ref] if _points_somewhere(there[place])), ref
            )
            link = there.get(text)
        found[ref] = {"text": text, "link": link} if _points_somewhere(link) else text
    return found


def _kind_of_link(ref: str | dict[str, object]) -> list[object]:
    if isinstance(ref, str):
        return [ref]
    link = ref["link"]
    assert isinstance(link, Mapping)
    return [ref["text"], link.get("status"), link.get("target")]


def _points_somewhere(link: Mapping[str, object] | None) -> bool:
    return link is not None and bool(link.get("url"))


def _moved_to(ref: str, near: Iterable[str]) -> list[str]:
    """Where the document of ``ref`` can be now: next to one of the reports ``near``."""
    lost = _DOCUMENT.fullmatch(ref)
    if lost is None:
        return []
    _, tagged, tag = lost["name"].rpartition("__")
    places: dict[str, None] = {}
    for report in near:
        found = _DOCUMENT.fullmatch(report.strip())
        if found is None or found["kind"] != lost["kind"]:
            continue
        folder = f"{found['kind']}:{found['folder']}"
        places[f"{folder}/{lost['name']}"] = None
        if tagged and found["name"].endswith(".md"):
            topic = found["name"].removesuffix(".md").partition("__")[0]
            places[f"{folder}/{topic}__{tag}"] = None
    places.pop(ref, None)
    return list(places)


def _digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]


__all__ = ["CONTRIBUTIONS_INVALID", "Resolve", "Shared", "share"]
