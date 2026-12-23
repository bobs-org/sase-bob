"""The return contract and honest Review, behind ``bob_sase.enforcement.enabled``.

The key defaults to off, so spec, worker instructions, and harvest stay
byte-identical to epic 2 until rollout-3. When it is on, new ``bob`` beads
require a return, workers are told to run ``sase bead return``, and harvest
maps notes from the host-completion verdict plus the bead return. Each
generation records whether it was drafted under enforcement, so an in-flight
request keeps epic 2's best-effort Review after the switch flips.

When enforcement is on but the installed sase lacks ``sase bead return`` or
``sase.agent.host_completion``, harvest writes nothing but ``observed_at``
(Checking) and never guesses.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal

from bob_sase.draft import clean_line
from bob_sase.sase_api import (
    BeadRecord,
    HostCompletionRecord,
    ResearchClanRecord,
    ResearchReportFacts,
)

THIN_REASON_MAX: Final = 60
REASON_NO_RETURN: Final = "ended without a return"
REASON_FINALIZER: Final = "finalizer failed"
REASON_RUN_FAILED: Final = "run failed"
REASON_REPORT_NOT_REGISTERED: Final = "report not registered"
REASON_NO_ANSWER: Final = "no answer"

_CANONICAL_RESEARCH_LABEL_RE: Final = re.compile(
    r"^research:(?P<ym>\d{6})/(?P<dir>[^/]+)/(?P<stem>[^/]+)\.md$"
)
_EXPLICIT_ARTIFACT_REF_RE: Final = re.compile(r"^file:explicit:[^\s]+$")

EnforcedState = Literal[
    "running", "needs_you", "review", "review_thin", "declined", "failed"
]


@dataclass(frozen=True)
class EnforcementSupport:
    """Whether the installed sase can honour the return contract."""

    bead_return: bool
    host_completion: bool

    @property
    def ready(self) -> bool:
        return self.bead_return and self.host_completion


@dataclass(frozen=True)
class ResearchSupport:
    """Whether the installed sase exposes research-clan and report helpers."""

    lookup_clan: bool
    lookup_report: bool

    @property
    def ready(self) -> bool:
        return self.lookup_clan and self.lookup_report


@dataclass(frozen=True)
class PlanSupport:
    """Whether installed sase can close a sponsoring bob task after an epic."""

    delegated_parent_close: bool

    @property
    def ready(self) -> bool:
        return self.delegated_parent_close


@dataclass(frozen=True)
class Epic4Support:
    """Installed SASE features required before either Epic 4 mode is enabled."""

    delegated_parent_close: bool
    lookup_research_clan: bool
    lookup_research_report: bool
    research_swarm_macro: bool

    @property
    def ready(self) -> bool:
        return all(
            (
                self.delegated_parent_close,
                self.lookup_research_clan,
                self.lookup_research_report,
                self.research_swarm_macro,
            )
        )


@dataclass(frozen=True)
class ModeCapabilities:
    """Installed SASE support resolved once for enabled request modes."""

    enforcement: EnforcementSupport | None = None
    plan: PlanSupport | None = None
    research: ResearchSupport | None = None
    research_swarm_macro: bool | None = None


def detect_mode_capabilities(
    *, plan_enabled: bool, research_enabled: bool
) -> ModeCapabilities:
    """Probe only prerequisites for modes enabled by the caller."""
    if not plan_enabled and not research_enabled:
        return ModeCapabilities()
    enforcement = detect_enforcement_support()
    plan = detect_plan_support() if plan_enabled else None
    research = detect_research_support() if research_enabled else None
    swarm = detect_research_swarm_macro() if research_enabled else None
    return ModeCapabilities(enforcement, plan, research, swarm)


@dataclass(frozen=True)
class EnforcedMapping:
    """The agent-note write one host verdict and bead return map to."""

    state: EnforcedState | None
    reason: str | None
    checking: bool = False
    write_return: bool = False
    report_artifact: str | None = None


def detect_enforcement_support(
    *,
    has_bead_return: Callable[[], bool] | None = None,
    has_host_completion: Callable[[], bool] | None = None,
) -> EnforcementSupport:
    """Feature-detect ``sase bead return`` and ``sase.agent.host_completion``."""
    return EnforcementSupport(
        bead_return=(has_bead_return or _has_bead_return)(),
        host_completion=(has_host_completion or _has_host_completion)(),
    )


def detect_research_support(
    *,
    has_lookup_clan: Callable[[], bool] | None = None,
    has_lookup_report: Callable[[], bool] | None = None,
) -> ResearchSupport:
    """Feature-detect ``lookup_research_clan`` and ``lookup_research_report``."""
    return ResearchSupport(
        lookup_clan=(has_lookup_clan or _has_lookup_research_clan)(),
        lookup_report=(has_lookup_report or _has_lookup_research_report)(),
    )


def detect_plan_support(
    *, has_delegated_parent_close: Callable[[], bool] | None = None
) -> PlanSupport:
    """Feature-detect immutable delegated-close support in installed sase."""
    return PlanSupport(
        delegated_parent_close=(
            has_delegated_parent_close or _has_delegated_parent_close
        )()
    )


def detect_epic4_support(
    *,
    has_delegated_parent_close: Callable[[], bool] | None = None,
    has_lookup_research_clan: Callable[[], bool] | None = None,
    has_lookup_research_report: Callable[[], bool] | None = None,
    has_research_swarm_macro: Callable[[], bool] | None = None,
) -> Epic4Support:
    """Feature-detect every SASE API the opt-in Epic 4 modes depend on."""
    return Epic4Support(
        delegated_parent_close=(
            has_delegated_parent_close or _has_delegated_parent_close
        )(),
        lookup_research_clan=(has_lookup_research_clan or _has_lookup_research_clan)(),
        lookup_research_report=(
            has_lookup_research_report or _has_lookup_research_report
        )(),
        research_swarm_macro=(has_research_swarm_macro or _has_research_swarm_macro)(),
    )


def detect_research_swarm_macro() -> bool:
    """Whether the installed macro catalog includes ``#research_swarm``."""
    return _has_research_swarm_macro()


def research_clan_slug(bead_id: str) -> str:
    """Deterministic dot-free research clan suffix matching ``sase``."""
    return bead_id.strip().replace(".", "_")


def research_clan_name(bead_id: str) -> str:
    """Deterministic clan name ``research.<slug>`` for a research ``bob`` bead."""
    return f"research.{research_clan_slug(bead_id)}"


def research_lead_name(bead_id: str) -> str:
    """Bound swarm lead agent name ``research.<slug>.final`` for ``bead_id``."""
    return f"{research_clan_name(bead_id)}.final"


def research_planner_name(bead_id: str) -> str:
    """Bound planner agent name ``research.<slug>.plan`` for a planning swarm."""
    return f"{research_clan_name(bead_id)}.plan"


def is_research_planner(owner_name: str) -> bool:
    """Whether a research bead's owner is its swarm's planner, not its lead."""
    return owner_name.strip().endswith(".plan")


def research_clan_from_lead(lead_name: str, bead_id: str) -> str:
    """Derive the clan name from a populated ``bead.assignee``, else ``bead_id``.

    The assignee is the swarm's bead owner: its ``.final`` lead or its ``.plan``
    planner.
    """
    cleaned = lead_name.strip()
    if cleaned.startswith("research."):
        clan, _, member = cleaned.rpartition(".")
        if member in {"final", "plan"} and clan != "research":
            return clan
    return research_clan_name(bead_id)


def research_stage_clan(clan: ResearchClanRecord) -> ResearchClanRecord:
    """Only the members a planning swarm's planner waits for.

    ``lookup_research_clan`` files every unrecognized member under
    ``researchers``, so the planner and the image and audio companions are
    dropped along with the linker. None of them says how the research is going.
    """
    companions = {f"{clan.clan}.{name}" for name in ("plan", "image", "audio")}
    return ResearchClanRecord(
        clan=clan.clan,
        lead_name=clan.lead_name,
        lead=clan.lead,
        researchers={
            name: record
            for name, record in clan.researchers.items()
            if name not in companions
        },
    )


def is_canonical_research_label(label: str | None) -> bool:
    """True only for canonical plain-Markdown ``research:<YYYYMM>/<name>/<name>.md``."""
    if not isinstance(label, str) or "_assets/" in label:
        return False
    match = _CANONICAL_RESEARCH_LABEL_RE.fullmatch(label)
    if match is None:
        return False
    directory = match.group("dir")
    stem = match.group("stem")
    if directory.endswith("_assets") or "__" in stem:
        return False
    return directory == stem


def is_explicit_artifact_ref(ref: str | None) -> bool:
    """True only for an explicit ``file:explicit:<id>`` snapshot reference."""
    return isinstance(ref, str) and bool(_EXPLICIT_ARTIFACT_REF_RE.fullmatch(ref))


def map_enforced_note(
    completion: HostCompletionRecord | None,
    bead: BeadRecord | None,
) -> EnforcedMapping:
    """Map a host-completion verdict and the bead's return to one note write.

    ``completion is None`` is "no lookup available": Checking.
    """
    if completion is None or completion.verdict in {"unknown", ""}:
        return EnforcedMapping(None, None, checking=True)
    verdict = completion.verdict
    if verdict == "running":
        return EnforcedMapping("running", None)
    if verdict == "needs_you":
        return EnforcedMapping("needs_you", "waiting")
    if verdict == "finalizer_failed":
        return EnforcedMapping("failed", REASON_FINALIZER)
    if verdict == "failed":
        host_reason = inert_reason(completion.outcome)
        if host_reason and host_reason not in {"completed", "failed"}:
            return EnforcedMapping("failed", host_reason)
        return EnforcedMapping("failed", REASON_RUN_FAILED)
    if verdict != "settled":
        return EnforcedMapping(None, None, checking=True)

    recorded = None if bead is None else bead.return_record
    if recorded is not None and recorded.declined:
        return EnforcedMapping(
            "declined",
            inert_reason(recorded.summary) or inert_reason(recorded.no_evidence),
            write_return=True,
        )
    if bead is not None and bead.finished and recorded is not None:
        if recorded.has_evidence:
            return EnforcedMapping("review", None, write_return=True)
        return EnforcedMapping(
            "review_thin",
            inert_reason(recorded.no_evidence),
            write_return=True,
        )
    return EnforcedMapping(
        "failed", REASON_NO_RETURN, write_return=recorded is not None
    )


def map_question_note(
    mapped: EnforcedMapping, bead: BeadRecord | None, *, answered: bool | None
) -> EnforcedMapping:
    """Judge a finished question bead by the answer on its task.

    A ``done`` return with no answer is ``Failed · no answer``. With one, the
    answer is the evidence, so a thin Review becomes a full one. ``answered`` is
    ``None`` when bob cannot say, which changes nothing. Neither do a mapping
    that is not a Review and an agent that said it found no answer.

    It judges a bead that sase holds open for its answer the same way, because
    :attr:`~bob_sase.sase_api.BeadRecord.finished` maps that to a Review first.
    """
    if answered is None or mapped.state not in ("review", "review_thin"):
        return mapped
    if answered:
        return replace(mapped, state="review", reason=None)
    recorded = None if bead is None else bead.return_record
    if recorded is None or recorded.outcome != "done":
        return mapped
    return replace(mapped, state="failed", reason=REASON_NO_ANSWER)


def map_research_note(
    clan: ResearchClanRecord | None,
    bead: BeadRecord | None,
    *,
    reports: Sequence[ResearchReportFacts] = (),
    linker_expected: bool = False,
) -> EnforcedMapping:
    """Map one research clan's host verdicts, bead return, and canonical report.

    No explicit canonical registration means no complete result: missing or
    non-canonical registration maps to ``Failed · report not registered``,
    never ``Review`` and never ``review_thin``.
    """
    if clan is None:
        return EnforcedMapping(None, None, checking=True)

    use_linker = (
        linker_expected or clan.linker_name is not None or clan.linker is not None
    )
    publisher_name = (
        clan.linker_name or f"{clan.clan}.linker" if use_linker else clan.lead_name
    )
    publisher = clan.linker if use_linker else clan.lead

    all_members: list[HostCompletionRecord] = [
        *clan.researchers.values(),
        *([] if clan.lead is None else [clan.lead]),
        *([] if clan.linker is None else [clan.linker]),
    ]
    if any(member.verdict == "needs_you" for member in all_members):
        return EnforcedMapping("needs_you", "waiting")

    if publisher is not None:
        if publisher.verdict == "finalizer_failed":
            return EnforcedMapping("failed", REASON_FINALIZER)
        if publisher.verdict == "failed":
            return EnforcedMapping("failed", _failed_reason(publisher.outcome))

    if any(member.verdict == "running" for member in all_members):
        return EnforcedMapping("running", None)

    if (
        use_linker
        and clan.lead is not None
        and clan.lead.verdict in {"failed", "finalizer_failed"}
        and (publisher is None or publisher.verdict != "settled")
    ):
        reason = (
            REASON_FINALIZER
            if clan.lead.verdict == "finalizer_failed"
            else _failed_reason(clan.lead.outcome)
        )
        return EnforcedMapping("failed", reason)

    lead_never_started = clan.lead is None or clan.lead.verdict == "unknown"
    if lead_never_started:
        for researcher in clan.researchers.values():
            if researcher.verdict == "finalizer_failed":
                return EnforcedMapping("failed", REASON_FINALIZER)
            if researcher.verdict == "failed":
                return EnforcedMapping("failed", _failed_reason(researcher.outcome))

    if publisher is None or publisher.verdict != "settled":
        return EnforcedMapping(None, None, checking=True)

    recorded = None if bead is None else bead.return_record
    if recorded is not None and recorded.declined:
        return EnforcedMapping(
            "declined",
            inert_reason(recorded.summary) or inert_reason(recorded.no_evidence),
            write_return=True,
        )
    if bead is None or not bead.finished or recorded is None:
        return EnforcedMapping(
            "failed", REASON_NO_RETURN, write_return=recorded is not None
        )

    candidates: list[ResearchReportFacts] = []
    if clan.canonical_report is not None:
        candidates.append(clan.canonical_report)
    for item in reports:
        if all(existing.ref != item.ref for existing in candidates):
            candidates.append(item)

    verified_ref = _verified_research_report_ref(
        candidates,
        publisher_name=publisher_name,
        evidence=recorded.evidence,
    )
    if verified_ref is None:
        return EnforcedMapping(
            "failed", REASON_REPORT_NOT_REGISTERED, write_return=True
        )
    return EnforcedMapping(
        "review", None, write_return=True, report_artifact=verified_ref
    )


def _failed_reason(outcome: str | None) -> str:
    host_reason = inert_reason(outcome)
    if host_reason and host_reason not in {"completed", "failed"}:
        return host_reason
    return REASON_RUN_FAILED


def agent_owns_report(owner: str, publisher_name: str) -> bool:
    """True when ``owner`` is ``publisher_name`` or a later turn of it."""
    cleaned = owner.strip()
    if not cleaned:
        return False
    if cleaned == publisher_name:
        return True
    base, sep, _turn = cleaned.partition("--")
    return bool(sep) and base == publisher_name


def _verified_research_report_ref(
    candidates: Sequence[ResearchReportFacts],
    *,
    publisher_name: str,
    evidence: Sequence[str],
) -> str | None:
    evidence_set = set(evidence)
    for report in reversed(candidates):
        if not agent_owns_report(report.agent_name, publisher_name):
            continue
        if not is_explicit_artifact_ref(report.ref):
            continue
        if not is_canonical_research_label(report.label):
            continue
        if report.ref not in evidence_set:
            continue
        return report.ref
    return None


def inert_reason(text: str | None, *, limit: int = THIN_REASON_MAX) -> str | None:
    """One line of reason text, links stripped, at most ``limit`` characters."""
    if text is None:
        return None
    line = clean_line(text)
    if not line:
        return None
    if len(line) > limit:
        return line[: limit - 1].rstrip() + "…"
    return line


def _has_bead_return() -> bool:
    try:
        import sase.bead.cli_crud_return  # noqa: F401
    except ImportError:
        return False
    return True


def _has_host_completion() -> bool:
    try:
        from sase.agent.host_completion import lookup
    except ImportError:
        return False
    return callable(lookup)


def _has_lookup_research_clan() -> bool:
    try:
        from sase.agent.host_completion import lookup_research_clan
    except ImportError:
        return False
    return callable(lookup_research_clan)


def _has_lookup_research_report() -> bool:
    try:
        from sase.agent.host_completion import lookup_research_report
    except ImportError:
        return False
    return callable(lookup_research_report)


def _has_delegated_parent_close() -> bool:
    try:
        from sase.bead.model import Issue
    except ImportError:
        return False
    return hasattr(Issue, "close_on_delegated_child") or (
        "close_on_delegated_child" in getattr(Issue, "__dataclass_fields__", {})
    )


def _has_research_swarm_macro() -> bool:
    try:
        from sase.macro.loader import get_all_macros

        macros = get_all_macros()
    except Exception:
        return False
    for name, macro in macros.items():
        if name.lstrip("#") == "research_swarm":
            return True
        if getattr(macro, "name", None) == "research_swarm":
            return True
    return False


__all__ = [
    "REASON_FINALIZER",
    "REASON_NO_ANSWER",
    "REASON_NO_RETURN",
    "REASON_REPORT_NOT_REGISTERED",
    "REASON_RUN_FAILED",
    "THIN_REASON_MAX",
    "EnforcedMapping",
    "EnforcementSupport",
    "Epic4Support",
    "ModeCapabilities",
    "PlanSupport",
    "ResearchSupport",
    "agent_owns_report",
    "detect_enforcement_support",
    "detect_epic4_support",
    "detect_mode_capabilities",
    "detect_plan_support",
    "detect_research_support",
    "detect_research_swarm_macro",
    "inert_reason",
    "is_canonical_research_label",
    "is_explicit_artifact_ref",
    "is_research_planner",
    "map_enforced_note",
    "map_question_note",
    "map_research_note",
    "research_clan_from_lead",
    "research_clan_name",
    "research_clan_slug",
    "research_lead_name",
    "research_planner_name",
    "research_stage_clan",
]
