"""Choose a Bob note and check that Bob will capture exactly the intended task."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from bob_sase.bead_task import BeadTaskRefused
from bob_sase.bob_client import BobClient
from bob_sase.errors import BobContractError
from bob_sase.models import ParentChainEntry
from bob_sase.sase_client import SaseProject


@dataclass(frozen=True)
class CaptureTarget:
    route: str
    note: ParentChainEntry
    parent: str | None

    @classmethod
    def from_json(cls, row: Mapping[str, Any]) -> CaptureTarget:
        route = row.get("route")
        path = row.get("relative_path")
        parent = row.get("parent")
        if (
            not isinstance(route, str)
            or not route
            or not isinstance(path, str)
            or not path
            or (parent is not None and not isinstance(parent, str))
        ):
            raise BobContractError("invalid note in bob capture-targets")
        note = ParentChainEntry.from_json(
            {**row, "stem": row.get("name"), "path": path}, "capture target"
        )
        return cls(route, note, parent)

    def matches(self, project: SaseProject, note: str | None) -> bool:
        names = (self.note.stem, self.route, *self.note.project_name_aliases)
        if note is not None:
            wanted = note.removeprefix("@").casefold()
            return any(
                name.casefold() == wanted for name in (*names, self.note.path) if name
            )
        return any(
            project.answers_to(name)
            for name in (*names, self.note.sase_project)
            if name
        )


def choose_note(
    rows: Sequence[Mapping[str, Any]], project: SaseProject, note: str | None
) -> tuple[CaptureTarget, tuple[ParentChainEntry, ...]]:
    """Select exactly one task home and follow its parents for private_sources."""
    targets = [
        CaptureTarget.from_json(row)
        for row in rows
        if row.get("kind") in ("area", "project") and row.get("is_inbox") is False
    ]
    matches = [target for target in targets if target.matches(project, note)]
    if len(matches) != 1:
        subject = project.name if note is None else note
        choices = ", ".join(sorted(item.route for item in matches or targets))
        reason = "several notes match" if matches else "no note matches"
        raise BeadTaskRefused(
            "note_required",
            f"{reason} {subject} · available notes: {choices or 'none'}",
            hint="choose a task home with --note NOTE",
        )
    (target,) = matches
    by_route = {item.route.casefold(): item for item in targets}
    chain = [target.note]
    parent = target.parent
    seen = {target.route.casefold()}
    while parent and parent.casefold() not in seen:
        seen.add(parent.casefold())
        ancestor = by_route.get(parent.casefold())
        if ancestor is None:
            chain.append(ParentChainEntry(parent, None, (), None))
            break
        chain.append(ancestor.note)
        parent = ancestor.parent
    return target, tuple(chain)


def _syntax(title: str, parsed: Mapping[str, Any]) -> str:
    """Show the offending part using Bob's half-open UTF-8 byte offsets."""
    for field in ("diagnostics", "spans"):
        rows = parsed.get(field)
        if not isinstance(rows, list):
            raise BobContractError(f"bob capture-parse did not report {field}")
        if not rows:
            continue
        match rows[0]:
            case {"range": [int(start), int(end)]} | {
                "start": int(start),
                "end": int(end),
            }:
                raw = title.encode()
                if not 0 <= start < end <= len(raw):
                    return title
                # Adjacent spans can be parts of one marker, e.g. %o: and agent.
                suffix = re.match(rb"\S*", raw[end:])
                assert suffix is not None
                return raw[start : end + suffix.end()].decode(errors="replace")
            case _:
                return title
    # Bob leaves a literal request tag in body but arms it during capture.
    tag = re.search(r"(?<!\w)#agent(?:_plan|_research)?\b", title, re.IGNORECASE)
    if tag:
        return tag.group()
    if (
        parsed.get("mode") != "task"
        or parsed.get("body") != title
        or parsed.get("needs") != []
        or any(parsed.get(key) for key in ("route", "block_id", "section", "items"))
    ):
        return title
    return ""


def check_title(bob: BobClient, title: str) -> None:
    if not title.strip() or title.splitlines() != [title]:
        raise BeadTaskRefused("invalid_title", "pass a nonempty, single-line title")
    syntax = _syntax(title, bob.capture_parse(title))
    if syntax:
        raise BeadTaskRefused(
            "invalid_title",
            f"Bob would interpret or change {syntax!r} in the title",
            hint="pass a plain-text title after the bead ID",
        )


def capture_task(
    bob: BobClient,
    target: CaptureTarget,
    block_id: str,
    title: str,
    block: str,
    *,
    agent: bool,
    dry_run: bool,
) -> None:
    """Keep the recipe inside one child fence, including any fences it contains."""
    longest = max((len(run) for run in re.findall(r"`+", block)), default=0)
    fence = "`" * max(3, longest + 1)
    tag = " %o:agent" if agent else ""
    draft = f"{title} @{target.route}^{block_id}{tag}\n{fence}sase\n{block}\n{fence}"
    preview = bob.capture(draft, dry_run=True)
    if preview.get("agent_todo"):
        raise BeadTaskRefused(
            "agent_todo", "Bob needs confirmation for a TODO · omit --agent"
        )
    handoff = preview.get("agent_handoff")
    if (
        preview.get("ok") is not True
        or preview.get("dry_run") is not True
        or preview.get("kind") != "task"
        or preview.get("captures")
        or preview.get("route") != target.route
        or preview.get("relative_target") != target.note.path
        or preview.get("block_id") != block_id
        or preview.get("text") != title + (" #agent" if agent else "")
        or not isinstance(handoff, dict)
        or handoff.get("needs") != []
        or not isinstance(handoff.get("day_links"), list)
        or bool(handoff.get("day_links")) != agent
    ):
        raise BobContractError("bob capture did not preview exactly the requested task")
    if not dry_run:
        result = bob.capture(draft, dry_run=False)
        if (
            result.get("ok") is not True
            or result.get("dry_run") is not False
            or result.get("kind") != "task"
            or result.get("relative_target") != target.note.path
            or result.get("block_id") != block_id
        ):
            raise BobContractError("bob capture did not confirm the requested task")
