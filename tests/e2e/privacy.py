"""Privacy-sentinel scanner for fake and real dispatch e2e surfaces.

Private vault markers must never appear on a SASE output. The cleaned task
snapshot marker may appear only on snapshot surfaces (bead title, the quoted
snapshot section of a description or worker read). Redo feedback may appear
only in N+1's ``Requested changes`` section and in Bob's own change-request
payloads (vault inputs). A leak in any other field of the same payload fails.

The mixed-project privacy proof also uses ``scan_strict_blobs``. It scans
public stores and shared output with no implicit title, description, or note
allowances; any private destination must be named by an exact field path.

``BobRequestExpectation`` also accepts an optional expected ``sase_block`` text
fragment on matched v2 ``agents requests`` records (``sase_block.text``). A
matched fragment is allowed only on that record's exact
``sase_block.text`` leaf; every other surface still fails on any private
marker, so ``sase`` block envelopes never smuggle vault text elsewhere.

Failure messages name only the surface and marker ID.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

SNAPSHOT_MARKER: Final = "ZX9Q_SNAPSHOT_ALLOWED"
FEEDBACK_MARKER: Final = "ZX9Q_REDO_FEEDBACK_PRIV"
PRIVACY_FEEDBACK: Final = (
    f"{FEEDBACK_MARKER}: tighten the watering schedule for the ferns"
)
PRIVATE_TITLE_MARKERS: Final = {
    "direct": "ZX9Q_PRIVATE_TITLE_DIRECT",
    "plan": "ZX9Q_PRIVATE_TITLE_PLAN",
    "research": "ZX9Q_PRIVATE_TITLE_RESEARCH",
}
PRIVATE_REQUIREMENT_MARKERS: Final = {
    "direct": "ZX9Q_PRIVATE_OPEN_REQ_DIRECT",
    "plan": "ZX9Q_PRIVATE_OPEN_REQ_PLAN",
    "research": "ZX9Q_PRIVATE_OPEN_REQ_RESEARCH",
}
PRIVATE_NOTE_MARKERS: Final = {
    "direct": "ZX9Q_PRIVATE_NOTE_DIRECT",
    "plan": "ZX9Q_PRIVATE_NOTE_PLAN",
    "research": "ZX9Q_PRIVATE_NOTE_RESEARCH",
}
PRIVATE_IMAGE_MARKERS: Final = {
    "direct": "zx9q-private-direct.png",
    "plan": "zx9q-private-plan.png",
    "research": "zx9q-private-research.png",
}
PRIVATE_PLAN_MARKER: Final = "ZX9Q_PRIVATE_PLAN_CONTENT"
PRIVATE_REPORT_MARKER: Final = "ZX9Q_PRIVATE_CANONICAL_REPORT"
PRIVATE_SOURCE_MARKER: Final = "ZX9Q_PRIVATE_SOURCE_REFUSAL"
#: Lives only inside a refused task-owned ``sase`` recipe, never its title.
PRIVATE_BLOCK_MARKER: Final = "ZX9Q_PRIVATE_SASE_BLOCK_RECIPE"
PUBLIC_CONTROL_MARKER: Final = "ZX9Q_PUBLIC_CONTROL"
REQUESTED_CHANGES: Final = "Requested changes"
# Exact feedback field and its Bob readback: change_request.feedback only.
_FEEDBACK_FIELD_SURFACE = re.compile(
    r"^bob\[\d+\]\.(payload\.)?change_request\.feedback$"
)
_SNAPSHOT_V2_INPUT = re.compile(
    r"snapshot\.(?:title_parts\[\d+\]\.text"
    r"|rows\[\d+\]\.parts\[\d+\]\.(?:text|display)"
    r"|attachments\[\d+\]\.path"
    r"|relations\[\d+\]\.targets\[\d+\]\.(?:display|path))"
)
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
# Bob persists the change request in the agent vault note; the `- **feedback:**`
# line is the source feedback field. Feedback anywhere else in a note is a leak.
_NOTE_FEEDBACK_LINE = re.compile(r"^-\s+\*\*feedback:\*\*\s")


def _is_description_surface(surface: str) -> bool:
    return (
        re.fullmatch(r"bead\.[^.]+\.description|worker_read(?:\[\d+\])?", surface)
        is not None
    )


@dataclass(frozen=True)
class MarkerHit:
    """One forbidden marker on one named surface."""

    surface: str
    marker: str

    def __str__(self) -> str:
        return f"{self.surface}: {self.marker}"


@dataclass(frozen=True)
class BobRequestExpectation:
    """Private source fields expected on one Bob request identity."""

    label: str
    mode: str
    title: str | None = None
    requirement: str | None = None
    note: str | None = None
    image: str | None = None
    sase_block: str | None = None


def bob_request_kind(argv: object) -> str | None:
    """Return the request envelope kind for exact ``agents requests`` argv."""
    if not isinstance(argv, Sequence) or isinstance(argv, (str, bytes)):
        return None
    if len(argv) < 3 or tuple(argv[1:3]) != ("agents", "requests"):
        return None
    if not all(isinstance(part, str) for part in argv):
        return None
    options = argv[3:]
    has_task = "--task" in options
    has_note = "--note" in options
    if has_task and has_note:
        return None
    return "targeted" if has_task or has_note else "bulk"


def collect_bob_request_blobs(
    calls: Sequence[Mapping[str, object]],
    *,
    expected_requests: Mapping[tuple[str, str], BobRequestExpectation],
    validate_response: Callable[[str, Mapping[str, object]], bool] | None = None,
) -> tuple[list[tuple[str, object]], dict[str, tuple[str, ...]], dict[str, object]]:
    """Collect every Bob call and allow only expected request snapshot leaves.

    The whole parsed response, argv, and stderr remain scan inputs. A request
    allowance requires a successful exact ``agents requests`` command, a valid
    envelope, optional caller schema validation, and a match on residence plus
    intent digest. A present mode must match the expected mode; a consumed tag
    (null mode) still matches that identity. After Bob consumes the tag and
    anchors the line, the intent digest changes, so a unique expected title
    marker on the same residence still matches. Expected private markers are
    allowed on every snapshot leaf of a matched record, including image embeds
    that Bob also lists as notes. Locators are intentionally excluded because
    Bob changes them when it anchors a task.
    """
    blobs: list[tuple[str, object]] = []
    allowed: dict[str, tuple[str, ...]] = {}
    seen_fields: set[str] = set()
    seen_fields_by_kind: dict[str, set[str]] = {
        "bulk": set(),
        "targeted": set(),
    }
    counts = {
        "response_calls": 0,
        "stderr_calls": 0,
        "bulk_calls": 0,
        "bulk_records": 0,
        "targeted_calls": 0,
        "targeted_records": 0,
    }

    def response_for(call: Mapping[str, object]) -> object:
        payload = call.get("payload")
        if payload is not None:
            return payload
        stdout = call.get("stdout")
        raw = stdout if isinstance(stdout, str) else str(stdout or "")
        parsed = parse_json(raw)
        return parsed if parsed is not None else raw

    def envelope_records(
        kind: str, response: object
    ) -> list[tuple[str, Mapping[str, object]]] | None:
        if not isinstance(response, Mapping):
            return None
        if type(response.get("schema_version")) is not int:
            return None
        warnings = response.get("warnings", [])
        if not isinstance(warnings, list) or not all(
            isinstance(warning, str) for warning in warnings
        ):
            return None
        if kind == "bulk":
            raw_records = response.get("requests")
            if "request" in response or not isinstance(raw_records, list):
                return None
            if not all(isinstance(record, Mapping) for record in raw_records):
                return None
            return [
                (f"requests[{index}]", record)
                for index, record in enumerate(raw_records)
            ]
        raw_record = response.get("request")
        if "requests" in response or not isinstance(raw_record, Mapping):
            return None
        return [("request", raw_record)]

    def snapshot_leaves(
        prefix: str, record: Mapping[str, object], expectation: BobRequestExpectation
    ) -> list[tuple[str, str, str]]:
        snapshot = record.get("snapshot")
        if not isinstance(snapshot, Mapping):
            return []
        candidates: list[tuple[str, str, str]] = []
        if expectation.title is not None:
            value = snapshot.get("title")
            if isinstance(value, str):
                candidates.append(("title", f"{prefix}.snapshot.title", value))
        if expectation.requirement is not None:
            reqs = snapshot.get("reqs")
            if isinstance(reqs, list):
                for index, req in enumerate(reqs):
                    if isinstance(req, str):
                        candidates.append(
                            ("requirement", f"{prefix}.snapshot.reqs[{index}]", req)
                        )
                    elif isinstance(req, Mapping) and isinstance(req.get("text"), str):
                        candidates.append(
                            (
                                "requirement",
                                f"{prefix}.snapshot.reqs[{index}].text",
                                str(req["text"]),
                            )
                        )
        if expectation.note is not None:
            notes = snapshot.get("notes")
            if isinstance(notes, list):
                for index, note in enumerate(notes):
                    if isinstance(note, str):
                        candidates.append(
                            (
                                "note",
                                f"{prefix}.snapshot.notes[{index}]",
                                note,
                            )
                        )
                    elif isinstance(note, Mapping) and isinstance(
                        note.get("text"), str
                    ):
                        candidates.append(
                            (
                                "note",
                                f"{prefix}.snapshot.notes[{index}].text",
                                str(note["text"]),
                            )
                        )
        if expectation.image is not None:
            images = snapshot.get("images")
            if isinstance(images, list):
                for index, image in enumerate(images):
                    if isinstance(image, str):
                        candidates.append(
                            ("image", f"{prefix}.snapshot.images[{index}]", image)
                        )
        return candidates

    def remember(surface: str, markers: tuple[str, ...]) -> None:
        if not markers:
            return
        current = allowed.get(surface, ())
        allowed[surface] = tuple(dict.fromkeys((*current, *markers)))

    def expectation_for(
        record: Mapping[str, object],
    ) -> BobRequestExpectation | None:
        residence = record.get("residence")
        digest = record.get("intent_digest")
        mode = record.get("mode")
        if isinstance(residence, str) and isinstance(digest, str):
            found = expected_requests.get((residence, digest))
            if found is not None:
                if isinstance(mode, str) and found.mode != mode:
                    return None
                return found
        if not isinstance(residence, str):
            return None
        snapshot = record.get("snapshot")
        if not isinstance(snapshot, Mapping):
            return None
        title = snapshot.get("title")
        if not isinstance(title, str):
            return None
        matches = [
            candidate
            for (res, _digest), candidate in expected_requests.items()
            if res == residence
            and candidate.title is not None
            and candidate.title in title
        ]
        if len(matches) != 1:
            return None
        return matches[0]

    for index, call in enumerate(calls):
        prefix = f"shared.bob_cli[{index}]"
        response = response_for(call)
        stdout = call.get("stdout")
        raw = stdout if isinstance(stdout, str) else str(stdout or "")
        counts["response_calls"] += 1
        counts["stderr_calls"] += 1
        blobs.extend(
            (
                (f"{prefix}.argv", call.get("argv")),
                (f"{prefix}.response", response if response is not None else raw),
                (f"{prefix}.stderr", call.get("stderr") or ""),
            )
        )

        kind = bob_request_kind(call.get("argv"))
        if kind is None or call.get("returncode") != 0:
            continue
        records = envelope_records(kind, response)
        if records is None or not isinstance(response, Mapping):
            continue
        if validate_response is not None:
            try:
                if not validate_response(kind, response):
                    continue
            except Exception:
                continue
        counts[f"{kind}_calls"] += 1
        counts[f"{kind}_records"] += len(records)
        for relative, record in records:
            expectation = expectation_for(record)
            if expectation is None:
                continue
            record_prefix = f"{prefix}.response.{relative}"
            expected_markers = {
                "title": expectation.title,
                "requirement": expectation.requirement,
                "note": expectation.note,
                "image": expectation.image,
            }
            if expectation.sase_block is not None:
                block = record.get("sase_block")
                block_text = block.get("text") if isinstance(block, Mapping) else None
                if isinstance(block_text, str) and expectation.sase_block in block_text:
                    surface = f"{record_prefix}.sase_block.text"
                    remember(surface, (expectation.sase_block,))
                    field_id = f"{expectation.label}.sase_block"
                    seen_fields.add(field_id)
                    seen_fields_by_kind[kind].add(field_id)
            expected_marker_values = tuple(
                marker for marker in expected_markers.values() if marker is not None
            )
            leaves = snapshot_leaves(record_prefix, record, expectation)
            for field, marker in expected_markers.items():
                if marker is None:
                    continue
                matches = [
                    (surface, text)
                    for leaf_field, surface, text in leaves
                    if leaf_field == field and marker in text
                ]
                if len(matches) == 1:
                    surface, _text = matches[0]
                    remember(surface, (marker,))
                    field_id = f"{expectation.label}.{field}"
                    seen_fields.add(field_id)
                    seen_fields_by_kind[kind].add(field_id)
            # The ordered v2 fields duplicate the legacy snapshot. Only the
            # matching Bob input may contain them, never a gate, log or output.
            if response["schema_version"] >= 2:
                for leaf, text in walk_values("snapshot", record.get("snapshot")):
                    if _SNAPSHOT_V2_INPUT.fullmatch(leaf):
                        remember(
                            f"{record_prefix}.{leaf}",
                            tuple(m for m in expected_marker_values if m in text),
                        )
            for _leaf_field, surface, text in leaves:
                present = tuple(
                    marker for marker in expected_marker_values if marker in text
                )
                if present:
                    remember(surface, present)

    expected_fields = sorted(
        f"{expectation.label}.{field}"
        for expectation in expected_requests.values()
        for field, marker in (
            ("title", expectation.title),
            ("requirement", expectation.requirement),
            ("note", expectation.note),
            ("image", expectation.image),
            ("sase_block", expectation.sase_block),
        )
        if marker is not None
    )
    coverage: dict[str, object] = {
        **counts,
        "expected_private_fields": expected_fields,
        "seen_private_fields": sorted(seen_fields),
        "seen_private_fields_bulk": sorted(seen_fields_by_kind["bulk"]),
        "seen_private_fields_targeted": sorted(seen_fields_by_kind["targeted"]),
    }
    return blobs, allowed, coverage


def private_markers() -> tuple[str, ...]:
    """Epic-2 private sentinels; imported lazily to avoid a harness cycle."""
    from e2e.harness import SENTINELS

    return (
        *SENTINELS,
        *PRIVATE_TITLE_MARKERS.values(),
        *PRIVATE_REQUIREMENT_MARKERS.values(),
        *PRIVATE_NOTE_MARKERS.values(),
        *PRIVATE_IMAGE_MARKERS.values(),
        PRIVATE_PLAN_MARKER,
        PRIVATE_REPORT_MARKER,
        PRIVATE_SOURCE_MARKER,
        PRIVATE_BLOCK_MARKER,
    )


def all_markers() -> tuple[str, ...]:
    return (*private_markers(), SNAPSHOT_MARKER, FEEDBACK_MARKER)


def format_hits(hits: Sequence[MarkerHit]) -> list[str]:
    return [str(hit) for hit in hits]


def assert_clean(hits: Sequence[MarkerHit]) -> None:
    """Fail with surface and marker ID only."""
    assert list(hits) == [], format_hits(hits)


def split_description(text: str) -> tuple[str, str | None]:
    """Snapshot body vs the optional Requested-changes tail."""
    if REQUESTED_CHANGES not in text:
        return text, None
    head, tail = text.split(REQUESTED_CHANGES, 1)
    return head, REQUESTED_CHANGES + tail


def _allowances(surface: str) -> frozenset[str]:
    # Exact destinations only: no whole-note or whole-payload exceptions, no
    # suffix-only title rules. Only the source change-request feedback field
    # and its Bob readback may carry feedback. Private titles never receive a
    # global allowance. Epic-2 private sentinels are never allowed.
    if _FEEDBACK_FIELD_SURFACE.fullmatch(surface):
        return frozenset({FEEDBACK_MARKER})
    return frozenset()


def _tail_outside_fences(tail: str) -> str:
    """Tail text outside fenced blocks: feedback here is a leak."""
    return _FENCE_RE.sub("", tail)


def _scan_text(surface: str, text: str, allowed: frozenset[str]) -> list[MarkerHit]:
    hits: list[MarkerHit] = []
    for marker in all_markers():
        if marker in allowed:
            continue
        if marker in text:
            hits.append(MarkerHit(surface, marker))
    return hits


def scan_text(surface: str, text: str) -> list[MarkerHit]:
    """Scan one named blob with field/section rules."""
    if _is_description_surface(surface):
        head, tail = split_description(text)
        allowed_snapshot = {SNAPSHOT_MARKER}
        notes_start = head.find("Notes:")
        note_section = ""
        if notes_start >= 0:
            note_section = head[notes_start + len("Notes:") :]
            close = re.search(r"(?m)^`{3,}\s*$", note_section)
            if close is not None:
                note_section = note_section[: close.start()]
        note_markers = {
            "ZX9Q_NOTE_BULLET_PRIV",
            *PRIVATE_NOTE_MARKERS.values(),
        }
        for marker in note_markers:
            tied_title = marker == "ZX9Q_NOTE_BULLET_PRIV" or any(
                marker == PRIVATE_NOTE_MARKERS[mode]
                and PRIVATE_TITLE_MARKERS[mode] in head
                for mode in PRIVATE_NOTE_MARKERS
            )
            if tied_title and marker in note_section:
                allowed_snapshot.add(marker)
        from e2e.harness import TASK_HEADER, VETTED_URL

        # Only the exact header and vetted autolink inside the quoted
        # snapshot are public. Keep scanning the rest of the same field.
        def redact_snapshot(match: re.Match[str]) -> str:
            snapshot = match.group()
            snapshot = re.sub(
                rf"(?m)^[ \t]*{re.escape(TASK_HEADER)}$", "", snapshot, count=1
            )
            return snapshot.replace(f"<{VETTED_URL}>", "")

        head = re.sub(
            r"(?ms)^[ \t]*`{3,}text\n.*?^[ \t]*`{3,}$", redact_snapshot, head, count=1
        )
        hits = _scan_text(f"{surface}/snapshot", head, frozenset(allowed_snapshot))
        if tail is not None:
            # Quoted Requested-changes block may carry feedback, but only
            # inside its fence: feedback after a closed fence is a leak.
            fenced: list[str] = _FENCE_RE.findall(tail)
            inside = "\n".join(fenced)
            outside = _tail_outside_fences(tail)
            if FEEDBACK_MARKER in inside:
                # Inside the fence is the one allowed destination: do not
                # report it, but still report any other marker there.
                for marker in all_markers():
                    if marker == FEEDBACK_MARKER:
                        continue
                    if marker in inside:
                        hits.append(MarkerHit(f"{surface}/requested-changes", marker))
            else:
                hits.extend(
                    _scan_text(
                        f"{surface}/requested-changes",
                        tail,
                        frozenset(),
                    )
                )
                # Skip the outside check below: the whole tail already failed.
                return hits
            if FEEDBACK_MARKER in outside:
                hits.append(MarkerHit(f"{surface}/requested-changes", FEEDBACK_MARKER))
            # Other markers outside the fence are also leaks.
            for marker in all_markers():
                if (
                    marker != FEEDBACK_MARKER
                    and marker in outside
                    and marker not in inside
                    and MarkerHit(f"{surface}/requested-changes", marker) not in hits
                ):
                    hits.append(MarkerHit(f"{surface}/requested-changes", marker))
        return hits
    if surface.startswith("note:"):
        # The source change-request feedback field lives in the agent note:
        # allow the feedback marker only on its exact `- **feedback:**` line.
        note_hits: list[MarkerHit] = []
        for line in text.splitlines():
            allowed = (
                frozenset({FEEDBACK_MARKER})
                if _NOTE_FEEDBACK_LINE.match(line)
                else frozenset()
            )
            note_hits.extend(_scan_text(surface, line, allowed))
        unique: list[MarkerHit] = []
        for hit in note_hits:
            if hit not in unique:
                unique.append(hit)
        return unique
    return _scan_text(surface, text, _allowances(surface))


def walk_values(prefix: str, value: object) -> Iterator[tuple[str, str]]:
    """Yield ``(surface, text)`` leaves so a leak in one field is visible."""
    if value is None:
        return
    if isinstance(value, str):
        yield prefix, value
        return
    if isinstance(value, Path):
        yield prefix, str(value)
        return
    if isinstance(value, bytes):
        yield prefix, value.decode("utf-8", "replace")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield from walk_values(f"{prefix}.{key}", item)
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for index, item in enumerate(value):
            yield from walk_values(f"{prefix}[{index}]", item)
        return
    if hasattr(value, "__dict__") and not isinstance(value, type):
        try:
            yield from walk_values(prefix, vars(value))
            return
        except TypeError:
            pass
    yield prefix, str(value)


def scan_value(surface: str, value: object) -> list[MarkerHit]:
    hits: list[MarkerHit] = []
    for name, text in walk_values(surface, value):
        hits.extend(scan_text(name, text))
    return hits


def scan_blobs(blobs: Iterable[tuple[str, object]]) -> list[MarkerHit]:
    hits: list[MarkerHit] = []
    for surface, value in blobs:
        hits.extend(scan_value(surface, value))
    return hits


def scan_strict_blobs(
    blobs: Iterable[tuple[str, object]],
    *,
    allowed_fields: Mapping[str, Iterable[str]] | None = None,
) -> list[MarkerHit]:
    """Scan every leaf with only caller-supplied exact field allowances.

    This bypasses the legacy snapshot-section rules in ``scan_text``. Use it
    for public repositories and shared output where private content has no
    implicit exemption.
    """
    allowances = {
        surface: frozenset(markers)
        for surface, markers in (allowed_fields or {}).items()
    }
    hits: list[MarkerHit] = []
    for surface, value in blobs:
        for name, text in walk_values(surface, value):
            hits.extend(_scan_text(name, text, allowances.get(name, frozenset())))
    return hits


def inject_marker(text: str, marker: str) -> str:
    """Negative-control helper: plant ``marker`` in captured data."""
    return f"{text}\n{marker}\n"


def dump_sqlite(path: Path) -> dict[str, list[dict[str, object]]]:
    """Read every row of a sqlite file as JSON-safe dicts."""
    if not path.is_file():
        return {}
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        names = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        out: dict[str, list[dict[str, object]]] = {}
        for name in names:
            rows = conn.execute(f"SELECT * FROM {name}").fetchall()
            out[name] = [dict(row) for row in rows]
        return out
    finally:
        conn.close()


def skip_bob_argv(argv: object) -> bool:
    """Bob's own vault ``requests`` readback is a vault input, not a SASE output."""
    return bob_request_kind(argv) is not None


class LogCapture(logging.Handler):
    """Collect logging records from the current process (and handlers it owns)."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []
        self._attached: list[logging.Logger] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(self.format(record))

    def attach(self) -> None:
        self.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
        root = logging.getLogger()
        root.addHandler(self)
        self._attached.append(root)

    def detach(self) -> None:
        for logger in self._attached:
            logger.removeHandler(self)
        self._attached.clear()

    def text(self) -> str:
        return "\n".join(self.records)


def parse_json(text: str) -> object | None:
    raw = text.strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def blob(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "__dict__") and not isinstance(value, dict):
        try:
            return json.dumps(vars(value), default=str, ensure_ascii=False)
        except TypeError:
            return str(value)
    try:
        return json.dumps(value, default=str, ensure_ascii=False)
    except TypeError:
        return str(value)


__all__ = [
    "FEEDBACK_MARKER",
    "PRIVACY_FEEDBACK",
    "PRIVATE_BLOCK_MARKER",
    "PRIVATE_IMAGE_MARKERS",
    "PRIVATE_NOTE_MARKERS",
    "PRIVATE_PLAN_MARKER",
    "PRIVATE_REPORT_MARKER",
    "PRIVATE_REQUIREMENT_MARKERS",
    "PRIVATE_SOURCE_MARKER",
    "PRIVATE_TITLE_MARKERS",
    "PUBLIC_CONTROL_MARKER",
    "REQUESTED_CHANGES",
    "SNAPSHOT_MARKER",
    "BobRequestExpectation",
    "LogCapture",
    "MarkerHit",
    "all_markers",
    "assert_clean",
    "blob",
    "bob_request_kind",
    "collect_bob_request_blobs",
    "dump_sqlite",
    "format_hits",
    "inject_marker",
    "parse_json",
    "private_markers",
    "scan_blobs",
    "scan_strict_blobs",
    "scan_text",
    "scan_value",
    "skip_bob_argv",
    "split_description",
    "walk_values",
]
