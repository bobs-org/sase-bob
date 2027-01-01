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
