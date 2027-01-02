"""The launch gate: one human gate per request, the re-check, Drop, and revoke."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bob_sase import launch_gate
from bob_sase.block_reservation import refusal_hold_reason
from bob_sase.config import BobSaseConfig, parse_config
from bob_sase.draft import run_claim, run_draft
from bob_sase.gateway import GatewaySupport
from bob_sase.intake import CHANGED, NotWriterError, run_intake
from bob_sase.launch_gate import (
    DAILY_CAP,
    DROP_CLOSE_REASON,
    GATE_CLOSED,
    MAX_GATES,
    NOT_WRITER,
    PAUSED,
    RESTAGE_GRACE,
    REVIEW_BACKLOG,
    TASK_CLOSED,
    TRIAGE_REASON,
    GateMember,
    GateOutcome,
    LaunchDesk,
    answer_gate,
    batch_gate_id,
    command_body,
    desired_note,
    gate_command,
    gate_id_for,
    gate_spec,
    run_gates,
)
from bob_sase.ledger import (
    Ledger,
    LedgerState,
    Request,
    ledger_path,
    new_york_day,
    writer_lock,
)
from bob_sase.models import is_moved_reason
from bob_sase.sase_api import (
    FakeAdmission,
    FakeSaseBlockAnalyzer,
    SaseApiError,
    SaseBlockAnalysisFacts,
    validate_gate_spec,
)
from bob_sase.sase_client import SaseProject
from bob_sase.visibility import StoreVisibility
from fakes.fake_beads import FakeBeads
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_vault import FakeVault, Task, present_block, tagged, untellable
from fakes.mail import MAIL_WORDS, gmail_task, leaked
from fakes.sase_data import PROJECTS

S = LedgerState
#: 2026-12-15 12:00 New York (EST).
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
PRIVATE = StoreVisibility("o/r", "private", "gh")
UNKNOWN = StoreVisibility(None, "unknown", "none", "no remote")
PUBLIC = StoreVisibility("o/r", "public", "gh")
BOB_CLI = "gh_bobs-org__bob-cli"
GATE = "bob-launch-bob-cli-1"


class Clock:
    def __init__(self, now: datetime = NOON) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class Directory:
    """Every fixture project, each with a 🔒 store unless told otherwise."""

    def __init__(self) -> None:
        self.projects_list = [
            SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)
        ]
        self.stores: dict[str, StoreVisibility] = {}

    def projects(self) -> list[SaseProject]:
        return self.projects_list

    def visibility(self, project: SaseProject) -> StoreVisibility:
        return self.stores.get(project.name, PRIVATE)


class Harness:
    """A ledger, fake vault, beads, gates, and launcher, ticked stage by stage."""

    def __init__(self, path: Path, clock: Clock) -> None:
        self.clock = clock
        self.vault = FakeVault()
        self.beads = FakeBeads()
        self.gates = FakeGates()
        self.launcher = FakeLauncher()
        self.admission = FakeAdmission()
        self.directory = Directory()
        self.gateway_support = GatewaySupport(bob_gate_id=True, pending_gate=True)
        self.analyzer: Any | None = None
        self.block: dict[str, Any] = {
            "dispatch": {"enabled": True, "settle_seconds": 60},
        }
        self.ledger = Ledger.connect(path, clock=clock, synchronous="OFF")

    @property
    def config(self) -> BobSaseConfig:
        return parse_config(self.block, source="test")

    def desk(self) -> LaunchDesk:
        return LaunchDesk(
            ledger=self.ledger,
            bob=self.vault,
            directory=self.directory,
            config=self.config,
            beads=self.beads,
            gates=self.gates,
            launcher=self.launcher,
            admission=self.admission,
            gateway_support=self.gateway_support,
            analyzer=self.analyzer,
        )

    def intake(self, *, advance: float = 60) -> None:
        self.clock.advance(seconds=advance)
        run_intake(
            ledger=self.ledger,
            bob=self.vault,
            directory=self.directory,
            config=self.config,
            analyzer=self.analyzer,
        )

    def draft_and_claim(self) -> None:
        kw: dict[str, Any] = {
            "ledger": self.ledger,
            "bob": self.vault,
            "directory": self.directory,
            "config": self.config,
            "beads": self.beads,
            "analyzer": self.analyzer,
        }
        run_draft(**kw)
        run_claim(**kw)

    def claim(self, *titles: str, path: str = "bob.md") -> list[Request]:
        """Settle, reserve, draft, and claim one request per title."""
        self.intake(advance=0)
        self.vault.add(path, *(tagged(title) for title in titles))
        self.intake()
        self.intake()
        self.draft_and_claim()
        claimed = self.ledger.requests(S.CLAIMED)
        assert len(claimed) == len(titles)
        return list(claimed)

    def gates_stage(self, *, advance: float = 60) -> Counter[str]:
        self.clock.advance(seconds=advance)
        return Counter(
            run_gates(
                ledger=self.ledger,
                bob=self.vault,
                directory=self.directory,
                config=self.config,
                beads=self.beads,
                gates=self.gates,
                launcher=self.launcher,
                admission=self.admission,
                gateway_support=self.gateway_support,
                analyzer=self.analyzer,
            )
        )

    def gated(self, *titles: str) -> list[Request]:
        self.claim(*titles)
        self.gates_stage()
        return list(self.ledger.requests(S.GATED))

    def answer(self, option: str, gate_id: str = GATE) -> GateOutcome:
        if self.gates.state(gate_id) == "pending":
            self.gates.answer(gate_id)
        return self.desk().answer(option, gate_id)

    def request(self, bead_id: str = "bob-cli-1") -> Request:
        found = self.ledger.request_for_bead(bead_id)
        assert found is not None
        return found

    def task(self, index: int = 0) -> Task:
        return self.vault.task("bob.md", index)


@pytest.fixture
def h(tmp_path: Path) -> Iterator[Harness]:
    harness = Harness(tmp_path / "dispatch.sqlite", Clock())
    yield harness
    harness.ledger.close()


def _claim_cmdsub_tasks(h: Harness, *texts: str) -> list[Task]:
    facts = SaseBlockAnalysisFacts(
        has_command_substitution=True,
        output_stores=("beads", "agents", "primary"),
    )
    h.analyzer = FakeSaseBlockAnalyzer(default=facts)
    h.intake(advance=0)
    tasks = h.vault.add(
        "bob.md",
        *(
            tagged(f"Shell task {index}", sase_block=present_block(text))
            for index, text in enumerate(texts, start=1)
        ),
    )
    h.intake()
    h.intake()
    h.draft_and_claim()
    return tasks


# --------------------------------------------------------------------------- #
# The gate spec
# --------------------------------------------------------------------------- #


def _member(bead: str = "sase-x7", **changes: Any) -> GateMember:
    values: dict[str, Any] = {
        "bead_id": bead,
        "project": "Bob CLI",
        "visibility": "private",
        "size": "medium",
    }
    values.update(changes)
    return GateMember(**values)


def test_a_single_gate_shows_its_bead_id_and_destination() -> None:
    spec = gate_spec("bob-launch-sase-x7", [_member()], command_script=str)
    assert spec["kind"] == "custom"
    assert spec["request_id"] == "bob-launch-sase-x7"
    assert "gate_timeout_seconds" not in spec
    presentation = spec["presentation"]
    assert presentation["title"] == "Launch sase-x7?"
    assert presentation["notes"] == ["sase-x7 → Bob CLI 🔒 · medium"]
    assert [option["id"] for option in spec["options"]] == ["launch", "drop"]
    assert [option["label"] for option in spec["options"]] == ["Launch", "Drop"]
    assert spec["query"] == "launch OR drop"
    assert spec["primary_branch"] == ["launch"]
    scripts = {r["path"]: r["content"] for r in spec["resources"]}
    assert scripts == {
        "commands/launch": command_body("launch", "bob-launch-sase-x7"),
        "commands/drop": command_body("drop", "bob-launch-sase-x7"),
    }
    assert spec["payload"] == {"source": "bob_dispatch", "beads": ["sase-x7"]}


def test_a_public_destination_shows_the_globe() -> None:
    assert _member(visibility="public").destination == "→ Bob CLI 🌐 · medium"
    assert _member(visibility="unknown").destination == "→ Bob CLI · medium"


def test_a_batch_gate_lists_each_bead() -> None:
    members = [_member("sase-a"), _member("sase-b")]
    spec = gate_spec(batch_gate_id(["sase-b", "sase-a"]), members, command_script=str)
    assert spec["presentation"]["title"] == "Launch 2 agent requests?"
    assert spec["presentation"]["notes"] == [
        "sase-a → Bob CLI 🔒 · medium",
        "sase-b → Bob CLI 🔒 · medium",
    ]
    assert batch_gate_id(["sase-a", "sase-b"]) == batch_gate_id(["sase-b", "sase-a"])
    assert batch_gate_id(["sase-a"]) != batch_gate_id(["sase-a", "sase-b"])


def test_gate_ids_number_restages() -> None:
    assert gate_id_for("sase-x7") == "bob-launch-sase-x7"
    assert gate_id_for("sase-x7", 1) == "bob-launch-sase-x7-2"
    assert gate_id_for("sase-x7", 2) == "bob-launch-sase-x7-3"


def test_a_gate_needs_a_member() -> None:
    with pytest.raises(ValueError, match="at least one"):
        gate_spec("bob-launch-x", [], command_script=str)


def test_cmdsub_gate_contains_private_block_only_in_preview_resource() -> None:
    text = "echo $(printf hi) ````\n"
    member = _member(
        requires_cmdsub_gate=True,
        sase_block_text=text,
        sase_block_digest="sha256:" + "a" * 64,
        block_digest="sha256:" + "b" * 64,
    )
    spec = gate_spec("bob-launch-sase-x7", [member], command_script=str)
    presentation = spec["presentation"]
    resources = {item["path"]: item for item in spec["resources"]}
    assert presentation["title"] == "Confirm $(...) launch sase-x7?"
    assert presentation["preview"] == "preview/sase_block.md"
    assert "sase_block_digest: sha256:" + "a" * 64 in "\n".join(presentation["notes"])
    assert "block_digest: sha256:" + "b" * 64 in "\n".join(presentation["notes"])
    preview = resources["preview/sase_block.md"]
    assert preview["role"] == "preview"
    assert "`````\necho $(printf hi) ````\n`````" in preview["content"]
    assert spec["payload"]["requires_cmdsub_gate"] is True
    assert spec["payload"]["sase_block_digest"] == "sha256:" + "a" * 64
    assert spec["payload"]["block_digest"] == "sha256:" + "b" * 64
    validate_gate_spec(spec)


# --------------------------------------------------------------------------- #
# Staging
# --------------------------------------------------------------------------- #


def test_one_gate_per_claimed_request_and_restaging_is_a_no_op(h: Harness) -> None:
    h.claim("Water the plants", "Fix the fence")
    counts = h.gates_stage()
    assert counts["gated"] == 2 and counts["notes"] == 2
    assert sorted(h.gates.pending()) == [GATE, "bob-launch-bob-cli-2"]
    assert h.gates.title(GATE) == "Launch bob-cli-1?"
    title = h.beads.get("bob-cli-1").title
    assert title in ("Water the plants", "Fix the fence")
    assert h.gates.notes(GATE) == ["bob-cli-1 → bob-cli 🔒 · medium"]
    assert title not in h.gates.notes(GATE)[0]
    request = h.request()
    assert request.state is S.GATED and request.gate_request_id == GATE
    assert request.gates_staged == 1 and request.gate_state == "pending"
    assert (request.note_state, request.note_reason) == ("needs_you", "launch")
    assert h.vault.note("bob-cli-1") == ("needs_you", "launch")
    # Later ticks change nothing: no second gate, no note rewrite.
    before = list(h.gates.creates)
    h.vault.calls.clear()
    assert h.gates_stage() == Counter()
    assert h.gates.creates == before
    assert h.vault.calls == [("list",)]


def test_stage_defers_without_card_state_facts(h: Harness, monkeypatch) -> None:
    h.claim("Water the plants")
    h.vault.calls.clear()
    monkeypatch.setattr(
        h.vault,
        "list_agents",
        lambda: (_ for _ in ()).throw(RuntimeError("card unavailable")),
    )

    counts = h.gates_stage()

    assert counts["deferred"] >= 1
    assert h.ledger.requests(S.CLAIMED)
    assert h.gates.creates == []
    assert h.vault.writes() == []


def test_answer_fails_closed_without_card_state_facts(h: Harness, monkeypatch) -> None:
    h.gated("Water the plants")
    (gate_id,) = h.gates.pending()
    monkeypatch.setattr(
        h.vault,
        "list_agents",
        lambda: (_ for _ in ()).throw(RuntimeError("card unavailable")),
    )

    outcome = h.desk().answer("launch", gate_id)

    assert outcome == GateOutcome("failed", "card state unavailable; nothing changed")
    assert h.ledger.requests(S.GATED)
    assert h.launcher.submits == []
    assert h.launcher.submits == []


def test_more_new_claims_than_the_threshold_share_one_batch_gate(h: Harness) -> None:
    h.block["dispatch"]["batch_gate_over"] = 2
    h.claim("One", "Two", "Three")
    counts = h.gates_stage()
    assert counts["gated"] == 3
    (gate_id,) = h.gates.pending()
    assert gate_id == batch_gate_id(["bob-cli-1", "bob-cli-2", "bob-cli-3"])
    assert h.gates.title(gate_id) == "Launch 3 agent requests?"
    assert {r.gate_request_id for r in h.ledger.requests(S.GATED)} == {gate_id}


def test_a_failed_gate_create_is_retried_by_the_next_tick(h: Harness) -> None:
    h.claim("Water the plants")
    h.gates.fail_create = True
    counts = h.gates_stage()
    # Staging failed, and so did the same tick's repair of the missing gate.
    assert counts["deferred"] == 2
    # Recorded first: the request is gated, its gate is missing.
    assert h.request().state is S.GATED and h.gates.state(GATE) == "missing"
    h.gates.fail_create = False
    h.gates_stage()
    assert h.gates.pending() == [GATE]
    assert h.request().gates_staged == 1


def test_a_claimed_request_whose_bead_closed_is_held(h: Harness) -> None:
    h.claim("Water the plants")
    h.beads.get("bob-cli-1").status = "closed"
    counts = h.gates_stage()
    assert counts["held"] == 1 and counts["gated"] == 0
    assert h.request().reason == "bead changed"
    assert h.vault.note("bob-cli-1") == ("held", "bead changed")


def test_missing_bead_resumes_into_a_gate(h: Harness) -> None:
    h.claim("Water")
    bead = h.beads.stores[BOB_CLI].pop()
    assert h.gates_stage()["held"] == 1
    assert h.request().reason == "bead unavailable"
    assert not h.gates.creates
    bead.stale = True
    h.beads.seed(BOB_CLI, bead)
    assert h.gates_stage()["gated"] == 1
    assert h.gates.pending() == [GATE]


def test_launch_click_waits_for_missing_bead(h: Harness) -> None:
    h.gated("Water")
    bead = h.beads.stores[BOB_CLI].pop()
    outcome = h.answer("launch")
    assert outcome == GateOutcome("ok", "launched 0; queued 1 for the next ticks")
    assert h.gates_stage()["deferred"] == 1
    assert h.request().approved and not h.launcher.submits
    h.beads.seed(BOB_CLI, bead)
    assert h.gates_stage()["launched"] == 1
    assert h.launcher.submits == [(BOB_CLI, bead.id)]


@pytest.mark.parametrize("clicked", [False, True])
def test_missing_bead_during_gate_repair_or_launch_has_a_time_limit(
    h: Harness, clicked: bool
) -> None:
    h.gates.fail_create = not clicked
    h.gated("Water")
    h.gates.fail_create = False
    h.beads.stores[BOB_CLI].clear()
    if clicked:
        assert h.answer("launch").status == "ok"
    assert h.gates_stage(advance=23 * 3600)["deferred"] == 1
    assert h.request().state is (S.LAUNCHING if clicked else S.GATED)
    assert h.gates_stage(advance=3600)["held"] == 1
    assert h.request().reason == "bead unavailable"
    assert h.gates_stage(advance=24 * 3600)["revoked"] == 1
    assert h.vault.note("bob-cli-1") == ("held", "bead unavailable")
    assert not h.launcher.submits


def test_a_bead_store_outage_defers_staging(h: Harness) -> None:
    h.claim("Water the plants")
    h.beads.fail_ops = True
    assert h.gates_stage()["deferred"] == 1
    assert h.request().state is S.CLAIMED
    h.beads.fail_ops = False
    assert h.gates_stage()["gated"] == 1


# --------------------------------------------------------------------------- #
# Launch
# --------------------------------------------------------------------------- #


def test_cmdsub_requests_get_individual_gates_under_gate_authority(h: Harness) -> None:
    _claim_cmdsub_tasks(h, "echo $(one)\n", "echo $(two)\n")
    assert h.gates_stage()["gated"] == 2
    assert sorted(h.gates.pending()) == ["bob-launch-bob-cli-1", "bob-launch-bob-cli-2"]
    assert all(
        h.gates.specs[gate_id]["payload"]["requires_cmdsub_gate"] is True
        for gate_id in h.gates.pending()
    )


def test_cmdsub_requests_still_get_confirmation_under_approved_authority(
    h: Harness,
) -> None:
    _claim_cmdsub_tasks(h, "echo $(hi)\n")
    h.ledger._set_launch_authority("approved")
    assert h.gates_stage()["gated"] == 1
    assert h.gates.pending() == [GATE]
    assert h.admission.grants == {}
    preview = next(
        resource
        for resource in h.gates.specs[GATE]["resources"]
        if resource["role"] == "preview"
    )
    assert "echo $(hi)" in preview["content"]
    assert h.answer("launch").status == "ok"
    assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]


@pytest.mark.parametrize("drift", ["vault", "bead"])
def test_cmdsub_digest_drift_holds_gate_launch(h: Harness, drift: str) -> None:
    (task,) = _claim_cmdsub_tasks(h, "echo $(hi)\n")
    assert h.gates_stage()["gated"] == 1
    if drift == "vault":
        task.sase_block = present_block("echo $(changed)\n")
    else:
        h.beads.stores[BOB_CLI][0].fields["sase_block"] = "echo $(changed)\n"
    outcome = h.answer("launch")
    assert outcome.status == "refused"
    reason = CHANGED if drift == "vault" else "bead changed"
    assert outcome.detail == f"nothing launched: bob-cli-1 held ({reason})"
    assert h.launcher.submits == []


@pytest.mark.parametrize("authority", ["gate", "approved"])
def test_a_paused_cmdsub_request_keeps_its_reason_and_regates_individually(
    h: Harness, authority: str
) -> None:
    _claim_cmdsub_tasks(h, "echo $(hi)\n")
    h.ledger._set_launch_authority(authority)
    h.block["dispatch"]["enabled"] = False

    paused = h.gates_stage()

    request = h.request()
    assert paused["held"] == 1
    assert request.state is S.HELD and request.reason == PAUSED
    assert h.gates.pending() == []

    h.block["dispatch"]["enabled"] = True
    resumed = h.gates_stage()

    request = h.request()
    assert resumed["gated"] == 1
    assert request.state is S.GATED
    assert h.gates.pending() == [GATE]
    assert h.gates.specs[GATE]["payload"]["requires_cmdsub_gate"] is True
    assert h.admission.grants == {}
    h.gates_stage()
    assert h.admission.grants == {}
    assert h.launcher.submits == []


def test_a_cmdsub_request_whose_task_closed_holds_with_that_reason(
    h: Harness,
) -> None:
    (task,) = _claim_cmdsub_tasks(h, "echo $(hi)\n")
    task.closed = True
    assert h.gates_stage()["held"] == 1
    assert h.request().reason == TASK_CLOSED
    assert h.gates.pending() == []


def _claim_block_task(h: Harness, text: str = "echo hi\n") -> Task:
    h.analyzer = FakeSaseBlockAnalyzer(default=SaseBlockAnalysisFacts())
    h.intake(advance=0)
    (task,) = h.vault.add(
        "bob.md", tagged("Block task", sase_block=present_block(text))
    )
    h.intake()
    h.intake()
    h.draft_and_claim()
    assert [request.state for request in h.ledger.requests()] == [S.CLAIMED]
    return task


def _drift_block(h: Harness, task: Task, drift: str) -> None:
    if drift == "vault":
        task.sase_block = present_block("echo changed\n")
    elif drift == "removed":
        task.sase_block = None
    elif drift == "bead":
        h.beads.stores[BOB_CLI][0].fields["sase_block"] = "echo changed\n"
    elif drift == "bead_digest":
        h.beads.stores[BOB_CLI][0].fields["sase_block_digest"] = "sha256:" + "0" * 64
    elif drift == "bead_size":
        h.beads.stores[BOB_CLI][0].size = "large"
    elif drift == "facts":
        # Same text, but the live analysis now derives a $(...) gate flag.
        h.analyzer = FakeSaseBlockAnalyzer(
            default=SaseBlockAnalysisFacts(has_command_substitution=True)
        )


@pytest.mark.parametrize(
    "drift", ["none", "vault", "removed", "bead", "bead_digest", "bead_size", "facts"]
)
def test_block_drift_prevents_gate_submission(h: Harness, drift: str) -> None:
    task = _claim_block_task(h)
    assert h.gates_stage()["gated"] == 1
    _drift_block(h, task, drift)

    outcome = h.answer("launch")

    if drift == "none":
        assert outcome == GateOutcome("ok", "launched 1")
        assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]
        return
    assert outcome.status == "refused"
    reason = "bead changed" if drift.startswith("bead") else CHANGED
    assert outcome.detail == f"nothing launched: bob-cli-1 held ({reason})"
    assert h.launcher.submits == []
    assert h.request().reason == reason


@pytest.mark.parametrize(
    "drift", ["none", "vault", "removed", "bead", "bead_digest", "bead_size", "facts"]
)
def test_block_drift_prevents_an_approved_grant(h: Harness, drift: str) -> None:
    task = _claim_block_task(h)
    h.ledger._set_launch_authority("approved")
    _drift_block(h, task, drift)

    counts = h.gates_stage()

    request = h.request()
    assert h.gates.creates == []
    if drift == "none":
        assert counts["granted"] == 1
        assert (BOB_CLI, request.request_id) in h.admission.grants
        return
    assert h.admission.grants == {}
    reason = "bead changed" if drift.startswith("bead") else CHANGED
    assert request.state is S.HELD and request.reason == reason


def test_a_drafted_bead_launches_though_its_note_went_bad(h: Harness) -> None:
    """It carries its own copy of the instructions, so the note no longer matters."""
    h.gated("Water the plants")
    h.vault.instruct("bob.md", "dev", untellable())
    assert h.answer("launch") == GateOutcome("ok", "launched 1")
    assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]


def test_bad_instructions_never_hide_another_reason_to_hold(h: Harness) -> None:
    h.gated("Water the plants")
    h.vault.instruct("bob.md", "dev", untellable())
    h.directory.stores["bob-cli"] = UNKNOWN
    assert h.answer("launch").status == "refused"
    assert h.launcher.submits == []
    assert h.request().reason == "store visibility unknown"


def test_launch_rechecks_then_submits_and_queues_the_note(h: Harness) -> None:
    h.gated("Water the plants")
    h.vault.calls.clear()
    outcome = h.answer("launch")
    assert outcome == GateOutcome("ok", "launched 1")
    assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]
    request = h.request()
    assert request.state is S.LAUNCHING and not request.approved
    assert request.launch_proc_id == "proc-1" and request.acknowledged
    assert request.launch_attempts == 1 and request.gate_state == "closed"
    assert h.vault.note("bob-cli-1") == ("queued", "")
    # The writer probe replays the anchor: a no-op write on the claimed line.
    anchors = [call for call in h.vault.calls if call[0] == "anchor"]
    assert len(anchors) == 1
    assert h.task().pickups == 1 and h.task().mode is None


def test_a_double_submit_launches_once(h: Harness) -> None:
    h.gated("Water the plants")
    assert h.answer("launch").status == "ok"
    again = h.desk().answer("launch", GATE)
    assert again.status == "refused"
    assert "nothing changed" in again.detail
    assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]
    # Drop after Launch changes nothing either.
    assert h.desk().answer("drop", GATE).status == "refused"
    assert h.request().state is S.LAUNCHING


def test_later_ticks_never_relaunch_an_acknowledged_launch(h: Harness) -> None:
    h.gated("Water the plants")
    h.answer("launch")
    for _ in range(3):
        h.gates_stage()
    assert len(h.launcher.submits) == 1


def test_a_crash_after_the_submit_leaves_it_unacknowledged(h: Harness) -> None:
    h.gated("Water the plants")
    h.launcher.fail_next = True
    outcome = h.answer("launch")
    assert outcome.status == "failed"
    assert "nothing relaunches" in outcome.detail
    request = h.request()
    assert request.state is S.LAUNCHING
    assert request.launch_submitted_at is not None and not request.acknowledged
    # Harvest's to resolve: no tick relaunches it blindly.
    for _ in range(3):
        h.gates_stage()
    assert len(h.launcher.submits) == 1
    assert h.request().state is S.LAUNCHING


def test_a_crash_before_the_ack_is_recorded_never_relaunches(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.gated("Water the plants")
    real = h.ledger.annotate

    def crash_on_ack(request_id: str, **values: Any) -> Request:
        if "launch_proc_id" in values:
            raise RuntimeError("crashed before the acknowledgement")
        return real(request_id, **values)

    monkeypatch.setattr(h.ledger, "annotate", crash_on_ack)
    with pytest.raises(RuntimeError):
        h.answer("launch")
    monkeypatch.undo()
    request = h.request()
    assert request.state is S.LAUNCHING
    assert request.launch_submitted_at is not None and not request.acknowledged
    h.gates_stage()
    assert len(h.launcher.submits) == 1


def _drift(h: Harness, kind: str) -> None:
    task = h.task()
    if kind == "paused":
        h.block["dispatch"]["enabled"] = False
    elif kind == "tripped":
        h.ledger.trip("duplicate launch")
    elif kind == "closed":
        task.closed = True
    elif kind == "unlinked":
        task.links.clear()
    elif kind == "vanished":
        h.vault.notes["bob.md"].remove(task)
    elif kind == "rerouted":
        h.vault.chains["bob.md"][0]["sase_project"] = "sase"
    elif kind == "not_dispatchable":
        h.directory.stores["bob-cli"] = UNKNOWN
    elif kind == "went_public":
        h.directory.stores["bob-cli"] = PUBLIC
    elif kind == "private_source":
        h.block["private_sources"] = ["bob"]
        h.directory.stores["bob-cli"] = PUBLIC
    elif kind == "visibility_changed":
        h.block["allow_public"] = True
        h.directory.stores["bob-cli"] = PUBLIC
    elif kind == "blocked":
        task.lane = "blocked"
    elif kind == "not_writer":
        h.vault.writer_ok = False
    elif kind == "bead_closed":
        h.beads.get("bob-cli-1").status = "closed"
    elif kind == "auto":
        h.vault.task("bob.md").machine = "auto"
    elif kind == "bead_running":
        h.beads.get("bob-cli-1").status = "in_progress"
    elif kind == "bead_fields":
        h.beads.get("bob-cli-1").fields["generation"] = "2"
    else:  # pragma: no cover - a typo in the parametrize list
        raise AssertionError(kind)


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("paused", PAUSED),
        ("tripped", PAUSED),
        ("closed", TASK_CLOSED),
        ("unlinked", CHANGED),
        ("vanished", CHANGED),
        ("auto", CHANGED),
        ("rerouted", "destination changed"),
        ("not_dispatchable", "store visibility unknown"),
        ("went_public", "public output off"),
        ("private_source", "private source"),
        ("visibility_changed", "visibility changed"),
        ("blocked", "not dispatchable: blocked"),
        ("not_writer", NOT_WRITER),
        ("bead_closed", "bead changed"),
        ("bead_running", "bead changed"),
        ("bead_fields", "bead changed"),
    ],
)
def test_each_drift_class_holds_and_launches_nothing(
    h: Harness, kind: str, reason: str
) -> None:
    h.gated("Water the plants")
    _drift(h, kind)
    outcome = h.answer("launch")
    assert outcome.status == "refused"
    assert outcome.detail == f"nothing launched: bob-cli-1 held ({reason})"
    assert h.launcher.submits == []
    request = h.request()
    assert request.state is S.HELD and request.reason == reason
    assert request.launch_submitted_at is None
    if kind != "not_writer":
        assert h.vault.note("bob-cli-1") == ("held", reason)


@pytest.mark.parametrize(
    ("drift", "reason"),
    [
        (None, None),
        ("went_public", "email needs a private project"),
        ("unknown", "store visibility unknown"),
        ("older_bob", "bob cannot read the email"),
    ],
)
@pytest.mark.parametrize("form", MAIL_WORDS)
def test_an_email_task_is_judged_again_before_it_launches(
    h: Harness, form: str, drift: str | None, reason: str | None
) -> None:
    h.block["allow_public"] = True
    h.intake(advance=0)
    (task,) = h.vault.add("bob.md", gmail_task(form))
    h.intake()
    h.intake()
    h.draft_and_claim()
    h.gates_stage()
    assert h.request().state is S.GATED
    assert leaked(form, " ".join(h.gates.presentation(GATE))) == []

    if drift == "older_bob":
        h.vault.mail_read = False
    elif drift is not None:
        h.directory.stores["bob-cli"] = PUBLIC if drift == "went_public" else UNKNOWN
    outcome = h.answer("launch")
    if reason is None:
        assert outcome.status == "ok"
        assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]
        return
    assert outcome.detail == f"nothing launched: bob-cli-1 held ({reason})"
    assert h.launcher.submits == []
    assert (h.request().state, h.request().reason) == (S.HELD, reason)
    assert h.vault.note("bob-cli-1") == ("held", reason)
    assert leaked(form, repr((outcome, task.row))) == []


def _busy_day(h: Harness) -> None:
    """Far past both retired limits: 40 requests today, 12 returns waiting."""
    h.vault.agent_states = ["review", "review_thin"] * 6
    h.ledger._conn.execute(
        "INSERT INTO budget (ny_date, reservations) VALUES (?, 40) "
        "ON CONFLICT (ny_date) DO UPDATE SET reservations = 40",
        (new_york_day(h.clock.now).isoformat(),),
    )


def test_a_launch_ignores_the_days_count_and_the_review_backlog(h: Harness) -> None:
    h.gated("Water the plants")
    _busy_day(h)
    assert h.answer("launch").status == "ok"
    assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]


@pytest.mark.parametrize("reason", [DAILY_CAP, REVIEW_BACKLOG])
def test_a_request_held_for_a_retired_limit_resumes_into_a_grant(
    h: Harness, reason: str
) -> None:
    (request,) = h.claim("Water the plants")
    h.ledger._set_launch_authority("approved")
    h.ledger.transition(request.request_id, expect=S.CLAIMED, to=S.HELD, reason=reason)
    _busy_day(h)
    assert h.gates_stage()["granted"] == 1
    resumed = h.request()
    assert resumed.state is S.CLAIMED and resumed.grant_state == "granted"
    assert h.gates.pending() == []


@pytest.mark.parametrize("reason", [DAILY_CAP, REVIEW_BACKLOG])
def test_a_cmdsub_request_held_for_a_retired_limit_resumes_into_its_gate(
    h: Harness, reason: str
) -> None:
    _claim_cmdsub_tasks(h, "echo $(hi)\n")
    h.ledger.transition(
        h.request().request_id, expect=S.CLAIMED, to=S.HELD, reason=reason
    )
    _busy_day(h)
    assert h.gates_stage()["gated"] == 1
    assert h.request().state is S.GATED
    assert h.gates.pending() == [GATE]


def test_refusal_hold_reason_uses_only_a_bounded_code() -> None:
    refusal = SimpleNamespace(code="x" * 100, message="private vault text")
    item = SimpleNamespace(refusals=(refusal,))

    reason = refusal_hold_reason(item)

    assert reason == "not dispatchable: " + "x" * 42
    assert len(reason) <= 60
    assert "private vault text" not in reason


def test_a_tampered_request_digest_holds(h: Harness) -> None:
    h.gated("Water the plants")
    conn = h.ledger._conn  # test-only: corrupt the stored digest
    conn.execute("UPDATE requests SET digest12 = 'ffffffffffff'")
    assert h.answer("launch").detail == (
        "nothing launched: bob-cli-1 held (task changed)"
    )
    assert h.launcher.submits == []


def test_a_writer_probe_race_holds_as_changed(h: Harness) -> None:
    h.gated("Water the plants")
    h.vault.fail_next["anchor"] = "digest_mismatch"
    assert h.answer("launch").detail == (
        "nothing launched: bob-cli-1 held (task changed)"
    )


def test_a_busy_vault_at_the_recheck_leaves_the_launch_for_the_tick(
    h: Harness,
) -> None:
    h.gated("Water the plants")
    h.vault.fail_next["anchor"] = "lock_busy"
    outcome = h.answer("launch")
    assert outcome == GateOutcome("ok", "launched 0; queued 1 for the next ticks")
    assert h.request().approved
    counts = h.gates_stage()
    assert counts["launched"] == 1
    assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]


def test_the_launch_cap_starts_some_now_and_the_rest_next_ticks(h: Harness) -> None:
    h.block["dispatch"].update(batch_gate_over=2, tick_launch_cap=2)
    h.gated("One", "Two", "Three", "Four", "Five")
    (gate_id,) = h.gates.pending()
    outcome = h.answer("launch", gate_id)
    assert outcome == GateOutcome("ok", "launched 2; queued 3 for the next ticks")
    assert len(h.launcher.submits) == 2
    approved = [r for r in h.ledger.requests(S.LAUNCHING) if r.approved]
    assert len(approved) == 3
    # Approved and waiting reads as Queued.
    assert {h.vault.note(r.bead_id or "")[0] for r in approved} == {"queued"}
    assert h.gates_stage()["launched"] == 2
    assert h.gates_stage()["launched"] == 1
    assert h.gates_stage()["launched"] == 0
    assert sorted(bead for _, bead in h.launcher.submits) == [
        f"bob-cli-{n}" for n in range(1, 6)
    ]


def test_an_approved_launch_that_drifts_before_its_tick_is_held(h: Harness) -> None:
    h.block["dispatch"].update(batch_gate_over=1, tick_launch_cap=1)
    h.gated("One", "Two")
    (gate_id,) = h.gates.pending()
    assert h.answer("launch", gate_id).detail == (
        "launched 1; queued 1 for the next ticks"
    )
    h.vault.task("bob.md", 1).closed = True
    counts = h.gates_stage()
    assert counts["held"] == 1 and counts["launched"] == 0
    assert h.request("bob-cli-2").reason == TASK_CLOSED


def test_a_partial_batch_launch_reports_what_held(h: Harness) -> None:
    h.block["dispatch"]["batch_gate_over"] = 1
    h.gated("One", "Two")
    (gate_id,) = h.gates.pending()
    h.vault.task("bob.md", 1).closed = True
    outcome = h.answer("launch", gate_id)
    assert outcome == GateOutcome("partial", "launched 1; held bob-cli-2")


# --------------------------------------------------------------------------- #
# A task that moves to another machine
# --------------------------------------------------------------------------- #

MOVED = "moved to apollo · add #agent to run there"


def _assert_dropped_for_the_move(h: Harness, bead_id: str) -> None:
    dropped = h.request(bead_id)
    assert dropped.state is S.DROPPED and dropped.reason == MOVED
    assert dropped.held_since is None and dropped.bead_settled == "closed"
    assert h.vault.note(bead_id) == ("dropped", MOVED)
    assert h.beads.get(bead_id).status == "closed"
    assert (BOB_CLI, bead_id) not in h.launcher.submits


def test_a_claimed_task_that_moves_is_dropped_instead_of_granted(h: Harness) -> None:
    h.vault.machines = ("athena", "apollo")
    h.claim("One", "Two")
    h.ledger._set_launch_authority("approved")
    h.task(0).machine = "apollo"
    counts = h.gates_stage()
    assert counts["dropped"] == 1 and counts["held"] == 0
    _assert_dropped_for_the_move(h, "bob-cli-1")
    # The stage goes on: the task that stayed is still granted.
    assert counts["granted"] == 1
    assert [row["bead_id"] for row in h.admission.grants.values()] == ["bob-cli-2"]


def test_a_launch_answer_on_a_moved_task_launches_nothing(h: Harness) -> None:
    h.vault.machines = ("athena", "apollo")
    h.gated("Water the plants")
    h.task().machine = "apollo"
    h.answer("launch")
    assert h.launcher.submits == []
    _assert_dropped_for_the_move(h, "bob-cli-1")


def test_an_approved_launch_that_moves_before_its_tick_is_dropped(h: Harness) -> None:
    h.vault.machines = ("athena", "apollo")
    h.block["dispatch"].update(batch_gate_over=1, tick_launch_cap=1)
    h.gated("One", "Two")
    (gate_id,) = h.gates.pending()
    h.answer("launch", gate_id)
    h.task(1).machine = "apollo"
    counts = h.gates_stage()
    assert counts["dropped"] == 1 and counts["held"] == 0
    _assert_dropped_for_the_move(h, "bob-cli-2")
    assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]


def test_a_gate_that_will_not_cancel_does_not_keep_a_moved_task(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.vault.machines = ("athena", "apollo")
    h.gated("Water the plants")
    h.task().machine = "apollo"

    def refuse(request_id: str, *, reason: str) -> bool:
        raise SaseApiError("gate_cancel", RuntimeError("injected"))

    monkeypatch.setattr(h.gates, "cancel", refuse)
    h.answer("launch")
    assert h.launcher.submits == []
    _assert_dropped_for_the_move(h, "bob-cli-1")


def test_a_move_between_the_recheck_and_the_probe_drops_the_launch(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.vault.machines = ("athena", "apollo")
    h.gated("Water the plants")
    anchor = h.vault.anchor

    def moved_first(**kwargs: Any) -> Any:
        h.task().machine = "apollo"
        return anchor(**kwargs)

    monkeypatch.setattr(h.vault, "anchor", moved_first)
    h.answer("launch")
    dropped = h.request()
    assert dropped.state is S.DROPPED and is_moved_reason(dropped.reason)
    assert h.beads.get("bob-cli-1").status == "closed"
    assert h.launcher.submits == []


def test_a_failed_bead_close_on_a_move_is_retried_by_the_tick(h: Harness) -> None:
    h.vault.machines = ("athena", "apollo")
    h.claim("Water the plants")
    h.ledger._set_launch_authority("approved")
    h.task().machine = "apollo"
    close = h.beads.close

    def refuse(project: str, bead_id: str, *, reason: str) -> Any:
        raise SaseApiError("bead_close", RuntimeError("injected"))

    h.beads.close = refuse  # type: ignore[method-assign]
    counts = h.gates_stage()
    assert counts["dropped"] == 1 and counts["deferred"] >= 1
    assert h.beads.get("bob-cli-1").status == "open"
    h.beads.close = close  # type: ignore[method-assign]
    h.gates_stage()
    _assert_dropped_for_the_move(h, "bob-cli-1")


# --------------------------------------------------------------------------- #
# Drop
# --------------------------------------------------------------------------- #


def test_drop_closes_the_bead_and_never_touches_the_task_line(h: Harness) -> None:
    h.gated("Water the plants")
    line_before = h.vault.record("bob.md", h.task())
    h.vault.calls.clear()
    outcome = h.answer("drop")
    assert outcome == GateOutcome("ok", "dropped bob-cli-1")
    bead = h.beads.get("bob-cli-1")
    assert bead.status == "closed" and bead.resolution == "canceled"
    assert bead.close_reason == DROP_CLOSE_REASON
    request = h.request()
    assert request.state is S.DROPPED and request.bead_settled == "closed"
    assert request.gate_state == "closed"
    assert h.vault.note("bob-cli-1") == ("dropped", "")
    # Only the note changed: the tag stays consumed and the line is untouched.
    assert [call[0] for call in h.vault.writes()] == ["update"]
    assert h.vault.record("bob.md", h.task()) == line_before
    assert h.launcher.submits == []
    writes_before_tick = h.vault.writes()
    h.gates_stage()
    assert h.launcher.submits == [] and h.vault.writes() == writes_before_tick


def test_a_failed_bead_close_on_drop_is_retried_by_the_tick(h: Harness) -> None:
    h.gated("Water the plants")
    h.beads.fail_ops = True
    outcome = h.answer("drop")
    assert outcome.status == "partial"
    assert h.request().bead_settled is None
    h.beads.fail_ops = False
    h.gates_stage()
    assert h.beads.get("bob-cli-1").status == "closed"
    assert h.request().bead_settled == "closed"


# --------------------------------------------------------------------------- #
# Revoke
# --------------------------------------------------------------------------- #


def test_a_request_held_a_day_is_handed_to_triage(h: Harness) -> None:
    h.gated("Water the plants")
    _drift(h, "unlinked")
    h.answer("launch")
    assert h.request().state is S.HELD
    h.gates_stage(advance=23 * 3600)
    assert h.request().state is S.HELD
    counts = h.gates_stage(advance=3600)
    assert counts["revoked"] == 1
    request = h.request()
    assert request.state is S.REVOKED and request.reason == TRIAGE_REASON
    assert request.bead_settled == "ready"
    assert h.beads.get("bob-cli-1").status == "ready"
    assert h.vault.note("bob-cli-1") == ("held", TRIAGE_REASON)
    # The bridge never acts on it again.
    h.beads.get("bob-cli-1").status = "open"
    for _ in range(3):
        h.gates_stage(advance=3600)
    assert h.beads.get("bob-cli-1").status == "open"
    assert h.launcher.submits == []


def test_revoking_a_gated_request_cancels_its_gate(h: Harness) -> None:
    h.gated("Water the plants")
    h.ledger.trip("x")
    # An intake hold leaves the gate pending: cleanup cancels it.
    request = h.request()
    h.ledger.transition(request.request_id, expect=S.GATED, to=S.HELD, reason=CHANGED)
    counts = h.gates_stage()
    assert h.gates.state(GATE) == "cancelled"
    assert h.request().gate_state == "closed"
    assert h.vault.note("bob-cli-1") == ("held", CHANGED)
    assert counts["notes"] == 1


def test_two_failed_launches_revoke_the_request(h: Harness) -> None:
    h.gated("Water the plants")
    request = h.request()
    for _ in range(2):
        h.ledger.transition(request.request_id, expect=S.GATED, to=S.LAUNCHING)
        h.ledger.transition(request.request_id, expect=S.LAUNCHING, to=S.GATED)
    assert h.request().failure_count == 2
    counts = h.gates_stage()
    assert counts["revoked"] == 1
    assert h.request().state is S.REVOKED
    assert h.gates.state(GATE) == "cancelled"
    assert h.beads.get("bob-cli-1").status == "ready"


def test_a_revoked_bead_already_taken_is_left_alone(h: Harness) -> None:
    h.gated("Water the plants")
    _drift(h, "unlinked")
    h.answer("launch")
    h.beads.get("bob-cli-1").status = "in_progress"
    h.gates_stage(advance=25 * 3600)
    assert h.beads.get("bob-cli-1").status == "in_progress"
    assert h.request().bead_settled == "ready"


def test_a_held_pre_claim_request_retries_once_without_triage(h: Harness) -> None:
    h.intake(advance=0)
    h.vault.add("bob.md", tagged("Water the plants"))
    h.intake()
    h.intake()
    (request,) = h.ledger.requests(S.RESERVED)
    h.ledger.transition(
        request.request_id, expect=S.RESERVED, to=S.HELD, reason=CHANGED
    )
    h.gates_stage(advance=25 * 3600)
    assert h.ledger.requests(S.HELD)
    h.draft_and_claim()
    assert h.ledger.requests(S.DROPPED)[0].never_claimed
    h.intake(advance=65)
    (second,) = h.ledger.requests(S.RESERVED)
    h.ledger.transition(second.request_id, expect=S.RESERVED, to=S.HELD, reason=CHANGED)
    h.gates_stage(advance=25 * 3600)
    h.draft_and_claim()
    assert len(h.ledger.requests()) == 2 and h.ledger.requests(S.HELD)
    assert "how or where it runs changed" in (h.task().row or "")
    assert h.beads.ops == [] and [c for c in h.vault.calls if c[0] == "update"] == []


# --------------------------------------------------------------------------- #
# Gates that close without effect
# --------------------------------------------------------------------------- #


def test_an_answered_gate_that_took_no_effect_is_restaged(h: Harness) -> None:
    h.gated("Water the plants")
    h.gates.answer(GATE)  # its command never got the ledger
    h.gates_stage()
    assert h.request().gate_state == "answered"
    h.gates_stage(advance=RESTAGE_GRACE.total_seconds() - 120)
    assert h.request().gate_request_id == GATE
    counts = h.gates_stage(advance=120)
    assert counts["restaged"] == 1
    request = h.request()
    assert request.gate_request_id == "bob-launch-bob-cli-1-2"
    assert request.gates_staged == 2 and request.gate_state == "pending"
    assert h.gates.pending() == ["bob-launch-bob-cli-1-2"]
    assert h.answer("launch", "bob-launch-bob-cli-1-2").status == "ok"


def test_a_request_out_of_gates_is_held(h: Harness) -> None:
    h.gated("Water the plants")
    for n in range(MAX_GATES):
        gate_id = h.request().gate_request_id or ""
        h.gates.answer(gate_id)
        h.gates_stage()
        h.gates_stage(advance=RESTAGE_GRACE.total_seconds())
        if n < MAX_GATES - 1:
            assert h.request().gates_staged == n + 2
    request = h.request()
    assert request.state is S.HELD and request.reason == GATE_CLOSED
    assert h.vault.note("bob-cli-1") == ("held", GATE_CLOSED)


def test_a_command_waiting_for_the_tick_still_lands(h: Harness) -> None:
    """A gate answered while the tick holds the lock: no restage, then launch."""
    h.gated("Water the plants")
    h.gates.answer(GATE)
    h.gates_stage()
    assert h.request().gate_state == "answered"
    outcome = h.desk().answer("launch", GATE)
    assert outcome.status == "ok"
    h.gates_stage(advance=RESTAGE_GRACE.total_seconds())
    assert h.gates.creates.count("bob-launch-bob-cli-1-2") == 0


# --------------------------------------------------------------------------- #
# Notes
# --------------------------------------------------------------------------- #


def test_desired_note_states() -> None:
    def req(state: LedgerState, reason: str | None = None) -> Any:
        class R:
            pass

        r = R()
        r.state, r.reason = state, reason  # type: ignore[attr-defined]
        r.grant_backed = False  # type: ignore[attr-defined]
        return r

    assert desired_note(req(S.GATED)) == ("needs_you", "launch")
    assert desired_note(req(S.LAUNCHING)) == ("queued", None)
    assert desired_note(req(S.HELD, "changed")) == ("held", "changed")
    assert desired_note(req(S.REVOKED, TRIAGE_REASON)) == ("held", TRIAGE_REASON)
    assert desired_note(req(S.DROPPED)) == ("dropped", None)
    assert desired_note(req(S.CLAIMED)) is None
    assert desired_note(req(S.LAUNCHED)) is None


def test_not_writer_at_the_note_write_stops_the_stage(h: Harness) -> None:
    h.claim("Water the plants")
    h.vault.writer_ok = False
    with pytest.raises(NotWriterError):
        h.gates_stage()
    # The gate was staged; the note write is retried once the pin is back.
    assert h.request().note_state == "claimed"
    h.vault.writer_ok = True
    assert h.gates_stage()["notes"] == 1


def test_a_missing_agent_note_stops_note_writes(h: Harness) -> None:
    h.claim("Water the plants")
    del h.vault.claims["bob-cli-1"]
    h.gates_stage()
    assert h.request().note_state is None
    h.vault.calls.clear()
    h.gates_stage()
    assert [c for c in h.vault.calls if c[0] == "update"] == []


def test_a_busy_note_write_is_retried(h: Harness) -> None:
    h.claim("Water the plants")
    h.vault.fail_next["update"] = "lock_busy"
    assert h.gates_stage()["deferred"] == 1
    assert h.request().note_state == "claimed"
    assert h.gates_stage()["notes"] == 1


def test_a_failed_gate_cancel_is_retried(h: Harness) -> None:
    h.gated("Water the plants")
    request = h.request()
    h.ledger.transition(request.request_id, expect=S.GATED, to=S.HELD, reason=CHANGED)

    def broken(request_id: str, *, reason: str) -> bool:
        raise launch_gate.SaseApiError("gate_cancel")

    real = h.gates.cancel
    h.gates.cancel = broken  # type: ignore[method-assign]
    assert h.gates_stage()["deferred"] == 1
    assert h.request().gate_state == "pending"
    h.gates.cancel = real  # type: ignore[method-assign]
    h.gates_stage()
    assert h.request().gate_state == "closed"


def test_a_gate_state_outage_defers_repair(h: Harness) -> None:
    h.gated("Water the plants")

    def broken(request_id: str) -> Any:
        raise launch_gate.SaseApiError("gate_state")

    h.gates.state = broken  # type: ignore[method-assign]
    assert h.gates_stage()["deferred"] == 1


# --------------------------------------------------------------------------- #
# The gate command
# --------------------------------------------------------------------------- #


def _answer(h: Harness, option: str, **kwargs: Any) -> GateOutcome:
    return answer_gate(
        option,
        GATE,
        config=h.config,
        bob=h.vault,
        directory=h.directory,
        beads=h.beads,
        gates=h.gates,
        launcher=h.launcher,
        clock=h.clock,
        **kwargs,
    )


@pytest.fixture
def hosted(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    """A harness on this host's own ledger path (what a gate command opens)."""
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    harness = Harness(path, Clock())
    yield harness
    harness.ledger.close()


def test_answer_gate_launches_under_the_lock(hosted: Harness) -> None:
    hosted.gated("Water the plants")
    hosted.gates.answer(GATE)
    assert _answer(hosted, "launch") == GateOutcome("ok", "launched 1")
    assert hosted.launcher.submits == [(BOB_CLI, "bob-cli-1")]


def test_answer_gate_reports_busy_when_the_tick_keeps_the_lock(
    hosted: Harness,
) -> None:
    hosted.gated("Water the plants")
    with writer_lock():
        outcome = _answer(hosted, "launch", wait_seconds=0.3)
    assert outcome.status == "busy" and "nothing changed" in outcome.detail
    assert hosted.request().state is S.GATED
    assert hosted.launcher.submits == []


def test_answer_gate_on_a_host_without_a_ledger_refuses() -> None:
    outcome = answer_gate("launch", GATE, config=parse_config(None, source="t"))
    assert outcome.status == "refused"
    assert "no dispatch ledger" in outcome.detail
    assert not ledger_path().exists()


def test_answer_gate_refuses_an_unknown_option() -> None:
    outcome = answer_gate("explode", GATE)
    assert outcome == GateOutcome("refused", "nothing changed: unknown gate option")


def test_answer_gate_reports_a_ledger_error(hosted: Harness) -> None:
    hosted.ledger._conn.execute("PRAGMA user_version = 99")
    outcome = _answer(hosted, "launch")
    assert outcome == GateOutcome(
        "failed", "the dispatch ledger refused (LedgerSchemaError)"
    )


def test_gate_command_prints_one_json_line_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("{}"))
    assert gate_command("launch", GATE) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused" and set(out) == {"status", "detail"}

    def boom(*args: Any, **kwargs: Any) -> GateOutcome:
        raise RuntimeError("secret vault text")

    monkeypatch.setattr(launch_gate, "answer_gate", boom)
    assert gate_command("launch", GATE) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed"
    assert "secret" not in out["detail"] and "RuntimeError" in out["detail"]


class _Stdin:
    def __init__(self, text: str) -> None:
        self.text = text

    def read(self) -> str:
        return self.text


def test_outputs_carry_no_vault_text(h: Harness) -> None:
    """Gate details, counts, and the ledger name beads, never task text."""
    h.gated("Water the SECRET plants")
    _drift(h, "unlinked")
    outcome = h.answer("launch")
    assert "SECRET" not in json.dumps(outcome.to_json())
    dump = "\n".join(str(tuple(row)) for row in h.ledger._conn.iterdump())
    assert "SECRET" not in dump


# --------------------------------------------------------------------------- #
# Gateway gate_id on launch-gate notes
# --------------------------------------------------------------------------- #


def test_launch_gate_omits_gate_id_when_gateway_is_off(h: Harness) -> None:
    (request,) = h.gated("Water the plants")
    assert request.gate_notification_id == f"n-{request.gate_request_id}"
    assert h.vault.note(request.bead_id) == ("needs_you", "launch")
    assert "gate_id" not in h.vault.claims[request.bead_id]


def test_launch_gate_publishes_notification_id_when_gateway_is_on(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    (request,) = h.gated("Water the plants")
    expected = f"n-{request.gate_request_id}"
    assert request.gate_notification_id == expected
    assert h.vault.note(request.bead_id) == ("needs_you", "launch")
    assert h.vault.claims[request.bead_id]["gate_id"] == expected
    assert request.note_gate_id == expected
    h.vault.calls.clear()
    assert h.gates_stage() == Counter()
    assert h.vault.calls == [("list",)]


def test_launch_gate_clears_gate_id_when_leaving_needs_you(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    h.gated("Water the plants")
    assert h.vault.claims["bob-cli-1"]["gate_id"] == f"n-{GATE}"
    outcome = h.answer("launch")
    assert outcome == GateOutcome("ok", "launched 1")
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert "gate_id" not in h.vault.claims["bob-cli-1"]
    assert h.request().note_gate_id is None


def test_launch_gate_omits_gate_id_when_capabilities_are_missing(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    h.gateway_support = GatewaySupport(bob_gate_id=False, pending_gate=False)
    (request,) = h.gated("Water the plants")
    assert request.gate_notification_id == f"n-{request.gate_request_id}"
    assert h.vault.note(request.bead_id) == ("needs_you", "launch")
    assert "gate_id" not in h.vault.claims[request.bead_id]
