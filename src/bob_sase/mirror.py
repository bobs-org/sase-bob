"""One ordered, byte-free task mirror for beads and the local #bob prompt."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import chain, count
from pathlib import PurePosixPath
from typing import Final, Literal
from urllib.parse import parse_qsl, urlsplit

from bob_sase.models import (
    AgentRequest,
    InlinePart,
    LinkTarget,
    Report,
    TaskAttachment,
    TaskMetadata,
    TaskRow,
)


class MirrorPolicy(StrEnum):
    bead = "bead"
    local_prompt = "local_prompt"


#: Raise this whenever the same task renders as different text on a bead. Beads then get
#: the new text without a note, because nobody changed the task.
RENDERER_VERSION: Final = 3

#: The sections that the renderer names itself, in the order a task shows them. All
#: other drawers of the task follow, each as a section of its own.
BUILT_IN_SECTIONS: Final = ("Requirements", "Retired requirements", "Notes")

LinkRenderer = Callable[[InlinePart, MirrorPolicy], str]
Disposition = Literal["rendered", "placeholdered", "held"]
HOLD_MESSAGES: Final = {
    "media_capability": "update bob-cli and sase-bob to read the full task snapshot",
    "attachment_capability": "update bob-cli and sase-bob to mirror task attachments",
    "attachment_not_found": "resolve the missing or ambiguous task attachment",
    "attachment_too_large": "reduce the task attachment below the export limit",
    "attachment_unsupported": "this bridge cannot mirror that attachment type",
}


@dataclass(frozen=True)
class MirrorAttachment:
    source: TaskAttachment
    label: str
    attachment_index: int | None = None
    image_index: int | None = None


@dataclass(frozen=True)
class TaskLinkText:
    """One link to another task or report: what the render shows, and its own words.

    ``shown`` can hold the other task's title and bead ID, or where its report is, so it
    can change while this task stays as it is. ``name`` is the alias Bryan wrote, else
    the note's name.
    """

    shown: str
    name: str
    #: The report behind the link, even when ``shown`` does not name it.
    report: Report | None = None
    #: The link leads to the report's whole note, not to a task.
    is_note: bool = False


@dataclass(frozen=True)
class MirrorParity:
    rows: Mapping[str, Disposition] = field(default_factory=dict)
    attachments: Mapping[int, Disposition] = field(default_factory=dict)


@dataclass(frozen=True)
class MirrorPart:
    """One section of a rendered task. Only the first, which opens it, has no heading.

    sase splits the text on a bead into the same parts, by the rules in
    ``docs/bob-contracts.md``.
    """

    heading: str | None = field(repr=False)
    text: str = field(repr=False)

    @property
    def rendered(self) -> str:
        if self.heading is None:
            return self.text
        return f"{self.heading}:\n{self.text}" if self.text else f"{self.heading}:"

    def to_json(self) -> dict[str, str]:
        """The shape that a bead's section gives the same part."""
        heading = {} if self.heading is None else {"heading": self.heading}
        return {**heading, "text": self.text}


@dataclass(frozen=True)
class MirrorRender:
    text: str = field(repr=False)
    attachments: tuple[MirrorAttachment, ...] = ()
    holds: tuple[str, ...] = ()
    parity: MirrorParity = field(default_factory=MirrorParity)
    #: ``text`` with every link as Bob displays it, when linked tasks changed it. The
    #: digest covers this one, so another task never moves it.
    plain_text: str | None = field(default=None, repr=False)
    #: The links to other tasks and to reports in ``text``, once each.
    task_links: tuple[TaskLinkText, ...] = field(default=(), repr=False)
    #: The reports that ``text`` says how to open.
    reports: tuple[Report, ...] = field(default=(), repr=False)
    #: What ``text`` is made of. The digest leaves it out, because it says nothing more.
    parts: tuple[MirrorPart, ...] = field(default=(), repr=False)


_CREDENTIAL_QUERY_KEYS: Final = frozenset(
    {"token", "key", "sig", "secret", "auth", "code"}
)
#: Bounds a title that stands outside its own task's mirror. The mirror never cuts one.
TITLE_CHARS: Final = 160
#: What can follow a link's words: where its report is, then its bead.
REPORT_WORDS: Final = r" \(report in ([^()]+) · (research:[^()\s]+)\)"
BEAD_WORDS: Final = r" \(bead:([^()\s]+)\)"
#: A title stands in double quotes, so quotes inside it become single ones.
_NESTED_QUOTES: Final = str.maketrans("“”", "‘’")  # noqa: RUF001


def is_public_https(url: str) -> bool:
    """True for an https URL a public bead may keep as an autolink."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = parsed.hostname
    if not host:
        return False
    folded = host.casefold().rstrip(".")
    if folded == "localhost" or folded.endswith((".local", ".ts.net")):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    query_keys = {
        key.casefold() for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    }
    return query_keys.isdisjoint(_CREDENTIAL_QUERY_KEYS)


def _bound_bead_id(target: LinkTarget, bound: Mapping[str, str]) -> str | None:
    if target.kind != "task" or target.locator is None:
        return None
    return bound.get(target.locator)


def _chain_stems(request: AgentRequest) -> tuple[str, ...]:
    if request.parent_chain:
        return tuple(entry.stem for entry in request.parent_chain)
    stem = PurePosixPath(request.residence).stem or request.residence
    return (stem,)


def _in_private_chain(request: AgentRequest, private: frozenset[str]) -> bool:
    """True when the task sits in or under a private source: name no note then."""
    return any(stem.casefold() in private for stem in _chain_stems(request))


def _locator_header(request: AgentRequest, private: frozenset[str]) -> str | None:
    stems = _chain_stems(request)
    if _in_private_chain(request, private):
        return None
    tail = "".join(f" ‹ {stem}" for stem in stems[1:])  # noqa: RUF001
    return f"Task: {request.locator} · in {stems[0]}{tail}"


#: What stands in for a link whose label and target must not be shown.
PRIVATE_LINK: Final = "[private link]"


def _local_link(part: InlinePart) -> str:
    """Local prompts retain raw locators and URLs, except for a link to an email.

    A mail link's label is the email's subject, so a stranger wrote it.
    """
    target = part.target
    if target and target.mail:
        return PRIVATE_LINK
    address = part.url
    if target:
        address = target.locator or target.path
    if part.display and address and address != part.display:
        return f"{part.display} ({address})"
    return part.display or address or "[link withheld]"


def is_private_target(target: LinkTarget, private_sources: frozenset[str]) -> bool:
    """True for an email, and for a note in or under a (casefolded) private source."""
    return target.mail or any(
        stem.casefold() in private_sources for stem in target.chain_stems
    )


@dataclass(frozen=True)
class SurgicalLinks:
    """Bead link policy: display, vetted https, linked tasks, withheld labels."""

    private_sources: frozenset[str] = frozenset()
    #: Task locator to the bead a link to it may name.
    bound_beads: Mapping[str, str] = field(default_factory=dict)
    #: Task locator to the title a link to it shows instead of a bare note name.
    titles: Mapping[str, str] = field(default_factory=dict)
    public_reports: frozenset[Report] | None = None
    #: Each report a link may name, to the words that say where it is.
    report_facts: Mapping[Report, str] = field(default_factory=dict)

    def __call__(self, part: InlinePart, policy: MirrorPolicy) -> str:
        if policy == MirrorPolicy.local_prompt:
            return _local_link(part)
        if part.t == "url":
            return self.render_url(part.display, part.url or "")
        if part.t == "link":
            if part.target is None:
                return part.display or "[link withheld]"
            return self.render_target(part.display, part.target)
        return part.display or ""

    def render_url(self, display: str, url: str) -> str:
        if is_public_https(url):
            return f"{display} <{url}>".strip()
        return f"{display} [link withheld]".strip()

    def _name(self, display: str, target: LinkTarget) -> str:
        """The words Bryan gave the link, else a title, else its note's name.

        Bob labels a link without an alias with its note's stem, which does not say
        which task inside that note it means, nor what a report is about.
        """
        title = None
        if target.kind == "task":
            title = self.titles.get(target.locator or "")
        elif target.report in self.report_facts:
            title = report_title(target.report)
        if title and display.strip() in {"", (target.stem or "").strip()}:
            return f"“{title.translate(_NESTED_QUOTES)}”"
        return display or target.stem or ""

    def render_target(self, display: str, target: LinkTarget) -> str:
        if is_private_target(target, self.private_sources) or (
            self.public_reports is not None
            and target.report
            and target.report.remote
            and target.report not in self.public_reports
        ):
            return PRIVATE_LINK
        if target.kind in {"missing", "ambiguous"}:
            return display or target.kind
        body = self._name(display, target)
        facts = self.report_facts.get(target.report) if target.report else None
        if facts:
            body = f"{body} ({facts})".strip()
        bead_id = _bound_bead_id(target, self.bound_beads)
        if bead_id:
            body = f"{body} (bead:{bead_id})".strip()
        return body or "[link withheld]"


def report_title(report: Report | None) -> str:
    """A report's own title as a bead may show it, or nothing if that is unsafe."""
    words = " ".join((report.title if report and report.title else "").split())
    title = unlinked(title_of(words))
    return "" if leaks_links(title) else title


def _link(part: InlinePart, policy: MirrorPolicy) -> str:
    """Default renderer: surgical on beads, raw non-mail locators on local prompts."""
    return SurgicalLinks()(part, policy)


def _metadata(meta: TaskMetadata) -> str:
    fields = (
        ("Type", meta.type),
        ("Priority", meta.priority),
        ("Created", meta.created),
        ("Scheduled", meta.scheduled),
        ("Start", meta.start),
        ("Due", meta.due),
        ("Tags", " ".join(meta.tags)),
    )
    return " · ".join(f"{name}: {value}" for name, value in fields if value)


def _attachment_hold(item: TaskAttachment, policy: MirrorPolicy) -> str | None:
    if item.status in {"missing", "ambiguous"}:
        return "attachment_not_found"
    if item.status == "too_large":
        return "attachment_too_large"
    if item.kind == "file" or item.status != "resolved":
        return "attachment_unsupported"
    if policy == MirrorPolicy.bead and item.kind not in {
        "image",
        "video",
        "audio",
        "pdf",
        "text",
    }:
        return "attachment_unsupported"
    if (
        not item.path
        or PurePosixPath(item.path).is_absolute()
        or ".." in PurePosixPath(item.path).parts
    ):
        return "media_capability"
    return None


def _format_row(row: TaskRow, text: str, policy: MirrorPolicy) -> str:
    if row.role == "req":
        mark = " " if row.state == "pending" else row.state
        birth = " +" + row.created_at.replace("T", " ") if row.created_at else ""
        return f"{row.path}. [{mark}] {text}{birth}"
    if row.role == "checklist":
        return f"- [{'x' if row.checked else ' '}] {text}"
    if row.role == "code":
        fence = backtick_fence(row.text)
        return f"{fence}{row.info}\n{row.text}\n{fence}"
    if row.role == "subtask":
        lane = f" [{row.lane}]" if row.lane else ""
        locator = (
            f" ({row.locator})"
            if row.locator and policy == MirrorPolicy.local_prompt
            else ""
        )
        return f"- Subtask{lane}: {text}{locator}"
    if row.role == "continuation":
        return text
    stamp = " · ".join(value for value in (row.stamp, row.signer) if value)
    return f"- {stamp} — {text}" if stamp else f"- {text}"


def longest_backticks(text: str) -> int:
    """The length of the longest run of backticks in ``text``."""
    return max((len(run) for run in re.findall(r"`+", text)), default=0)


def backtick_fence(text: str) -> str:
    """One more backtick than any run inside, including nested code fences."""
    return "`" * max(3, longest_backticks(text) + 1)


def drawer_key(title: str) -> str:
    """What makes two drawer titles one drawer, as in bob: neither case nor spacing."""
    return " ".join(title.split()).upper()


def free_heading(title: str, taken: Collection[str]) -> str:
    """``title``, with a suffix when another section is already called that."""
    numbered = (f"{title} (drawer {n})" for n in count(2))
    names = chain((title, f"{title} (drawer)"), numbered)
    return next(name for name in names if drawer_key(name) not in taken)


@dataclass
class _Section:
    """A section while its rows are collected."""

    heading: str
    lines: list[str] = field(default_factory=list)
    #: A drawer without rows still shows its heading.
    shown: bool = False


def _valid_structure(request: AgentRequest) -> bool:
    """Reject dangling references, conflicting ownership, and duplicate keys."""
    snap = request.snapshot
    depths: dict[str | None, int] = {None: 0}
    owners: dict[int, set[str]] = {}
    for index, item in enumerate(snap.attachments or (), 1):
        if item.n != index:
            return False
        owners[item.n] = set()
    for row in snap.rows or ():
        if row.id == "title" or row.id in depths or row.parent not in depths:
            return False
        if row.depth != depths[row.parent] + 1:
            return False
        depths[row.id] = row.depth
    for owner, parts in chain(
        [("title", snap.title_parts or ())],
        ((row.id, row.parts) for row in snap.rows or ()),
    ):
        for part in parts:
            if part.t == "embed":
                if part.attachment is None or part.attachment not in owners:
                    return False
                owners[part.attachment].add(owner)
    return all(
        owners[item.n] and owners[item.n] == set(item.owners)
        for item in snap.attachments or ()
    )


class _Renderer:
    def __init__(
        self,
        request: AgentRequest,
        policy: MirrorPolicy,
        links: LinkRenderer,
        attachment_labels: Mapping[int, str],
        private_sources: frozenset[str],
        extra_parts: Iterable[tuple[InlinePart, ...]] = (),
        report_facts: Mapping[Report, str] | None = None,
    ):
        self.policy = policy
        self.links = links
        self.private_sources = private_sources
        self.holds: list[str] = []
        self.attachments: list[MirrorAttachment] = []
        self.labels: dict[int, str] = {}
        self.attachment_states: dict[int, Disposition] = {}
        self.row_states: dict[str, Disposition] = {}
        self.report_facts = report_facts or {}
        self.task_links: dict[TaskLinkText, None] = {}
        self.reports: dict[Report, None] = {}
        snap = request.snapshot
        paths = {request.residence, *snap.images}
        paths.update(item.path for item in snap.attachments or () if item.path)
        paths.update(entry.path for entry in request.parent_chain if entry.path)
        for parts in chain(
            [snap.title_parts or ()],
            (row.parts for row in snap.rows or ()),
            extra_parts,
        ):
            paths.update(
                part.target.path for part in parts if part.target and part.target.path
            )
        for relation in snap.relations or ():
            paths.update(
                item.target.path for item in relation.targets if item.target.path
            )
        paths.update(path.rsplit("/", 1)[-1] for path in snap.images)
        self.paths = sorted(filter(None, paths), key=len, reverse=True)
        self._plan_attachments(request, attachment_labels)

    def _plan_attachments(
        self, request: AgentRequest, attachment_labels: Mapping[int, str]
    ) -> None:
        snap = request.snapshot
        image_indexes = {path: n for n, path in enumerate(snap.images, 1)}
        counts: Counter[str] = Counter()
        for item in snap.attachments or ():
            counts[item.kind] += 1
            if item.kind == "transclusion":
                self.labels[item.n] = "[embedded note withheld]"
                self.attachment_states[item.n] = "placeholdered"
                continue
            if item.kind == "remote":
                self.labels[item.n] = "[remote media withheld]"
                self.attachment_states[item.n] = "placeholdered"
                continue
            reason = _attachment_hold(item, self.policy)
            index = item.n
            if not re.fullmatch("[a-zA-Z0-9]+", item.ext):
                label = "[attachment withheld]"
                reason = reason or "media_capability"
            else:
                label = f"{item.kind}-{counts[item.kind]}.{item.ext}"
            label = attachment_labels.get(index, label)
            self.labels[item.n] = label
            if reason:
                self.holds.append(reason)
                self.attachment_states[item.n] = "held"
            else:
                self.attachments.append(
                    MirrorAttachment(
                        item,
                        label,
                        attachment_index=index,
                        image_index=(
                            image_indexes.get(item.path or "")
                            if item.kind == "image"
                            else None
                        ),
                    )
                )
                self.attachment_states[item.n] = "rendered"

    def protect(self, text: str) -> str:
        """Guard literal code, free text and metadata outside structured links."""
        if self.policy == MirrorPolicy.local_prompt:
            return text
        for pattern in _STRIPPED:
            text = pattern.sub("[link withheld]", text)
        for path in self.paths:
            text = text.replace(path, "[path withheld]")
        return text

    def inline(self, parts: tuple[InlinePart, ...]) -> tuple[str, Disposition]:
        pieces: list[str] = []
        state: Disposition = "rendered"
        stripped = False
        for part in parts:
            if part.t == "embed":
                assert part.attachment is not None
                pieces.append(self.labels[part.attachment])
                disposition = self.attachment_states[part.attachment]
                if disposition == "held" or state == "rendered":
                    state = disposition
            elif part.t == "text":
                literal = self.protect(part.text)
                if literal != part.text and state == "rendered":
                    state = "placeholdered"
                pieces.append(literal)
            else:
                link = self.links(part, self.policy)
                self._note_task_link(part, link)
                stripped |= not link
                pieces.append(link or " ")
        body = "".join(pieces).strip()
        if stripped:
            body = " ".join(body.split())
            if not body:
                return "[link withheld]", "placeholdered"
        return body, state

    def _note_task_link(self, part: InlinePart, shown: str) -> None:
        target = part.target
        if (
            not shown
            or target is None
            or is_private_target(target, self.private_sources)
        ):
            return
        report = target.report
        # A report can be withheld only because nobody could tell who may read it.
        if target.kind == "task":
            follow = shown != PRIVATE_LINK or report is not None
        else:
            follow = target.kind == "note" and report is not None
        if not follow:
            return
        name = part.display.strip() or target.stem or ""
        link = TaskLinkText(shown, name, report, is_note=target.kind == "note")
        self.task_links[link] = None
        facts = self.report_facts.get(report) if report else None
        if report and facts and f"({facts})" in shown:
            self.reports[report] = None

    def render(self, request: AgentRequest) -> MirrorRender:
        snap = request.snapshot
        assert snap.title_parts is not None and snap.metadata is not None
        title, _ = self.inline(snap.title_parts)
        if not title:
            self.holds.append("media_capability")
        lines = [title]
        if self.policy == MirrorPolicy.bead:
            header = _locator_header(request, self.private_sources)
            if header:
                lines.append(header)
        metadata = _metadata(snap.metadata)
        if metadata:
            lines.append(self.protect(metadata))
        parts = (
            MirrorPart(None, "\n".join(lines)),
            *(
                MirrorPart(section.heading, "\n".join(section.lines))
                for section in self._sections(snap.rows or ())
                if section.shown
            ),
        )
        return MirrorRender(
            text="\n\n".join(part.rendered for part in parts),
            attachments=tuple(self.attachments),
            holds=tuple(dict.fromkeys(self.holds)),
            parity=MirrorParity(self.row_states, self.attachment_states),
            task_links=tuple(self.task_links),
            reports=tuple(self.reports),
            parts=parts,
        )

    def _sections(self, rows: Iterable[TaskRow]) -> list[_Section]:
        """Every row under its heading, in the order the task shows the sections."""
        sections = [_Section(heading) for heading in BUILT_IN_SECTIONS]
        active, retired, notes = sections
        #: Each drawer by its key, which never leaves this method. The Notes drawer is
        #: where the loose notes go too.
        drawers = {drawer_key(notes.heading): notes}
        taken = {drawer_key(heading) for heading in BUILT_IN_SECTIONS}
        # Bob already reports pre-order. Descendants inherit the owner's section, even
        # when a retired branch sits inside a pending one. With it goes how many levels
        # they move left: a drawer's heading stands outside its rows.
        places: dict[str | None, tuple[_Section, int]] = {None: (notes, 0)}
        previous: TaskRow | None = None
        for row in rows:
            section, shift = places[row.parent]
            if row.role == "req":
                section, shift = active if row.state == "pending" else retired, 0
            # Bob reports a drawer only right under the task.
            is_drawer = row.role == "drawer" and row.parent is None
            text, state = self.inline(row.parts)
            if row.role == "drawer" and not row.parts:
                text = row.name or ""
            elif row.role == "subtask" and not row.parts:
                text = row.title or ""
            if row.role != "code" and not text:
                self.holds.append("media_capability")
                state = "held"
                text = "[empty row withheld]"
            body = text if is_drawer else _format_row(row, text, self.policy)
            # Structured parts are already protected. Never filter generated
            # labels (a file may itself be named image-1.png) or hook output.
            safe = body if row.parts else self.protect(body)
            if safe != body and state == "rendered":
                state = "placeholdered"
            if is_drawer:
                key, shift = drawer_key(row.name or text), 1
                if key not in drawers:
                    drawers[key] = _Section(free_heading(safe, taken))
                    taken.add(drawer_key(drawers[key].heading))
                    sections.append(drawers[key])
                section = drawers[key]
            elif (
                row.role == "continuation"
                and previous is not None
                # Prose cannot go on with a heading, nor with a closed fence.
                and previous.role not in ("code", "drawer")
                and (
                    previous.id == row.parent
                    or (
                        previous.role == "continuation"
                        and previous.parent == row.parent
                    )
                )
            ):
                section.lines[-1] += " " + safe
            else:
                indent = "  " * (row.depth - 1 - shift)
                section.lines.extend(indent + line for line in safe.split("\n"))
            section.shown = True
            places[row.id] = (section, shift)
            self.row_states[row.id] = state
            previous = row
        return sections


def render_task_mirror(
    request: AgentRequest,
    policy: MirrorPolicy,
    *,
    links: LinkRenderer | None = None,
    image_labels: Mapping[int, str] | None = None,
    attachment_labels: Mapping[int, str] | None = None,
    private_sources: Iterable[str] = (),
    bound_beads: Mapping[str, str] | None = None,
    linked_titles: Mapping[str, str] | None = None,
    public_reports: frozenset[Report] | None = None,
    report_facts: Mapping[Report, str] | None = None,
) -> MirrorRender:
    """Render without IO. Holds veto the entire bead before attachment export.

    ``bound_beads`` and ``linked_titles`` map a linked task's locator to the bead and
    the title a link to it shows. ``report_facts`` maps a confirmed report to the words
    that say where it is. Another task's title can never put a raw link in this one's
    text: when it would, every link keeps what Bob displays.
    """
    if policy not in (MirrorPolicy.bead, MirrorPolicy.local_prompt):
        raise ValueError("unknown task mirror policy")
    if not request.mirror_capable or not _valid_structure(request):
        return MirrorRender(
            text="",
            holds=("media_capability",),
            parity=MirrorParity(
                {row.id: "held" for row in request.snapshot.rows or ()},
                {item.n: "held" for item in request.snapshot.attachments or ()},
            ),
        )
    labels = attachment_labels if attachment_labels is not None else image_labels
    private = frozenset(stem.casefold() for stem in private_sources)

    def rendered(surgical: SurgicalLinks) -> MirrorRender:
        hook = links if links is not None else surgical
        return _Renderer(
            request,
            policy,
            hook,
            labels or {},
            private,
            report_facts=surgical.report_facts,
        ).render(request)

    plain = rendered(SurgicalLinks(private, public_reports=public_reports))
    if not bound_beads and not linked_titles and not report_facts:
        return plain
    named = rendered(
        SurgicalLinks(
            private,
            dict(bound_beads or {}),
            dict(linked_titles or {}),
            public_reports,
            dict(report_facts or {}),
        )
    )
    if leaks_links(named.text) and not leaks_links(plain.text):
        return plain
    return replace(named, plain_text=plain.text)


def short_title(
    request: AgentRequest, render: MirrorRender, block_id: str | None
) -> str:
    """A task's title as rendered, cut to :data:`TITLE_CHARS`.

    When only an email names the task, its block ID does instead.
    """
    if request.flags.gmail and not any(
        _adds_words(part) for part in request.snapshot.title_parts or ()
    ):
        return email_title(block_id)
    return title_of(render.text)


def email_title(block_id: str | None) -> str:
    """What names a task that has no words but its email."""
    return f"Email task · {block_id}" if block_id else "Email task"


def title_of(text: str) -> str:
    """The title in a rendered task, cut to :data:`TITLE_CHARS`.

    It leaves out where a report is: the task's text says it, and here it could be cut.
    """
    title = re.sub(REPORT_WORDS, "", text.split("\n", 1)[0])
    if len(title) <= TITLE_CHARS:
        return title
    return title[: TITLE_CHARS - 1].rstrip() + "…"


def _adds_words(part: InlinePart) -> bool:
    """True when this part of a title says something besides its mail links."""
    if part.t == "link":
        return part.target is None or not part.target.mail
    return part.t == "url" or any(char.isalnum() for char in part.text)


def instruction_sources(request: AgentRequest) -> tuple[str, ...]:
    """The notes whose standing instructions a task inherits, broadest first."""
    return tuple(
        entry.stem
        for entry in reversed(request.parent_chain)
        if entry.instructions is not None and entry.instructions.items
    )


def unreadable_instructions(
    request: AgentRequest, *, private_sources: Iterable[str] = ()
) -> tuple[tuple[str, str], ...]:
    """Each note whose instructions bob cannot read, nearest first, and why.

    The reason never quotes the note. When a private source is in the chain, the note
    is not named either, as in the instructions' own headings.
    """
    private = frozenset(stem.casefold() for stem in private_sources)
    hidden = _in_private_chain(request, private)
    return tuple(
        (
            "a note above this task" if hidden else entry.stem,
            entry.instructions.problems[0].message,
        )
        for entry in request.parent_chain
        if entry.instructions is not None and entry.instructions.problems
    )


def render_instructions(
    request: AgentRequest,
    policy: MirrorPolicy,
    *,
    private_sources: Iterable[str] = (),
    bound_beads: Mapping[str, str] | None = None,
    public_reports: frozenset[Report] | None = None,
) -> str | None:
    """The standing instructions a task inherits, or ``None`` without any.

    Broadest note first, so the nearest one comes last and wins a conflict. Links
    and text get the same protection as the task's own lines. This stays out of
    :class:`MirrorRender`, because editing a parent note must not change the mirror
    digest of every task beneath it. A note bob cannot read adds nothing here:
    dispatch has already refused it (:func:`bob_sase.scan.task_refusals`), and every
    other caller reports it (:func:`unreadable_instructions`).
    """
    notes = [
        (entry.stem, entry.instructions.items)
        for entry in reversed(request.parent_chain)
        if entry.instructions is not None and entry.instructions.items
    ]
    if not notes:
        return None
    private = frozenset(stem.casefold() for stem in private_sources)
    surgical = SurgicalLinks(
        private, dict(bound_beads or {}), public_reports=public_reports
    )
    renderer = _Renderer(
        request,
        policy,
        surgical,
        {},
        private,
        extra_parts=[item for _, items in notes for item in items],
    )

    def line(item: tuple[InlinePart, ...]) -> str:
        text = renderer.inline(item)[0]
        return unlinked(text) if policy == MirrorPolicy.bead else text

    blocks = [
        (stem, "\n".join(f"- {line(item)}" for item in items)) for stem, items in notes
    ]
    if _in_private_chain(request, private):
        return "\n".join(body for _, body in blocks)
    return "\n\n".join(f"From {stem}:\n{body}" for stem, body in blocks)


#: Link and image syntax, stripped whole (target, alias, label, and URL), so
#: no note name, image path, or mail link crosses into the bead.
_STRIPPED: Final = tuple(
    re.compile(pattern)
    for pattern in (
        r"<[A-Za-z][A-Za-z0-9+.-]*:[^>\s]*>",  # <https://…> autolinks
        r"!?\[\[[^\]]*\]\]",  # wikilinks and embeds
        r"!?\[[^\]]*\]\([^)]*\)",  # Markdown links and images
        r"\b[A-Za-z][A-Za-z0-9+.-]*://\S+",  # bare URLs
        r"\bmailto:\S+",
    )
)


def clean_line(text: str) -> str:
    """One line of task text with every link and image removed."""
    for pattern in _STRIPPED:
        text = pattern.sub(" ", text)
    return " ".join(text.split())


def canonical_mirror_payload(
    render: MirrorRender,
    content_digests: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Canonical JSON payload behind a mirror digest (no paths, no bytes).

    It holds the task's own words only: links read as Bob displays them, so a linked
    task that is renamed, or gets a bead, never changes this one's digest. Neither does
    a report that gains an address.
    """
    known = dict(content_digests or {})
    attachments: list[dict[str, object]] = []
    for item in render.attachments:
        entry: dict[str, object] = {
            "label": item.label,
            "kind": item.source.kind,
            "ext": item.source.ext,
            "n": item.source.n,
        }
        sha = known.get(item.label)
        if sha:
            entry["sha256"] = sha
        attachments.append(entry)
    return {
        "text": render.text if render.plain_text is None else render.plain_text,
        "attachments": attachments,
        "holds": list(render.holds),
    }


def mirror_digest(
    render: MirrorRender,
    content_digests: Mapping[str, str] | None = None,
) -> str:
    """Hex sha256 over the canonical JSON of the ordered render.

    ``content_digests`` maps attachment label to its verified content sha256
    (the draft manifest, when bytes were exported). A preview without exports
    omits them; the ledger stores the content-bound digest at draft and redo
    time so a later re-render on changed bytes mismatches instead of
    silently drifting.
    """
    canonical = json.dumps(
        canonical_mirror_payload(render, content_digests),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_MARKDOWN_LINK: Final = re.compile(r"!?\[[^\]]*\]\(([^)]*)\)")
_FORBIDDEN_SCHEME: Final = re.compile(r"(?i)\b(?:mailto:|(?:file|obsidian|http)://)")


def unlinked(text: str) -> str:
    """Reword link syntax that links nothing, as in "never use http:// or [[".

    Real links are withheld before this. :func:`leaks_links` cannot tell the two
    apart, and one trip stops all intake, so words about links must not reach a bead as
    written when they come from a broad note or from another task's title.
    """
    text = _FORBIDDEN_SCHEME.sub(lambda match: match[0].rstrip(":/"), text)
    return re.sub(r"\[(?=\[)", "[ ", text)


def leaks_links(text: str) -> bool:
    """True when bead or gate text still contains raw vault or forbidden-scheme links.

    Surgical renders may keep display text, ``bead:<id>`` rewrites, vetted
    ``https://`` autolinks, and the locator header. Harvest trips on wikilinks,
    markdown whose target is not ``https:`` or ``bead:``, and ``mailto:`` /
    ``file://`` / ``obsidian://`` / ``http://``.
    """
    if not text:
        return False
    if "[[" in text or _FORBIDDEN_SCHEME.search(text):
        return True
    for match in _MARKDOWN_LINK.finditer(text):
        dest = match.group(1).strip().strip("<>").split()[0] if match.group(1) else ""
        folded = dest.casefold()
        if folded.startswith(("https:", "bead:")):
            continue
        return True
    return False
