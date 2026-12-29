"""``#for:<bead-id>``: how it is read, where it routes, and what refuses it."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bob_sase import commands, for_bead, sase_api
from bob_sase.config import parse_config
from bob_sase.enforcement import (
    EnforcementSupport,
    ModeCapabilities,
    PlanSupport,
    ResearchSupport,
)
from bob_sase.for_bead import (
    CANNOT_ATTACH,
    ForBead,
    check_bead,
    for_line,
    in_order,
    read_for,
)
from bob_sase.models import AgentRequest
from bob_sase.sase_api import (
    FakeSaseBlockAnalyzer,
    NamedBead,
    SaseApiError,
    SaseBlockAnalysisFacts,
    SaseBlockAnalyzerImpl,
    SaseBlockArgFacts,
    SaseBlockMacroFacts,
    SaseBlockProjectRefFacts,
    SaseBlockTaskDispatchFacts,
    WorksOn,
)
from bob_sase.sase_block import decide_sase_block
from bob_sase.sase_client import SaseProject
from bob_sase.scan import Refusal, classify, scan
from bob_sase.visibility import StoreVisibility
from fakes.fake_beads import FakeBeads, StoredBead
from fakes.fake_vault import FakeVault, present_block, tagged
from fakes.sase_data import PROJECTS
from tests.test_intake import Clock, Harness

SASE, BOB_CLI = "gh_sase-org__sase", "gh_bobs-org__bob-cli"
UNREADABLE = "can't read #for · write one #for:<bead-id>"
OLD_SASE = "this sase can't attach beads · update sase"
READY = ModeCapabilities(
    EnforcementSupport(True, True),
    PlanSupport(True),
    ResearchSupport(True, True),
    True,
)
MODES: dict[str, Any] = {
    "enforcement": {"enabled": True},
    "modes": {"plan": True, "research": True},
}
PRIVATE = StoreVisibility("o/r", "private", "gh")
PUBLIC = StoreVisibility("o/r", "public", "gh")


@pytest.fixture(autouse=True)
def _prefixes(monkeypatch: pytest.MonkeyPatch) -> None:
    """``sase-…`` and ``x-…`` are sase's beads, ``bob-cli-…`` are bob-cli's."""
    owners = {
        "sase": {SASE},
        "x": {SASE},
        "bob-cli": {BOB_CLI},
        "both": {SASE, BOB_CLI},
    }
    monkeypatch.setattr(
        sase_api,
        "bead_project_keys",
        lambda bead_id: frozenset(owners.get(bead_id.rpartition("-")[0], ())),
    )


@pytest.fixture
def attaches(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bridge with the works_on capability."""
    monkeypatch.setattr(sase_api, "bead_attach_available", lambda: True)


def _projects() -> list[SaseProject]:
    return [SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)]


def _project(key: str) -> SaseProject:
    return next(project for project in _projects() if project.key == key)


def _call(*values: str, **named: str) -> SaseBlockMacroFacts:
    args = [SaseBlockArgFacts(None, value) for value in values]
    args += [SaseBlockArgFacts(name, value) for name, value in named.items()]
    return SaseBlockMacroFacts(name="for", args=tuple(args), resolved_name="for")


def _swarm(*, plan: bool) -> SaseBlockMacroFacts:
    return SaseBlockMacroFacts(
        name="research_swarm",
        is_dispatch=True,
        plan_requested=plan,
        linker_requested=False,
        resolved_name="research_swarm",
        task_dispatch=SaseBlockTaskDispatchFacts("research", ("research",)),
    )


def _analyzer(*macros: SaseBlockMacroFacts, **facts: Any) -> FakeSaseBlockAnalyzer:
    return FakeSaseBlockAnalyzer(SaseBlockAnalysisFacts(macros=macros, **facts))


def _line(text: str = "#for:sase-lk\n", note: str = "bob.md") -> AgentRequest:
    vault = FakeVault()
    (task,) = vault.add(note, tagged("Fix it", sase_block=present_block(text)))
    return vault.request_for_task(vault.locator(note, task))


def _decide(analyzer: FakeSaseBlockAnalyzer, line: AgentRequest | None = None) -> Any:
    return decide_sase_block(
        line or _line(),
        projects=_projects(),
        config=parse_config(MODES, source="test"),
        analyzer=analyzer,
        capabilities=READY,
    )


def _bead(bead_id: str = "sase-lk", **changes: Any) -> StoredBead:
    values: dict[str, Any] = {
        "title": "Flaky under the full parallel lane",
        "description": "",
        "external_ref": "",
        "fields": {},
        "size": "medium",
        "task_type": "flake",
    }
    return StoredBead(id=bead_id, **(values | changes))


def _beads(*beads: StoredBead, project: str = SASE) -> FakeBeads:
    return FakeBeads(stores={project: list(beads)})


# --------------------------------------------------------------------------- #
# Reading the call, with sase's own analyzer
# --------------------------------------------------------------------------- #


def _read(text: str) -> ForBead | Refusal | None:
    facts = SaseBlockAnalyzerImpl().analyze(
        text, include_macros=False, project_targets=[]
    )
    return read_for(facts, text)


@pytest.mark.contract
@pytest.mark.parametrize(
    ("text", "keep"),
    [
        ("#for:sase-lk\n#plan", False),
        ("Fix it.\n\n#for:sase-lk", False),
        ("#for(sase-lk)", False),
        ("#for(sase-lk, keep=true)", True),
        ("#for(sase-lk, keep=Yes)", True),
        ("#for(sase-lk, keep=false)", False),
        ("#for(sase-lk, true)", True),
        ("#for(keep=true, bead=sase-lk)", True),
        ("#research_swarm:: Look at this.\n#for:sase-lk", False),
    ],
)
def test_a_block_names_one_bead(text: str, keep: bool) -> None:
    assert _read(text) == ForBead("sase-lk", keep)


@pytest.mark.contract
@pytest.mark.parametrize(
    "text",
    [
        "#for: sase-lk",
        "#for:: sase-lk",
        "#for(sase-lk):: more",
        "#for",
        "#for:",
        "#for()",
        "#for+",
        "#for:lk",
        "#for:sase-lk#plan",
        "#for:sase-lk,",
        "#for:{{ bead }}",
        "#for(sase-lk, keep={{ keep }})",
        "#for(sase-lk, keep=maybe)",
        "#for(sase-lk, keep=true, keep=false)",
        "#for(sase-lk, stay=true)",
        "#for(sase-lk, true, false)",
        "#for:sase-lk\n#for:sase-ab",
        "#for:sase-lk\n#for:sase-lk",
        "#for(sase-lk",
        "(#for:sase-lk)",
        # sase would expand these to nothing without telling that they were there.
        "#other:: #for:sase-lk",
        "#other([[\n#for:sase-lk\n]])",
        "%wait:#for:sase-lk",
        "{% if later %}#for:sase-lk{% endif %}",
    ],
)
def test_a_call_that_is_not_plainly_one_bead_is_refused(text: str) -> None:
    refusal = _read(text)
    assert isinstance(refusal, Refusal)
    assert (refusal.code, refusal.message) == ("for_unreadable", UNREADABLE)


@pytest.mark.contract
@pytest.mark.parametrize(
    "text",
    [
        "#plan",
        "Explain `#for:sase-lk` in the docs.",
        "```\n#for:sase-lk\n```",
        r"Write \#for:sase-lk there.",
        "#fork:sase-lk",
        "Look at x/#for:sase-lk",
    ],
)
def test_text_about_the_macro_is_not_a_call(text: str) -> None:
    assert _read(text) is None


def test_an_id_that_is_no_plain_word_never_reaches_a_row() -> None:
    for text in ("[[note]]-ab", "a`b`-ab", "a·b-ab", "$(x)-ab"):
        read = read_for(SaseBlockAnalysisFacts(macros=(_call(text),)), "")
        assert isinstance(read, Refusal) and read.message == UNREADABLE


def test_a_sase_that_cannot_read_ids_cannot_attach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_bead_id: str) -> str | None:
        raise SaseApiError("bead_id_prefix")

    monkeypatch.setattr(sase_api, "bead_prefix", broken)
    read = read_for(SaseBlockAnalysisFacts(macros=(_call("sase-lk"),)), "")
    assert isinstance(read, Refusal) and read.message == OLD_SASE


# --------------------------------------------------------------------------- #
# Routing, by the block alone
# --------------------------------------------------------------------------- #


def _plus(name: str, key: str) -> SaseBlockProjectRefFacts:
    return SaseBlockProjectRefFacts("plus_tag", name, name, identity=key)


@pytest.mark.usefixtures("attaches")
def test_the_bead_picks_the_project_over_the_notes() -> None:
    decision = _decide(_analyzer(_call("sase-lk")))
    assert decision.refusals == ()
    # The note itself belongs to bob-cli.
    assert decision.route.project.key == SASE
    assert (decision.route.via, decision.route.value) == ("sase_block", "sase-lk")
    assert decision.resolved.for_bead == ForBead("sase-lk")
    assert decision.resolved.for_bead.close == "when_done"


@pytest.mark.usefixtures("attaches")
def test_a_project_that_agrees_is_fine_and_settles_a_shared_prefix() -> None:
    sase = (_plus("sase", SASE),)
    decision = _decide(_analyzer(_call("sase-lk"), project_refs=sase))
    assert decision.refusals == () and decision.route.project.key == SASE
    decision = _decide(_analyzer(_call("both-lk"), project_refs=sase))
    assert decision.refusals == () and decision.route.project.key == SASE


@pytest.mark.parametrize(
    ("bead", "ref", "message"),
    [
        (
            "sase-lk",
            _plus("bob-cli", BOB_CLI),
            "sase-lk is in sase, not bob-cli · remove +bob-cli",
        ),
        (
            "sase-lk",
            replace(
                _plus("gh", BOB_CLI),
                form="workspace",
                workflow="gh",
                target="bob-cli",
            ),
            "sase-lk is in sase, not bob-cli · remove #gh:bob-cli",
        ),
        ("nope-lk", None, "no bead nope-lk · check the ID after #for"),
        (
            "both-lk",
            None,
            "both-lk could be in bob-cli, sase · add +project to pick one",
        ),
    ],
)
def test_a_bead_without_one_agreed_project_is_refused(
    bead: str, ref: SaseBlockProjectRefFacts | None, message: str
) -> None:
    refs = () if ref is None else (ref,)
    decision = _decide(_analyzer(_call(bead), project_refs=refs))
    assert decision.route is None and decision.facts is None
    assert [refusal.message for refusal in decision.refusals] == [message]


def test_a_failed_project_lookup_is_told_apart_from_a_missing_bead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_bead_id: str) -> frozenset[str]:
        raise SaseApiError("bead_project_keys")

    monkeypatch.setattr(sase_api, "bead_project_keys", broken)
    (refusal,) = _decide(_analyzer(_call("sase-lk"))).refusals
    assert refusal.code == for_bead.LOOKUP_FAILED


def test_an_alias_of_the_macro_is_refused() -> None:
    alias = SaseBlockMacroFacts(name="mine", resolved_name="for")
    (refusal,) = _decide(_analyzer(alias)).refusals
    assert refusal.message == UNREADABLE


def test_a_bad_form_shows_before_the_error_that_sase_has_for_it() -> None:
    error = sase_api.SaseBlockAnalysisDiagnostic("unclosed_macro_call", "error", 0)
    unclosed = SaseBlockMacroFacts(name="for", is_open=True)
    (refusal,) = _decide(_analyzer(unclosed, diagnostics=(error,))).refusals
    assert refusal.message == UNREADABLE


@pytest.mark.usefixtures("attaches")
def test_privacy_is_judged_by_the_project_of_the_bead() -> None:
    def refusals(public: str, **config: Any) -> list[str]:
        item = classify(
            _line(),
            projects=_projects(),
            config=parse_config(MODES | config, source="test"),
            visibility=lambda project: PUBLIC if project.key == public else PRIVATE,
            capabilities=READY,
            analyzer=_analyzer(_call("sase-lk")),
        )
        return [refusal.code for refusal in item.refusals]

    assert refusals(BOB_CLI) == []
    assert refusals(SASE) == ["public_store"]
    private = {"allow_public": True, "private_sources": ["bob"]}
    assert refusals(SASE, **private) == ["private_source"]


@pytest.mark.usefixtures("attaches")
@pytest.mark.parametrize(
    ("macros", "facts", "close", "ending"),
    [
        ((_call("sase-lk"),), {}, "when_done", "closes when done"),
        ((_call("sase-lk", keep="true"),), {}, "never", "stays open"),
        (
            (_call("sase-lk"), _swarm(plan=False)),
            {},
            "never",
            "stays open · research only",
        ),
        (
            (_call("sase-lk", keep="true"), _swarm(plan=False)),
            {},
            "never",
            "stays open",
        ),
        (
            (_call("sase-lk"), _swarm(plan=True)),
            {"plan_requested": True},
            "when_done",
            "closes when done",
        ),
    ],
)
def test_only_a_run_that_can_settle_the_bead_closes_it(
    macros: tuple[SaseBlockMacroFacts, ...],
    facts: dict[str, Any],
    close: str,
    ending: str,
) -> None:
    decision = _decide(_analyzer(*macros, **facts))
    assert decision.refusals == ()
    named = decision.resolved.for_bead
    assert (named.close, named.ending) == (close, ending)


@pytest.fixture
def old_sase(monkeypatch: pytest.MonkeyPatch) -> None:
    from sase.core import bead_mutation_facade

    monkeypatch.delattr(
        bead_mutation_facade, "bead_create_supports_works_on", raising=False
    )


@pytest.mark.usefixtures("old_sase")
def test_nothing_launches_while_no_bead_can_be_attached() -> None:
    assert sase_api.bead_attach_available() is False
    decision = _decide(_analyzer(_call("sase-lk")))
    assert decision.resolved is None
    assert [refusal.message for refusal in decision.refusals] == [OLD_SASE]
    # The previews still say what the recipe asks for.
    assert decision.facts.for_bead == ForBead("sase-lk")


# --------------------------------------------------------------------------- #
# The bead as it is now
# --------------------------------------------------------------------------- #

RUN = _bead("sase-26a", task_type="bob", works_on=WorksOn("sase-lk", "when_done"))
OTHER_RUN = replace(RUN, id="sase-26b", works_on=WorksOn("sase-ab", "never"))
ROWS: list[tuple[str, tuple[StoredBead, ...], str | None]] = [
    ("open", (_bead(),), None),
    ("ready", (_bead(status="ready"),), None),
    ("snoozed", (_bead(status="snoozed"),), None),
    ("missing", (), "no bead sase-lk · check the ID after #for"),
    (
        "closed",
        (_bead(status="closed"),),
        "sase-lk is already closed · reopen it, or remove #for",
    ),
    (
        "epic",
        (_bead(issue_type="plan", tier="epic", task_type=""),),
        "sase-lk is an epic · #for takes a task bead",
    ),
    (
        "closed epic",
        (_bead(issue_type="plan", tier="epic", task_type="", status="closed"),),
        "sase-lk is an epic · #for takes a task bead",
    ),
    (
        "plan",
        (_bead(issue_type="plan", tier="plan", task_type=""),),
        "sase-lk is a plan · #for takes a task bead",
    ),
    (
        "phase",
        (_bead(issue_type="phase", task_type=""),),
        "sase-lk is a phase · #for takes a task bead",
    ),
    (
        "flag",
        (_bead(task_type="flag"),),
        "sase-lk is a flag · #for takes a task bead",
    ),
    (
        "bob bead",
        (_bead(task_type="bob"),),
        "sase-lk belongs to another Bob task · link the tasks instead",
    ),
    (
        "taken",
        (_bead(dependencies=[("sase-lk", "sase-26a")]), RUN),
        "sase-26a is already working on sase-lk · wait, or remove the tag",
    ),
    (
        "taken and waiting",
        (
            _bead(dependencies=[("sase-lk", "sase-zz"), ("sase-lk", "sase-26a")]),
            _bead("sase-zz"),
            RUN,
        ),
        "sase-26a is already working on sase-lk · wait, or remove the tag",
    ),
    (
        "in progress",
        (_bead(status="in_progress"),),
        "sase-lk is in progress · wait, or remove the tag",
    ),
    (
        "a run of a standing task",
        (_bead(task_type="run", works_on=WorksOn("sase-s1", "never")),),
        "sase-lk is a run of a standing task · #for takes a task bead",
    ),
    (
        "claimed",
        (_bead(status="claimed"),),
        "sase-lk is in progress · wait, or remove the tag",
    ),
    (
        "waits",
        (_bead(dependencies=[("sase-lk", "sase-zz")]), _bead("sase-zz")),
        "sase-lk waits for sase-zz · finish that first, or remove the dependency",
    ),
    (
        "waits for the run of another bead",
        (_bead(dependencies=[("sase-lk", "sase-26b")]), OTHER_RUN),
        "sase-lk waits for sase-26b · finish that first, or remove the dependency",
    ),
    (
        "waited, and its runs are over",
        (
            _bead(dependencies=[("sase-lk", "sase-zz"), ("sase-lk", "sase-26a")]),
            _bead("sase-zz", status="closed"),
            replace(RUN, status="closed"),
        ),
        None,
    ),
    (
        "waits for a bead that is gone",
        (_bead(dependencies=[("sase-lk", "sase-gone")]),),
        None,
    ),
]


@pytest.mark.parametrize(
    ("beads", "row"), [row[1:] for row in ROWS], ids=[row[0] for row in ROWS]
)
def test_the_bead_has_to_be_a_free_task(
    beads: tuple[StoredBead, ...], row: str | None
) -> None:
    checked = check_bead(_beads(*beads), _project(SASE), ForBead("sase-lk"))
    assert (checked.refusal.message if checked.refusal else None) == row
    assert (checked.record is None) == (not beads)


def _standing(**changes: Any) -> StoredBead:
    return _bead("sase-s1", task_type="standing", **changes)


@pytest.mark.parametrize(
    ("bead", "keep", "row"),
    [
        (_standing(), True, None),
        (_standing(fields={"resumed_at": "2026-12-28"}), True, None),
        (
            _standing(),
            False,
            "sase-s1 is a standing task and stays open · "
            "write #for(sase-s1, keep=true)",
        ),
        (
            _standing(fields={"paused_at": "2026-12-28", "paused_reason": "secret"}),
            True,
            "standing task sase-s1 is paused · run sase standing resume sase-s1",
        ),
        (
            _standing(status="closed", fields={"paused_at": "2026-12-28"}),
            True,
            "standing task sase-s1 is closed · reopen it, or remove #for",
        ),
    ],
)
def test_a_standing_task_says_why_no_run_may_start(
    bead: StoredBead, keep: bool, row: str | None
) -> None:
    checked = check_bead(_beads(bead), _project(SASE), ForBead("sase-s1", keep))
    assert (checked.refusal.message if checked.refusal else None) == row


def test_a_standing_task_with_an_open_run_is_taken() -> None:
    run = _bead("sase-r7", task_type="run", works_on=WorksOn("sase-s1", "never"))
    bead = _standing(dependencies=[("sase-s1", "sase-r7")])
    named = ForBead("sase-s1", keep=True)
    checked = check_bead(_beads(bead, run), _project(SASE), named)
    assert checked.refusal is not None
    assert checked.refusal.message == (
        "sase-r7 is already working on sase-s1 · wait, or remove the tag"
    )


def test_an_unreadable_store_says_nothing_about_the_bead() -> None:
    beads = _beads(_bead())
    beads.fail_ops = True
    checked = check_bead(beads, _project(SASE), ForBead("sase-lk"))
    assert checked.record is None and checked.refusal is not None
    assert checked.refusal.code == for_bead.LOOKUP_FAILED


def test_what_only_an_update_fixes_comes_last() -> None:
    old, first, bead = Refusal(CANNOT_ATTACH, "o"), Refusal("a", "a"), Refusal("b", "b")
    assert in_order([old, first], bead) == (first, bead, old)
    assert in_order([old]) == (old,) and in_order([], bead) == (bead,)


def test_the_line_is_one_finished_sentence() -> None:
    record = _bead(title="Flaky  under\nload").record()
    assert for_line(ForBead("sase-lk"), record) == (
        "For sase-lk · Flaky under load · closes when done"
    )
    assert for_line(ForBead("sase-lk", keep=True), record).endswith(" · stays open")
    assert for_line(ForBead("sase-lk"), None) == "For sase-lk"


# --------------------------------------------------------------------------- #
# Intake: rows, and one look at the bead
# --------------------------------------------------------------------------- #


@pytest.fixture
def h(tmp_path: Path) -> Iterator[Harness]:
    harness = Harness(tmp_path / "dispatch.sqlite", Clock())
    harness.analyzer = _analyzer(_call("sase-lk"))
    harness.beads = _beads(_bead())
    yield harness
    harness.ledger.close()


def _tag(h: Harness, **changes: Any) -> Any:
    h.start()
    block = present_block("#for:sase-lk\n")
    (task,) = h.vault.add("bob.md", tagged("Fix it", sase_block=block, **changes))
    return task


def _looks(h: Harness) -> int:
    return sum(1 for op, *_rest in h.beads.ops if op == "named")


@pytest.mark.usefixtures("attaches")
@pytest.mark.parametrize(
    ("beads", "row"), [row[1:] for row in ROWS], ids=[row[0] for row in ROWS]
)
def test_each_cause_writes_its_row(
    h: Harness, beads: tuple[StoredBead, ...], row: str | None
) -> None:
    h.beads = _beads(*beads)
    task = _tag(h)
    counts = h.settle().as_counts()
    if row is None:
        assert task.row is None and counts["reserved"] == 1
        (request,) = h.ledger.requests()
        assert request.destination.key == SASE
    else:
        assert task.row == f"⚠️ AGENT: {row}"
        assert counts["reserved"] == 0 and h.ledger.requests() == ()


@pytest.mark.usefixtures("attaches")
def test_a_row_clears_once_its_cause_is_gone(h: Harness) -> None:
    h.beads = _beads(_bead(status="in_progress"))
    task = _tag(h)
    h.settle()
    assert task.row is not None
    h.beads.set_status("sase-lk", "ready")
    counts = h.tick().as_counts()
    assert counts["rows_cleared"] == 1 and counts["reserved"] == 1
    assert task.row is None


@pytest.mark.usefixtures("attaches")
def test_the_bead_is_not_looked_at_after_the_reservation(h: Harness) -> None:
    task = _tag(h)
    h.settle()
    assert _looks(h) == 1
    # From here on the run itself blocks the bead.
    h.beads.get("sase-lk").dependencies.append(("sase-lk", "sase-26a"))
    h.beads.stores[SASE].append(replace(RUN))
    for _ in range(3):
        h.tick()
    assert _looks(h) == 1 and task.row is None


@pytest.mark.usefixtures("old_sase")
def test_a_fine_task_still_waits_for_a_sase_that_can_attach(h: Harness) -> None:
    task = _tag(h)
    assert h.settle().as_counts()["reserved"] == 0
    assert task.row == f"⚠️ AGENT: {OLD_SASE}"


@pytest.mark.usefixtures("old_sase")
def test_a_mistake_shows_before_the_missing_support(h: Harness) -> None:
    h.beads = _beads()
    task = _tag(h)
    h.settle()
    assert task.row == "⚠️ AGENT: no bead sase-lk · check the ID after #for"


@pytest.mark.usefixtures("attaches")
def test_a_task_with_another_problem_never_opens_the_store(h: Harness) -> None:
    task = _tag(h, flags={"recurring": True})
    h.settle()
    assert task.row == "⚠️ AGENT: recurring tasks never dispatch · remove the tag"
    assert _looks(h) == 0


@pytest.mark.usefixtures("attaches")
def test_an_unreadable_store_is_tried_again_without_a_row(h: Harness) -> None:
    h.beads.fail_ops = True
    task = _tag(h)
    assert h.settle().as_counts()["deferred"] == 1
    assert task.row is None
    h.beads.fail_ops = False
    assert h.tick().as_counts()["reserved"] == 1


# --------------------------------------------------------------------------- #
# Scan and preview
# --------------------------------------------------------------------------- #


class _Resolver:
    """Every store is private."""

    def for_stores(self, _project: SaseProject, _stores: Any) -> StoreVisibility:
        return PRIVATE

    def for_project_mode(self, _project: SaseProject, _mode: str) -> StoreVisibility:
        return PRIVATE


def _preview(
    monkeypatch: pytest.MonkeyPatch, beads: FakeBeads | None, *calls: Any
) -> dict[str, Any]:
    import bob_sase.enforcement as enforcement

    monkeypatch.setattr(enforcement, "detect_mode_capabilities", lambda **_kw: READY)
    report: dict[str, Any] = commands._preview_request(
        _line(),
        _projects(),
        _Resolver(),  # type: ignore[arg-type]
        parse_config(MODES, source="test"),
        analyzer=_analyzer(*(calls or (_call("sase-lk"),))),
        beads=beads,
    )
    return report


def _text(report: dict[str, Any]) -> str:
    from io import StringIO

    out = StringIO()
    commands._print_preview(report, (), out)
    return out.getvalue()


@pytest.mark.usefixtures("attaches")
def test_preview_says_which_bead_and_what_becomes_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = "For sase-lk · Flaky under the full parallel lane · closes when done"
    report = _preview(monkeypatch, _beads(_bead(status="ready")))
    assert report["schema_version"] == 1
    assert report["for"] == {
        "bead": "sase-lk",
        "title": "Flaky under the full parallel lane",
        "status": "ready",
        "close": "when_done",
        "line": line,
    }
    assert report["destination_label"] == "→ sase 🔒"
    assert all(row["allowed"] for row in report["modes"].values())
    assert f"  {line}\n" in _text(report)


@pytest.mark.usefixtures("attaches")
def test_preview_refuses_what_intake_would(monkeypatch: pytest.MonkeyPatch) -> None:
    report = _preview(monkeypatch, _beads())
    assert report["for"] == {
        "bead": "sase-lk",
        "title": None,
        "status": None,
        "close": "when_done",
        "line": "For sase-lk",
    }
    for row in report["modes"].values():
        assert not row["allowed"] and not row["arming"]["allowed"]
        assert row["refusal"]["message"] == "no bead sase-lk · check the ID after #for"


@pytest.mark.usefixtures("old_sase")
def test_preview_puts_the_bead_before_the_missing_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def messages(beads: FakeBeads) -> set[str]:
        rows = _preview(monkeypatch, beads)["modes"].values()
        return {row["refusal"]["message"] for row in rows}

    assert messages(_beads(_bead())) == {OLD_SASE}
    assert messages(_beads(_bead(status="closed"))) == {
        "sase-lk is already closed · reopen it, or remove #for"
    }


def test_preview_leaves_the_field_out_without_a_bead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = SaseBlockMacroFacts(name="plan", is_planning_marker=True)
    assert "for" not in _preview(monkeypatch, _beads(_bead()), plan)
    # The mirror preview shares the report and has no use for the bead.
    assert "for" not in _preview(monkeypatch, None)


@pytest.mark.usefixtures("attaches")
def test_scan_looks_at_the_bead_like_intake() -> None:
    def first(beads: FakeBeads) -> str | None:
        (item,) = scan(
            [_line()],
            projects=_projects(),
            config=parse_config(MODES, source="test"),
            visibility=lambda _project: PRIVATE,
            analyzer=_analyzer(_call("sase-lk")),
            beads=beads,
        ).items
        return item.refusals[0].message if item.refusals else None

    assert first(_beads(_bead())) is None
    assert first(_beads()) == "no bead sase-lk · check the ID after #for"


def test_the_fake_reads_like_the_real_store() -> None:
    beads = _beads(_bead(dependencies=[("sase-lk", "sase-zz")]), _bead("sase-zz"))
    found = beads.named_bead(SASE, "sase-lk")
    assert isinstance(found, NamedBead)
    assert [blocker.id for blocker in found.blockers] == ["sase-zz"]
