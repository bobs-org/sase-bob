"""One card for a whole task swarm: its members first, and then its owner."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bob_sase import enforcement
from bob_sase.enforcement import EnforcementSupport
from bob_sase.harvest import QUEUED, WAITING_REASON, agents_to_follow
from bob_sase.ledger import LedgerState, Request, StaleStateError
from bob_sase.logged_runs import LOG_REASON
from bob_sase.sase_api import (
    BeadReturnFacts,
    HostCompletionRecord,
    SaseApiError,
    TaskSwarmMemberRecord,
    TaskSwarmRecord,
)
from bob_sase.task_swarm import (
    failure_reason,
    goes_on,
    has_live_member,
    is_owned_by,
    swarm_stage,
)
from fakes.fake_vault import calls_of
from fakes.tick_world import BEAD, BOB_CLI, World
from test_harvest import (
    DONE_RETURN,
    PLAN_READY,
    Harness,
    _meta,
    _seed_plan_epic,
    _seed_plan_phase,
)

# The harness's own fixtures: this host's name, and one world.
from test_harvest import _host as _host
from test_harvest import h as h

S = LedgerState
FIRST = "20261215120000"
LATER = "20261215121500"

RUNNING = HostCompletionRecord("running", launched_at=FIRST, model="opus")
ASKING = HostCompletionRecord("needs_you", launched_at=FIRST, model="opus")
SETTLED = HostCompletionRecord("settled", outcome="completed", launched_at=FIRST)
FAILED = HostCompletionRecord(
    "failed", outcome="failed", launched_at=FIRST, ended_at=100.0, recovery="none"
)
WAITING = HostCompletionRecord("unknown", waiting=True, launched_at=FIRST)
UNKNOWN = HostCompletionRecord("unknown", launched_at=FIRST)


def _swarm(owner: str = "land", **members: HostCompletionRecord) -> TaskSwarmRecord:
    return TaskSwarmRecord(
        BEAD,
        f"{BEAD}.{owner}",
        {
            f"{BEAD}.{name}": TaskSwarmMemberRecord(
                f"{BEAD}.{name}", f"{BEAD}.{name}", completion
            )
            for name, completion in members.items()
        },
    )


# --------------------------------------------------------------------------- #
# One look at the members
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("members", "kind", "progress"),
    [
        # Nobody has started, or not everybody has launched yet.
        ({}, "queued", "0 of 3 done"),
        (
            {"opus": WAITING, "sonnet": WAITING, "land": WAITING},
            "queued",
            "0 of 3 done",
        ),
        ({"opus": RUNNING}, "working", "0 of 3 done"),
        ({"opus": RUNNING, "sonnet": WAITING}, "working", "0 of 3 done"),
        (
            {"opus": SETTLED, "sonnet": RUNNING, "land": WAITING},
            "working",
            "1 of 3 done",
        ),
        # A step that waits for a settled one is the swarm at work.
        (
            {"opus": SETTLED, "sonnet": WAITING, "land": WAITING},
            "working",
            "1 of 3 done",
        ),
        (
            {"opus": SETTLED, "sonnet": SETTLED, "land": WAITING},
            "working",
            "2 of 3 done",
        ),
        # The owner boots before it waits, which reads as running.
        (
            {"opus": RUNNING, "sonnet": RUNNING, "land": RUNNING},
            "working",
            "0 of 3 done",
        ),
        ({"opus": SETTLED, "land": RUNNING}, "working", "1 of 3 done"),
        # Questions come first, then failures.
        ({"opus": ASKING, "sonnet": RUNNING, "land": WAITING}, "asking", "0 of 3 done"),
        ({"opus": ASKING, "sonnet": FAILED, "land": WAITING}, "asking", "0 of 3 done"),
        ({"opus": ASKING, "sonnet": UNKNOWN, "land": WAITING}, "asking", "0 of 3 done"),
        ({"opus": FAILED, "sonnet": RUNNING, "land": WAITING}, "failed", "0 of 3 done"),
        ({"opus": FAILED, "sonnet": UNKNOWN}, "failed", "0 of 3 done"),
        # A member explains more than an owner that failed because of it.
        ({"opus": FAILED, "sonnet": SETTLED, "land": FAILED}, "failed", "1 of 3 done"),
        # Nothing here is proven.
        ({"opus": UNKNOWN, "sonnet": RUNNING, "land": WAITING}, "unclear", None),
        ({"opus": SETTLED, "sonnet": SETTLED, "land": UNKNOWN}, "unclear", None),
        # From here on the owner decides.
        (
            {"opus": SETTLED, "sonnet": SETTLED, "land": RUNNING},
            "owner",
            "2 of 3 done · landing",
        ),
        (
            {"opus": SETTLED, "sonnet": SETTLED, "land": ASKING},
            "owner",
            "2 of 3 done · landing",
        ),
        ({"opus": SETTLED, "sonnet": SETTLED, "land": FAILED}, "owner", ""),
        ({"opus": UNKNOWN, "sonnet": SETTLED, "land": SETTLED}, "owner", None),
    ],
)
def test_who_decides(
    members: dict[str, HostCompletionRecord], kind: str, progress: str | None
) -> None:
    stage = swarm_stage(_swarm(**members), 3)
    assert (stage.kind, stage.progress) == (kind, progress)


def test_an_unreadable_swarm_is_unclear() -> None:
    assert swarm_stage(TaskSwarmRecord(BEAD), 3).kind == "unclear"


def test_an_owner_among_the_steps_does_not_land() -> None:
    stage = swarm_stage(_swarm("s2", opus=SETTLED, s2=RUNNING), 2)
    assert (stage.kind, stage.progress) == ("owner", "1 of 2 done")


def test_an_owner_that_waits_in_a_later_turn_has_started() -> None:
    first = replace(WAITING, latest_turn=f"{BEAD}.land")
    later = replace(WAITING, latest_turn=f"{BEAD}.land--1")
    for turn, kind in ((first, "working"), (later, "owner")):
        assert swarm_stage(_swarm(opus=SETTLED, land=turn), 2).kind == kind


def test_the_first_failure_names_the_card() -> None:
    late = replace(FAILED, ended_at=200.0)
    unknown = replace(FAILED, ended_at=None)
    stage = swarm_stage(_swarm(opus=late, sonnet=FAILED, haiku=unknown), 4)
    assert [member.name for member in stage.members] == [f"{BEAD}.sonnet"]


def test_progress_fits_on_the_card() -> None:
    members = {f"s{index}": SETTLED for index in range(98)}
    stage = swarm_stage(_swarm(**members, land=RUNNING), 99)
    assert stage.progress is not None and len(stage.progress) <= 40


def test_a_long_name_is_cut_in_the_reason() -> None:
    name = f"{BEAD}.{'x' * 80}"
    reason = failure_reason(BEAD, TaskSwarmMemberRecord(name, name, FAILED))
    assert len(reason) == 60 and reason.endswith("… failed")


def test_what_is_left_of_a_swarm() -> None:
    assert has_live_member(TaskSwarmRecord(BEAD))
    assert has_live_member(_swarm(opus=FAILED, land=WAITING))
    assert has_live_member(_swarm(opus=ASKING))
    assert not has_live_member(_swarm(opus=SETTLED, sonnet=FAILED, land=UNKNOWN))
    assert goes_on(_swarm(opus=SETTLED, land=WAITING))
    assert not goes_on(_swarm(opus=FAILED, land=WAITING))
    assert not goes_on(_swarm(opus=UNKNOWN, land=WAITING))
    assert not goes_on(_swarm(opus=SETTLED, land=SETTLED))


def test_a_later_turn_and_a_retry_of_the_owner_own_the_swarm() -> None:
    owner = TaskSwarmMemberRecord(f"{BEAD}.land", f"{BEAD}.land.r1", RUNNING)
    swarm = TaskSwarmRecord(BEAD, owner.name, {owner.name: owner})
    for name in (".land", ".land--1", ".land.r1", ".land.r1--2"):
        assert is_owned_by(swarm, f"{BEAD}{name}")
    for name in (".opus", "", ".landing"):
        assert not is_owned_by(swarm, f"{BEAD}{name}")


# --------------------------------------------------------------------------- #
# The card
# --------------------------------------------------------------------------- #


def _make_swarm(ledger: Any, request: Request, *, owner: str, agents: int) -> None:
    """What the claim of a swarm's block saves."""
    ledger._conn.execute(
        "UPDATE requests SET swarm_fingerprint = ?, swarm_owner = ?, "
        "swarm_agents = ?, lead_agent = ? WHERE request_id = ?",
        ("a" * 64, owner, agents, f"{request.bead_id}.{owner}", request.request_id),
    )


class Card:
    """A launched swarm of ``opus``, ``sonnet`` and the added ``land``."""

    def __init__(self, h: Harness, *, plan: bool = False, owner: str = "land") -> None:
        self.h = h
        self.owner = owner
        if plan:
            request = h.claim_plan()
        else:
            h.block["enforcement"] = {"enabled": True}
            (request,) = h.claim("Water")
        assert request.enforced and request.bead_id is not None
        self.bead_id = request.bead_id
        self.request_id = request.request_id
        _make_swarm(h.ledger, request, owner=owner, agents=3)
        h.to_launching(h._req(self.request_id), acked=True)
        h.beads.set_status(
            self.bead_id, "in_progress", assignee=f"{self.bead_id}.{owner}"
        )

    def show(self, **members: HostCompletionRecord) -> tuple[str, str]:
        """The members stand like this, a minute passes, and harvest runs."""
        h = self.h
        h.task_swarms.seed(self.bead_id, self.owner, **members)
        name = f"{self.bead_id}.{self.owner}"
        if (completion := members.get(self.owner)) is not None:
            h.host_completion.records[name] = completion
        h.clock.advance(minutes=1)
        h.harvest()
        return self.note

    def retry(self, name: str, completion: HostCompletionRecord) -> None:
        """``<name>.r1`` does the work of ``name`` from now on."""
        swarm = self.h.task_swarms.swarms[self.bead_id]
        assert swarm is not None
        full = f"{self.bead_id}.{name}"
        member = TaskSwarmMemberRecord(full, f"{full}.r1", completion)
        self.h.task_swarms.swarms[self.bead_id] = replace(
            swarm, members={**swarm.members, full: member}
        )

    def returned(self, facts: BeadReturnFacts = DONE_RETURN) -> None:
        self.h.beads.close_done(self.bead_id, return_record=facts)

    @property
    def request(self) -> Request:
        return self.h._req(self.request_id)

    @property
    def note(self) -> tuple[str, str]:
        return self.h.vault.note(self.bead_id)

    @property
    def progress(self) -> str:
        return self.h.vault.claims[self.bead_id].get("progress") or ""

    @property
    def writes(self) -> int:
        return len(calls_of(self.h.vault, "update"))

    @property
    def alerts(self) -> list[dict[str, Any]]:
        posts = self.h.notifier.posts
        return [post for post in posts if str(post["key"]).startswith("launch_failed")]


@pytest.fixture
def card(h: Harness) -> Card:
    return Card(h)


def test_the_card_follows_the_members_and_then_the_owner(card: Card) -> None:
    assert card.show(opus=WAITING, sonnet=WAITING, land=WAITING) == (QUEUED, "")
    assert card.show(opus=RUNNING, sonnet=RUNNING, land=WAITING) == ("running", "")
    assert card.progress == "0 of 3 done"
    assert card.show(opus=SETTLED, sonnet=RUNNING, land=WAITING) == ("running", "")
    assert card.progress == "1 of 3 done"
    assert card.show(opus=SETTLED, sonnet=ASKING, land=WAITING) == (
        "needs_you",
        WAITING_REASON,
    )
    assert card.progress == "1 of 3 done"
    assert card.show(opus=SETTLED, sonnet=SETTLED, land=RUNNING) == ("running", "")
    assert card.progress == "2 of 3 done · landing"
    assert card.show(opus=SETTLED, sonnet=SETTLED, land=ASKING)[0] == "needs_you"
    assert card.request.state is S.LAUNCHED

    card.returned()
    # It is a Review only once the owner has settled, as for one agent.
    assert card.show(opus=SETTLED, sonnet=SETTLED, land=RUNNING) == ("running", "")
    assert card.show(opus=SETTLED, sonnet=SETTLED, land=SETTLED) == ("review", "")
    assert card.request.state is S.REVIEW
    assert card.progress == "" and card.alerts == []
    assert card.h.vault.recorded(card.bead_id)["summary"] == DONE_RETURN.summary


def test_the_facts_speak_for_everybody(card: Card) -> None:
    """One member's model is not the swarm's, and its start is the first one's."""
    late = replace(RUNNING, launched_at=LATER, model="sonnet")
    card.show(opus=late, sonnet=RUNNING, land=WAITING)
    facts = card.h.vault.facts(card.bead_id)
    assert facts["launched_at"].startswith("2026-12-15T17:00:00")
    assert "model" not in facts


def test_a_quiet_swarm_costs_no_commit(card: Card) -> None:
    card.h.block["dispatch"]["heartbeat_seconds"] = 3600
    stages: list[dict[str, HostCompletionRecord]] = [
        {"opus": WAITING, "sonnet": WAITING, "land": WAITING},
        {"opus": RUNNING, "sonnet": RUNNING, "land": WAITING},
        {"opus": SETTLED, "sonnet": ASKING, "land": WAITING},
        {"opus": SETTLED, "sonnet": SETTLED, "land": RUNNING},
    ]
    for members in stages:
        card.show(**members)
        writes = card.writes
        for _ in range(3):
            card.show(**members)
        assert card.writes == writes


def test_a_card_at_work_does_not_go_back_to_queued(card: Card) -> None:
    card.show(opus=RUNNING, sonnet=WAITING, land=WAITING)
    assert card.show(opus=WAITING, sonnet=WAITING, land=WAITING) == ("running", "")


@pytest.mark.parametrize(
    ("facts", "want"),
    [
        (
            BeadReturnFacts("declined", "Not worth it", "", (), "nothing to do"),
            S.DECLINED,
        ),
        (None, S.FAILED),
    ],
)
def test_an_owner_ends_the_card_as_one_agent_does(
    card: Card, facts: BeadReturnFacts | None, want: LedgerState
) -> None:
    card.show(opus=SETTLED, sonnet=SETTLED, land=RUNNING)
    if facts is not None:
        card.returned(facts)
    card.show(opus=SETTLED, sonnet=SETTLED, land=replace(SETTLED, recovery="none"))
    assert card.request.state is want and card.progress == ""
    # No member failed, so there is none to start again.
    assert not any("sase bead work" in str(post["notes"]) for post in card.alerts)


# --------------------------------------------------------------------------- #
# A member that fails
# --------------------------------------------------------------------------- #


def test_a_failed_member_fails_the_card_at_once(card: Card) -> None:
    card.show(opus=RUNNING, sonnet=RUNNING, land=WAITING)
    for _ in range(3):
        note = card.show(opus=FAILED, sonnet=RUNNING, land=WAITING)
        assert note == ("failed", "opus failed")
    assert (card.request.state, card.request.reason) == (S.FAILED, "opus failed")
    assert card.progress == ""
    (alert,) = card.alerts
    assert alert["title"] == f"{card.bead_id} failed: opus failed"
    assert f"run `sase bead work {card.bead_id}`." in str(alert["notes"])


def test_a_question_comes_before_a_failure(card: Card) -> None:
    card.show(opus=FAILED, sonnet=ASKING, land=WAITING)
    assert card.note == ("needs_you", WAITING_REASON) and card.alerts == []
    card.show(opus=FAILED, sonnet=RUNNING, land=WAITING)
    assert card.note == ("failed", "opus failed") and len(card.alerts) == 1


@pytest.mark.parametrize("same_name", [True, False])
def test_a_retried_member_brings_the_card_back(card: Card, same_name: bool) -> None:
    card.show(opus=FAILED, sonnet=SETTLED, land=WAITING)
    again = replace(RUNNING, launched_at=LATER)
    if same_name:
        card.h.task_swarms.seed(
            card.bead_id, "land", opus=again, sonnet=SETTLED, land=WAITING
        )
    else:
        card.retry("opus", again)
    card.h.harvest()
    assert card.note == ("running", "") and card.progress == "1 of 3 done"
    request = card.request
    assert (request.state, request.reason) == (S.LAUNCHED, None)
    # The bead never changed hands.
    assert (request.first_worker, request.worker_run) == (None, None)
    assert request.lead_agent == f"{card.bead_id}.land"
    suffix = "" if same_name else ".r1"
    assert card.h.vault.resumed == [(card.bead_id, f"{card.bead_id}.opus{suffix}")]
    assert "ended_at" not in card.h.vault.facts(card.bead_id)

    card.h.harvest()
    assert len(card.h.vault.resumed) == 1
    card.returned()
    card.show(opus=SETTLED, sonnet=SETTLED, land=SETTLED)
    assert card.request.state is S.REVIEW and len(card.alerts) == 1


def test_a_retry_that_ended_between_two_ticks_counts(card: Card) -> None:
    card.show(opus=FAILED, sonnet=SETTLED, land=WAITING)
    done = replace(SETTLED, launched_at=LATER)
    assert card.show(opus=done, sonnet=SETTLED, land=RUNNING) == ("running", "")
    assert card.request.state is S.LAUNCHED


def test_a_retry_that_fails_too_alerts_once_more(card: Card) -> None:
    card.show(opus=FAILED, sonnet=SETTLED, land=WAITING)
    card.show(opus=replace(RUNNING, launched_at=LATER), sonnet=SETTLED, land=WAITING)
    again = replace(FAILED, launched_at=LATER, ended_at=300.0)
    for _ in range(2):
        card.show(opus=again, sonnet=SETTLED, land=WAITING)
    assert card.note == ("failed", "opus failed")
    keys = [str(post["key"]) for post in card.alerts]
    assert len(keys) == 2 and len(set(keys)) == 2


@pytest.mark.parametrize(
    "members",
    [
        # The run that failed, seen again under any verdict.
        {"opus": RUNNING, "sonnet": SETTLED, "land": WAITING},
        # Another member is newer, and the failed one is as it was.
        {"opus": FAILED, "sonnet": replace(RUNNING, launched_at=LATER)},
        # One came back and another one failed.
        {"opus": replace(RUNNING, launched_at=LATER), "sonnet": FAILED},
        {"opus": replace(RUNNING, launched_at=LATER), "sonnet": UNKNOWN},
        {"opus": replace(RUNNING, launched_at=None), "sonnet": SETTLED},
    ],
)
def test_no_proven_retry_leaves_the_card_failed(
    card: Card, members: dict[str, HostCompletionRecord]
) -> None:
    card.show(opus=FAILED, sonnet=SETTLED, land=WAITING)
    card.show(**{"land": WAITING, **members})
    assert card.request.state is S.FAILED and card.h.vault.resumed == []


def test_an_old_bob_leaves_a_retried_card_failed_until_the_return(card: Card) -> None:
    card.h.vault.resumes = False
    card.show(opus=FAILED, sonnet=SETTLED, land=WAITING)
    again = replace(RUNNING, launched_at=LATER)
    card.show(opus=again, sonnet=SETTLED, land=WAITING)
    assert card.note == ("failed", "opus failed")
    card.returned()
    done = replace(SETTLED, launched_at=LATER)
    card.show(opus=done, sonnet=SETTLED, land=SETTLED)
    assert card.request.state is S.REVIEW and card.note == ("review", "")


def test_a_resume_that_stopped_after_the_card_is_finished(
    card: Card, monkeypatch: pytest.MonkeyPatch
) -> None:
    card.show(opus=FAILED, sonnet=SETTLED, land=WAITING)
    again = replace(RUNNING, launched_at=LATER)
    with monkeypatch.context() as patch:

        def crash(_request_id: str) -> None:
            raise KeyboardInterrupt

        patch.setattr(card.h.ledger, "resume", crash)
        with pytest.raises(KeyboardInterrupt):
            card.show(opus=again, sonnet=SETTLED, land=WAITING)
    assert card.note == ("running", "") and card.request.state is S.FAILED
    card.show(opus=again, sonnet=SETTLED, land=WAITING)
    assert card.request.state is S.LAUNCHED and len(card.h.vault.resumed) == 1


def test_only_the_current_failed_swarm_resumes(card: Card) -> None:
    with pytest.raises(StaleStateError):
        card.h.ledger.resume(card.request_id)


def test_an_outsider_that_takes_the_bead_over_decides(
    card: Card, tmp_path: Path
) -> None:
    card.show(opus=FAILED, sonnet=RUNNING, land=WAITING)
    h = card.h
    arts = _meta(
        tmp_path / "run-coder",
        bead_id=card.bead_id,
        started_at=h.clock.now.isoformat(),
    )
    h.beads.set_status(card.bead_id, "in_progress", assignee="coder")
    h.agents.seed("coder", is_live=True, artifacts_dir=arts)
    h.host_completion.seed("coder", "running")
    for _ in range(2):
        card.show(opus=FAILED, sonnet=RUNNING, land=WAITING)
        assert card.note == ("running", "") and card.progress == ""
    assert card.request.lead_agent == "coder" and len(card.alerts) == 1


# --------------------------------------------------------------------------- #
# Reads that prove nothing
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("before", [RUNNING, ASKING, FAILED])
def test_an_unreadable_swarm_changes_nothing(
    card: Card, before: HostCompletionRecord
) -> None:
    card.show(opus=before, sonnet=RUNNING, land=WAITING)
    was = (card.note, card.progress, card.writes, card.request.state, card.alerts)
    card.h.task_swarms.swarms[card.bead_id] = TaskSwarmRecord(card.bead_id)
    for _ in range(3):
        card.h.clock.advance(minutes=20)
        card.h.harvest()
    now = (card.note, card.progress, card.writes, card.request.state, card.alerts)
    assert now == was


def test_an_unclear_member_changes_nothing(card: Card) -> None:
    card.show(opus=SETTLED, sonnet=RUNNING, land=WAITING)
    writes = card.writes
    card.show(opus=UNKNOWN, sonnet=RUNNING, land=WAITING)
    assert card.writes == writes and card.progress == "1 of 3 done"


def test_an_unreadable_bead_store_changes_nothing(
    card: Card, monkeypatch: pytest.MonkeyPatch
) -> None:
    card.show(opus=RUNNING, sonnet=RUNNING, land=WAITING)
    writes = card.writes

    def broken(*_args: Any) -> None:
        raise SaseApiError("bead_store", RuntimeError("busy"))

    monkeypatch.setattr(card.h.beads, "bead", broken)
    card.show(opus=FAILED, sonnet=RUNNING, land=WAITING)
    assert card.writes == writes and card.request.state is S.LAUNCHED


def test_a_sase_without_the_lookup_follows_the_owner(card: Card) -> None:
    card.h.host_completion.seed(f"{card.bead_id}.land", "running")
    card.h.harvest()
    assert card.note == ("running", "") and card.progress == ""


# --------------------------------------------------------------------------- #
# A plan
# --------------------------------------------------------------------------- #


def test_a_planning_swarm_shows_its_epic_once_it_has_one(h: Harness) -> None:
    card = Card(h, plan=True)
    assert h.plan_support == PLAN_READY
    card.show(opus=RUNNING, sonnet=RUNNING, land=WAITING)
    assert card.note == ("running", "") and card.progress == "0 of 3 done"
    card.show(opus=SETTLED, sonnet=SETTLED, land=RUNNING)
    assert card.progress == "2 of 3 done · landing"
    assert card.show(
        opus=SETTLED,
        sonnet=SETTLED,
        land=replace(ASKING, pending_gate_kind="plan_approval"),
    ) == ("needs_you", "plan approval")

    epic = _seed_plan_epic(h, card.request)
    phase = _seed_plan_phase(h, card.request, epic)
    h.host_completion.seed(phase.id, "running")
    answered = replace(UNKNOWN, outcome="gate_answered")
    for _ in range(2):
        card.show(opus=SETTLED, sonnet=SETTLED, land=answered)
        assert card.note == ("running", "") and card.progress == "Epic · 0/1"
    assert card.request.state is S.LAUNCHED


# --------------------------------------------------------------------------- #
# Canceled, dropped, logged
# --------------------------------------------------------------------------- #

MEMBERS_WORK = {"opus": SETTLED, "sonnet": RUNNING, "land": WAITING}
OWNER_WORKS = {"opus": SETTLED, "sonnet": SETTLED, "land": RUNNING}
STAGES = pytest.mark.parametrize(
    ("members", "live"),
    [(MEMBERS_WORK, "sonnet"), (OWNER_WORKS, "land")],
    ids=["members", "owner"],
)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    ready = EnforcementSupport(True, True)
    monkeypatch.setattr(enforcement, "detect_enforcement_support", lambda **_kw: ready)
    return World(tmp_path)


def _stand(world: World, **members: HostCompletionRecord) -> None:
    world.task_swarms.seed(BEAD, "land", **members)
    for name, completion in members.items():
        full = f"{BEAD}.{name}"
        world.host_completion.records[full] = completion
        live = completion.verdict in ("running", "needs_you") or completion.waiting
        world.agents.seed(full, is_live=live, is_done=not live)


def _at_work(world: World, members: dict[str, HostCompletionRecord]) -> None:
    world.block["enforcement"] = {"enabled": True}
    request = world.gated()
    assert world.answer().status == "ok"
    # Intake knows a swarm by a sase that can plan one, which not every test has.
    ledger = world.ledger()
    _make_swarm(ledger, request, owner="land", agents=3)
    ledger.close()
    world.beads.set_status(BEAD, "in_progress", assignee=f"{BEAD}.land")
    _stand(world, **members)
    world.tick()
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")


@STAGES
def test_a_canceled_swarm_is_dropped_once_nobody_is_left(
    world: World, members: dict[str, HostCompletionRecord], live: str
) -> None:
    _at_work(world, members)
    world.sase.rounds[BEAD] = 3
    world.cancel_task()
    for _ in range(3):
        world.tick()
    assert world.bead.resolution == "canceled"
    # The killed members read as failed, and one is still there.
    killed = replace(FAILED, outcome="killed")
    _stand(world, **{**members, "opus": killed})
    world.tick()
    assert world.note == ("running", "") and world.failures() == []
    _stand(world, **{**members, "opus": killed, live: killed})
    world.tick()
    world.assert_dropped()


@STAGES
def test_a_bead_canceled_in_sase_waits_for_every_member(
    world: World, members: dict[str, HostCompletionRecord], live: str
) -> None:
    _at_work(world, members)
    world.sase.rounds[BEAD] = 2
    world.sase.close(BOB_CLI, BEAD)
    killed = replace(FAILED, outcome="killed")
    _stand(world, **{**members, "opus": killed})
    world.tick()
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")
    _stand(world, **{**members, "opus": killed, live: killed})
    world.sase.stop(BEAD)
    world.tick()
    assert world.request.state is S.DROPPED and world.note[0] == "dropped"
    assert world.failures() == []


@STAGES
def test_a_dropped_card_leaves_the_bead_of_a_live_swarm(
    world: World, members: dict[str, HostCompletionRecord], live: str
) -> None:
    _at_work(world, members)
    world.vault.set_note_state(BEAD, "dropped")
    world.tick()
    assert world.request.state is S.DROPPED
    assert world.request.bead_settled == "left_open"
    assert world.bead.status == "in_progress" and world.sase.cancels == []


@pytest.mark.parametrize(
    ("left", "closes"), [("unreadable", False), ("a member", False), ("nobody", True)]
)
def test_a_dropped_card_closes_the_bead_only_when_no_member_is_left(
    world: World, left: str, closes: bool
) -> None:
    """Nothing but the members says here that the launch got through."""
    _at_work(world, MEMBERS_WORK)
    ledger = world.ledger()
    ledger._conn.execute(
        "UPDATE requests SET launch_submitted_at = NULL, launch_proc_id = NULL"
    )
    ledger.close()
    world.bead.status = "open"
    # The owner is gone, so a look at it alone would find nobody.
    end = RUNNING if left == "a member" else FAILED
    _stand(world, opus=FAILED, sonnet=end, land=FAILED)
    if left == "unreadable":
        world.task_swarms.swarms[BEAD] = TaskSwarmRecord(BEAD)
    world.vault.set_note_state(BEAD, "dropped")
    world.tick()
    assert world.request.state is S.DROPPED
    assert world.bead.status == ("closed" if closes else "open")


@STAGES
def test_a_logged_swarm_settles_once_every_member_is_gone(
    world: World, members: dict[str, HostCompletionRecord], live: str
) -> None:
    _at_work(world, members)
    world.bead.status, world.bead.resolution = "closed", "done"
    world.vault.log_run(BEAD)
    world.tick()
    assert "log_settled_at" not in world.vault.claims[BEAD]
    swarm = world.task_swarms.swarms[BEAD]
    world.task_swarms.swarms[BEAD] = TaskSwarmRecord(BEAD)
    for name in members:
        world.agents.seed(f"{BEAD}.{name}", is_done=True)
    world.tick()
    assert "log_settled_at" not in world.vault.claims[BEAD]
    world.task_swarms.swarms[BEAD] = swarm
    world.tick()
    assert world.vault.claims[BEAD]["log_settled_at"]
    assert world.request.state is S.DROPPED


@STAGES
def test_a_logged_swarm_is_stopped_as_a_whole(
    world: World, members: dict[str, HostCompletionRecord], live: str
) -> None:
    _at_work(world, members)
    world.sase.rounds[BEAD] = 2
    world.vault.log_run(BEAD)
    world.tick()
    assert world.sase.cancels[0] == (BEAD, LOG_REASON)
    assert "log_settled_at" not in world.vault.claims[BEAD]
    for _ in range(2):
        world.tick()
    assert world.vault.claims[BEAD]["log_settled_at"] and world.failures() == []


# --------------------------------------------------------------------------- #
# One read
# --------------------------------------------------------------------------- #


def test_a_followed_swarm_is_read_with_the_others(card: Card) -> None:
    card.show(opus=RUNNING, sonnet=RUNNING, land=WAITING)
    names, clans, swarms = agents_to_follow(card.h.ledger, card.h.beads)
    assert names == {f"{card.bead_id}.land"}
    assert (clans, swarms) == (set(), {card.bead_id})
    assert json.loads(card.request.note_facts or "{}")["launched_at"]


@pytest.mark.parametrize("owner_started", [True, False])
def test_an_owner_whose_epic_goes_on_brings_the_card_back(
    h: Harness, owner_started: bool
) -> None:
    card = Card(h, plan=True)
    epic = _seed_plan_epic(h, card.request)
    phase = _seed_plan_phase(h, card.request, epic)
    failed = replace(FAILED, launched_at="20261215120000")
    h.host_completion.records[phase.id] = failed
    done = {"opus": SETTLED, "sonnet": SETTLED, "land": SETTLED}
    assert card.show(**done) == ("failed", "phase failed")

    h.host_completion.records[phase.id] = replace(RUNNING, launched_at=LATER)
    if not owner_started:
        # A member works again, so the next tick would not read the epic.
        card.show(opus=RUNNING, sonnet=SETTLED, land=WAITING)
        assert card.request.state is S.FAILED and h.vault.resumed == []
        return
    for _ in range(2):
        assert card.show(**done) == ("running", "")
    assert card.progress == "Epic · 0/1"
    assert h.vault.resumed == [(card.bead_id, phase.id)]
    assert card.request.lead_agent == f"{card.bead_id}.land"
