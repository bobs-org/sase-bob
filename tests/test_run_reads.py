"""One tick reads each bead store once and the agent index once (``RunReads``)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bob_sase import sase_api
from bob_sase.harvest import UNPROVEN, agents_to_follow
from bob_sase.lane import LANE_STAGES
from bob_sase.ledger import Ledger, LedgerState, LiveText, Request, ledger_path
from bob_sase.models import AgentNote
from bob_sase.sase_api import (
    INDEX_READS,
    STORES_FAILED,
    STORES_OPENED,
    AgentLookup,
    DraftResult,
    HostCompletionRecord,
    NoteRead,
    RunReads,
    SaseAgents,
    SaseApiError,
    SaseBeadCancels,
    SaseBeads,
    SaseHostCompletion,
    SaseLauncher,
    SaseResearchClan,
    SaseTaskSwarms,
)
from bob_sase.tick import (
    CANCELS,
    GATES,
    REACTIONS,
    Clients,
    Stage,
    TickContext,
    TickResult,
    run_pass,
    run_tick,
)
from fakes.fake_beads import StoredBead
from fakes.fake_vault import present_block, tagged
from test_harvest import Clock, Harness, _meta, _seed_plan_epic, _seed_plan_phase

# The harness's own fixtures: this host's name, and one world.
from test_harvest import _host as _host
from test_sase_api import _draft, _opener_for
from test_sase_api import store as store

S = LedgerState
BOB_CLI = "gh_bobs-org__bob-cli"
SASE = "gh_sase-org__sase"


@dataclass
class Sase:
    """The fakes of a :class:`Harness` behind the real sase clients.

    A test sees every store opening and every read of the agent index.
    """

    h: Harness
    broken: set[str] = field(default_factory=set)
    opened: list[str] = field(default_factory=list)
    index_reads: list[tuple[list[str], list[str]]] = field(default_factory=list)
    swarm_reads: list[list[str]] = field(default_factory=list)
    lookups: list[str] = field(default_factory=list)
    #: What sase says of a bead's task swarm.
    swarms: dict[str, Any] = field(default_factory=dict)

    @contextmanager
    def open_store(self, project: str) -> Iterator[tuple[Path, Path, Any]]:
        self.opened.append(project)
        if project in self.broken:
            raise SaseApiError("bead_store", RuntimeError("injected"))
        yield Path(project), Path(project), None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import sase.agent.host_completion as host_completion

        monkeypatch.setattr(sase_api, "all_issues_in_store", self.all_issues)
        monkeypatch.setattr(sase_api, "close_in_store", self.close)
        monkeypatch.setattr(sase_api, "_schedule_convergence", lambda _project: None)
        monkeypatch.setattr(host_completion, "observe", self.observe, raising=False)
        monkeypatch.setattr(host_completion, "lookup", self.completion)

    def all_issues(self, checkout: Path) -> list[Any]:
        return [_issue(bead) for bead in self.h.beads.stores.get(checkout.name, [])]

    def close(
        self,
        checkout: Path,
        bead_id: str,
        *,
        reason: str,
        withdrawal: Request | None = None,
        operation_context: Any | None = None,
    ) -> Any:
        return self.h.beads.close(
            checkout.name, bead_id, reason=reason, withdrawal=withdrawal
        )

    def named(self, name: str) -> Any:
        found = self.h.agents.by_name.get(name, AgentLookup()).agent
        if found is None:
            return None
        return SimpleNamespace(
            name=found.name,
            artifacts_dir=str(found.artifacts_dir or ""),
            is_done=found.is_done,
            outcome=found.outcome,
        )

    def completion(self, name: str) -> Any:
        from sase.agent.host_completion import HostCompletion

        self.lookups.append(name)
        record = self.h.host_completion.records.get(name)
        return None if record is None else HostCompletion(**vars(record))

    def observe(self, names: Any = (), *, clans: Any = (), swarms: Any = ()) -> Any:
        self.index_reads.append((list(names), list(clans)))
        self.swarm_reads.append(list(swarms))
        agents = {}
        for name in names:
            seeded = self.h.agents.by_name.get(name, AgentLookup())
            agents[name] = SimpleNamespace(
                agent=self.named(name),
                alive=seeded.live_count > 0,
                completion=self.completion(name),
                unavailable=seeded.unavailable,
            )
        return SimpleNamespace(
            agents=agents,
            clans=dict.fromkeys(clans),
            swarms={bead: self.swarms.get(bead) for bead in swarms},
        )

    def tick(self, **kwargs: Any) -> TickResult:
        h = self.h
        return run_tick(
            h.config,
            bob=h.vault,
            directory=h.directory,
            beads=SaseBeads(open_store=self.open_store),
            gates=h.gates,
            launcher=h.launcher,
            agents=SaseAgents(),
            notifier=h.notifier,
            admission=h.admission,
            plan_support=h.plan_support,
            research_support=h.research_support,
            clock=h.clock,
            **kwargs,
        )


def _issue(bead: StoredBead) -> Any:
    from sase.bead.model import (
        BeadReturn,
        Issue,
        IssueType,
        Resolution,
        ReturnOutcome,
        Status,
    )

    recorded = None
    if bead.return_record is not None:
        recorded = BeadReturn(
            outcome=ReturnOutcome(bead.return_record.outcome),
            summary=bead.return_record.summary,
            verify=bead.return_record.verify,
            recorded_by=bead.return_record.recorded_by or "worker",
            recorded_at="2026-12-29T11:00:00Z",
            evidence=tuple(bead.return_record.evidence),
            no_evidence=bead.return_record.no_evidence,
            answer_digest=bead.return_record.answer_digest,
            run=bead.return_record.run,
        )
    return Issue(
        id=bead.id,
        title=bead.title,
        status=Status(bead.status),
        issue_type=IssueType(bead.issue_type),
        parent_id=bead.parent_id,
        assignee=bead.assignee or "",
        description=bead.description,
        external_ref=bead.external_ref,
        task_type=bead.task_type,
        task_type_fields=dict(bead.fields),
        model=bead.model,
        resolution=Resolution(bead.resolution) if bead.resolution else None,
        return_record=recorded,
    )


@pytest.fixture
def sase(monkeypatch: pytest.MonkeyPatch) -> Iterator[Sase]:
    h = Harness(ledger_path(), Clock())
    world = Sase(h)
    world.install(monkeypatch)
    yield world
    h.ledger.close()


def _five_live(sase: Sase, tmp_path: Path) -> list[Request]:
    """Three launched requests in one project and two in another, all running.

    One of them is a plan whose epic has an open phase, a closed one and a land agent.
    """
    h = sase.h
    h.block.update({"enforcement": {"enabled": True}, "modes": {"plan": True}})
    h.intake(advance=0)
    plan = present_block("#plan\n")
    h.vault.add("bob.md", tagged("Water"), tagged("Weed"))
    h.vault.add("bob.md", tagged("Plan the beds", sase_block=plan))
    h.vault.add("sase.md", tagged("Sow"), tagged("Rake"), project="sase")
    h.intake()
    h.intake()
    h.draft_and_claim()
    requests = [
        h.to_launching(request, acked=True) for request in h.ledger.requests(S.CLAIMED)
    ]
    assert [request.destination.key for request in requests].count(BOB_CLI) == 3
    assert [request.destination.key for request in requests].count(SASE) == 2
    for request in requests:
        _run(sase, str(request.bead_id), tmp_path)
    (planned,) = [request for request in requests if request.mode == "plan"]
    epic = _seed_plan_epic(h, planned, status="in_progress")
    phase = _seed_plan_phase(h, planned, epic, ident="1")
    _seed_plan_phase(h, planned, epic, ident="2", status="closed", resolution="done")
    _run(sase, phase.id, tmp_path)
    return requests


def _run(sase: Sase, name: str, tmp_path: Path) -> None:
    arts = _meta(tmp_path / name)
    sase.h.agents.seed(name, is_live=True, artifacts_dir=arts)
    sase.h.host_completion.seed(name, "running")


def _cards(sase: Sase, project: str) -> dict[str, Any]:
    vault = sase.h.vault
    return {
        bead.id: (vault.note(bead.id), vault.facts(bead.id))
        for bead in sase.h.beads.stores[project]
        if bead.id in vault.claims
    }


# --------------------------------------------------------------------------- #
# One run
# --------------------------------------------------------------------------- #


def test_five_live_requests_in_two_projects_cost_two_stores_and_one_index_read(
    sase: Sase, tmp_path: Path
) -> None:
    requests = _five_live(sase, tmp_path)
    result = sase.tick()
    assert result.outcome == "ok" and result.errors == ()
    assert sorted(sase.opened) == [BOB_CLI, SASE]
    ((names, clans),) = sase.index_reads
    (planned,) = [request for request in requests if request.mode == "plan"]
    epic = f"{planned.bead_id}.1"
    # The closed phase needs no lookup.
    assert set(names) == {
        *(str(request.bead_id) for request in requests),
        f"{epic}.1",
        f"{epic}.land",
    }
    assert clans == []
    assert result.reads == {STORES_OPENED: 2, STORES_FAILED: 0, INDEX_READS: 1}
    for request in requests:
        assert sase.h.vault.note(str(request.bead_id))[0] == "running"
        assert sase.h.vault.facts(str(request.bead_id))["model"] == "opus"


@pytest.mark.parametrize("broken", [False, True])
def test_who_read_a_note_is_asked_while_the_store_is_open_anyway(
    sase: Sase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: bool
) -> None:
    monkeypatch.setattr(sase_api, "task_updates_available", lambda: True)
    asked: list[tuple[str, str]] = []
    gone = ""

    def reads(beads_dir: Path, notes: Any) -> dict[str, NoteRead]:
        ((bead, note_ids),) = notes.items()
        asked.append((beads_dir.name, bead))
        if bead == gone:
            raise SaseApiError("bead_store", KeyError(bead))
        return dict.fromkeys(note_ids, NoteRead(read=True))

    monkeypatch.setattr(sase_api, "note_reads_in_store", reads)
    requests = _five_live(sase, tmp_path)
    h = sase.h
    h.block["live_updates"] = {"enabled": True}
    told = [request for request in requests if request.mode != "plan"]
    for request in told:
        h.ledger.save_live_text(LiveText(request.request_id, checked_at=h.clock()))
        h.ledger.record_live_notes(request.request_id, [f"{request.bead_id}-n1"])
    if broken:
        gone = str(told[0].bead_id)
    result = sase.tick()
    assert result.errors == ()
    assert result.counts["changes_read"] == len(told) - int(broken)
    # The bead that is gone is asked for once more, and hides no other.
    home = told[0].destination.key
    assert sorted(sase.opened) == sorted([BOB_CLI, SASE, *([home] if broken else [])])
    beads = [(request.destination.key, str(request.bead_id)) for request in told]
    assert sorted(asked) == sorted([*beads, *(beads[:1] if broken else [])])


def test_the_run_reads_give_the_same_cards_as_a_read_for_each_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dead and missing agents too, not only the running ones."""
    cards = []
    for shared in (True, False):
        with _world(tmp_path / str(shared), monkeypatch) as sase:
            requests = _five_live(sase, tmp_path / str(shared) / "runs")
            dead, missing = [
                str(request.bead_id) for request in requests if request.mode != "plan"
            ][:2]
            sase.h.agents.seed(dead, artifacts_dir=tmp_path / "gone")
            sase.h.host_completion.seed(dead, "settled", recovery="none")
            del sase.h.agents.by_name[missing]
            sase.h.host_completion.miss(missing)
            if shared:
                sase.tick()
                assert len(sase.opened) == 2
            else:
                sase.h.harvest()
                assert sase.opened == []  # straight from the fakes
            cards.append({p: _cards(sase, p) for p in (BOB_CLI, SASE)})
            assert sase.h.vault.note(dead)[0] == "failed"
            assert sase.h.vault.note(missing)[0] == "claimed"
    assert cards[0] == cards[1]


@contextmanager
def _world(home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Sase]:
    monkeypatch.setenv("SASE_HOME", str(home))
    h = Harness(ledger_path(), Clock())
    try:
        sase = Sase(h)
        sase.install(monkeypatch)
        yield sase
    finally:
        h.ledger.close()


def test_a_broken_store_leaves_the_other_projects_harvest_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cards = []
    for broken in (set[str](), {SASE}):
        home = tmp_path / str(len(broken))
        with _world(home, monkeypatch) as sase:
            _five_live(sase, tmp_path / "runs")
            sase.broken = broken
            result = sase.tick()
            cards.append(_cards(sase, BOB_CLI))
            # The broken one is tried once, not once for each request.
            assert sorted(sase.opened) == [BOB_CLI, SASE]
            assert result.reads[STORES_FAILED] == len(broken)
            assert result.reads[INDEX_READS] == 1
            assert "harvest" in result.stages and result.errors == ()
    assert cards[0] == cards[1]
    assert {note[0] for note, _facts in cards[0].values()} == {"running"}


def test_a_write_in_one_stage_is_visible_in_the_next(
    sase: Sase, tmp_path: Path
) -> None:
    requests = _five_live(sase, tmp_path)
    ids = {request.destination.key: str(request.bead_id) for request in requests}
    seen: list[tuple[str, str]] = []

    def look(ctx: TickContext) -> dict[str, int]:
        for project, bead_id in ids.items():
            bead = ctx.beads.bead(project, bead_id)
            assert bead is not None
            seen.append((project, bead.status))
        return {}

    def close(ctx: TickContext) -> dict[str, int]:
        ctx.beads.close(BOB_CLI, ids[BOB_CLI], reason="no longer needed")
        return {}

    stages = tuple(
        Stage(name, run, intake=False)
        for name, run in (("before", look), ("write", close), ("after", look))
    )
    result = sase.tick(stages=stages)
    assert result.errors == ()
    assert seen == [
        (BOB_CLI, "open"),
        (SASE, "open"),
        (BOB_CLI, "closed"),
        (SASE, "open"),
    ]
    # One opening each, one for the write, and one to read what it wrote.
    assert sase.opened == [BOB_CLI, SASE, BOB_CLI, BOB_CLI]


def test_the_next_run_reads_everything_again(sase: Sase, tmp_path: Path) -> None:
    requests = _five_live(sase, tmp_path)
    beads = SaseBeads(open_store=sase.open_store)
    first, second = beads.for_run(RunReads()), beads.for_run(RunReads())
    bead_id = str(requests[0].bead_id)
    project = requests[0].destination.key
    before = first.bead(project, bead_id)
    sase.h.beads.set_status(bead_id, "in_progress")
    after = second.bead(project, bead_id)
    assert before is not None and after is not None
    assert (before.status, after.status) == ("open", "in_progress")
    # The clients a caller passed in keep nothing, so each tick starts over.
    sase.opened.clear()
    for _ in range(2):
        sase.tick()
    assert sorted(sase.opened) == [BOB_CLI, BOB_CLI, SASE, SASE]
    assert len(sase.index_reads) == 2


def test_an_agent_that_starts_during_the_run_still_proves_its_launch(
    sase: Sase, tmp_path: Path
) -> None:
    """The last look before an ``unproven`` alert is a new read, not the run's copy."""
    h = sase.h
    request = h.to_launching(h.claim("Water")[0])
    bead_id = str(request.bead_id)
    real_observe = sase.observe

    def observe(names: Any = (), *, clans: Any = ()) -> Any:
        found = real_observe(names, clans=clans)
        _run(sase, bead_id, tmp_path)  # it starts just after the first read
        return found

    import sase.agent.host_completion as host_completion

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(host_completion, "observe", observe, raising=False)
        result = sase.tick()
    # One for the run, and one for the last look.
    assert result.reads[INDEX_READS] == 2
    assert h._req(request.request_id).state is S.LAUNCHED
    assert h.vault.note(bead_id) == ("running", "")
    assert h.notifier.posts == []


def test_an_agent_that_never_starts_is_unproven_after_one_more_look(
    sase: Sase,
) -> None:
    h = sase.h
    request = h.to_launching(h.claim("Water")[0])
    assert sase.tick().reads[INDEX_READS] == 2
    assert h._req(request.request_id).reason == UNPROVEN
    # Held now, so later ticks do not look twice.
    assert sase.tick().reads[INDEX_READS] == 1


def test_an_unreadable_last_look_leaves_the_launch_for_the_next_tick(
    sase: Sase, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = sase.h
    request = h.to_launching(h.claim("Water")[0])
    all_issues = sase.all_issues

    def once(checkout: Path) -> list[Any]:
        sase.broken = {BOB_CLI}  # the store cannot be opened a second time
        return all_issues(checkout)

    monkeypatch.setattr(sase_api, "all_issues_in_store", once)
    sase.tick()
    assert h._req(request.request_id).state is S.LAUNCHING
    assert h.notifier.posts == []


def test_a_dropped_card_keeps_a_bead_whose_agent_just_started(
    sase: Sase, tmp_path: Path
) -> None:
    """The drop would close the bead, so it looks again before it does."""
    h = sase.h
    request = h.claim("Water")[0]
    bead_id = str(request.bead_id)
    h.vault.claims[bead_id]["state"] = "dropped"

    def start(ctx: TickContext) -> dict[str, int]:
        assert ctx.agents.lookup(bead_id).agent is None
        assert ctx.beads.bead(BOB_CLI, bead_id) is not None
        _run(sase, bead_id, tmp_path)
        return {}

    result = sase.tick(stages=(Stage("start", start, intake=False), REACTIONS))
    assert result.errors == ()
    assert h._req(request.request_id).state is S.DROPPED
    assert h.beads.get(bead_id).status == "open"


def test_a_launch_checks_the_bead_as_it_is_now(sase: Sase) -> None:
    """A bead that closes after the run first read it must not launch."""
    h = sase.h
    request = h.claim("Water")[0]
    bead_id = str(request.bead_id)
    rid = request.request_id
    h.ledger.transition(rid, expect=S.CLAIMED, to=S.GATED, gate_request_id="gate-1")
    h.ledger.transition(rid, expect=S.GATED, to=S.LAUNCHING)
    assert h._req(rid).approved

    def close_elsewhere(ctx: TickContext) -> dict[str, int]:
        assert ctx.beads.bead(BOB_CLI, bead_id) is not None
        h.beads.close(BOB_CLI, bead_id, reason="closed by hand")
        return {}

    sase.tick(stages=(Stage("close", close_elsewhere, intake=False), GATES))
    assert h.launcher.submits == []
    assert h._req(rid).state is S.HELD


def test_an_older_sase_answers_the_same_one_lookup_at_a_time(
    sase: Sase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.agent.host_completion as host_completion
    import sase.agent.names._lookup_named as names

    requests = _five_live(sase, tmp_path)
    monkeypatch.delattr(host_completion, "observe")
    monkeypatch.setattr(
        names, "find_named_agent", lambda name, **_kwargs: sase.named(name)
    )
    monkeypatch.setattr(sase_api, "_process_alive", lambda _artifacts: True)
    result = sase.tick()
    assert result.errors == ()
    assert result.reads[STORES_OPENED] == 2
    assert result.reads[INDEX_READS] >= 2 * len(requests)
    for request in requests:
        assert sase.h.vault.note(str(request.bead_id))[0] == "running"


def test_the_tick_reports_times_and_reads_without_any_title(
    sase: Sase, tmp_path: Path
) -> None:
    from bob_sase.harvest import load_last_tick

    _five_live(sase, tmp_path)
    result = sase.tick()
    assert list(result.stage_ms) == ["look", "report", *result.stages]
    assert all(type(ms) is int and ms >= 0 for ms in result.stage_ms.values())
    fields = result.summary_fields()
    for name in ("look", "report", *result.stages):
        assert fields[f"{name}_ms"] == result.stage_ms[name]
    assert (fields[STORES_OPENED], fields[INDEX_READS]) == (2, 1)
    assert list(fields)[-1] == "errors"
    wire = result.to_json()
    assert wire["reads"] == dict(result.reads)
    assert wire["stage_ms"] == dict(result.stage_ms)
    last = load_last_tick(sase.h.ledger)
    assert last is not None
    assert last["reads"] == wire["reads"] and last["stage_ms"] == wire["stage_ms"]
    shown = f"{fields} {wire} {last}"
    for title in ("Water", "Weed", "Plan the beds", "Sow", "Rake"):
        assert title not in shown


def test_a_stage_that_fails_is_still_timed(sase: Sase) -> None:
    def fail(_ctx: TickContext) -> dict[str, int]:
        raise SaseApiError("bead_show")

    result = sase.tick(stages=(Stage("broken", fail, intake=False),))
    assert result.outcome == "failed"
    assert list(result.stage_ms) == ["report", "broken"]


# --------------------------------------------------------------------------- #
# Which agents a run reads together
# --------------------------------------------------------------------------- #


def test_only_requests_that_harvest_follows_are_read(
    sase: Sase, tmp_path: Path
) -> None:
    h = sase.h
    requests = _five_live(sase, tmp_path)
    direct = [request for request in requests if request.mode != "plan"]
    finished, gone, research, plain = direct
    h.ledger.transition(finished.request_id, expect=S.LAUNCHED, to=S.REVIEW)
    h.ledger.transition(gone.request_id, expect=S.LAUNCHED, to=S.DROPPED)
    h.ledger._conn.execute(
        "UPDATE requests SET mode = 'research' WHERE request_id = ?",
        (research.request_id,),
    )
    h.beads.get(str(research.bead_id)).assignee = "research.beds.final"
    notes = [
        SimpleNamespace(
            agent=agent,
            stem=agent,
            origin=origin,
            is_active=active,
            is_logged=False,
        )
        for agent, origin, active in (
            ("bound.1", "manual", True),
            ("bound.over", "manual", False),
            ("dispatched", "dispatch", True),
        )
    ]
    names, clans, swarms = agents_to_follow(h.ledger, h.beads, _notes(notes))
    assert swarms == set()
    (planned,) = [request for request in requests if request.mode == "plan"]
    epic = f"{planned.bead_id}.1"
    assert names == {
        # What it can be called before anything records its owner.
        f"{research.bead_id}.final",
        f"research.{research.bead_id}.final",
        "research.beds.final",
        str(plain.bead_id),
        str(planned.bead_id),
        f"{epic}.1",
        f"{epic}.land",
        "bound.1",
    }
    assert clans == {"research.beds"}


def _notes(notes: list[Any]) -> list[AgentNote]:
    return notes


def test_agents_to_follow_includes_returning_agent_from_run(
    sase: Sase, tmp_path: Path
) -> None:
    from bob_sase.sase_api import BeadReturnFacts

    h = sase.h
    requests = _five_live(sase, tmp_path)
    direct = [request for request in requests if request.mode != "plan"]
    failed, hand, same_session, active = direct

    h.ledger.transition(
        failed.request_id, expect=S.LAUNCHED, to=S.FAILED, reason="run failed"
    )
    h.beads.get(str(failed.bead_id)).return_record = BeadReturnFacts(
        outcome="done",
        summary="Rescued",
        verify="Checked",
        evidence=("abc1234",),
        recorded_by="rescue-failed",
        run="20261229110000",
    )
    # Manual return without run is not followed.
    h.beads.get(str(hand.bead_id)).return_record = BeadReturnFacts(
        outcome="done",
        summary="Manual",
        verify="Checked",
        evidence=("abc1234",),
        recorded_by="bryan",
        run=None,
    )
    # Same-session later turn is already covered by the recorded worker.
    h.beads.get(str(same_session.bead_id)).return_record = BeadReturnFacts(
        outcome="done",
        summary="Same",
        verify="Checked",
        evidence=("abc1234",),
        recorded_by=f"{same_session.bead_id}--3",
        run="20261229110100",
    )
    # Active request returned by a second agent is followed too.
    h.beads.get(str(active.bead_id)).return_record = BeadReturnFacts(
        outcome="done",
        summary="Rescued live",
        verify="Checked",
        evidence=("abc1234",),
        recorded_by="rescue-active",
        run="20261229110200",
    )

    names, _clans, _swarms = agents_to_follow(h.ledger, h.beads)
    assert "rescue-failed" in names
    assert "rescue-active" in names
    assert "bryan" not in names
    assert f"{same_session.bead_id}--3" not in names


def test_returning_agent_is_read_in_the_same_single_index_read(
    sase: Sase, tmp_path: Path
) -> None:
    from bob_sase.sase_api import BeadReturnFacts

    h = sase.h
    requests = _five_live(sase, tmp_path)
    direct = [request for request in requests if request.mode != "plan"]
    failed = direct[0]
    bead_id = str(failed.bead_id)

    h.ledger.transition(
        failed.request_id, expect=S.LAUNCHED, to=S.FAILED, reason="run failed"
    )
    h.vault.set_note_state(bead_id, "failed", "run failed")
    h.ledger.annotate(
        failed.request_id,
        expect=S.FAILED,
        note_state="failed",
        note_reason="run failed",
    )
    h.host_completion.seed(bead_id, "failed", outcome="killed", recovery="none")
    arts = _meta(tmp_path / "rescue", bead_id=bead_id)
    h.agents.seed("rescue", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "settled", outcome="completed")
    h.beads.close_done(
        bead_id,
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Rescued in one read",
            verify="Checked",
            evidence=("abc1234",),
            recorded_by="rescue",
            run="20261229110000",
        ),
    )

    result = sase.tick()
    assert result.errors == ()
    assert result.reads[INDEX_READS] == 1
    assert h._req(failed.request_id).state is S.REVIEW
    assert h.vault.note(bead_id) == ("review", "")


def test_a_forecast_that_fails_costs_reads_but_no_answer(sase: Sase) -> None:
    sase.h.agents.seed("one", is_live=True)
    sase.h.agents.seed("two", is_done=True)
    reads = RunReads()

    def forecast() -> Any:
        raise RuntimeError("injected")

    reads.read_together(forecast)
    agents = SaseAgents().for_run(reads)
    assert agents.lookup("one").live_count == 1
    assert agents.lookup("two").agent is not None
    assert agents.lookup(" one ").live_count == 1
    assert [names for names, _clans in sase.index_reads] == [["one"], ["two"]]


def test_an_unreadable_index_proves_nothing(
    sase: Sase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.agent.host_completion as host_completion

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("injected")

    monkeypatch.setattr(host_completion, "observe", broken, raising=False)
    reads = RunReads()
    assert SaseAgents().for_run(reads).lookup("one").unavailable
    unknown = HostCompletionRecord("unknown")
    assert SaseHostCompletion().for_run(reads).lookup("one") == unknown
    clan = SaseResearchClan().for_run(reads).lookup_clan("research.beds")
    assert clan is not None and clan.lead == unknown
    # The two agent lookups shared a read; the clan was not known to be wanted.
    assert reads.counts[INDEX_READS] == 2


# --------------------------------------------------------------------------- #
# What makes a run read a project again
# --------------------------------------------------------------------------- #


def _read(beads: SaseBeads, project: str = BOB_CLI) -> None:
    beads.issue_tree(project)


def test_a_write_that_fails_may_have_written(sase: Sase) -> None:
    beads = SaseBeads(open_store=sase.open_store).for_run(RunReads())
    _read(beads)
    with pytest.raises(SaseApiError):
        beads.close(BOB_CLI, "bob-cli-9", reason="missing")
    _read(beads)
    _read(beads)
    assert sase.opened == [BOB_CLI] * 3


@pytest.mark.parametrize(("added", "openings"), [(0, 2), (1, 3)])
def test_late_links_that_add_nothing_keep_what_was_read(
    sase: Sase, monkeypatch: pytest.MonkeyPatch, added: int, openings: int
) -> None:
    from bob_sase.sase_api import LateLinks, LateResult

    result = LateResult(
        linked=frozenset(), noted=True, links_added=added, notes_added=0
    )
    monkeypatch.setattr(
        sase_api, "add_late_links_in_store", lambda *_args, **_kwargs: result
    )
    beads = SaseBeads(open_store=sase.open_store).for_run(RunReads())
    _read(beads)
    beads.add_late_links(BOB_CLI, "bob-cli-1", LateLinks())
    _read(beads)
    assert len(sase.opened) == openings


def test_a_launch_and_a_cancel_forget_only_their_own_project(
    sase: Sase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.task_launch as task_launch

    monkeypatch.setattr(
        task_launch,
        "submit_task_launch_for_project",
        lambda *_args, **_kwargs: SimpleNamespace(proc_id="proc-1", status="running"),
    )
    reads = RunReads()
    beads = SaseBeads(open_store=sase.open_store).for_run(reads)
    _read(beads)
    _read(beads, SASE)
    SaseLauncher().for_run(reads).submit(BOB_CLI, "bob-cli-1")
    _read(beads)
    _read(beads, SASE)
    assert sase.opened == [BOB_CLI, SASE, BOB_CLI]
    sase.opened.clear()
    sase.broken = {SASE}
    with pytest.raises(SaseApiError):
        SaseBeadCancels(open_store=sase.open_store).for_run(reads).cancel(
            SASE, "sase-1", reason="canceled", seconds=1
        )
    sase.broken = set()
    _read(beads)
    _read(beads, SASE)
    assert sase.opened == [SASE, SASE]
    assert reads.counts[STORES_OPENED] == 5


# --------------------------------------------------------------------------- #
# Against the installed sase
# --------------------------------------------------------------------------- #


@pytest.mark.contract
def test_a_run_reads_a_real_store_as_single_calls_do(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sase_api, "_schedule_convergence", lambda _project: None)
    with _opener_for(store) as (opener, calls):
        single = SaseBeads(open_store=opener)
        beads = single.for_run(RunReads())
        draft = _draft()
        empty = beads.draft("p", draft.external_ref, None)
        assert empty == DraftResult()
        created = beads.draft("p", draft.external_ref, draft).created
        assert created is not None
        calls.clear()
        found = beads.draft("p", draft.external_ref, None)
        assert [match.id for match in found.matches] == [created.id]
        assert found == single.draft("p", draft.external_ref, None)
        assert beads.bead("p", created.id) == single.bead("p", created.id)
        assert beads.bead("p", "nobody-1") is None
        assert beads.issues("p") == single.issues("p")
        assert beads.issue_tree("p") == single.issue_tree("p")
        assert calls == ["p"] * 5  # one for the run, four for the single calls
        beads.assign_in_progress("p", created.id, assignee="worker-1")
        after = beads.bead("p", created.id)
        assert after is not None and after.assignee == "worker-1"
        beads.close("p", created.id, reason="done with it")
        closed = beads.bead("p", created.id)
        assert closed is not None and closed.is_closed
        assert closed == single.bead("p", created.id)


@pytest.mark.contract
def test_the_installed_sase_looks_many_agents_up_together() -> None:
    from sase.agent.host_completion import observe

    found = observe(["nobody-1", "nobody-2"], clans=["research.nobody"])
    assert set(found.agents) == {"nobody-1", "nobody-2"}
    reads = RunReads()
    agents = SaseAgents()
    assert agents.for_run(reads).lookup("nobody-1") == agents.lookup("nobody-1")
    completion = SaseHostCompletion()
    assert completion.for_run(reads).lookup("nobody-1") == completion.lookup("nobody-1")
    clans = SaseResearchClan()
    scoped = clans.for_run(reads).lookup_clan("research.nobody")
    assert scoped == clans.lookup_clan("research.nobody")
    assert reads.counts[INDEX_READS] == 2


# --------------------------------------------------------------------------- #
# Task swarms
# --------------------------------------------------------------------------- #


def _status(bead_id: str, **verdicts: str) -> Any:
    from sase.agent._host_completion_types import TaskSwarmMember
    from sase.agent.host_completion import HostCompletion, TaskSwarmStatus

    members = {
        f"{bead_id}.{name}": TaskSwarmMember(
            f"{bead_id}.{name}", f"{bead_id}.{name}.r1", HostCompletion(verdict)
        )
        for name, verdict in verdicts.items()
    }
    return TaskSwarmStatus(bead_id, f"{bead_id}.land", members)


def test_a_task_swarm_is_part_of_the_one_index_read(sase: Sase) -> None:
    reads = RunReads()
    sase.swarms["b-1"] = _status("b-1", opus="running", land="unknown")
    reads.read_together(lambda: (("b-1.land",), (), ("b-1", "b-2")))
    swarms = SaseTaskSwarms().for_run(reads)
    found = swarms.lookup("b-1")
    assert found is not None and found.owner_name == "b-1.land"
    member = found.members["b-1.opus"]
    assert (member.agent_name, member.completion.verdict) == ("b-1.opus.r1", "running")
    assert swarms.lookup("b-2") is None
    assert sase.index_reads == [(["b-1.land"], [])]
    assert sase.swarm_reads == [["b-1", "b-2"]]

    reads.forget_swarm("b-1")
    sase.swarms["b-1"] = _status("b-1", opus="settled", land="running")
    again = swarms.lookup("b-1")
    assert again is not None
    assert again.members["b-1.opus"].completion.verdict == "settled"
    assert reads.counts[INDEX_READS] == 2


def test_an_unreadable_index_makes_every_task_swarm_unreadable(
    sase: Sase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.agent.host_completion as host_completion

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("index busy")

    monkeypatch.setattr(host_completion, "observe", broken)
    monkeypatch.setattr(host_completion, "lookup_task_swarm", broken)
    for swarms in (SaseTaskSwarms(), SaseTaskSwarms().for_run(RunReads())):
        found = swarms.lookup("b-1")
        assert found is not None and found.unreadable


def test_a_sase_that_cannot_look_a_swarm_up_is_not_asked(
    sase: Sase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.agent.host_completion as host_completion

    monkeypatch.delattr(host_completion, "lookup_task_swarm")
    assert not sase_api.task_swarm_lookup_present()
    # A swarm that nobody could follow never launches.
    assert not sase_api._task_swarm_planner_present()
    reads = RunReads()
    reads.read_together(lambda: (("b-1.land",), (), ("b-1",)))
    assert SaseTaskSwarms().for_run(reads).lookup("b-1") is None
    SaseAgents().for_run(reads).lookup("b-1.land")
    assert sase.index_reads == [(["b-1.land"], [])] and sase.swarm_reads == [[]]


# --------------------------------------------------------------------------- #
# A lane beside the tick
# --------------------------------------------------------------------------- #


def _lane_pass(
    sase: Sase, *, stages: tuple[Stage, ...] = LANE_STAGES, beads: Any = None
) -> TickResult:
    """One pass of the short lane, whose reads the tick's counts leave out."""
    h = sase.h
    clients = Clients(
        bob=h.vault,
        directory=h.directory,
        beads=h.beads if beads is None else beads,
        gates=h.gates,
        launcher=h.launcher,
        agents=h.agents,
        notifier=h.notifier,
        host_completion=h.host_completion,
        admission=h.admission,
    )
    return run_pass(
        h.config,
        clients,
        stages=stages,
        clock=h.clock,
        wait_seconds=5,
        record_as="last_lane",
        trust_unlinked=True,
    )


def _in_first_loan(
    monkeypatch: pytest.MonkeyPatch, act: Callable[[], object]
) -> list[object]:
    """Run ``act`` once harvest has read the index and before it has the lock back."""
    lend = Ledger.lent
    did: list[object] = []

    @contextmanager
    def lent(ledger: Ledger, wait_seconds: Any) -> Iterator[set[str]]:
        with lend(ledger, wait_seconds) as changed:
            yield changed
            if not did:
                did.append(None)
                did[0] = act()

    monkeypatch.setattr(Ledger, "lent", lent)
    return did


def test_a_lane_that_changes_nothing_costs_the_tick_no_other_read(
    sase: Sase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its pass sees to the grants of all five, and none of them is news."""
    monkeypatch.setattr(sase_api, "bead_cancel_available", lambda: True)
    h = sase.h
    requests = _five_live(sase, tmp_path)
    for request in requests:
        row = h.admission.grant(
            project=request.destination.key,
            bead_id=str(request.bead_id),
            request_id=request.request_id,
            generation=request.generation,
        )
        h.ledger.annotate(
            request.request_id,
            expect=S.LAUNCHED,
            grant_state=row["state"],
            granted_at=datetime.fromtimestamp(row["granted_at"], tz=UTC),
        )
    reads_before: list[int] = []

    def lane() -> TickResult:
        reads_before.append(len(sase.index_reads))
        h.clock.advance(seconds=20)
        return _lane_pass(sase)

    did = _in_first_loan(monkeypatch, lane)
    result = sase.tick()
    (passed,) = did
    assert isinstance(passed, TickResult) and passed.errors == ()
    assert "gates" in passed.stages and reads_before == [1]
    assert result.outcome == "ok" and result.errors == ()
    assert result.reads == {STORES_OPENED: 2, STORES_FAILED: 0, INDEX_READS: 1}
    assert sorted(sase.opened) == [BOB_CLI, SASE]
    for request in requests:
        assert h.vault.note(str(request.bead_id))[0] == "running"
        assert h.vault.facts(str(request.bead_id))["model"] == "opus"


def test_what_the_lane_did_change_is_read_again_in_one_go(
    sase: Sase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = _five_live(sase, tmp_path)

    def touch() -> None:
        for request in requests:
            sase.h.ledger.annotate(
                request.request_id, expect=S.LAUNCHED, launch_proc_id="proc-2"
            )

    _in_first_loan(monkeypatch, touch)
    result = sase.tick()
    assert result.errors == () and result.reads[INDEX_READS] == 2
    assert {str(request.bead_id) for request in requests} <= set(sase.index_reads[1][0])


def test_forgotten_agents_and_swarms_share_the_next_read(sase: Sase) -> None:
    reads = RunReads()
    sase.swarms["b-1"] = _status("b-1", opus="running")
    names = ("one", "two", "three")
    reads.read_together(lambda: (names, (), ("b-1", "b-2")))
    agents, swarms = SaseAgents().for_run(reads), SaseTaskSwarms().for_run(reads)
    assert agents.lookup("one").agent is None and swarms.lookup("b-2") is None
    assert reads.counts[INDEX_READS] == 1

    for name in ("one", "two", "never read"):
        reads.forget_agent(name)
    reads.forget_swarm("b-2")  # known to be missing, which can change, too
    for name in ("one", "two"):
        sase.h.agents.seed(name, is_live=True)
    sase.swarms["b-2"] = _status("b-2", opus="running")
    assert agents.lookup("two").agent is not None
    assert agents.lookup("one").agent is not None
    assert swarms.lookup("b-2") is not None
    assert reads.counts[INDEX_READS] == 2
    assert sase.index_reads[1] == (["one", "two"], [])
    assert sase.swarm_reads[1] == ["b-2"]

    # A last look before a decision is never the copy from that batch.
    del sase.h.agents.by_name["one"]
    reads.forget_agent("one")
    assert agents.lookup("one").agent is None
    assert reads.counts[INDEX_READS] == 3
    assert sase.index_reads[2] == (["one"], [])


def test_the_lane_opens_no_store_for_runs_that_work_on_no_other_bead(
    sase: Sase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sase_api, "bead_cancel_available", lambda: True)
    _five_live(sase, tmp_path)
    beads = SaseBeads(open_store=sase.open_store)
    cold = _lane_pass(sase, stages=(CANCELS,), beads=beads)
    assert cold.reads[STORES_OPENED] == 2 and cold.errors == ()
    sase.tick()
    warm = _lane_pass(sase, stages=(CANCELS,), beads=beads)
    assert warm.reads[STORES_OPENED] == 0 and warm.errors == ()
