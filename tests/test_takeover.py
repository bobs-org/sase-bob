"""A new agent goes on with a run that failed, got lost, or never had a coder."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bob_sase.harvest import agents_to_follow
from bob_sase.ledger import LedgerState, Request
from bob_sase.sase_api import HostCompletionRecord, SaseApiError
from bob_sase.takeover import CODERLESS
from fakes.sase_data import write_done
from test_harvest import (
    DECLINED_RETURN,
    DONE_RETURN,
    Harness,
    _agent_return,
    _enforced,
    _launch_research,
    _meta,
    _PlanningSwarm,
    _seed_plan_epic,
    _seed_plan_phase,
)

# The harness's own fixtures: this host's name, one world, and a planning swarm.
from test_harvest import _host as _host
from test_harvest import h as h
from test_harvest import swarm as swarm

S = LedgerState


def _fail(h: Harness, request: Request, name: str | None = None) -> Request:
    """The run of ``name`` (the first worker by default) fails, and harvest sees it."""
    worker = name or str(request.bead_id)
    h.host_completion.seed(
        worker, "failed", recovery="none", ended_at=h.clock.now.timestamp()
    )
    h.harvest()
    failed = h._req(request.request_id)
    assert failed.state is S.FAILED
    assert h.vault.note(str(request.bead_id))[0] == "failed"
    return failed


def _start(
    h: Harness,
    tmp_path: Path,
    request: Request,
    name: str,
    *,
    run: str | None = None,
    **meta: Any,
) -> Path:
    """``name`` claims the bead and runs."""
    assert request.bead_id is not None
    fields = {"bead_id": request.bead_id, "started_at": h.clock.now.isoformat(), **meta}
    arts = _meta(tmp_path / (run or f"run-{name}"), **fields)
    h.beads.set_status(request.bead_id, "in_progress", assignee=name)
    h.agents.seed(name, is_live=True, artifacts_dir=arts)
    h.host_completion.seed(name, "running")
    return arts


def _end(h: Harness, name: str, arts: Path, verdict: str = "settled") -> None:
    h.agents.seed(name, is_done=True, artifacts_dir=arts)
    h.host_completion.seed(
        name, verdict, recovery="none", ended_at=h.clock.now.timestamp()
    )


def _alerts(h: Harness, request: Request) -> list[object]:
    prefix = f"launch_failed:{request.request_id}"
    keys = [post["key"] for post in h.notifier.posts]
    return [key for key in keys if str(key).startswith(prefix)]


def _unchanged(h: Harness, request: Request, reason: str = "run failed") -> None:
    assert h._req(request.request_id) == request
    assert h.vault.note(str(request.bead_id)) == ("failed", reason)
    assert h.vault.resumed == []


# --------------------------------------------------------------------------- #
# The card follows the new agent
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["direct", "plan"])
@pytest.mark.parametrize("days", [0, 40])
def test_a_failed_card_runs_again_and_reaches_review(
    h: Harness, tmp_path: Path, mode: str, days: int
) -> None:
    req = h.to_launching(h.claim_plan(), acked=True) if mode == "plan" else _enforced(h)
    failed = _fail(h, req)
    bead_id = str(req.bead_id)
    assert "ended_at" in h.vault.facts(bead_id)
    h.clock.advance(days=days, minutes=5)

    arts = _start(h, tmp_path, req, "coder-2", model="fable")
    assert h.harvest()["harvested"] == 1
    taken = h._req(req.request_id)
    assert (taken.state, taken.reason) == (S.LAUNCHED, None)
    assert (taken.worker_agent, taken.worker_run) == ("coder-2", arts.name)
    assert taken.first_worker == failed.bead_id and taken.mode == req.mode
    assert h.vault.note(bead_id) == ("running", "")
    assert h.vault.resumed == [(bead_id, "coder-2")]
    facts = h.vault.facts(bead_id)
    assert facts["model"] == "fable" and not {"ended_at", "host_outcome"} & set(facts)

    # It goes on as any other run does, and nothing resumes it twice.
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(bead_id) == ("running", "")
    assert len(h.vault.resumed) == 1

    h.beads.close_done(bead_id, return_record=_agent_return("coder-2"))
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    _end(h, "coder-2", arts)
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(bead_id) == ("review", "")
    assert h.vault.recorded(bead_id)["summary"] == DONE_RETURN.summary
    assert len(_alerts(h, req)) == 1 and h.ledger.active_trip() is None


def test_an_unenforced_card_runs_again_too(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.agents.seed(req.bead_id, artifacts_dir=tmp_path / "gone")
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED and not req.enforced
    arts = _start(h, tmp_path, req, "coder-2")
    h.harvest()
    assert h.vault.note(str(req.bead_id)) == ("running", "")
    write_done(arts, response="Fixed.\n")
    _end(h, "coder-2", arts)
    h.harvest()
    assert h._req(req.request_id).state in (S.REVIEW, S.REVIEW_THIN)


def test_each_replacement_that_fails_alerts_once_more(
    h: Harness, tmp_path: Path
) -> None:
    req = _enforced(h)
    _fail(h, req)
    first = f"launch_failed:{req.request_id}"
    assert _alerts(h, req) == [first]
    want: list[object] = [first]
    for name in ("coder-2", "coder-3"):
        h.clock.advance(minutes=5)
        arts = _start(h, tmp_path, req, name)
        h.harvest()
        assert h._req(req.request_id).state is S.LAUNCHED
        h.agents.seed(name, artifacts_dir=arts)
        _fail(h, req, name)
        want.append(f"{first}:{arts.name}")
        for _ in range(2):
            h.harvest()
        assert _alerts(h, req) == want
    # The run that failed is never taken for a new one, even while it lingers.
    h.agents.seed("coder-3", is_live=True, artifacts_dir=arts)
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED
    assert len(h.vault.resumed) == 2


@pytest.mark.parametrize("known_run", [True, False])
def test_a_retry_in_the_first_agents_session_shows_running(
    h: Harness, tmp_path: Path, known_run: bool
) -> None:
    req = _enforced(h)
    bead_id = str(req.bead_id)
    old = _meta(
        tmp_path / "20261215120000", bead_id=bead_id, started_at=h.clock.now.isoformat()
    )
    h.agents.seed(bead_id, artifacts_dir=old)
    if known_run:
        h.ledger._conn.execute(
            "UPDATE requests SET worker_agent = ?, worker_run = ?", (bead_id, old.name)
        )
    h.clock.advance(minutes=5)
    failed = _fail(h, req)

    # The process of the failed run is still there. That is no retry.
    h.beads.set_status(bead_id, "in_progress", assignee=bead_id)
    h.agents.seed(bead_id, is_live=True, artifacts_dir=old)
    h.harvest()
    _unchanged(h, failed)

    h.clock.advance(minutes=5)
    # 12:11 in New York, and the clock says 17:10 UTC.
    new = _start(h, tmp_path, req, bead_id, run="20261215121100")
    h.harvest()
    taken = h._req(req.request_id)
    assert taken.state is S.LAUNCHED and taken.worker_run == new.name
    assert taken.worker_agent == taken.first_worker == bead_id
    assert h.vault.note(bead_id) == ("running", "")


def test_a_retry_without_a_start_time_is_not_trusted(
    h: Harness, tmp_path: Path
) -> None:
    req = _enforced(h)
    failed = _fail(h, req)
    _start(h, tmp_path, req, str(req.bead_id), started_at=None)
    h.harvest()
    _unchanged(h, failed)


# --------------------------------------------------------------------------- #
# What must not move a card
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "change",
    [
        "other bead",
        "no bead",
        "no agent",
        "ended",
        "not live",
        "two live",
        "unreadable",
        "open bead",
        "unassigned",
        "cancel seen",
    ],
)
def test_an_agent_without_a_proven_run_on_the_bead_changes_nothing(
    h: Harness, tmp_path: Path, change: str
) -> None:
    req = _enforced(h)
    failed = _fail(h, req)
    arts = _start(h, tmp_path, req, "coder-2")
    bead = h.beads.get(str(req.bead_id))
    match change:
        case "other bead":
            _meta(arts, bead_id="bob-cli-99")
        case "no bead":
            _meta(arts)
        case "no agent":
            del h.agents.by_name["coder-2"]
        case "ended":
            _end(h, "coder-2", arts)
        case "not live":
            h.agents.seed("coder-2", artifacts_dir=arts)
        case "two live":
            h.agents.seed("coder-2", is_live=True, live_count=2, artifacts_dir=arts)
        case "unreadable":
            h.agents.seed("coder-2", unavailable=True)
        case "open bead":
            bead.status = "open"
        case "unassigned":
            bead.assignee = None
        case "cancel seen":
            failed = h.ledger.annotate(
                req.request_id, expect=S.FAILED, cancel_seen_at=h.clock.now
            )
    h.harvest()
    _unchanged(h, failed)
    assert h.ledger.active_trip() is None


@pytest.mark.parametrize("how", ["dropped", "dropped in bob", "logged", "replaced"])
def test_dropped_logged_and_replaced_cards_never_come_back(
    h: Harness, tmp_path: Path, how: str
) -> None:
    req = _enforced(h)
    _fail(h, req)
    bead_id = str(req.bead_id)
    _start(h, tmp_path, req, "coder-2")
    match how:
        case "dropped":
            h.ledger.annotate(req.request_id, expect=S.FAILED, note_state="dropped")
            h.vault.set_note_state(bead_id, "dropped")
        case "dropped in bob":
            h.vault.set_note_state(bead_id, "dropped")
        case "logged":
            h.vault.log_run(bead_id)
        case "replaced":
            h.ledger.reserve_redo(
                h._req(req.request_id),
                destination=req.destination,
                visibility=req.visibility,
                fingerprint=req.fingerprint,
                change_id="change-1",
            )
    before = (h._req(req.request_id), h.vault.note(bead_id))
    h.harvest()
    assert (h._req(req.request_id), h.vault.note(bead_id)) == before
    assert h.vault.resumed == []


def test_an_old_bob_leaves_the_card_failed_until_the_return(
    h: Harness, tmp_path: Path
) -> None:
    h.vault.resumes = False
    req = _enforced(h)
    failed = _fail(h, req)
    posts = len(h.notifier.posts)
    arts = _start(h, tmp_path, req, "coder-2")
    h.harvest()
    _unchanged(h, failed)
    h.beads.close_done(str(req.bead_id), return_record=_agent_return("coder-2"))
    _end(h, "coder-2", arts)
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert len(h.notifier.posts) == posts


def test_a_refused_card_leaves_the_ledger_alone(h: Harness, tmp_path: Path) -> None:
    req = _enforced(h)
    failed = _fail(h, req)
    _start(h, tmp_path, req, "coder-2")
    h.vault.fail_next["update"] = "wrong_machine"
    assert h.harvest()["deferred"] == 1
    _unchanged(h, failed)
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED


# --------------------------------------------------------------------------- #
# Interrupted, and old
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("ended", [False, True])
def test_a_takeover_that_stopped_after_the_card_is_finished(
    h: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: bool
) -> None:
    req = _enforced(h)
    _fail(h, req)
    arts = _start(h, tmp_path, req, "coder-2")
    with monkeypatch.context() as patch:

        def crash(*_args: Any, **_kwargs: Any) -> None:
            raise KeyboardInterrupt

        patch.setattr(h.ledger, "annotate", crash)
        with pytest.raises(KeyboardInterrupt):
            h.harvest()
    assert h._req(req.request_id).state is S.FAILED
    assert h.vault.note(str(req.bead_id)) == ("running", "")
    if ended:
        h.agents.seed("coder-2", artifacts_dir=arts)
        h.host_completion.seed("coder-2", "failed", recovery="none")

    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(str(req.bead_id)) == ("running", "")
    h.harvest()
    want = "failed" if ended else "running"
    assert h.vault.note(str(req.bead_id))[0] == want
    assert len(_alerts(h, req)) == (2 if ended else 1)


def test_an_old_failed_card_costs_one_look_at_its_bead(
    h: Harness, tmp_path: Path
) -> None:
    req = _enforced(h)
    _fail(h, req)
    h.clock.advance(days=30)
    h.agents.finds.clear()
    h.harvest()
    assert h.agents.finds == []
    assert agents_to_follow(h.ledger, h.beads) == (set(), set(), set())

    _start(h, tmp_path, req, "coder-2")
    names, _clans, _swarms = agents_to_follow(h.ledger, h.beads)
    assert names == {str(req.bead_id), "coder-2"}


def test_an_unreadable_store_hides_an_old_failed_card(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = _enforced(h)
    failed = _fail(h, req)
    h.clock.advance(days=30)

    def broken(*_args: Any) -> None:
        raise SaseApiError("bead", RuntimeError("no store"))

    monkeypatch.setattr(h.beads, "bead", broken)
    h.harvest()
    _unchanged(h, failed)
    assert agents_to_follow(h.ledger, h.beads) == (set(), set(), set())


# --------------------------------------------------------------------------- #
# Epics and swarms
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("epic_status", ["open", "canceled"])
@pytest.mark.parametrize("outcome", ["review", "failed"])
def test_a_replacement_is_not_judged_by_the_epic_it_replaced(
    h: Harness, tmp_path: Path, epic_status: str, outcome: str
) -> None:
    req = h.to_launching(h.claim_plan(), acked=True)
    bead_id = str(req.bead_id)
    epic = _seed_plan_epic(h, req)
    phase = _seed_plan_phase(h, req, epic)
    h.host_completion.seed(phase.id, "failed", recovery="none")
    h.harvest()
    assert h.vault.note(bead_id) == ("failed", "phase failed")
    if epic_status == "canceled":
        epic.status, epic.resolution = "closed", "canceled"

    arts = _start(h, tmp_path, req, "coder-2")
    for _ in range(3):
        h.harvest()
        assert h.vault.note(bead_id) == ("running", "")
        assert h._req(req.request_id).state is S.LAUNCHED
    if outcome == "review":
        h.beads.close_done(bead_id, return_record=_agent_return("coder-2"))
        _end(h, "coder-2", arts)
        h.harvest()
        assert h._req(req.request_id).state is S.REVIEW
    else:
        h.agents.seed("coder-2", artifacts_dir=arts)
        _fail(h, req, "coder-2")
        assert len(_alerts(h, req)) == 2
    assert len(h.vault.resumed) == 1


def test_a_replacement_that_starts_its_own_epic_is_followed_there(
    h: Harness, tmp_path: Path
) -> None:
    req = h.to_launching(h.claim_plan(), acked=True)
    _fail(h, req)
    arts = _start(h, tmp_path, req, "planner-2")
    h.harvest()
    epic = _seed_plan_epic(h, req)
    phase = _seed_plan_phase(h, req, epic)
    _end(h, "planner-2", arts)
    h.host_completion.seed(phase.id, "running")
    h.harvest()
    assert h.vault.note(str(req.bead_id)) == ("running", "")
    assert h._req(req.request_id).note_progress == "Epic · 0/1"


@pytest.mark.parametrize("with_block", [True, False])
def test_a_coder_takes_over_from_a_swarms_planner(
    h: Harness, tmp_path: Path, swarm: _PlanningSwarm, with_block: bool
) -> None:
    if not with_block:
        h.ledger._conn.execute(
            "UPDATE requests SET sase_block_digest = NULL, lead_agent = ?",
            (swarm.owner,),
        )
    swarm.research("settled", cdx="settled")
    swarm.planner("failed", recovery="none")
    assert swarm.harvest() == ("failed", "run failed")

    arts = _start(h, tmp_path, swarm.request, "coder-2")
    for _ in range(3):
        assert swarm.harvest() == ("running", "")
    taken = h._req(swarm.request.request_id)
    assert (taken.lead_agent, taken.mode) == ("coder-2", "research")
    h.beads.close_done(swarm.bead_id, return_record=_agent_return("coder-2"))
    _end(h, "coder-2", arts)
    assert swarm.harvest() == ("review", "")


def test_an_agent_that_takes_over_a_report_has_to_register_it(
    h: Harness, tmp_path: Path
) -> None:
    req, clan, owner = _launch_research(h)
    h.research_clan.seed_clan(
        clan, lead_name=owner, lead=HostCompletionRecord("failed", recovery="none")
    )
    h.agents.seed(owner, artifacts_dir=_meta(tmp_path / "lead", bead_id=req.bead_id))
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED

    arts = _start(h, tmp_path, req, "writer-2")
    for _ in range(3):
        h.harvest()
        assert h.vault.note(str(req.bead_id)) == ("running", "")
    h.beads.close_done(str(req.bead_id), return_record=_agent_return("writer-2"))
    _end(h, "writer-2", arts)
    h.harvest()
    assert h.vault.note(str(req.bead_id)) == ("failed", "report not registered")
    assert len(_alerts(h, req)) == 2


# --------------------------------------------------------------------------- #
# The first agent is gone without a verdict
# --------------------------------------------------------------------------- #


def _launched(h: Harness, mode: str) -> Request:
    return (
        h.to_launching(h.claim_plan(), acked=True) if mode == "plan" else _enforced(h)
    )


def _lost(h: Harness, mode: str, card: str = "running") -> Request:
    """The first agent ran once. Now the host can no longer say how it stands."""
    req = _launched(h, mode)
    bead_id = str(req.bead_id)
    h.beads.set_status(bead_id, "in_progress", assignee=bead_id)
    if card == "running":
        h.host_completion.seed(bead_id, "running")
    elif card == "needs_you":
        h.host_completion.seed(bead_id, "needs_you", pending_gate_kind="plan")
    else:
        h.host_completion.seed(bead_id, "unknown", outcome="gate_answered")
    h.harvest()
    assert h.vault.note(bead_id)[0] == card
    h.host_completion.seed(
        bead_id, "unknown", outcome="gate_answered" if card == "queued" else None
    )
    h.clock.advance(minutes=5)
    return h._req(req.request_id)


def _return(h: Harness, request: Request, name: str, arts: Path, **fields: Any) -> None:
    recorded = _agent_return(name, **{"run": arts.name, **fields})
    h.beads.close_done(str(request.bead_id), return_record=recorded)


def _reviewed(h: Harness, request: Request) -> None:
    bead_id = str(request.bead_id)
    assert h._req(request.request_id).state is S.REVIEW
    assert h.vault.note(bead_id) == ("review", "")
    assert h.vault.recorded(bead_id)["summary"] == DONE_RETURN.summary
    assert _alerts(h, request) == [] and h.ledger.active_trip() is None


@pytest.mark.parametrize("mode", ["direct", "plan"])
@pytest.mark.parametrize("card", ["running", "queued", "needs_you"])
def test_a_card_follows_the_agent_that_took_its_bead(
    h: Harness, tmp_path: Path, mode: str, card: str
) -> None:
    req = _lost(h, mode, card)
    bead_id = str(req.bead_id)
    arts = _start(h, tmp_path, req, "coder-2", model="fable")
    assert h.harvest()["harvested"] == 1
    taken = h._req(req.request_id)
    assert (taken.worker_agent, taken.worker_run) == ("coder-2", arts.name)
    assert (taken.state, taken.first_worker) == (S.LAUNCHED, bead_id)
    assert taken.state_since == req.state_since
    assert h.vault.note(bead_id) == ("running", "")
    assert h.vault.facts(bead_id)["model"] == "fable" and h.vault.resumed == []

    _return(h, req, "coder-2", arts)
    h.harvest()
    assert h.vault.note(bead_id) == ("running", "")
    _end(h, "coder-2", arts)
    h.harvest()
    _reviewed(h, req)


@pytest.mark.parametrize("mode", ["direct", "plan"])
@pytest.mark.parametrize("known_run", [True, False])
def test_a_replacement_that_finished_between_two_ticks_reaches_review(
    h: Harness, tmp_path: Path, mode: str, known_run: bool
) -> None:
    req = _lost(h, mode)
    if known_run:
        # SASE no longer finds the run that the request names.
        h.ledger._conn.execute("UPDATE requests SET worker_run = '20261215120000'")
    arts = _start(h, tmp_path, req, "coder-2")
    _return(h, req, "coder-2", arts)
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(str(req.bead_id)) == ("running", "")
    _end(h, "coder-2", arts)
    h.harvest()
    _reviewed(h, req)


def test_the_card_of_a_replacement_follows_the_next_one(
    h: Harness, tmp_path: Path
) -> None:
    req = _lost(h, "plan")
    for name in ("coder-2", "coder-3"):
        arts = _start(h, tmp_path, req, name)
        h.harvest()
        taken = h._req(req.request_id)
        assert (taken.worker_agent, taken.first_worker) == (name, req.bead_id)
        h.agents.seed(name, artifacts_dir=arts)
        h.host_completion.seed(name, "unknown")


def test_a_replacement_that_fails_shows_failed(h: Harness, tmp_path: Path) -> None:
    req = _lost(h, "plan")
    arts = _start(h, tmp_path, req, "coder-2")
    h.harvest()
    h.agents.seed("coder-2", artifacts_dir=arts)
    _fail(h, req, "coder-2")
    assert _alerts(h, req) == [f"launch_failed:{req.request_id}:{arts.name}"]


@pytest.mark.parametrize("mode", ["direct", "plan"])
@pytest.mark.parametrize(
    "change",
    [
        "other bead",
        "not live",
        "two live",
        "unreadable",
        "same session",
        "open bead",
        "cancel seen",
        "child epic",
        "other run",
        "other returner",
        "return of another bead",
    ],
)
def test_a_launched_card_stays_without_proof_of_a_takeover(
    h: Harness, tmp_path: Path, mode: str, change: str
) -> None:
    req = _lost(h, mode)
    bead_id = str(req.bead_id)
    arts = _start(h, tmp_path, req, "coder-2")
    match change:
        case "other bead":
            _meta(arts, bead_id="bob-cli-99")
        case "not live":
            h.agents.seed("coder-2", artifacts_dir=arts)
        case "two live":
            h.agents.seed("coder-2", is_live=True, live_count=2, artifacts_dir=arts)
        case "unreadable":
            h.agents.seed("coder-2", unavailable=True)
        case "same session":
            _start(h, tmp_path, req, f"{bead_id}--code")
        case "open bead":
            h.beads.get(bead_id).status = "open"
        case "cancel seen":
            h.ledger.annotate(
                req.request_id, expect=S.LAUNCHED, cancel_seen_at=h.clock.now
            )
        case "child epic":
            if mode == "direct":
                pytest.skip("a child epic turns the request into plan mode")
            _seed_plan_epic(h, req)
        case "other run":
            _return(h, req, "coder-2", arts, run="20261229110000")
            _end(h, "coder-2", arts)
        case "other returner":
            _return(h, req, "coder-3", arts)
            h.agents.seed("coder-3", is_done=True, artifacts_dir=arts)
            h.host_completion.seed("coder-3", "settled")
        case "return of another bead":
            _meta(arts, bead_id="bob-cli-99")
            _return(h, req, "coder-2", arts)
            _end(h, "coder-2", arts)
    h.harvest()
    now = h._req(req.request_id)
    assert (now.state, now.worker_run, now.first_worker) == (S.LAUNCHED, None, None)
    assert h.vault.note(bead_id)[0] in ("running", "queued")
    assert h.ledger.active_trip() is None


@pytest.mark.parametrize("coderless", [False, True])
@pytest.mark.parametrize("trip", ["duplicate", "privacy"])
def test_a_takeover_keeps_the_duplicate_and_privacy_checks(
    h: Harness, tmp_path: Path, trip: str, coderless: bool
) -> None:
    req = _coderless(h, "plan") if coderless else _lost(h, "plan")
    bead = h.beads.get(str(req.bead_id))
    before = (req, h.vault.note(bead.id))
    _start(h, tmp_path, req, "coder-2")
    if trip == "privacy":
        bead.description = "See [[a private note]]"
    else:
        twin = replace(bead, id="bob-cli-77", status="open", assignee=None)
        h.beads.stores[req.destination.key].append(twin)
    h.harvest()
    assert h.ledger.active_trip() is not None
    assert (h._req(req.request_id), h.vault.note(bead.id)) == before


@pytest.mark.parametrize("returned", [False, True])
def test_a_replacement_survives_a_stop_between_card_and_ledger(
    h: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returned: bool
) -> None:
    req = _lost(h, "plan")
    arts = _start(h, tmp_path, req, "coder-2")
    _crash(h, monkeypatch, "take_over")
    assert h._req(req.request_id).worker_agent is None
    if returned:
        _return(h, req, "coder-2", arts)
        _end(h, "coder-2", arts)
        h.harvest()
        _reviewed(h, req)
    else:
        h.harvest()
        assert h._req(req.request_id).worker_agent == "coder-2"


def test_harvest_reads_a_replacement_with_the_other_agents(
    h: Harness, tmp_path: Path
) -> None:
    req = _lost(h, "plan")
    _start(h, tmp_path, req, "coder-2")
    names, _clans, _swarms = agents_to_follow(h.ledger, h.beads)
    assert names == {str(req.bead_id), "coder-2"}


# --------------------------------------------------------------------------- #
# An approved plan whose coder starts later
# --------------------------------------------------------------------------- #


def _coderless(h: Harness, mode: str) -> Request:
    """The plan is approved and committed, and nobody starts its coder."""
    req = _launched(h, mode)
    bead_id = str(req.bead_id)
    h.beads.set_status(bead_id, "in_progress", assignee=bead_id)
    h.host_completion.seed(
        bead_id,
        "unknown",
        outcome="plan_committed",
        ended_at=h.clock.now.timestamp(),
        latest_turn=bead_id,
    )
    h.harvest()
    assert h.vault.note(bead_id) == ("declined", CODERLESS)
    h.clock.advance(minutes=5)
    declined = h._req(req.request_id)
    assert declined.state is S.DECLINED
    return declined


def _join(h: Harness, tmp_path: Path, request: Request) -> tuple[str, Path]:
    """A coder joins the planner's session, and the bead stays with the planner."""
    bead_id = str(request.bead_id)
    name = f"{bead_id}--code"
    planner = _meta(tmp_path / "planner", bead_id=bead_id)
    h.agents.seed(bead_id, is_done=True, artifacts_dir=planner)
    # 12:30 in New York, and the plan was approved at about 17:02 UTC.
    arts = _start(h, tmp_path, request, name, run="20261215123000")
    h.beads.set_status(bead_id, "in_progress", assignee=bead_id)
    for member in (bead_id, name):
        h.host_completion.seed(member, "running", latest_turn=name)
    return name, arts


def _end_all(h: Harness, request: Request, name: str, arts: Path) -> None:
    _end(h, name, arts)
    if name.startswith(str(request.bead_id)):
        h.host_completion.seed(str(request.bead_id), "settled", latest_turn=name)


def _crash(h: Harness, monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    def crash(*_args: Any, **_kwargs: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(h.ledger, method, crash)
        with pytest.raises(KeyboardInterrupt):
            h.harvest()


@pytest.mark.parametrize("mode", ["direct", "plan"])
@pytest.mark.parametrize("joined", [False, True])
@pytest.mark.parametrize("seen", [True, False])
def test_a_coder_started_later_moves_the_card_to_review(
    h: Harness, tmp_path: Path, mode: str, joined: bool, seen: bool
) -> None:
    req = _coderless(h, mode)
    bead_id = str(req.bead_id)
    if joined:
        name, arts = _join(h, tmp_path, req)
    else:
        name, arts = "coder-2", _start(h, tmp_path, req, "coder-2")
    if seen:
        h.harvest()
        taken = h._req(req.request_id)
        assert (taken.state, taken.reason) == (S.LAUNCHED, None)
        assert (taken.worker_agent, taken.worker_run) == (name, arts.name)
        assert taken.first_worker == bead_id
        assert h.vault.resumed == [(bead_id, name)]
        h.harvest()
        assert h.vault.note(bead_id) == ("running", "")

    _return(h, req, name, arts)
    h.harvest()
    assert h._req(req.request_id).state is (S.LAUNCHED if seen else S.DECLINED)
    assert h.vault.note(bead_id)[0] == ("running" if seen else "declined")
    _end_all(h, req, name, arts)
    h.harvest()
    _reviewed(h, req)
    assert len(h.vault.resumed) == (1 if seen else 0)


@pytest.mark.parametrize("source", ["intake", "cli"])
@pytest.mark.parametrize("step", ["annotate", "take_over"])
@pytest.mark.parametrize("ended", ["no", "failed", "returned"])
def test_a_resume_survives_a_stop_between_card_and_ledger(
    h: Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    step: str,
    ended: str,
) -> None:
    req = _coderless(h, "plan")
    bead_id = str(req.bead_id)
    h.ledger._conn.execute("UPDATE requests SET claim_source = ?", (source,))
    arts = _start(h, tmp_path, req, "coder-2")
    _crash(h, monkeypatch, step)
    assert h._req(req.request_id).state is S.DECLINED
    assert h.vault.note(bead_id) == ("running", "")
    if ended == "returned":
        _return(h, req, "coder-2", arts)
        _end(h, "coder-2", arts)
        h.harvest()
        _reviewed(h, req)
    else:
        if ended == "failed":
            h.agents.seed("coder-2", artifacts_dir=arts)
            h.host_completion.seed("coder-2", "failed", recovery="none")
        h.harvest()
        assert h._req(req.request_id).worker_agent == "coder-2"
        h.harvest()
        want = "failed" if ended == "failed" else "running"
        assert h.vault.note(bead_id)[0] == want
    assert h.vault.resumed == [(bead_id, "coder-2")]


def test_a_review_survives_a_stop_between_card_and_ledger(
    h: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = _coderless(h, "plan")
    arts = _start(h, tmp_path, req, "coder-2")
    _return(h, req, "coder-2", arts)
    _end(h, "coder-2", arts)
    _crash(h, monkeypatch, "correct_coderless")
    assert h._req(req.request_id).state is S.DECLINED
    h.harvest()
    _reviewed(h, req)


@pytest.mark.parametrize(
    "change",
    [
        "other bead",
        "not live",
        "planner only",
        "child epic",
        "old bob",
        "old bob, returned",
        "declined return",
        "other reason",
        "other run",
        "no run",
        "canceled",
        "dropped",
        "logged",
        "replaced",
    ],
)
def test_a_declined_card_stays_without_proof_of_a_coder(
    h: Harness, tmp_path: Path, change: str
) -> None:
    req = _coderless(h, "plan")
    bead_id = str(req.bead_id)
    arts = _start(h, tmp_path, req, "coder-2")
    match change:
        case "other bead":
            _meta(arts, bead_id="bob-cli-99")
        case "not live":
            h.agents.seed("coder-2", artifacts_dir=arts)
        case "planner only":
            old = _meta(tmp_path / "planner", bead_id=bead_id)
            h.beads.set_status(bead_id, "in_progress", assignee=bead_id)
            h.agents.seed(bead_id, is_live=True, artifacts_dir=old)
        case "child epic":
            _seed_plan_epic(h, req)
        case "old bob":
            h.vault.resumes_coderless = False
        case "old bob, returned":
            h.vault.resumes_coderless = False
            _return(h, req, "coder-2", arts)
            _end(h, "coder-2", arts)
        case "declined return":
            h.beads.get(bead_id).return_record = _agent_return(
                "coder-2", run=arts.name, base=DECLINED_RETURN
            )
        case "other reason":
            h.ledger.annotate(
                req.request_id, expect=S.DECLINED, note_reason="out of scope"
            )
            h.vault.set_note_state(bead_id, "declined", "out of scope")
        case "other run" | "no run":
            run = None if change == "no run" else "20261229110000"
            _return(h, req, "coder-2", arts, run=run)
            _end(h, "coder-2", arts)
        case "canceled":
            h.beads.get(bead_id).status = "closed"
            h.beads.get(bead_id).resolution = "canceled"
        case "dropped":
            h.vault.set_note_state(bead_id, "dropped")
        case "logged":
            h.vault.log_run(bead_id)
        case "replaced":
            h.ledger.reserve_redo(
                h._req(req.request_id),
                destination=req.destination,
                visibility=req.visibility,
                fingerprint=req.fingerprint,
                change_id="change-1",
            )
    before = (h._req(req.request_id), h.vault.note(bead_id))
    for _ in range(2):
        h.harvest()
    assert (h._req(req.request_id), h.vault.note(bead_id)) == before
    assert h.vault.resumed == [] and h.ledger.active_trip() is None


def test_an_old_coderless_card_costs_one_look_at_its_bead(
    h: Harness, tmp_path: Path
) -> None:
    req = _coderless(h, "plan")
    bead_id = str(req.bead_id)
    h.beads.get(bead_id).status = "open"
    h.clock.advance(days=30)
    h.agents.finds.clear()
    h.harvest()
    assert h.agents.finds == []
    assert agents_to_follow(h.ledger, h.beads) == (set(), set(), set())

    name, arts = _join(h, tmp_path, req)
    _return(h, req, name, arts)
    names, _clans, _swarms = agents_to_follow(h.ledger, h.beads)
    assert names == {bead_id, name}


# --------------------------------------------------------------------------- #
# An epic goes on after a failure
# --------------------------------------------------------------------------- #

#: Starts of runs, as SASE names them in New York time: noon, and ten minutes later.
OLD, NEW = "20261215120000", "20261215121000"
OLD_UTC, NEW_UTC = "2026-12-15T17:00:00+00:00", "2026-12-15T17:10:00+00:00"


class _Epic:
    """A launched plan request whose epic has two phases and a land agent."""

    def __init__(self, h: Harness, request: Request | None = None) -> None:
        self.h = h
        found = request or h.to_launching(h.claim_plan(), acked=True)
        assert found.bead_id is not None
        self.request_id, self.bead_id = found.request_id, found.bead_id
        if request is None:
            h.beads.set_status(self.bead_id, "in_progress", assignee=self.bead_id)
            h.host_completion.seed(self.bead_id, "settled", launched_at=OLD)
        self.epic = _seed_plan_epic(h, found)
        self.phases = [
            _seed_plan_phase(h, found, self.epic, ident=ident) for ident in ("1", "2")
        ]
        self.one, self.two = (phase.id for phase in self.phases)
        self.land = f"{self.epic.id}.land"
        for name in (self.one, self.two, self.land):
            self.waits(name)

    def waits(self, name: str) -> None:
        self.h.host_completion.seed(name, "unknown", waiting=True)

    def runs(self, name: str, start: str | None = NEW, **fields: Any) -> None:
        self.h.host_completion.seed(name, "running", launched_at=start, **fields)

    def fails(
        self, name: str, start: str | None = OLD, verdict: str = "failed"
    ) -> None:
        ended = self.h.clock.now.timestamp()
        self.h.host_completion.seed(name, verdict, launched_at=start, ended_at=ended)

    def failed(self, name: str | None = None, **fields: Any) -> Request:
        """That agent (the first phase's by default) fails, and the card says so."""
        self.fails(name or self.one, **fields)
        self.tick()
        assert self.request.state is S.FAILED and self.note[0] == "failed"
        return self.request

    def closes(self) -> None:
        """Every phase is done, and the epic too."""
        for bead in (*self.phases, self.epic):
            bead.status, bead.resolution = "closed", "done"

    def tick(self) -> tuple[str, str]:
        self.h.clock.advance(minutes=1)
        self.h.harvest()
        assert self.h.ledger.active_trip() is None
        return self.note

    @property
    def request(self) -> Request:
        return self.h._req(self.request_id)

    @property
    def note(self) -> tuple[str, str]:
        return self.h.vault.note(self.bead_id)

    @property
    def progress(self) -> object:
        return self.h.vault.claims[self.bead_id].get("progress")

    @property
    def alerts(self) -> list[object]:
        return _alerts(self.h, self.request)

    def key(self, name: str, start: str = OLD_UTC) -> str:
        return f"launch_failed:{self.request_id}:{name}:{start}"

    def stays_failed(self, before: Request) -> None:
        note = self.note
        for _ in range(2):
            self.tick()
        assert self.request == before and self.note == note
        assert self.h.vault.resumed == []


@pytest.fixture
def epic(h: Harness) -> _Epic:
    return _Epic(h)


@pytest.mark.parametrize("days", [0, 40])
def test_a_retried_phase_brings_its_card_back(
    h: Harness, epic: _Epic, days: int
) -> None:
    failed = epic.failed()
    assert epic.note == ("failed", "phase failed")
    assert "ended_at" in h.vault.facts(epic.bead_id)
    assert epic.alerts == [epic.key(epic.one)]
    h.clock.advance(days=days)
    names, _clans, _swarms = agents_to_follow(h.ledger, h.beads)
    assert {epic.one, epic.two, epic.land} <= names

    epic.runs(epic.one, model="fable")
    assert epic.tick() == ("running", "") and epic.progress == "Epic · 0/2"
    again = epic.request
    assert (again.state, again.reason) == (S.LAUNCHED, None)
    for name in ("worker_agent", "worker_run", "first_worker", "lead_agent"):
        assert getattr(again, name) == getattr(failed, name)
    facts = h.vault.facts(epic.bead_id)
    assert facts["model"] == "fable" and facts["launched_at"] == NEW_UTC
    assert not {"ended_at", "host_outcome"} & set(facts)
    for _ in range(3):
        assert epic.tick() == ("running", "")
    assert h.vault.resumed == [(epic.bead_id, epic.one)]

    epic.closes()
    h.beads.close_done(epic.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed(epic.land, "settled", launched_at=NEW)
    assert epic.tick() == ("review", "")
    assert epic.request.state is S.REVIEW and len(epic.alerts) == 1


@pytest.mark.parametrize("who", ["phase", "land", "land after close"])
@pytest.mark.parametrize("verdict", ["failed", "finalizer_failed"])
def test_each_failed_run_of_an_epic_alerts_once(
    epic: _Epic, who: str, verdict: str
) -> None:
    name = epic.one if who == "phase" else epic.land
    if who == "land after close":
        epic.closes()
    epic.failed(name, verdict=verdict)
    reason = epic.note[1]
    want: list[object] = [epic.key(name)]
    assert epic.alerts == want
    epic.runs(name)
    assert epic.tick() == ("running", "")
    epic.fails(name, NEW, verdict)
    for _ in range(3):
        assert epic.tick() == ("failed", reason)
    assert epic.alerts == [*want, epic.key(name, NEW_UTC)]
    assert epic.h.vault.resumed == [(epic.bead_id, name)]


def test_a_land_agent_that_ends_without_a_return_again_alerts_again(
    h: Harness, epic: _Epic
) -> None:
    epic.closes()
    for start in (OLD, NEW):
        epic.runs(epic.land, start)
        assert epic.tick() == ("running", "")
        h.host_completion.seed(epic.land, "settled", launched_at=start)
        for _ in range(2):
            assert epic.tick() == ("failed", "ended without a return")
    assert epic.alerts == [epic.key(epic.land), epic.key(epic.land, NEW_UTC)]


def test_a_retry_that_fails_beside_an_older_failure_still_alerts(epic: _Epic) -> None:
    epic.fails(epic.two)
    epic.failed()
    assert epic.alerts == [epic.key(epic.one)]
    epic.runs(epic.two)
    assert epic.tick() == ("running", "")
    epic.fails(epic.two, NEW)
    for _ in range(2):
        assert epic.tick() == ("failed", "phase failed")
    assert epic.alerts == [epic.key(epic.one), epic.key(epic.two, NEW_UTC)]


@pytest.mark.parametrize("who", ["phase", "inactive phase", "land", "land after close"])
def test_a_question_shows_one_tick_after_the_card_is_back(
    h: Harness, epic: _Epic, who: str
) -> None:
    name = epic.land if who.startswith("land") else epic.two
    epic.failed(epic.land if who == "land after close" else None)
    if who == "inactive phase":
        epic.phases[1].status = "open"
    elif who == "land after close":
        epic.closes()
    h.host_completion.seed(name, "needs_you", launched_at=NEW)
    assert epic.tick() == ("running", "")
    assert epic.tick() == ("needs_you", "waiting")
    assert h.vault.resumed == [(epic.bead_id, name)]


@pytest.mark.parametrize(
    ("case", "state", "progress"),
    [
        ("phase", "queued", "Epic · 0/2"),
        ("failed phase closed", "queued", "Epic · 1/2"),
        ("land", "queued", "Epic · 0/2"),
        ("land after all phases", "running", "Epic · 2/2"),
        ("land after close", "queued", "Epic · 2/2"),
        ("finalizer", "queued", "Epic · 0/2"),
    ],
)
def test_a_retry_that_waits_for_a_slot_is_queued(
    h: Harness, epic: _Epic, case: str, state: str, progress: str
) -> None:
    h.block["dispatch"]["heartbeat_seconds"] = 3600
    if case.startswith("land after"):
        epic.closes()
        if case == "land after all phases":
            epic.epic.status, epic.epic.resolution = "open", ""
    name = epic.land if case.startswith("land") else epic.one
    epic.failed(name, verdict="finalizer_failed" if case == "finalizer" else "failed")
    epic.waits(name)
    if case == "failed phase closed":
        epic.phases[0].status, epic.phases[0].resolution = "closed", "done"
    assert epic.tick() == (state, "") and epic.progress == progress
    assert epic.request.state is S.LAUNCHED
    assert h.vault.resumed == [(epic.bead_id, epic.epic.id)]
    facts = h.vault.facts(epic.bead_id)
    assert facts["host"] == "athena" and not {"model", "ended_at"} & set(facts)
    assert epic.request.note_facts == '{"host": "athena"}'

    writes = len(h.vault.writes())
    for _ in range(3):
        assert epic.tick() == (state, "")
    assert len(h.vault.writes()) == writes and len(epic.alerts) == 1
    epic.runs(epic.two if case == "failed phase closed" else name)
    assert epic.tick() == ("running", "") and len(h.vault.resumed) == 1


@pytest.mark.parametrize("start", [OLD, "20261215115500"])
@pytest.mark.parametrize("old_key", [False, True])
def test_a_working_sibling_brings_the_card_back_without_a_second_alert(
    h: Harness, epic: _Epic, start: str, old_key: bool
) -> None:
    epic.failed()
    if old_key:
        h.ledger._conn.execute(
            "UPDATE notifications SET key = ?", (f"launch_failed:{epic.request_id}",)
        )
    epic.runs(epic.two, start)
    assert epic.tick() == ("running", "")
    assert h.vault.resumed == [(epic.bead_id, epic.two)]
    epic.tick()
    epic.waits(epic.two)
    for _ in range(3):
        assert epic.tick() == ("failed", "phase failed")
    assert len(epic.alerts) == 1 and len(h.vault.resumed) == 1


def test_a_sibling_counts_once_the_failed_run_had_its_alert(epic: _Epic) -> None:
    """The failed agent waits for its retry, so nothing reads failed anymore."""
    epic.failed()
    epic.waits(epic.one)
    epic.runs(epic.two, OLD)
    assert epic.tick() == ("running", "")
    assert epic.h.vault.resumed == [(epic.bead_id, epic.two)]


@pytest.mark.parametrize(
    "case",
    [
        "same run",
        "older run",
        "no start",
        "failed without a start",
        "missing record",
        "no lookup",
        "wait beside a failure",
        "inactive phase beside a failure",
        "canceled epic",
        "superseded epic",
        "open bead",
        "old bob",
        "unreadable tree",
        "plan mode off",
    ],
)
def test_an_epic_without_proof_of_new_work_stays_failed(
    h: Harness, epic: _Epic, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    before = epic.failed(start=None if case == "failed without a start" else OLD)
    # Only what a case names keeps the card: otherwise this retry brings it back.
    epic.runs(epic.one)
    match case:
        case "same run":
            epic.runs(epic.one, OLD)
        case "older run":
            epic.runs(epic.one, "20261215115500")
        case "no start":
            epic.runs(epic.one, None)
        case "missing record":
            h.host_completion.seed(epic.one, "unknown")
        case "no lookup":
            h.host_completion.miss(epic.one)
        case "wait beside a failure":
            epic.fails(epic.one)
        case "inactive phase beside a failure":
            epic.fails(epic.one)
            epic.phases[1].status = "open"
            epic.runs(epic.two)
        case "canceled epic" | "superseded epic":
            epic.epic.status = "closed"
            epic.epic.resolution = case.partition(" ")[0]
        case "open bead":
            h.beads.get(epic.bead_id).status = "open"
        case "old bob":
            h.vault.resumes = False
        case "unreadable tree":

            def unreadable(_project: str) -> Any:
                raise SaseApiError("busy")

            monkeypatch.setattr(h.beads, "issue_tree", unreadable)
        case "plan mode off":
            h.block["modes"] = {"plan": False}
    epic.stays_failed(before)


@pytest.mark.parametrize("verdict", ["failed", "finalizer_failed"])
def test_waits_do_not_clear_a_parent_whose_launch_failed(
    epic: _Epic, verdict: str
) -> None:
    epic.waits(epic.one)
    before = epic.failed(epic.bead_id, verdict=verdict)
    assert epic.alerts == [f"launch_failed:{epic.request_id}"]
    epic.stays_failed(before)
    # Work does, whoever failed.
    epic.runs(epic.one)
    assert epic.tick() == ("running", "")


@pytest.mark.parametrize("how", ["dropped", "logged", "replaced"])
def test_a_retried_phase_moves_no_settled_card(
    h: Harness, epic: _Epic, how: str
) -> None:
    epic.failed()
    epic.runs(epic.one)
    match how:
        case "dropped":
            h.vault.set_note_state(epic.bead_id, "dropped")
        case "logged":
            h.vault.log_run(epic.bead_id)
        case "replaced":
            h.ledger.reserve_redo(
                epic.request,
                destination=epic.request.destination,
                visibility=epic.request.visibility,
                fingerprint=epic.request.fingerprint,
                change_id="change-1",
            )
    epic.stays_failed(epic.request)


def test_a_new_agent_on_the_bead_wins_over_its_epic(
    h: Harness, epic: _Epic, tmp_path: Path
) -> None:
    epic.failed()
    epic.runs(epic.one)
    _start(h, tmp_path, epic.request, "coder-2")
    assert epic.tick() == ("running", "")
    assert h.vault.resumed == [(epic.bead_id, "coder-2")]
    assert epic.request.worker_agent == "coder-2"


def test_the_epic_of_an_agent_that_took_over_comes_back_too(
    h: Harness, epic: _Epic, tmp_path: Path
) -> None:
    epic.failed()
    arts = _start(h, tmp_path, epic.request, "coder-2")
    epic.tick()
    _end(h, "coder-2", arts)
    epic.fails(epic.two)
    assert epic.tick() == ("failed", "phase failed")
    key = f"launch_failed:{epic.request_id}:{arts.name}:{epic.one}:{OLD_UTC}"
    assert epic.alerts == [epic.key(epic.one), key]
    epic.runs(epic.one)
    for _ in range(2):
        assert epic.tick() == ("running", "")
    assert h.vault.resumed[1:] == [(epic.bead_id, epic.one)]
    assert epic.request.worker_run == arts.name


def test_an_unreadable_new_agent_is_waited_for(
    h: Harness, epic: _Epic, tmp_path: Path
) -> None:
    before = epic.failed()
    epic.runs(epic.one)
    _start(h, tmp_path, epic.request, "coder-2")
    h.agents.seed("coder-2", unavailable=True)
    epic.stays_failed(before)


@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.parametrize("step", ["annotate", "resume"])
@pytest.mark.parametrize("ended", ["no", "failed", "gone"])
def test_an_epic_resume_survives_a_stop_between_card_and_ledger(
    h: Harness,
    epic: _Epic,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    ended: str,
    waiting: bool,
) -> None:
    epic.failed()
    if waiting:
        epic.waits(epic.one)
    else:
        epic.runs(epic.one)
    _crash(h, monkeypatch, step)
    state = "queued" if waiting else "running"
    assert epic.request.state is S.FAILED and epic.note == (state, "")
    if ended == "failed":
        epic.fails(epic.one, NEW)
    elif ended == "gone":
        h.host_completion.miss(epic.one)
    assert epic.tick() == (state, "") and epic.request.state is S.LAUNCHED
    epic.tick()
    # Nobody is at work after a run that is gone, and the other phase waits.
    want = {"no": state, "failed": "failed", "gone": "queued"}[ended]
    assert epic.note[0] == want
    assert len(h.vault.resumed) == 1
    assert len(epic.alerts) == (2 if ended == "failed" else 1)


def test_a_planning_swarm_follows_its_retried_phase(
    h: Harness, swarm: _PlanningSwarm
) -> None:
    swarm.research(lead="settled")
    swarm.planner("settled", launched_at=OLD)
    h.beads.set_status(swarm.bead_id, "in_progress", assignee=swarm.owner)
    epic = _Epic(h, h._req(swarm.request.request_id))
    epic.failed()
    epic.runs(epic.one)
    for _ in range(2):
        assert epic.tick() == ("running", "")
    assert epic.progress == "Epic · 0/2"
    assert h.vault.resumed == [(epic.bead_id, epic.one)]
    assert epic.request.lead_agent == swarm.owner


def test_research_without_a_planner_stays_failed(h: Harness) -> None:
    request, clan, owner = _launch_research(h)
    bead_id = str(request.bead_id)
    h.beads.set_status(bead_id, "in_progress", assignee=owner)
    failed = HostCompletionRecord("failed", launched_at=OLD)
    h.host_completion.records[owner] = failed
    h.research_clan.seed_clan(clan, lead_name=owner, lead=failed, researchers={})
    h.harvest()
    before = h._req(request.request_id)
    assert before.state is S.FAILED
    h.block["modes"] = {"plan": True, "research": True}
    epic = _Epic(h, before)
    epic.runs(epic.one)
    epic.stays_failed(before)
