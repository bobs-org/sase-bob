"""What changed in what a Bob task asks for, and the note that tells its agent.

A bead keeps its task as the text that :mod:`bob_sase.mirror` rendered. This module
reads that text back, compares it with a newer render of the same task, and writes the
note for the agent at work. It is free of IO: it never opens a store, the ledger, or
the vault.

Only a change to what the task asks for reminds an agent: its title, requirements,
notes, checklist items, code, subtasks, and files. Dates, priority, tags, lanes, the
note the task lives in, a row that only moved, another task's new title or bead ID, and
the words that say where a linked report is do not.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from itertools import chain
from typing import Final, Literal

from bob_sase.mirror import (
    BEAD_WORDS,
    BUILT_IN_SECTIONS,
    PRIVATE_LINK,
    REPORT_WORDS,
    TaskLinkText,
    drawer_key,
    longest_backticks,
)
from bob_sase.prompt import quote

#: How every note about a changed task opens.
UPDATE_LEAD: Final = "Bob task updated"
UPDATE_CLOSING: Final = "The Bob Task section is the current version."
#: How the note opens that says the task was marked done, and the whole note.
DONE_LEAD: Final = "Bob task marked done"
DONE_NOTE: Final = (
    f"{DONE_LEAD}\n\nThe task was closed in Obsidian. Nothing was stopped, and the Bob "
    "Task section is as it was. You can wrap up sooner."
)
#: What the note says when the two texts could not be compared part by part.
REPLACED: Final = "The task text was replaced."
#: Lines of changes one note may hold, and lines one code block may take on each side.
NOTE_LINES: Final = 20
CODE_LINES: Final = 6

Kind = Literal[
    "requirement", "note", "checklist", "subtask", "code", "drawer", "continuation"
]
Sign = Literal["+", "~", "-"]

_LABELS: Final[Mapping[Kind, str]] = {
    "requirement": "Requirement",
    "note": "Note",
    "checklist": "Checklist item",
    "subtask": "Subtask",
    "code": "Code block",
    "drawer": "Section",
    "continuation": "Text",
}
#: A subtask in one of these lanes no longer needs doing. The other lanes only plan it.
_CLOSED_LANES: Final = frozenset({"done", "cancelled"})
#: Two texts at least this alike, counted in words, are one item that was reworded.
_ALIKE: Final = 0.5

_METADATA: Final = re.compile(
    r"(?:Type|Priority|Created|Scheduled|Start|Due|Tags): .*", re.DOTALL
)
_REQUIREMENT: Final = re.compile(r"(\d+(?:\.\d+)*)\. \[([^\]]*)\] (.*)", re.DOTALL)
_BIRTH: Final = re.compile(r" \+(\d{4}-\d\d-\d\d \d\d:\d\d(?::\d\d)?)(?= |$)")
_CHECKLIST: Final = re.compile(r"- \[([ x])\] (.*)", re.DOTALL)
_SUBTASK: Final = re.compile(r"- Subtask(?: \[([^\]]*)\])?: (.*)", re.DOTALL)
_STAMPED: Final = re.compile(
    r"(\d{4}-\d\d-\d\d(?: \d\d:\d\d)?)(?: · (\S+))? — (.*)", re.DOTALL
)
_KIND: Final = r"(?:image|video|audio|pdf|text|file)-\d+\."
_FILE: Final = re.compile(rf"{_KIND}[A-Za-z0-9]+?(?={_KIND}|\b)")
#: Two embeds without a space between them render as one word.
_FILES: Final = re.compile(rf"\b(?:{_FILE.pattern})+")
#: What may follow the words of a link: its report's project and reference, its bead.
_FACTS: Final = f"(?:{REPORT_WORDS})?(?:{BEAD_WORDS})?"
_LINK_FACTS: Final = re.compile(rf"(?:“([^”]*)”|.*?){_FACTS}", re.DOTALL)


# --------------------------------------------------------------------------- #
# Reading a rendered task
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TaskPart:
    """One row of a rendered task, or the heading of one of its drawers."""

    kind: Kind
    #: The words alone, without number, state, dates, or signer. Code keeps its lines.
    #: For a drawer, its title as the bead shows it.
    text: str = field(repr=False)
    depth: int = 1
    #: Index of the row this one sits under, when that row is in the same section.
    parent: int | None = None
    #: A requirement's path (``1.2``) and state, a checklist item's ``x``, or a
    #: subtask's lane.
    number: str = ""
    state: str = ""
    #: The minute a requirement or a note says it was written.
    born: str = ""
    signer: str = ""
    #: A code block's language.
    info: str = ""
    #: The heading it stands under. A drawer names itself.
    section: str = field(default="", repr=False)

    @property
    def files(self) -> tuple[str, ...]:
        """The attachments this row shows, by the names they have on the bead."""
        return () if self.kind == "code" else _files(self.text)


@dataclass(frozen=True)
class ParsedTask:
    """A Bob Task section, read back into its parts."""

    title: str = field(repr=False)
    #: The ``Task: …`` line, which names the note the task lives in.
    header: str = field(default="", repr=False)
    metadata: Mapping[str, str] = field(default_factory=dict, repr=False)
    parts: tuple[TaskPart, ...] = ()

    def of(self, kind: Kind) -> tuple[TaskPart, ...]:
        return tuple(part for part in self.parts if part.kind == kind)

    @property
    def files(self) -> tuple[str, ...]:
        """Every attachment the task shows, once each, in task order."""
        rows = (part.files for part in self.parts)
        return tuple(dict.fromkeys(chain(_files(self.title), *rows)))


def _files(text: str) -> tuple[str, ...]:
    return tuple(
        name for run in _FILES.finditer(text) for name in _FILE.findall(run[0])
    )


def parse_task(text: str) -> ParsedTask | None:
    """Read what :func:`~bob_sase.mirror.render_task_mirror` wrote for a bead.

    ``None`` means that the text has another shape, as one from a much older renderer or
    from a person does.
    """
    head, _, body = text.rstrip("\n").partition("\n\n")
    title, *above = head.split("\n")
    header = above.pop(0) if above and above[0].startswith("Task: ") else ""
    metadata = above.pop(0) if above and _METADATA.fullmatch(above[0]) else ""
    if not title.strip() or above:
        return None
    parts = _parse_sections(body.split("\n")) if body else ()
    if parts is None:
        return None
    pairs = (item.partition(": ") for item in metadata.split(" · ") if item)
    return ParsedTask(
        title, header, {name: value for name, _, value in pairs}, tuple(parts)
    )


def _parse_sections(lines: Sequence[str]) -> list[TaskPart] | None:
    """The rows under each heading, or ``None`` when a line does not fit.

    sase finds the same headings and code blocks in the text, by the same rules. They
    are in ``docs/bob-contracts.md``.
    """
    parts: list[TaskPart] = []
    blocks = _code_blocks(lines)
    #: Rows that may own the next one, as ``(depth, index)``, outermost first.
    owners: list[tuple[int, int]] = []
    #: The built-in headings that may still come. None does after a drawer.
    expected = list(BUILT_IN_SECTIONS)
    taken = {drawer_key(heading) for heading in BUILT_IN_SECTIONS}
    section = ""
    after_blank = True
    at = 0
    while at < len(lines):
        line = lines[at]
        if after_blank:
            # Only a code block holds blank lines, so a heading follows any other one.
            if not _is_heading(lines, at):
                return None
            heading = line[:-1]
            section = _words(heading)
            owners.clear()
            if heading in expected:
                del expected[: expected.index(heading) + 1]
            elif drawer_key(heading) in taken:
                return None
            else:
                expected.clear()
                taken.add(drawer_key(heading))
                parts.append(TaskPart("drawer", section, section=section))
            after_blank = False
            at += 1
            continue
        if not line:
            after_blank = True
            at += 1
            continue
        body = line.lstrip(" ")
        indent = line[: len(line) - len(body)]
        depth = len(indent) // 2 + 1
        while owners and owners[-1][0] >= depth:
            owners.pop()
        parent = owners[-1][1] if owners else None
        if at in blocks:
            ticks, end = blocks[at]
            code = [item.removeprefix(indent) for item in lines[at + 1 : end]]
            part = TaskPart("code", "\n".join(code), depth, parent, info=body[ticks:])
            at = end
        else:
            part = _parse_row(body, depth, parent)
            if part.kind not in ("continuation", "subtask"):
                owners.append((depth, len(parts)))
        parts.append(replace(part, section=section))
        at += 1
    return parts


def _is_heading(lines: Sequence[str], at: int) -> bool:
    """True for a heading, if this line is outside a code block."""
    line = lines[at]
    after_blank = at == 0 or not lines[at - 1]
    return after_blank and line[1:].endswith(":") and not line[0].isspace()


def _code_blocks(lines: Sequence[str]) -> dict[int, tuple[int, int]]:
    """Each line that opens a code block: its fence's backticks, and its last line.

    Prose can start with backticks, and so can a language, so some lines can be read in
    several ways. The reading that leaves the fewest fences without a partner is the one
    the renderer wrote. Of two such readings, the one with the longer fence is, unless
    the line starts with what may be a code span. That line is prose then.
    """
    blocks: dict[int, tuple[int, int]] = {}
    runs = [longest_backticks(line) for line in lines]
    #: For each line outside a block, how many fences from there on have no partner.
    alone = [0] * (len(lines) + 1)
    for at in range(len(lines) - 1, -1, -1):
        alone[at] = alone[at + 1]
        if runs[at] < 3 or _is_heading(lines, at):
            continue
        body = lines[at].lstrip(" ")
        indent = lines[at][: len(lines[at]) - len(body)]
        info = body.lstrip("`")
        opening = len(body) - len(info)
        if opening < 3:
            continue
        # With other backticks behind it, the line can be prose as it stands.
        alone[at] += "`" not in info
        # A run of the same length further on may end a code span. The language can hold
        # one too, so the line opens a block only when prose leaves more fences alone.
        span = any(len(run) == opening for run in re.findall("`+", info))
        ends = list(_fence_ends(lines, runs, at, indent, opening))
        if not ends:
            continue
        ticks, end = min(ends, key=lambda fit: (alone[fit[1] + 1], -fit[0]))
        if alone[end + 1] + span <= alone[at]:
            alone[at] = alone[end + 1]
            blocks[at] = ticks, end
    return blocks


def _fence_ends(
    lines: Sequence[str], runs: Sequence[int], at: int, indent: str, opening: int
) -> Iterator[tuple[int, int]]:
    """Every line that could close a block opened at ``at``, shortest fence first.

    It holds only backticks after the indent of the first line: at least three, and more
    than any line between the two has in a row. The first line starts with as many, and
    any more there belong to the language.
    """
    longest = 2
    for end in range(at + 1, len(lines)):
        if longest >= opening:
            return
        ticks = runs[end]
        if longest < ticks <= opening and lines[end] == indent + "`" * ticks:
            yield ticks, end
        longest = max(longest, ticks)


def _parse_row(body: str, depth: int, parent: int | None) -> TaskPart:
    if found := _REQUIREMENT.fullmatch(body):
        text, born = _birth(found[3])
        state = "pending" if found[2] == " " else found[2]
        return TaskPart(
            "requirement",
            _words(text),
            depth,
            parent,
            number=found[1],
            state=state,
            born=born,
        )
    if found := _CHECKLIST.fullmatch(body):
        return TaskPart(
            "checklist", _words(found[2]), depth, parent, state=found[1].strip()
        )
    if found := _SUBTASK.fullmatch(body):
        return TaskPart(
            "subtask", _words(found[2]), depth, parent, state=found[1] or ""
        )
    if body.startswith("- "):
        stamp = signer = ""
        text = body[2:]
        if found := _STAMPED.fullmatch(text):
            stamp, signer, text = found[1], found[2] or "", found[3]
        return TaskPart("note", _words(text), depth, parent, born=stamp, signer=signer)
    return TaskPart("continuation", _words(body), depth, parent)


def _birth(text: str) -> tuple[str, str]:
    """A requirement's words and birth minute, which stands before any added text."""
    found = list(_BIRTH.finditer(text))
    if not found:
        return text, ""
    mark = found[-1] if found[-1].end() == len(text) else found[0]
    return text[: mark.start()] + text[mark.end() :], mark[1]


def _words(text: str) -> str:
    return " ".join(text.split())


# --------------------------------------------------------------------------- #
# Comparing two versions
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class AskChange:
    """One thing that was added, reworded, or removed."""

    sign: Sign
    label: str = field(repr=False)
    was: tuple[str, ...] = field(default=(), repr=False)
    now: tuple[str, ...] = field(default=(), repr=False)

    def lines(self) -> list[str]:
        if self.sign == "~":
            return [
                f"~ {self.label}",
                *_hanging("    was: ", self.was),
                *_hanging("    now: ", self.now),
            ]
        shown = self.now if self.sign == "+" else self.was
        if len(shown) == 1:
            return [f"{self.sign} {self.label}: {shown[0]}"]
        return [f"{self.sign} {self.label}:", *_hanging("    ", shown)]


@dataclass(frozen=True)
class AskChanges:
    """How a task's current text differs from the one on its bead."""

    #: What the agent should hear about: additions, rewordings, then removals.
    changes: tuple[AskChange, ...] = ()
    #: Changes made only by the bead's own agents, which already know them.
    own: int = 0
    #: The texts differ, and one of them could not be read part by part.
    replaced: bool = False

    @property
    def remind(self) -> bool:
        """The agent at work has to read the new text."""
        return self.replaced or bool(self.changes)

    @property
    def update(self) -> bool:
        """The bead should get the new text now, with or without a reminder.

        When this is false the texts can still differ, for example in a due date. Such a
        difference waits for the next real change.
        """
        return self.remind or self.own > 0


def compare_asks(
    old: str,
    new: str,
    *,
    task_links: Iterable[TaskLinkText] = (),
    own_agents: Collection[str] = (),
) -> AskChanges:
    """Compare the task on a bead with the same task as it renders now.

    ``task_links`` are those of the new render
    (:attr:`~bob_sase.mirror.MirrorRender.task_links`). A link shows another task's
    title and bead, or where a report is, so its words can change when nobody touched
    this task.

    ``own_agents`` names the agents that work on this bead. Bob signs a note with the
    machine's name in front (``athena.dev-7.2.final``), and either form matches.
    """
    if old == new:
        return AskChanges()
    before, after = parse_task(old), parse_task(new)
    if before is None or after is None:
        return AskChanges(replaced=_words(old) != _words(new))
    same = _SameWords(task_links)
    changes: list[AskChange] = []
    if not same(_words(before.title), _words(after.title)):
        changes.append(AskChange("~", "Title", (before.title,), (after.title,)))
    pairs = _pair_all(before.parts, after.parts, same, own_agents)
    kept_old = {o for o, _ in pairs}
    kept_new = {n for _, n in pairs}

    own = 0
    for index, part in enumerate(after.parts):
        if index not in kept_new:
            if _is_own(after.parts, index, kept_new, own_agents):
                own += 1
            else:
                changes.append(AskChange("+", _label(part), now=_shown(part)))
    for o, n in sorted(pairs, key=lambda pair: pair[1]):
        was, now = before.parts[o], after.parts[n]
        if same(was.text, now.text) and _open_state(was) == _open_state(now):
            continue
        if _signed(now, own_agents):
            own += 1
        else:
            changes.append(_reworded(was, now))
    for index, part in enumerate(before.parts):
        if index not in kept_old:
            if _is_own(before.parts, index, kept_old, own_agents):
                own += 1
            else:
                changes.append(AskChange("-", _label(part), was=_shown(part)))
    changes.sort(key=lambda change: "+~-".index(change.sign))
    return AskChanges(tuple(changes), own)


class _SameWords:
    """Whether two rows say the same, whatever the tasks they link to are called now.

    The words that say where a report is count as little as a title does.
    """

    def __init__(self, links: Iterable[TaskLinkText]) -> None:
        #: What a link shows now, to every link that shows it.
        self._links: dict[str, list[TaskLinkText]] = {}
        for link in links:
            if shown := _words(link.shown):
                self._links.setdefault(shown, []).append(link)
        longest_first = sorted(self._links, key=len, reverse=True)
        self._shown = (
            re.compile("|".join(map(re.escape, longest_first)))
            if longest_first
            else None
        )

    def __call__(self, old: str, new: str) -> bool:
        if old == new:
            return True
        if self._shown is None:
            return False
        pattern, at = "", 0
        shown: list[str] = []
        for link in self._shown.finditer(new):
            names = {re.escape(_words(item.name)) for item in self._links[link[0]]}
            if any(item.report for item in self._links[link[0]]):
                names.add(re.escape(PRIVATE_LINK))
            either = "|".join(sorted(names, key=len, reverse=True))
            pattern += re.escape(new[at : link.start()])
            pattern += f"(?:“([^”]*)”|{either}){_FACTS}"
            shown.append(link[0])
            at = link.end()
        found = re.fullmatch(pattern + re.escape(new[at:]), old)
        if found is None:
            return False
        facts = [found.groups()[n * 4 : n * 4 + 4] for n in range(len(shown))]
        return all(
            any(_one_target(was, now, link) for link in self._links[now])
            for was, now in zip(facts, shown, strict=True)
        )


def _one_target(was: Sequence[str | None], shown: str, link: TaskLinkText) -> bool:
    """Whether a link that showed ``was`` may lead where ``link`` does now.

    ``was`` holds the title, the report's project and reference, and the bead, each only
    if the old text had it. What one of the two texts does not say proves nothing.
    """
    found = _LINK_FACTS.fullmatch(shown)
    title, project, ref, bead = found.groups() if found else (None,) * 4
    old_title, old_project, old_ref, old_bead = was
    if old_title is not None and old_ref is None and link.is_note:
        # A note never shows its title without these words, so Bryan wrote that text.
        return False
    if link.report and link.report.path:
        # Bob knows the address even when the lookup failed this time.
        ref = f"research:{link.report.path}"

    def differ(one: str | None, other: str | None) -> bool:
        return one is not None and other is not None and one != other

    # A project can get a new name, and so can a report. Both at once are two reports
    # that have the same path. A new title without any report is another task.
    moved = differ(old_title, title) and (
        differ(old_project, project) or (old_ref is not None and link.report is None)
    )
    return not (moved or differ(old_ref, ref) or differ(old_bead, bead))


def _pair_all(
    old: Sequence[TaskPart],
    new: Sequence[TaskPart],
    same: Callable[[str, str], bool],
    own_agents: Collection[str],
) -> list[tuple[int, int]]:
    """Each old row with the new row that it became, by index."""

    def pair(kind: Kind, sections: Mapping[str, str]) -> list[tuple[int, int]]:
        left = [index for index, part in enumerate(old) if part.kind == kind]
        right = [index for index, part in enumerate(new) if part.kind == kind]
        return _pair_kind(old, new, left, right, same, own_agents, sections)

    pairs = pair("drawer", {})
    # What each drawer is called now, so its rows find each other when it is renamed.
    sections = {old[o].section: new[n].section for o, n in pairs}
    for kind in _LABELS:
        if kind != "drawer":
            pairs += pair(kind, sections)
    return pairs


def _pair_kind(
    old: Sequence[TaskPart],
    new: Sequence[TaskPart],
    left: list[int],
    right: list[int],
    same: Callable[[str, str], bool],
    own_agents: Collection[str],
    sections: Mapping[str, str],
) -> list[tuple[int, int]]:
    """Pair rows of one kind, by birth minute first and by text second.

    Two different birth minutes are two different items, so only a row without one is
    ever matched by likeness, or by a requirement's number. Of several rows that match
    equally well, the one in the same section comes first. ``sections`` maps the old
    title of a drawer to the new one.
    """
    pairs: list[tuple[int, int]] = []

    def moved(was: TaskPart, now: TaskPart) -> bool:
        return sections.get(was.section, was.section) != now.section

    def take(score: Callable[[TaskPart, TaskPart], float]) -> None:
        """Pair the best matches first, and never one with a score of zero."""
        ranked = [
            (
                -value,
                old[o].number != new[n].number,
                moved(old[o], new[n]),
                abs(o - n),
                o,
                n,
            )
            for o in left
            for n in right
            if (value := score(old[o], new[n])) > 0
        ]
        for *_, o, n in sorted(ranked):
            if o in left and n in right:
                left.remove(o)
                right.remove(n)
                pairs.append((o, n))

    def says_same(was: TaskPart, now: TaskPart) -> bool:
        return same(was.text, now.text)

    def one_birth(was: TaskPart, now: TaskPart) -> bool:
        return bool(was.born) and was.born == now.born

    def one_author(was: TaskPart, now: TaskPart) -> bool:
        return _signed(was, own_agents) == _signed(now, own_agents)

    def may_be_one(was: TaskPart, now: TaskPart) -> bool:
        return one_author(was, now) and not (was.born and now.born)

    take(lambda was, now: one_birth(was, now) and says_same(was, now))
    take(
        lambda was, now: (
            0.01 + _likeness(was, now)
            if one_birth(was, now) and one_author(was, now)
            else 0
        )
    )
    take(says_same)
    take(
        lambda was, now: (
            likeness
            if may_be_one(was, now) and (likeness := _likeness(was, now)) >= _ALIKE
            else 0
        )
    )
    take(
        lambda was, now: (
            bool(was.number) and was.number == now.number and may_be_one(was, now)
        )
    )
    return pairs


def _likeness(was: TaskPart, now: TaskPart) -> float:
    def pieces(part: TaskPart) -> list[str]:
        if part.kind == "code":
            return part.text.split("\n")
        return part.text.casefold().split()

    return SequenceMatcher(None, pieces(was), pieces(now)).ratio()


def _signed(part: TaskPart, own_agents: Collection[str]) -> bool:
    """True when one of the bead's own agents signed this note."""
    names = {part.signer, part.signer.partition(".")[2]} - {""}
    return not names.isdisjoint(own_agents)


def _is_own(
    parts: Sequence[TaskPart],
    index: int,
    kept: Collection[int],
    own_agents: Collection[str],
) -> bool:
    """True when a row came, or went, with a note that one of the bead's agents signed.

    Bob signs only the first line of a note. An unsigned row beneath it is the agent's
    when both arrived together. Under a note that was already there, it is a reply.
    """
    at: int | None = index
    while at is not None and at not in kept:
        part = parts[at]
        if _signed(part, own_agents):
            return True
        if part.born or part.signer:
            return False
        at = part.parent
    return False


def _open_state(part: TaskPart) -> str:
    """The state that decides whether a row still asks for work."""
    if part.kind == "subtask":
        return "closed" if part.state in _CLOSED_LANES else ""
    return part.state


# --------------------------------------------------------------------------- #
# Telling the agent
# --------------------------------------------------------------------------- #


def update_note(changes: AskChanges, files: Iterable[str] = ()) -> str | None:
    """The bead note that tells an agent what changed, or ``None`` when nothing did.

    ``files`` names the attachments that are new on the bead. Task text stays inside a
    fence, so words in it that look like a macro or an attachment stay words.
    """
    if not changes.remind:
        return None
    if changes.replaced:
        body = REPLACED
    else:
        body = "\n".join(quote("\n".join(_capped(changes.changes))))
    blocks = [UPDATE_LEAD, body, UPDATE_CLOSING]
    names = "\n".join(f"@attachment:{name}" for name in files)
    return "\n\n".join([*blocks, names] if names else blocks)


def note_for_epic(note: str, bead_id: str) -> str:
    """The same note for the epic that ``bead_id``'s plan became.

    An epic has no Bob Task section, so the note says whose it means. Only the last
    mention of one is ours: the task's own words come before it.
    """
    section = "Bob Task section"
    before, found, after = note.rpartition(section)
    return f"{before}{section} of {bead_id}{after}" if found else note


def _capped(changes: Sequence[AskChange]) -> list[str]:
    """Whole changes up to :data:`NOTE_LINES`, then how many were left out."""
    lines: list[str] = []
    for shown, change in enumerate(changes):
        more = change.lines()
        if len(lines) + len(more) > NOTE_LINES:
            return [*lines, f"and {len(changes) - shown} more"]
        lines += more
    return lines


def _label(part: TaskPart) -> str:
    """What the note calls a row. In a drawer of the task's own, it says which."""
    label = _LABELS[part.kind]
    if part.number:
        label = f"{label} {part.number}"
    elif part.info:
        label = f"{label} ({part.info})"
    if part.kind == "drawer" or part.section in ("", *BUILT_IN_SECTIONS):
        return label
    return f"{label} in “{part.section}”"


def _shown(part: TaskPart) -> tuple[str, ...]:
    """A row that was added or removed. A state is named only when it matters."""
    if part.kind == "code":
        return _clipped(part.text.split("\n"))
    ordinary = part.kind == "subtask" or part.state in ("", "pending")
    return (part.text if ordinary else f"[{part.state}] {part.text}",)


def _reworded(was: TaskPart, now: TaskPart) -> AskChange:
    if was.kind == "code":
        return AskChange("~", _label(now), *_changed_lines(was.text, now.text))
    if _open_state(was) == _open_state(now):
        return AskChange("~", _label(now), (was.text,), (now.text,))
    return AskChange("~", _label(now), (_with_state(was),), (_with_state(now),))


def _with_state(part: TaskPart) -> str:
    state = "" if part.state == "pending" else part.state
    return f"[{state or ' '}] {part.text}"


def _changed_lines(was: str, now: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Only the lines of a code block that differ, on each side."""
    old, new = was.split("\n"), now.split("\n")
    gone: list[str] = []
    came: list[str] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, old, new).get_opcodes():
        if tag != "equal":
            gone += old[i1:i2]
            came += new[j1:j2]
    return _clipped(gone), _clipped(came)


def _clipped(lines: Sequence[str]) -> tuple[str, ...]:
    if not any(line.strip() for line in lines):
        return ("(nothing)",)
    if len(lines) <= CODE_LINES:
        return tuple(lines)
    kept = CODE_LINES - 1
    return (*lines[:kept], f"… {len(lines) - kept} more lines")


def _hanging(lead: str, lines: Sequence[str]) -> list[str]:
    """``lines`` with ``lead`` before the first and the others aligned beneath it."""
    leads = [lead, *[" " * len(lead)] * (len(lines) - 1)]
    return [(start + line).rstrip() for start, line in zip(leads, lines, strict=True)]


__all__ = [
    "CODE_LINES",
    "DONE_LEAD",
    "DONE_NOTE",
    "NOTE_LINES",
    "REPLACED",
    "UPDATE_CLOSING",
    "UPDATE_LEAD",
    "AskChange",
    "AskChanges",
    "ParsedTask",
    "TaskPart",
    "compare_asks",
    "note_for_epic",
    "parse_task",
    "update_note",
]
