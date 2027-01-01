"""Tests for claiming an existing Bob bead by bead ID or plan."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from bob_sase.claim import ClaimResult, claim_for_running_agent
from bob_sase.claim_bead import (
    _closed_bead_message,
    is_explicit_plan,
    is_task_locator,
    looks_like_bead_id,
)
from bob_sase.cli import main
from bob_sase.commands import _print_claim
from bob_sase.errors import BobCommandError
from bob_sase.ledger import Ledger, LedgerState, ledger_path, open_ledger
from bob_sase.sase_api import (
    BeadReturnFacts,
    BeadTakeoverRefused,
    PlanBeadTarget,
    PlanTargetFacts,
    RunningClaimOutcome,
    SaseApiError,
    TurnBeadConflictError,
    WorksOn,
)
from bob_sase.takeover import CODERLESS
from bob_sase.task_types import AGENT_INSTRUCTIONS_FIELD, QUESTION_FIELD
from fakes.fake_beads import FakeBeads, StoredBead
from fakes.fake_vault import UNANSWERED, tagged
from test_claim import BOB_CLI, SASE, ClaimHarness, Clock

S = LedgerState


@dataclass
class FakePlanResolver:
    """In-memory :class:`PlanResolver` for claim_bead unit tests."""

    located: dict[str, tuple[Path, ...]] = field(default_factory=dict)
    targets: dict[Path, PlanTargetFacts] = field(default_factory=dict)
    locate_error: BaseException | None = None
    resolve_error: BaseException | None = None

    def register(
        self,
        selector: str,
        path: Path,
        target: PlanTargetFacts,
        *,
        aliases: tuple[str, ...] = (),
    ) -> None:
        for key in (selector, str(path), path.name, path.stem, *aliases):
            self.located[key] = (path,)
        self.targets[path] = target

    def locate(self, selector: str) -> tuple[Path, ...]:
        if self.locate_error is not None:
            raise self.locate_error
        return self.located.get(selector, ())

    def resolve(self, path: Path) -> PlanTargetFacts:
        if self.resolve_error is not None:
            raise self.resolve_error
        return self.targets[path]


@dataclass
class FakeRunningBeadClaimer:
    """In-memory :class:`RunningBeadClaimer` backed by :class:`FakeBeads`."""

    beads: FakeBeads
    prefixes: dict[str, str] = field(
        default_factory=lambda: {"bob-cli": BOB_CLI, "sase": SASE}
    )
    refusals: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    error: BaseException | None = None
    claims: list[tuple[str, str, str, str | None, str | None]] = field(
        default_factory=list
    )
    checks: list[tuple[str, str, str, str | None]] = field(default_factory=list)

    def project_keys(self, bead_id: str) -> frozenset[str]:
        top = bead_id.split(".", maxsplit=1)[0]
        prefix, sep, _ = top.rpartition("-")
        if not sep or prefix not in self.prefixes:
            return frozenset()
        return frozenset({self.prefixes[prefix]})

    def check_takeover(
        self,
        project: str,
        bead_id: str,
        *,
        agent_name: str,
        session: str | None = None,
    ) -> None:
        self.checks.append((project, bead_id, agent_name, session))
        if self.error is not None:
            raise self.error
        if bead_id in self.refusals:
            message, hint = self.refusals[bead_id]
            raise BeadTakeoverRefused(message, hint=hint)

    def claim(
        self,
        project: str,
        bead_id: str,
        *,
        agent_name: str,
        artifacts_dir: Path,
        session: str | None = None,
        run_id: str | None = None,
    ) -> RunningClaimOutcome:
        del artifacts_dir
        self.claims.append((project, bead_id, agent_name, session, run_id))
        if self.error is not None:
            raise self.error
        if bead_id in self.refusals:
            message, hint = self.refusals[bead_id]
            raise BeadTakeoverRefused(message, hint=hint)
        stored = self.beads.get(bead_id)
        assignee = session or agent_name
        previous = stored.assignee
        taken_over_from: str | None = None
        notice: str | None = None
        if stored.status == "in_progress" and previous and previous != assignee:
            taken_over_from = previous
            notice = (
                f"Host notice: you have taken bead `{bead_id}` over from "
                f"`{previous}` (its run ended without finishing). "
                f"See what that agent did with `sase agent show {previous}`."
            )
        stored.status = "in_progress"
        stored.assignee = assignee
        return RunningClaimOutcome(
            bead=stored.record(),
            taken_over_from=taken_over_from,
            notice=notice,
        )


class BeadClaimHarness(ClaimHarness):
    """Extends :class:`ClaimHarness` with plan and takeover-claimer fakes."""

    def __init__(self, root: Path, clock: Clock) -> None:
        super().__init__(root, clock)
        self.plans = FakePlanResolver()
        self.claimer = FakeRunningBeadClaimer(self.beads)

    def claim_target(
        self,
        target: str,
        *,
        source: Any = "cli",
        mode: str = "auto",
        dry_run: bool = False,
        env: dict[str, str] | None = None,
        bind_bead: Any = None,
    ) -> ClaimResult:
        return claim_for_running_agent(
            target,
            source=source,
            mode=mode,
            dry_run=dry_run,
            env=self.env if env is None else env,
            config=self.config,
            bob=self.vault,
            directory=self.directory,
            beads=self.beads,
            agents=self.agents,
            bind_bead=self.bind if bind_bead is None else bind_bead,
            clock=self.clock,
            new_request_id=self.next_request_id,
            wait_seconds=0.0,
            plans=self.plans,
            bead_claim=self.claimer,
        )

    def switch_worker(
        self, name: str, *, run: str = "20261218140000", **extra_meta: Any
    ) -> Path:
        art = self.root / "artifacts" / run
        art.mkdir(parents=True, exist_ok=True)
        meta: dict[str, Any] = {"name": name, "model": "claude/opus", **extra_meta}
        (art / "agent_meta.json").write_text(json.dumps(meta), encoding="utf-8")
        self.artifacts_dir = art
        self.meta_path = art / "agent_meta.json"
        self.agents.seed(name, artifacts_dir=art, is_live=True)
        self.env = {
            **self.env,
            "SASE_AGENT_NAME": name,
            "SASE_ARTIFACTS_DIR": str(art),
        }
        return art

    def seed_failed_run(
        self,
        *,
        title: str = "Fix images from Google Keep!",
        mode: str = "direct",
        question: Any = None,
        gmail: bool = False,
        todos: int = 0,
        instructions: bool = False,
        works_on: WorksOn | None = None,
        intake: bool = False,
    ) -> tuple[str, str, str]:
        """Create a Bob task + bead + Failed card + Failed ledger row.

        Returns ``(bead_id, request_id, fresh_delivery_instructions)``.
        """
        task = tagged(
            title,
            block_id="t1",
            question=question,
            flags={"gmail": True} if gmail else {},
            todo_count=todos,
        )
        self.vault.add("bob.md", task)
        fresh = self.claim("bob.md#^t1", mode=mode)
        assert fresh.status == "attached"
        assert fresh.bead_id is not None and fresh.request_id is not None
        assert fresh.delivery_instructions is not None
        bead_id = fresh.bead_id
        request_id = fresh.request_id

        stored = self.beads.get(bead_id)
        if instructions:
            stored.fields[AGENT_INSTRUCTIONS_FIELD] = "Always keep tests green."
        if works_on is not None:
            stored.works_on = works_on
        if question is not None:
            stored.fields[QUESTION_FIELD] = "true"
            stored.requires_answer = True

        # Transition card and ledger to Failed (as harvest does when worker-1 dies).
        self.vault.dispatch_update(
            agent=bead_id,
            request=request_id,
            state="failed",
            reason="run failed",
            ended_at="2026-12-18T17:10:00+00:00",
        )
        with open_ledger(self.env, clock=self.clock) as ledger:
            if intake:
                ledger._conn.execute(
                    "UPDATE requests SET claim_source = 'intake', "
                    "worker_agent = NULL, worker_run = NULL WHERE request_id = ?",
                    (request_id,),
                )
            ledger.annotate(
                request_id,
                expect=S.LAUNCHED,
                note_state="failed",
                note_reason="run failed",
                note_progress="Plan · 1/2" if mode == "plan" else None,
            )
            ledger.transition(
                request_id, expect=S.LAUNCHED, to=S.FAILED, reason="run failed"
            )
        self.agents.seed("worker-1", artifacts_dir=self.artifacts_dir, is_done=True)
        self.switch_worker("worker-2")
        return bead_id, request_id, fresh.delivery_instructions

    def seed_coderless_run(self, *, reason: str = CODERLESS) -> tuple[str, str]:
        """A plan that was approved without its coder, so its card says Declined."""
        bead_id, request_id, _ = self.seed_failed_run(mode="plan")
        self.vault.set_note_state(bead_id, "declined", reason)
        with open_ledger(self.env, clock=self.clock) as ledger:
            ledger.transition(request_id, expect=S.FAILED, to=S.DECLINED)
            ledger.annotate(
                request_id, expect=S.DECLINED, note_state="declined", note_reason=reason
            )
        return bead_id, request_id


@pytest.fixture
def bh(tmp_path: Path) -> Iterator[BeadClaimHarness]:
    yield BeadClaimHarness(tmp_path, Clock())


# --------------------------------------------------------------------------- #
# Target classification
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("value", "task", "plan", "bead"),
    [
        ("bob:gkeep-images", True, False, False),
        ("[[bob#^gkeep-images]]", True, False, False),
        ("bob.md#^t1", True, False, False),
        ("bob.md@1a2b3c4d", True, False, False),
        ("bob.md@oldkey", True, False, False),
        ("plan:202612/fix.md", False, True, False),
        ("@plan:202612/fix.md", False, True, False),
        ("plans:202612/fix", False, True, False),
        ("/tmp/fix.md", False, True, False),
        ("202612/fix", False, True, False),
        ("fix.md", False, True, False),
        ("bob-cli-1", False, False, True),
        ("dev-3m.1.7", False, False, True),
        ("bob_failed_run_takeover", False, False, False),
    ],
)
def test_target_classification(value: str, task: bool, plan: bool, bead: bool) -> None:
    assert is_task_locator(value) is task
    assert is_explicit_plan(value) is plan
    assert looks_like_bead_id(value) is bead


# --------------------------------------------------------------------------- #
# Claim by bead ID & by plan: takeover, card resume, ledger, instructions
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("intake", [False, True])
def test_claim_by_bead_id_takes_over_resumes_card_and_replays(
    bh: BeadClaimHarness, intake: bool
) -> None:
    bead_id, request_id, fresh_instructions = bh.seed_failed_run(
        title="Fix SECRET-TITLE-1234", intake=intake
    )
    bh.clock.advance(minutes=10)

    taken = bh.claim_target(bead_id)

    assert taken.status == "attached"
    assert taken.reason == "attached"
    assert taken.bead_id == bead_id
    assert taken.request_id == request_id
    assert taken.mode == "direct"
    assert taken.project == "bob-cli"
    assert taken.worker_agent == "worker-2"
    assert taken.note_stem == bead_id
    assert taken.notice is not None
    assert f"`{bead_id}`" in taken.notice and "`worker-1`" in taken.notice
    assert taken.delivery_instructions == fresh_instructions
    assert "SECRET-TITLE-1234" not in json.dumps(taken.to_json())
    assert BOB_CLI not in json.dumps(taken.to_json())

    # Bead, turn meta, Bob card, and dispatch ledger all moved to worker-2.
    assert bh.beads.get(bead_id).assignee == "worker-2"
    assert bh.read_meta()["bead_id"] == bead_id
    assert bh.vault.note(bead_id) == ("running", "")
    assert bh.vault.resumed == [(bead_id, "worker-2")]
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        req = ledger.request(request_id)
        assert req is not None
        assert req.state is S.LAUNCHED
        assert req.worker_agent == "worker-2"
        assert req.worker_run == bh.artifacts_dir.name
        assert req.first_worker is not None

    # Repeating the command prints the exact same instructions and changes nothing.
    writes_before = list(bh.vault.writes())
    claims_before = list(bh.claimer.claims)
    replay = bh.claim_target(bead_id)
    assert replay.status == "already_attached"
    assert replay.bead_id == bead_id
    assert replay.delivery_instructions == fresh_instructions
    assert replay.notice is None
    assert bh.vault.writes() == writes_before
    assert bh.claimer.claims == claims_before

    # Task-locator replay also succeeds cleanly after an intake takeover.
    loc_replay = bh.claim_target("bob.md#^t1")
    assert loc_replay.status == "already_attached"
    assert loc_replay.bead_id == bead_id


@pytest.mark.parametrize(
    "selector",
    [
        "plan:202612/fix_images.md",
        "@plan:202612/fix_images.md",
        "202612/fix_images",
        "fix_images.md",
        "fix_images",
        "bob-cli-fix",
    ],
)
def test_claim_by_plan_resolves_and_takes_over(
    bh: BeadClaimHarness, tmp_path: Path, selector: str
) -> None:
    bead_id, request_id, _ = bh.seed_failed_run(mode="plan")
    plan_path = tmp_path / "202612" / "fix_images.md"
    stored = bh.beads.get(bead_id)
    bh.plans.register(
        selector.removeprefix("@"),
        plan_path,
        PlanTargetFacts(
            path=plan_path,
            tier="tale",
            project=BOB_CLI,
            planner="worker-1",
            bead=PlanBeadTarget(id=bead_id, state="open", bead=stored.record()),
        ),
        aliases=("plan:202612/fix_images.md", "202612/fix_images", "bob-cli-fix"),
    )

    taken = bh.claim_target(selector)

    assert taken.status == "attached"
    assert taken.bead_id == bead_id
    assert taken.request_id == request_id
    assert taken.mode == "plan"
    assert taken.notice is not None
    # An approved plan gives coder delivery instructions (record return + close),
    # not "propose a new plan".
    assert taken.delivery_instructions is not None
    assert f"sase bead return {bead_id}" in taken.delivery_instructions
    assert 'bead_action: "close"' in taken.delivery_instructions
    assert "while proposing your plan" not in taken.delivery_instructions
    assert bh.read_meta()["bead_id"] == bead_id
    assert bh.vault.note(bead_id) == ("running", "")
    assert bh.vault.resumed == [(bead_id, "worker-2")]

    # Second run via the same plan replays with identical instructions and no writes.
    writes_before = list(bh.vault.writes())
    claims_before = list(bh.claimer.claims)
    replay = bh.claim_target(selector)
    assert replay.status == "already_attached"
    assert replay.delivery_instructions == taken.delivery_instructions
    assert bh.vault.writes() == writes_before
    assert bh.claimer.claims == claims_before


def test_claim_by_bead_id_preserves_question_email_todos_and_instructions(
    bh: BeadClaimHarness,
) -> None:
    bead_id, _, fresh_instructions = bh.seed_failed_run(
        question=UNANSWERED, gmail=True, todos=2
    )
    taken = bh.claim_target(bead_id)
    assert taken.status == "attached"
    assert taken.delivery_instructions == fresh_instructions
    assert f"sase bob answer {bead_id}" in (taken.delivery_instructions or "")
    assert f"sase bob mail {bead_id}" in (taken.delivery_instructions or "")
    assert "2 TODOs" in (taken.delivery_instructions or "")


def test_claim_by_bead_id_handles_missing_task_and_instructions_fallback(
    bh: BeadClaimHarness,
) -> None:
    bead_id, _, _ = bh.seed_failed_run(
        question=UNANSWERED,
        gmail=True,
        instructions=True,
        works_on=WorksOn("bob-cli-99", "when_done"),
    )
    # Remove the task from the fake vault so request_for_task fails; bead metadata
    # still supplies question, email, instructions, and #for rules.
    bh.vault.notes.clear()
    taken = bh.claim_target(bead_id)
    assert taken.status == "attached"
    text = taken.delivery_instructions or ""
    assert f"sase bob answer {bead_id}" in text
    assert f"sase bob mail {bead_id}" in text
    assert f"Follow the Instructions section of {bead_id}" in text
    assert "This task is for bead `bob-cli-99`" in text


# --------------------------------------------------------------------------- #
# Every refusal in the takeover rule
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("kind", "setup_kwargs", "expect_snippet"),
    [
        (
            "return_done",
            {
                "return_record": BeadReturnFacts(
                    outcome="done", summary="Shipped the fix"
                )
            },
            "Shipped the fix",
        ),
        (
            "return_no_summary",
            {"return_record": BeadReturnFacts(outcome="partial", summary="")},
            "returned (partial)",
        ),
        ("close_reason", {"close_reason": "Already fixed upstream"}, "Already fixed"),
        ("resolution", {"resolution": "canceled"}, "canceled"),
        ("bare_closed", {}, "already closed"),
    ],
)
def test_refuses_closed_bead_and_shows_how_it_ended(
    bh: BeadClaimHarness,
    kind: str,
    setup_kwargs: dict[str, Any],
    expect_snippet: str,
) -> None:
    del kind
    bead_id, _, _ = bh.seed_failed_run()
    stored = bh.beads.get(bead_id)
    stored.status = "closed"
    for key, value in setup_kwargs.items():
        setattr(stored, key, value)

    refused = bh.claim_target(bead_id)
    assert refused.status == "refused"
    assert refused.reason == "bead_closed"
    assert expect_snippet in (refused.message or "")
    assert f"sase bead open {bead_id}" in (refused.hint or "")
    assert bh.claimer.claims == []
    assert "bead_id" not in bh.read_meta()


@pytest.mark.parametrize(
    ("rule_case", "message", "hint"),
    [
        (
            "completion_failed",
            "Nothing was started for bead bob-cli-1: worker-1 finished its work on it, "
            "but the work could not be committed and the bead could not be closed.",
            "To finish that work: sase run '...'\n"
            "To give that work up, run this and try again: "
            "sase bead update bob-cli-1 -s in_progress -a ''",
        ),
        (
            "owned_running",
            "Nothing was started for bead bob-cli-1: worker-1 is working on it.",
            "To stop it first: sase agent kill -n worker-1\n"
            "Then try again two minutes later.",
        ),
        (
            "owned_gate",
            "Nothing was started for bead bob-cli-1: "
            "worker-1 is waiting for you to answer its gate.",
            "To stop it first: sase agent kill -n worker-1",
        ),
        (
            "owned_parked_hijack",
            "Nothing was started for bead bob-cli-1: "
            "worker-1 was hijacked and is parked with its work.",
            "Choose how it goes on with: sase agent recover worker-1",
        ),
        (
            "delegated",
            "Nothing was started for bead bob-cli-1: "
            "worker-1 passed it on to bob-cli-2, which is still open.",
            "Look at that work with: sase bead show bob-cli-2",
        ),
        (
            "blocked",
            "Nothing was started for bead bob-cli-1: "
            "it is waiting for bob-cli-3, and nothing resumes that one.",
            "Continue there first: sase bead show bob-cli-3",
        ),
        (
            "settling",
            "Nothing was started for bead bob-cli-1: "
            "worker-1 ended less than two minutes ago, "
            "and something may still resume it.",
            "Try again in 45 seconds.",
        ),
        (
            "remote_owner",
            "Nothing was started for bead bob-cli-1: "
            "worker-1 ran on apollo, so this machine cannot tell whether it has ended.",
            "Check it there with: sase agent show worker-1\n"
            "Once it has ended, release the bead with: sase bead open bob-cli-1",
        ),
        (
            "unknown",
            "Nothing was started for bead bob-cli-1: "
            "it is assigned to worker-1, and nothing here proves "
            "that this agent has ended.",
            "Look for it with: sase agent show worker-1",
        ),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_refuses_every_takeover_rule_branch(
    bh: BeadClaimHarness,
    rule_case: str,
    message: str,
    hint: str,
    dry_run: bool,
) -> None:
    del rule_case
    bead_id, request_id, _ = bh.seed_failed_run()
    bh.claimer.refusals[bead_id] = (message, hint)
    writes_before = list(bh.vault.writes())

    refused = bh.claim_target(bead_id, dry_run=dry_run)

    assert refused.status == "refused"
    assert refused.reason == "takeover_refused"
    assert refused.message == message
    assert refused.hint == hint
    assert "bead_id" not in bh.read_meta()
    assert bh.vault.writes() == writes_before
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        assert ledger.request(request_id).state is S.FAILED


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_refusal_keeps_the_commands_that_name_a_project_key(
    bh: BeadClaimHarness, dry_run: bool
) -> None:
    bead_id, _, _ = bh.seed_failed_run()
    message = "Nothing was started for bead gh_acme__tools-1: gh_acme__tools-4 has it."
    hint = "Its work is in: /runs/gh_acme__tools/1\nsase agent show gh_acme__tools-4"
    bh.claimer.refusals[bead_id] = (message, hint)

    refused = bh.claim_target(bead_id, dry_run=dry_run)

    assert (refused.message, refused.hint) == (message, hint)


def test_the_takeover_notice_keeps_an_agent_name_with_a_project_key(
    bh: BeadClaimHarness,
) -> None:
    bead_id, _, _ = bh.seed_failed_run()
    bh.beads.get(bead_id).assignee = "gh_acme__tools-4"

    claimed = bh.claim_target(bead_id)

    assert claimed.status == "attached"
    assert "`sase agent show gh_acme__tools-4`" in (claimed.notice or "")


def test_a_closed_bead_keeps_its_id_but_not_the_keys_in_its_summary(
    bh: BeadClaimHarness,
) -> None:
    bead_id, _, _ = bh.seed_failed_run()
    record = replace(
        bh.beads.get(bead_id).record(),
        id="gh_acme__tools-1",
        return_record=BeadReturnFacts(outcome="done", summary="Fixed gh_acme__tools"),
    )

    assert _closed_bead_message(record) == (
        "bead gh_acme__tools-1 is closed; its agent returned (done): Fixed project"
    )


# --------------------------------------------------------------------------- #
# Declined run, non-Bob bead, already-bound agent, wrong project
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("where", ["return", "ledger", "note"])
def test_refuses_declined_run_and_points_to_request_changes(
    bh: BeadClaimHarness, where: str
) -> None:
    bead_id, request_id, _ = bh.seed_failed_run()
    if where == "return":
        bh.beads.get(bead_id).return_record = BeadReturnFacts(
            outcome="declined", summary="Need clarification"
        )
    elif where == "ledger":
        with open_ledger(bh.env, clock=bh.clock) as ledger:
            ledger.transition(request_id, expect=S.FAILED, to=S.DECLINED)
    else:
        bh.vault.set_note_state(bead_id, "declined")

    refused = bh.claim_target(bead_id)

    assert refused.status == "refused"
    assert refused.reason == "declined"
    assert "declined" in (refused.message or "")
    assert "Request changes" in (refused.hint or "")
    assert bh.claimer.claims == []
    assert "bead_id" not in bh.read_meta()


@pytest.mark.parametrize("crash", [None, "annotate", "take_over"])
def test_claims_a_plan_that_was_approved_without_its_coder(
    bh: BeadClaimHarness, monkeypatch: pytest.MonkeyPatch, crash: str | None
) -> None:
    bead_id, request_id = bh.seed_coderless_run()
    assert bh.claim_target(bead_id, dry_run=True).reason == "would_attach"
    if crash is not None:

        def stop(*_args: Any, **_kwargs: Any) -> None:
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(Ledger, crash, stop)
            with pytest.raises(KeyboardInterrupt):
                bh.claim_target(bead_id)
        assert bh.vault.note(bead_id) == ("running", "")
        with open_ledger(bh.env, clock=bh.clock) as ledger:
            assert ledger.request(request_id).state is S.DECLINED

    assert bh.claim_target(bead_id).status == "attached"
    assert bh.vault.note(bead_id) == ("running", "")
    assert bh.vault.resumed == [(bead_id, "worker-2")]
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        taken = ledger.request(request_id)
    assert (taken.state, taken.worker_agent) == (S.LAUNCHED, "worker-2")
    assert bh.claim_target(bead_id).status == "already_attached"


@pytest.mark.parametrize(
    "change", ["return", "outcome", "note", "ledger", "old bob", "replaced"]
)
def test_refuses_a_declined_plan_without_proof_that_only_its_coder_is_missing(
    bh: BeadClaimHarness, change: str
) -> None:
    reason = "out of scope" if change == "ledger" else CODERLESS
    bead_id, request_id = bh.seed_coderless_run(reason=reason)
    match change:
        case "return":
            bh.beads.get(bead_id).return_record = BeadReturnFacts(
                outcome="declined", summary="Need clarification"
            )
        case "outcome":
            bh.vault.claims[bead_id]["returned"] = {"outcome": "declined"}
        case "note":
            bh.vault.set_note_state(bead_id, "declined", "out of scope")
        case "old bob":
            bh.vault.resumes_coderless = False
        case "replaced":
            with open_ledger(bh.env, clock=bh.clock) as ledger:
                declined = ledger.request(request_id)
                ledger.reserve_redo(
                    declined,
                    destination=declined.destination,
                    visibility=declined.visibility,
                    fingerprint=declined.fingerprint,
                    change_id="change-1",
                )
    refused = bh.claim_target(bead_id)
    assert (refused.status, refused.reason) == ("refused", "declined")
    assert bh.claimer.claims == [] and bh.vault.resumed == []


@pytest.mark.parametrize(
    ("bead_id", "project", "issue_type", "tier", "task_type", "expect_hint"),
    [
        ("bob-cli-9", BOB_CLI, "task", "", "bug", "sase bead work bob-cli-9"),
        ("bob-cli-10", BOB_CLI, "plan", "epic", "", "sase bead work bob-cli-10"),
        ("bob-cli-11", BOB_CLI, "plan", "legend", "", "sase bead work bob-cli-11"),
        ("bob-cli-12.1", BOB_CLI, "phase", "", "", "sase bead work bob-cli-12.1"),
        # Even in another project, a non-Bob bead reports not_a_bob_bead first.
        ("sase-5", SASE, "task", "", "feature", "sase bead work sase-5"),
    ],
)
def test_refuses_non_bob_bead_and_says_what_to_do_instead(
    bh: BeadClaimHarness,
    bead_id: str,
    project: str,
    issue_type: str,
    tier: str,
    task_type: str,
    expect_hint: str,
) -> None:
    bh.beads.stores.setdefault(project, []).append(
        StoredBead(
            id=bead_id,
            title="Not a Bob task",
            description="",
            external_ref="",
            fields={},
            size="small",
            task_type=task_type,
            issue_type=issue_type,
            tier=tier,
        )
    )

    refused = bh.claim_target(bead_id)

    assert refused.status == "refused"
    assert refused.reason == "not_a_bob_bead"
    assert "not a Bob task" in (refused.message or "")
    assert expect_hint in (refused.hint or "")
    assert bh.claimer.claims == []
    assert "bead_id" not in bh.read_meta()


def test_refuses_already_bound_agent_by_env_or_meta_or_ledger(
    bh: BeadClaimHarness,
) -> None:
    bead_id, _, _ = bh.seed_failed_run()

    for env_key in ("SASE_BEAD_ID", "SASE_PHASE_BEAD_ID", "SASE_EPIC_BEAD_ID"):
        res = bh.claim_target(bead_id, env={**bh.env, env_key: "bob-cli-99"})
        assert res.status == "refused" and res.reason == "already_bound"

    bh.write_meta({"name": "worker-2", "bead_id": "bob-cli-99"})
    res_meta = bh.claim_target(bead_id)
    assert res_meta.status == "refused" and res_meta.reason == "already_bound"

    bh.write_meta({"name": "worker-2", "phase_bead_id": "bob-cli-99.1"})
    res_phase = bh.claim_target(bead_id)
    assert res_phase.status == "refused" and res_phase.reason == "already_bound"

    # Bound to another active Bob task in the local ledger.
    bh.write_meta({"name": "worker-2"})
    bh.vault.add("bob.md", tagged("Second task", block_id="t2"))
    other = bh.claim("bob.md#^t2")
    assert other.status == "attached" and other.bead_id != bead_id
    # Clear disk bead_id to isolate the ledger worker_already_attached check.
    bh.write_meta({"name": "worker-2"})
    conflict = bh.claim_target(bead_id)
    assert conflict.status == "conflict"
    assert conflict.reason == "worker_already_attached"
    assert bh.claimer.claims == []


def test_refuses_wrong_project_bead_and_missing_project_context(
    bh: BeadClaimHarness,
) -> None:
    bh.beads.stores.setdefault(SASE, []).append(
        StoredBead(
            id="sase-7",
            title="Wrong project Bob task",
            description="",
            external_ref="bob:req:abc",
            fields={"mode": "direct"},
            size="medium",
            task_type="bob",
        )
    )

    mismatch = bh.claim_target("sase-7")
    assert mismatch.status == "refused" and mismatch.reason == "project_mismatch"
    assert "sase" in (mismatch.message or "")
    assert "bob-cli" in (mismatch.message or "")

    no_project = bh.claim_target(
        "sase-7", env={**bh.env, "SASE_AGENT_PROJECT_FILE": ""}
    )
    assert no_project.status == "refused" and no_project.reason == "project_mismatch"
    assert bh.claimer.claims == []


# --------------------------------------------------------------------------- #
# Plan resolution refusals
# --------------------------------------------------------------------------- #


def test_plan_resolution_refusals(bh: BeadClaimHarness, tmp_path: Path) -> None:
    missing = bh.claim_target("plan:202612/does_not_exist.md")
    assert missing.status == "refused" and missing.reason == "plan_not_found"

    p1, p2 = tmp_path / "a.md", tmp_path / "b.md"
    bh.plans.located["dup.md"] = (p1, p2)
    ambiguous = bh.claim_target("dup.md")
    assert ambiguous.status == "refused" and ambiguous.reason == "ambiguous_plan"

    bh.plans.located["bare_dup"] = (p1, p2)
    assert bh.claim_target("bare_dup").reason == "ambiguous_plan"

    bh.plans.located["bob-cli-dup"] = (p1, p2)
    assert bh.claim_target("bob-cli-dup").reason == "ambiguous_plan"

    awaiting = tmp_path / "awaiting.md"
    bh.plans.register(
        "awaiting.md",
        awaiting,
        PlanTargetFacts(
            path=awaiting,
            tier="tale",
            project=BOB_CLI,
            planner="p1",
            bead=None,
            awaiting_approval="awaiting",
        ),
    )
    res_wait = bh.claim_target("awaiting.md")
    assert res_wait.status == "refused" and res_wait.reason == "plan_awaiting_approval"
    assert "sase plan approve awaiting" in (res_wait.hint or "")

    for tier in ("epic", "legend"):
        ep = tmp_path / f"{tier}_plan.md"
        bh.plans.register(
            ep.name,
            ep,
            PlanTargetFacts(
                path=ep, tier=tier, project=BOB_CLI, planner="p1", bead=None
            ),
        )
        res_ep = bh.claim_target(ep.name)
        assert res_ep.status == "refused" and res_ep.reason == "epic_plan"
        assert f"sase bead work {ep}" in (res_ep.hint or "")

    no_proj = tmp_path / "no_proj.md"
    bh.plans.register(
        "no_proj.md",
        no_proj,
        PlanTargetFacts(
            path=no_proj, tier="tale", project=None, planner=None, bead=None
        ),
    )
    assert bh.claim_target("no_proj.md").reason == "plan_no_project"

    no_bead = tmp_path / "no_bead.md"
    bh.plans.register(
        "no_bead.md",
        no_bead,
        PlanTargetFacts(
            path=no_bead, tier="tale", project=BOB_CLI, planner="p1", bead=None
        ),
    )
    assert bh.claim_target("no_bead.md").reason == "plan_no_bead"

    missing_bead = tmp_path / "missing_bead.md"
    bh.plans.register(
        "missing_bead.md",
        missing_bead,
        PlanTargetFacts(
            path=missing_bead,
            tier="tale",
            project=BOB_CLI,
            planner="p1",
            bead=PlanBeadTarget(id="bob-cli-404", state="missing"),
        ),
    )
    assert bh.claim_target("missing_bead.md").reason == "bead_not_found"

    unreadable = tmp_path / "unreadable.md"
    bh.plans.register(
        "unreadable.md",
        unreadable,
        PlanTargetFacts(
            path=unreadable,
            tier="tale",
            project=BOB_CLI,
            planner="p1",
            bead=PlanBeadTarget(id="bob-cli-500", state="unreadable"),
        ),
    )
    assert bh.claim_target("unreadable.md").reason == "bead_unreadable"

    assert bh.claim_target("bob-cli-404").reason == "bead_not_found"
    assert bh.claim_target("nonsense_token").reason == "invalid_locator"


# --------------------------------------------------------------------------- #
# old_bob = skip, dropped/logged/replaced cards, dry-run, crash recovery
# --------------------------------------------------------------------------- #


def test_old_bob_without_resume_leaves_card_and_ledger_failed(
    bh: BeadClaimHarness,
) -> None:
    bead_id, request_id, fresh_instructions = bh.seed_failed_run()
    bh.vault.resumes = False

    taken = bh.claim_target(bead_id)

    assert taken.status == "attached"
    assert taken.bead_id == bead_id
    assert taken.delivery_instructions == fresh_instructions
    assert bh.beads.get(bead_id).assignee == "worker-2"
    assert bh.read_meta()["bead_id"] == bead_id
    # old_bob = skip: card and ledger stay Failed until credit corrects at return.
    assert bh.vault.note(bead_id) == ("failed", "run failed")
    assert bh.vault.resumed == []
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        assert ledger.request(request_id).state is S.FAILED

    # Repeating still replays cleanly with zero mutations.
    claims_before = list(bh.claimer.claims)
    replay = bh.claim_target(bead_id)
    assert replay.status == "already_attached"
    assert bh.claimer.claims == claims_before


@pytest.mark.parametrize("how", ["dropped", "logged", "replaced", "wrong_machine"])
def test_dropped_logged_replaced_and_foreign_cards_never_resume(
    bh: BeadClaimHarness, how: str
) -> None:
    bead_id, request_id, _ = bh.seed_failed_run()
    if how == "dropped":
        bh.vault.set_note_state(bead_id, "dropped")
    elif how == "logged":
        bh.vault.log_run(bead_id)
    elif how == "replaced":
        with open_ledger(bh.env, clock=bh.clock) as ledger:
            failed = ledger.request(request_id)
            assert failed is not None
            ledger.reserve_redo(
                failed,
                destination=failed.destination,
                visibility=failed.visibility,
                fingerprint=failed.fingerprint,
                change_id="change-1",
            )
    else:
        bh.vault.machines = ("athena", "apollo")
        bh.vault.claims[bead_id]["dispatch_host"] = "apollo"

    taken = bh.claim_target(bead_id)

    assert taken.status == "attached"
    assert bh.beads.get(bead_id).assignee == "worker-2"
    assert bh.read_meta()["bead_id"] == bead_id
    assert bh.vault.resumed == []
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        assert ledger.request(request_id).state is S.FAILED


def test_dry_run_checks_takeover_read_only_and_replays(bh: BeadClaimHarness) -> None:
    bead_id, request_id, _ = bh.seed_failed_run()
    writes_before = list(bh.vault.writes())

    preview = bh.claim_target(bead_id, dry_run=True)
    assert preview.status == "dry_run"
    assert preview.reason == "would_attach"
    assert preview.bead_id == bead_id
    assert bh.claimer.checks == [(BOB_CLI, bead_id, "worker-2", None)]
    assert bh.claimer.claims == []
    assert bh.vault.writes() == writes_before
    assert "bead_id" not in bh.read_meta()
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        assert ledger.request(request_id).state is S.FAILED

    out, err = io.StringIO(), io.StringIO()
    _print_claim(preview, code=0, out=out, err=err)
    assert f"Dry run: would attach worker-2 to {bead_id}" in out.getvalue()

    assert bh.claim_target(bead_id).status == "attached"
    replay_preview = bh.claim_target(bead_id, dry_run=True)
    assert replay_preview.status == "dry_run"
    assert replay_preview.reason == "already_attached"
    out2, err2 = io.StringIO(), io.StringIO()
    _print_claim(replay_preview, code=0, out=out2, err=err2)
    assert f"Dry run: already attached to {bead_id}" in out2.getvalue()


def test_crash_after_bind_before_card_resume_finishes_on_retry(
    bh: BeadClaimHarness,
) -> None:
    bead_id, request_id, _ = bh.seed_failed_run()
    bh.vault.fail_next["update"] = "lock_busy"
    with pytest.raises(BobCommandError):
        bh.claim_target(bead_id)

    assert bh.beads.get(bead_id).assignee == "worker-2"
    assert bh.read_meta()["bead_id"] == bead_id
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        assert ledger.request(request_id).state is S.FAILED

    # Retrying completes the card resume and ledger take_over.
    retried = bh.claim_target(bead_id)
    assert retried.status == "attached"
    assert bh.vault.note(bead_id) == ("running", "")
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        assert ledger.request(request_id).state is S.LAUNCHED


def test_ordinary_claim_of_open_bob_bead_without_local_ledger(
    bh: BeadClaimHarness,
) -> None:
    bh.switch_worker("worker-2")
    bh.beads.stores.setdefault(BOB_CLI, []).append(
        StoredBead(
            id="bob-cli-42",
            title="Open Bob task",
            description="Work on it",
            external_ref="bob:req:xyz",
            fields={"mode": "direct"},
            size="medium",
            task_type="bob",
            status="open",
        )
    )
    assert not ledger_path(bh.env).exists()

    claimed = bh.claim_target("bob-cli-42")
    assert claimed.status == "attached"
    assert claimed.bead_id == "bob-cli-42"
    assert claimed.notice is None
    assert claimed.note_stem is None
    assert "sase bead return bob-cli-42" in (claimed.delivery_instructions or "")
    assert bh.beads.get("bob-cli-42").assignee == "worker-2"
    assert bh.read_meta()["bead_id"] == "bob-cli-42"
    assert not ledger_path(bh.env).exists()

    out, err = io.StringIO(), io.StringIO()
    _print_claim(claimed, code=0, out=out, err=err)
    assert "None.md" not in out.getvalue()


def test_turn_bead_conflict_and_unavailable_sase_apis(
    bh: BeadClaimHarness, tmp_path: Path
) -> None:
    bead_id, request_id, _ = bh.seed_failed_run()

    def conflict_bind(_art: Path, _bead: str, *, env: Any = None) -> bool:
        raise TurnBeadConflictError("bind_turn_bead", RuntimeError("conflict"))

    res = bh.claim_target(bead_id, bind_bead=conflict_bind)
    assert res.status == "conflict" and res.reason == "turn_bead_conflict"
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        assert ledger.request(request_id).state is S.FAILED

    bh.claimer.error = SaseApiError("claim_running_bead", ImportError("old sase"))
    assert bh.claim_target(bead_id).reason == "takeover_unavailable"
    assert bh.claim_target(bead_id, dry_run=True).reason == "takeover_unavailable"
    bh.claimer.error = None

    bh.plans.locate_error = SaseApiError("locate_plans", ImportError("old sase"))
    assert bh.claim_target("plan:202612/x.md").reason == "plan_lookup_unavailable"
    assert bh.claim_target("bare_plan").reason == "plan_lookup_unavailable"
    assert bh.claim_target("bob-cli-404").reason == "bead_not_found"
    bh.plans.locate_error = None

    p = tmp_path / "p.md"
    bh.plans.located["p.md"] = (p,)
    bh.plans.resolve_error = SaseApiError("resolve_plan", ImportError("old sase"))
    assert bh.claim_target("p.md").reason == "plan_lookup_unavailable"


# --------------------------------------------------------------------------- #
# CLI output & skill text
# --------------------------------------------------------------------------- #


def test_claim_cli_text_and_json_show_notice_and_instructions(
    bh: BeadClaimHarness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import bob_sase.commands as commands

    bead_id, _, _ = bh.seed_failed_run()
    monkeypatch.setattr(
        commands,
        "claim_for_running_agent",
        lambda target, **kwargs: bh.claim_target(
            target,
            source=kwargs["source"],
            mode=kwargs["mode"],
            dry_run=kwargs["dry_run"],
            env=bh.env,
        ),
    )

    code = main(["claim", bead_id], prog="sase bob")
    captured = capsys.readouterr()
    assert code == 0 and not captured.err
    assert f"Attached worker-2 to {bead_id}" in captured.out
    assert f"Host notice: you have taken bead `{bead_id}` over" in captured.out
    assert f"sase bead return {bead_id}" in captured.out

    code_replay = main(["claim", bead_id, "-f", "json"], prog="sase bob")
    captured_replay = capsys.readouterr()
    assert code_replay == 0 and not captured_replay.err
    payload = json.loads(captured_replay.out)
    assert payload["ok"] is True
    assert payload["status"] == "already_attached"
    assert payload["bead_id"] == bead_id
    assert payload["notice"] is None


def test_bob_claim_skill_covers_bead_plan_and_read_only_guard() -> None:
    skill_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "bob_sase"
        / "skills"
        / "bob_claim.md"
    )
    text = skill_path.read_text(encoding="utf-8")
    assert "Bob bead" in text
    assert "plan" in text
    assert "NEVER claim when only reading" in text
    assert "--source skill" in text


def test_solo_agent_takes_over_failed_research_bead_and_swarm_checks_lead(
    bh: BeadClaimHarness,
) -> None:
    # Seed a failed research-mode Bob bead and have a solo agent take it over.
    bh.vault.add("bob.md", tagged("Research topic", block_id="r1"))
    bh.setup_swarm(clan="research.s1", agent="research.s1.final")
    fresh = bh.claim("bob.md#^r1", mode="research")
    assert fresh.status == "attached" and fresh.bead_id and fresh.request_id
    bead_id, request_id = fresh.bead_id, fresh.request_id
    bh.vault.dispatch_update(
        agent=bead_id, request=request_id, state="failed", reason="run failed"
    )
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        ledger.transition(request_id, expect=S.LAUNCHED, to=S.FAILED, reason="failed")

    # Solo agent takes it over and must register the canonical report itself
    # (no .linker handoff).
    bh.switch_worker("coder-solo")
    taken = bh.claim_target(bead_id)
    assert taken.status == "attached" and taken.mode == "research"
    assert taken.delivery_instructions is not None
    assert "mode: research" in taken.delivery_instructions
    assert "sase artifact create" in taken.delivery_instructions
    assert "__final.md" not in taken.delivery_instructions

    # Explicit --mode plan overrides delivery instructions mode.
    bh.switch_worker("coder-explicit", run="20261218150000")
    bh.vault.dispatch_update(
        agent=bead_id, request=request_id, state="failed", reason="run failed"
    )
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        ledger.transition(request_id, expect=S.LAUNCHED, to=S.FAILED, reason="failed")
    explicit = bh.claim_target(bead_id, mode="plan")
    assert explicit.status == "attached"
    assert "mode: plan" in (explicit.delivery_instructions or "")

    # Solo agent taking over a failed planning swarm delivers a plan, not a report.
    bh.switch_worker("planner-solo", run="20261218160000")
    bh.vault.dispatch_update(
        agent=bead_id, request=request_id, state="failed", reason="run failed"
    )
    with open_ledger(bh.env, clock=bh.clock) as ledger:
        ledger.transition(request_id, expect=S.LAUNCHED, to=S.FAILED, reason="failed")
        ledger._conn.execute(
            "UPDATE requests SET first_worker = ? WHERE request_id = ?",
            ("research.s1.plan", request_id),
        )
    solo_plan = bh.claim_target(bead_id)
    assert solo_plan.status == "attached"
    assert "mode: plan" in (solo_plan.delivery_instructions or "")
    assert "sase artifact create" not in (solo_plan.delivery_instructions or "")


def test_research_swarm_conflict_and_session_member_replay(
    bh: BeadClaimHarness,
) -> None:
    bead_id, _, _ = bh.seed_failed_run()
    # Session member with agent_session claims and replays idempotently.
    bh.switch_worker("rescue--2", agent_session="rescue")
    claimed = bh.claim_target(bead_id)
    assert claimed.status == "attached"
    assert bh.beads.get(bead_id).assignee == "rescue"
    assert bh.claim_target(bead_id).status == "already_attached"

    # A research swarm already attached to another task gets worker_already_attached.
    bh.vault.add("bob.md", tagged("Active research", block_id="r2"))
    bh.setup_swarm(clan="research.s2", agent="research.s2.final")
    active = bh.claim("bob.md#^r2", mode="research")
    assert active.status == "attached"
    # Clear disk bead_id on swarm meta to isolate the ledger lead conflict check.
    meta_path = Path(bh.env["SASE_ARTIFACTS_DIR"]) / "agent_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.pop("bead_id", None)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    bh.beads.stores.setdefault(BOB_CLI, []).append(
        StoredBead(
            id="bob-cli-88",
            title="Other research bead",
            description="",
            external_ref="bob:req:r88",
            fields={"mode": "research"},
            size="medium",
            task_type="bob",
        )
    )
    conflict = bh.claim_target("bob-cli-88")
    assert conflict.status == "conflict"
    assert conflict.reason == "worker_already_attached"


def test_plan_open_bead_fallback_and_concurrent_ledger_takeover(
    bh: BeadClaimHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bob_sase.ledger import Ledger, StaleStateError

    bead_id, request_id, _ = bh.seed_failed_run()
    # Plan target with state='open' and bead=None falls back to beads.bead(fresh=True).
    plan_path = tmp_path / "fallback.md"
    bh.plans.register(
        "~/fallback.md",
        plan_path,
        PlanTargetFacts(
            path=plan_path,
            tier="tale",
            project=BOB_CLI,
            planner="worker-1",
            bead=PlanBeadTarget(id=bead_id, state="open", bead=None),
        ),
    )

    # Simulate harvest racing and completing Ledger.take_over concurrently.
    def race(*_args: Any, **_kwargs: Any) -> Any:
        raise StaleStateError("already launched")

    monkeypatch.setattr(Ledger, "take_over", race)
    res = bh.claim_target("~/fallback.md")
    assert res.status == "attached" and res.bead_id == bead_id
    assert res.request_id == request_id


def test_unexpected_sase_and_bob_errors_propagate(
    bh: BeadClaimHarness, tmp_path: Path
) -> None:
    bead_id, _, _ = bh.seed_failed_run()

    # Non-ImportError SaseApiError from claimer/plan resolver propagates as host error.
    bh.claimer.error = SaseApiError("claim_running_bead", RuntimeError("disk full"))
    with pytest.raises(SaseApiError, match="claim_running_bead"):
        bh.claim_target(bead_id)
    with pytest.raises(SaseApiError, match="claim_running_bead"):
        bh.claim_target(bead_id, dry_run=True)
    bh.claimer.error = None

    bh.plans.locate_error = SaseApiError("locate_plans", RuntimeError("io"))
    with pytest.raises(SaseApiError, match="locate_plans"):
        bh.claim_target("plan:202612/x.md")
    with pytest.raises(SaseApiError, match="locate_plans"):
        bh.claim_target("bare_plan")
    with pytest.raises(SaseApiError, match="locate_plans"):
        bh.claim_target("bob-cli-404")
    bh.plans.locate_error = None

    p = tmp_path / "p.md"
    bh.plans.located["p.md"] = (p,)
    bh.plans.resolve_error = SaseApiError("resolve_plan", RuntimeError("boom"))
    with pytest.raises(SaseApiError, match="resolve_plan"):
        bh.claim_target("p.md")
    bh.plans.resolve_error = None

    # Plan target naming a bead absent from both plan and store refuses cleanly.
    bh.plans.register(
        "gone.md",
        tmp_path / "gone.md",
        PlanTargetFacts(
            path=tmp_path / "gone.md",
            tier="tale",
            project="gh_unknown__proj",
            planner="p1",
            bead=PlanBeadTarget(id="proj-1", state="open", bead=None),
        ),
    )
    missing = bh.claim_target("gone.md")
    assert missing.status == "refused" and missing.reason == "bead_not_found"
    assert missing.project == "proj"

    # Non-agent_note_missing Bob error from show_agent propagates.
    bh.vault.fail_next["show"] = "vault_locked"
    orig_show = bh.vault.show_agent

    def broken_show(stem: str) -> Any:
        code = bh.vault.fail_next.pop("show", None)
        if code is not None:
            raise BobCommandError(
                "locked",
                argv=("agents", "show", stem),
                returncode=1,
                payload={"ok": False, "error": {"code": code, "message": "locked"}},
            )
        return orig_show(stem)

    bh.vault.show_agent = broken_show  # type: ignore[method-assign]
    with pytest.raises(BobCommandError):
        bh.claim_target(bead_id)


def test_stale_card_response_leaves_failed_ledger_untouched(
    bh: BeadClaimHarness,
) -> None:
    bead_id, req_id, _ = bh.seed_failed_run()
    # The vault card was replaced by another request_id while the local ledger
    # still holds the older failed request.
    bh.vault.claims[bead_id]["request"] = "other-req-id"
    bh.switch_worker("worker-2")

    res = bh.claim_target(bead_id)
    assert res.status == "attached"
    with open_ledger(bh.env) as ledger:
        req = ledger.request(req_id)
        assert req is not None and req.state is S.FAILED


def test_interrupted_resume_on_running_card_finishes_ledger_for_new_worker(
    bh: BeadClaimHarness,
) -> None:
    bead_id, req_id, _ = bh.seed_failed_run()
    # Simulate an earlier takeover that moved the card to running and died
    # before writing Ledger.take_over.
    bh.vault.claims[bead_id]["state"] = "running"
    bh.switch_worker("worker-3")

    res = bh.claim_target(bead_id)
    assert res.status == "attached"
    assert bh.vault.claims[bead_id]["state"] == "running"
    with open_ledger(bh.env) as ledger:
        req = ledger.request(req_id)
        assert req is not None and req.state is S.LAUNCHED
        assert req.worker_agent == "worker-3"
