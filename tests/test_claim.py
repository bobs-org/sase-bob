"""Unit tests for the guarded ``claim_for_running_agent`` engine."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.claim import ClaimResult, claim_for_running_agent
from bob_sase.commands import _print_claim
from bob_sase.config import BobSaseConfig, parse_config
from bob_sase.errors import BobCommandError, BobContractError, BobNotFoundError
from bob_sase.ledger import (
    LedgerBusyError,
    LedgerState,
    ledger_path,
    new_york_day,
    open_ledger,
)
from bob_sase.ledger.rows import merged_facts, when
from bob_sase.models import AnchorResult
from bob_sase.prompt import email_instructions
from bob_sase.sase_api import (
    NEXT_RUN_REASON,
    BeadDraftLink,
    SaseApiError,
    TurnBeadConflictError,
    bind_turn_bead,
)
from bob_sase.sase_client import SaseProject
from bob_sase.scan import Destination
from bob_sase.visibility import StoreVisibility
from fakes.fake_agents import FakeAgents
from fakes.fake_beads import FakeBeads, StoredBead
from fakes.fake_vault import (
    UNANSWERED,
    FakeVault,
    Task,
    invalid_block,
    link_mirror,
    present_block,
    tagged,
    told,
    untellable,
    waits_on,
)
from fakes.mail import MAIL_WORDS, RECIPES, gmail_task, leaked, recipe_analyzer
from fakes.sase_data import PROJECTS

S = LedgerState
NOON = datetime(2026, 12, 18, 17, 0, tzinfo=UTC)
PRIVATE = StoreVisibility("o/r", "private", "gh")
PUBLIC = StoreVisibility("o/r", "public", "gh")
UNKNOWN = StoreVisibility("o/r", "unknown", "gh", "gh failed")
BOB_CLI = "gh_bobs-org__bob-cli"
SASE = "gh_sase-org__sase"


class Clock:
    def __init__(self, now: datetime = NOON) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class Directory:
    def __init__(self) -> None:
        self.projects_list = [
            SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)
        ]
        self.stores: dict[str, StoreVisibility] = {}

    def projects(self) -> list[SaseProject]:
        return self.projects_list

    def visibility(self, project: SaseProject) -> StoreVisibility:
        return self.stores.get(project.name, PRIVATE)

    def beads_store(self, project: SaseProject) -> StoreVisibility:
        return self.visibility(project)


class ClaimHarness:
    def __init__(self, root: Path, clock: Clock) -> None:
        self.root = root
        self.clock = clock
        self.vault = FakeVault(project="bob-cli")
        self.beads = FakeBeads()
        self.directory = Directory()
        self.agents = FakeAgents()
        self.sase_home = root / "sase-home"
        self.artifacts_dir = root / "artifacts" / "20261218120000"
        self.artifacts_dir.mkdir(parents=True)
        self.meta_path = self.artifacts_dir / "agent_meta.json"
        self.write_meta({"name": "worker-1", "model": "claude/opus"})
        self.agents.seed(
            "worker-1",
            artifacts_dir=self.artifacts_dir,
            is_live=True,
        )
        self.env: dict[str, str] = {
            "SASE_HOME": str(self.sase_home),
            "SASE_AGENT_NAME": "worker-1",
            "SASE_ARTIFACTS_DIR": str(self.artifacts_dir),
            "SASE_AGENT_PROJECT_FILE": f"/tmp/{BOB_CLI}.gp",
            "HOSTNAME": "athena",
        }
        # Note: dispatch.enabled is intentionally False!
        self.block: dict[str, Any] = {
            "enforcement": {"enabled": True},
            "modes": {"plan": True, "research": True},
            "research": {"linker": True},
            "dispatch": {"enabled": False},
        }
        self._id_seq = 0

    def write_meta(self, meta: dict[str, Any]) -> None:
        self.meta_path.write_text(json.dumps(meta), encoding="utf-8")

    def read_meta(self) -> dict[str, Any]:
        return dict(json.loads(self.meta_path.read_text(encoding="utf-8")))

    def next_request_id(self) -> str:
        self._id_seq += 1
        return f"00000000-0000-4000-8000-{self._id_seq:012d}"

    @property
    def config(self) -> BobSaseConfig:
        return parse_config(self.block, source="test")

    def bind(self, artifacts_dir: Path, bead_id: str, *, env: Any = None) -> bool:
        meta = dict(json.loads((artifacts_dir / "agent_meta.json").read_text()))
        existing = meta.get("bead_id")
        if existing and existing != bead_id:
            raise TurnBeadConflictError("bind_turn_bead", RuntimeError("conflict"))
        if existing == bead_id:
            return False
        meta["bead_id"] = bead_id
        (artifacts_dir / "agent_meta.json").write_text(json.dumps(meta))
        return True

    def claim(
        self,
        locator: str,
        *,
        source: Any = "cli",
        mode: str = "auto",
        dry_run: bool = False,
        env: dict[str, str] | None = None,
        bind_bead: Any = None,
        image_uploader: Any = None,
        analyzer: Any | None = None,
    ) -> ClaimResult:
        return claim_for_running_agent(
            locator,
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
            image_uploader=image_uploader,
            clock=self.clock,
            new_request_id=self.next_request_id,
            wait_seconds=0.0,
            analyzer=analyzer,
        )

    def setup_swarm(
        self,
        *,
        clan: str = "research.s1",
        agent: str = "research.s1.final",
        tribe: str | None = "research",
        members: tuple[str, ...] = (),
        generation: str | None = None,
    ) -> Path:
        """Run as ``agent``. ``members`` are suffixes SASE recorded at launch."""
        art = self.root / "artifacts" / f"{agent}-20261218120100"
        art.mkdir(parents=True, exist_ok=True)
        meta: dict[str, Any] = {
            "name": agent,
            "model": "codex/gpt-5",
            "agent_clan": clan,
        }
        if tribe is not None:
            meta["clan_tribe"] = tribe
        if members:
            meta["agent_clan_members"] = [f"{clan}.{name}" for name in members]
        if generation is not None:
            meta["agent_clan_generation"] = generation
        (art / "agent_meta.json").write_text(json.dumps(meta), encoding="utf-8")
        self.agents.seed(agent, artifacts_dir=art, is_live=True)
        self.env["SASE_AGENT_NAME"] = agent
        self.env["SASE_ARTIFACTS_DIR"] = str(art)
        return art

    def assert_zero_mutations(self) -> None:
        assert self.vault.writes() == []
        assert self.beads.creates() == 0
        assert not ledger_path(self.env).exists()


@pytest.fixture
def h(tmp_path: Path) -> Iterator[ClaimHarness]:
    yield ClaimHarness(tmp_path, Clock())


# --------------------------------------------------------------------------- #
# Caller verification refusals (zero mutations)
# --------------------------------------------------------------------------- #


def test_invalid_source_and_mode(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    with pytest.raises(ValueError, match="unknown claim source"):
        h.claim("bob.md#^t1", source="bogus")
    res = h.claim("bob.md#^t1", mode="turbo")
    assert res.status == "refused" and res.reason == "invalid_mode"
    h.assert_zero_mutations()


def test_an_agent_claim_links_the_beads_of_its_linked_tasks(h: ClaimHarness) -> None:
    peer = tagged("Peer", mode=None, block_id="peer", links=["agents/2026/bob-cli-7"])
    h.vault.add("peers.md", peer)
    h.vault.claimed_elsewhere("bob-cli-7", "private")
    task = tagged("Task", block_id="t1")
    target = h.vault.target(peer, "the peer")
    link_mirror(task, ("depends-on", target), text=[target])
    h.vault.add("bob.md", task)

    result = h.claim("bob.md#^t1")
    assert result.bead_id is not None
    bead = h.beads.get(result.bead_id)
    assert bead.bob_links == (BeadDraftLink("bead:bob-cli-7", "depends on"),)
    assert "the peer (bead:bob-cli-7)" in bead.fields["bob_task"]
    assert "this task — depends on → “Peer”\n" in bead.fields["linked_tasks"]


@pytest.mark.parametrize("arrives", [True, False])
def test_an_agent_claim_copies_a_linked_task(h: ClaimHarness, arrives: bool) -> None:
    from bob_sase.store import MemoryUploader

    notes = [{"text": "Start with the roses.", "depth": 1}]
    peer = tagged("Peer", mode=None, block_id="peer", notes=notes)
    h.vault.add("peers.md", peer)
    task = tagged("Task", block_id="t1")
    link_mirror(task, ("links", h.vault.target(peer)))
    h.vault.add("bob.md", task)
    uploader = MemoryUploader(fail_verify=not arrives)

    # A crash between the bead and the ledger, and a peer that moves on meanwhile.
    h.beads.crash_after_create = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^t1", image_uploader=uploader)
    peer.notes = [{"text": "Start with the ferns.", "depth": 1}]
    result = h.claim("bob.md#^t1", image_uploader=uploader)
    assert result.status == "attached" and result.bead_id is not None
    (bead,) = h.beads.all()
    assert [wire["name"] for wire in bead.copies] == ["linked-peer.md"] * arrives
    says = "snapshot: linked-peer.md" if arrives else "not copied"
    assert bead.fields["linked_tasks"].endswith(f"“Peer”\n  ready · {says}")


@pytest.mark.parametrize("marker", ["1", "true", "yes", "ON"])
def test_refuses_native_helper_without_mutation(h: ClaimHarness, marker: str) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    res = h.claim("bob.md#^t1", env={**h.env, "SASE_NATIVE_HELPER": marker})
    assert res.status == "refused" and res.reason == "native_helper"
    h.assert_zero_mutations()


def test_refuses_missing_identity_and_meta(h: ClaimHarness, tmp_path: Path) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))

    h.write_meta({"model": "x"})
    no_agent = h.claim("bob.md#^t1", env={**h.env, "SASE_AGENT_NAME": ""})
    assert no_agent.status == "refused" and no_agent.reason == "no_agent_name"

    h.write_meta({"name": "worker-1"})
    no_dir = h.claim("bob.md#^t1", env={**h.env, "SASE_ARTIFACTS_DIR": ""})
    assert no_dir.status == "refused" and no_dir.reason == "missing_artifacts_dir"

    empty_dir = tmp_path / "empty-art"
    empty_dir.mkdir()
    no_meta = h.claim("bob.md#^t1", env={**h.env, "SASE_ARTIFACTS_DIR": str(empty_dir)})
    assert no_meta.status == "refused" and no_meta.reason == "missing_agent_meta"
    h.assert_zero_mutations()


@pytest.mark.parametrize(
    "env_key", ["SASE_BEAD_ID", "SASE_PHASE_BEAD_ID", "SASE_EPIC_BEAD_ID"]
)
def test_refuses_launch_time_bead_env_vars(h: ClaimHarness, env_key: str) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    res = h.claim("bob.md#^t1", env={**h.env, env_key: "sase-1"})
    assert res.status == "refused" and res.reason == "already_bound"
    h.assert_zero_mutations()


@pytest.mark.parametrize("meta_key", ["phase_bead_id", "epic_bead_id", "bead_id"])
def test_refuses_on_disk_bead_bindings(h: ClaimHarness, meta_key: str) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    h.write_meta({"name": "worker-1", meta_key: "sase-99"})
    res = h.claim("bob.md#^t1")
    assert res.status == "refused" and res.reason == "already_bound"
    h.assert_zero_mutations()


def test_refuses_agent_lookup_failures_and_run_mismatch(
    h: ClaimHarness, tmp_path: Path
) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))

    h.agents.unavailable = True
    unavail = h.claim("bob.md#^t1")
    assert unavail.status == "refused" and unavail.reason == "agent_lookup_unavailable"

    h.agents.unavailable = False
    h.agents.by_name.clear()
    missing = h.claim("bob.md#^t1")
    assert missing.status == "refused" and missing.reason == "agent_not_live"

    h.agents.seed(
        "worker-1", artifacts_dir=h.artifacts_dir, is_done=True, is_live=False
    )
    done = h.claim("bob.md#^t1")
    assert done.status == "refused" and done.reason == "agent_not_live"

    other_dir = tmp_path / "other-run"
    other_dir.mkdir()
    h.agents.seed("worker-1", artifacts_dir=other_dir, is_live=True)
    mismatch = h.claim("bob.md#^t1")
    assert mismatch.status == "refused" and mismatch.reason == "agent_run_mismatch"
    h.assert_zero_mutations()


@pytest.mark.parametrize("clan", ["dev-7.2", "km"])
@pytest.mark.parametrize("tribe", ["research", None])
def test_skill_knows_a_swarm_whatever_its_name(
    h: ClaimHarness, clan: str, tribe: str | None
) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    swarm = {"clan": clan, "tribe": tribe, "members": ("cdx", "final")}
    h.setup_swarm(agent=f"{clan}.cdx", **swarm)
    res = h.claim("bob.md#^t1", source="skill")
    assert res.status == "skipped" and res.reason == "research_swarm_non_lead"
    assert f"its lead {clan}.final does" in (res.message or "")
    h.assert_zero_mutations()

    h.setup_swarm(agent=f"{clan}.final", **swarm)
    claimed = h.claim("bob.md#^t1", source="skill")
    assert claimed.status == "attached" and claimed.mode == "research"
    assert claimed.lead_agent == claimed.worker_agent == f"{clan}.final"


@pytest.mark.parametrize("tribe", ["epic", None])
def test_an_epic_phase_next_to_its_swarm_claims_alone(
    h: ClaimHarness, tribe: str | None
) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    h.setup_swarm(
        clan="dev-7.1", agent="dev-7.1.2", tribe=tribe, members=("1", "2", "land")
    )
    claimed = h.claim("bob.md#^t1", source="skill")
    assert claimed.status == "attached" and claimed.mode == "direct"
    assert claimed.worker_agent == "dev-7.1.2" and claimed.lead_agent is None


def test_skill_skips_non_lead_research_swarm_member(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    h.setup_swarm(clan="research.s1", agent="research.s1.cdx")
    res = h.claim("bob.md#^t1", source="skill")
    assert res.status == "skipped" and res.reason == "research_swarm_non_lead"
    assert "its lead research.s1.final does" in (res.message or "")
    # Only the planner is looked up, to name the owner.
    assert h.agents.finds == ["research.s1.plan"]
    h.assert_zero_mutations()


@pytest.mark.parametrize("member", ["cdx", "final", "linker"])
def test_skill_names_the_planner_as_a_planning_swarms_owner(
    h: ClaimHarness, member: str
) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    h.setup_swarm(
        agent=f"research.s1.{member}", members=("cdx", "final", "linker", "plan")
    )
    res = h.claim("bob.md#^t1", source="skill")
    assert res.status == "skipped" and res.reason == "research_swarm_non_lead"
    assert "its planner research.s1.plan does" in (res.message or "")
    assert h.agents.finds == []
    h.assert_zero_mutations()


# --------------------------------------------------------------------------- #
# Task read, eligibility, and allow_scheduled_blocked matrix
# --------------------------------------------------------------------------- #


def test_refuses_bad_locator_and_bob_task_errors_without_leaking_text(
    h: ClaimHarness,
) -> None:
    bad = h.claim("  \n  ")
    assert bad.status == "refused" and bad.reason == "invalid_locator"

    not_found = h.claim("bob.md#^missing")
    assert not_found.status == "refused" and not_found.reason == "task_not_found"

    def raise_secret_error(locator: str) -> Any:
        raise BobCommandError(
            "task PRIVATE_VAULT_SECRET is closed",
            argv=("agents", "requests", "--task", locator),
            returncode=2,
            stderr="PRIVATE_VAULT_SECRET",
            payload={
                "ok": False,
                "error": {"code": "task_closed", "message": "PRIVATE_VAULT_SECRET"},
            },
        )

    h.vault.request_for_task = raise_secret_error  # type: ignore[method-assign]
    closed = h.claim("bob.md#^secret")
    assert closed.status == "refused" and closed.reason == "task_closed"
    assert "PRIVATE_VAULT_SECRET" not in json.dumps(closed.to_json())
    h.assert_zero_mutations()


def test_non_dispatch_ready_task_raises_contract_error(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    req = h.vault.request_for_task("bob.md#^t1")
    from dataclasses import replace

    incomplete = replace(req, occurrence=None)
    h.vault.request_for_task = lambda _loc: incomplete  # type: ignore[method-assign]
    with pytest.raises(BobContractError):
        h.claim("bob.md#^t1")
    h.assert_zero_mutations()


def test_refuses_closed_and_disallowed_flags(h: ClaimHarness) -> None:
    h.vault.add(
        "bob.md",
        tagged("Closed", block_id="c1", closed=True),
        tagged("Prj", block_id="p1", flags={"prj_line": True}),
        tagged("Recurring", block_id="r1", flags={"recurring": True}),
    )
    for loc, code in (
        ("bob.md#^c1", "task_closed"),
        ("bob.md#^p1", "prj_line"),
        ("bob.md#^r1", "recurring"),
    ):
        res = h.claim(loc)
        assert res.status == "refused" and res.reason == code
    h.assert_zero_mutations()


@pytest.mark.parametrize("form", MAIL_WORDS)
def test_an_older_bob_refuses_to_claim_an_email_task(
    h: ClaimHarness, form: str
) -> None:
    h.vault.mail_read = False
    (task,) = h.vault.add("bob.md", gmail_task(form))
    res = h.claim(f"bob.md#^{task.block_id}")
    assert (res.status, res.reason) == ("refused", "gmail")
    assert res.message == "this bob cannot read the task's email · update bob-cli"
    h.assert_zero_mutations()


@pytest.mark.parametrize(
    ("blocked_reason", "expected_status"),
    [
        ("date", "attached"),
        ("priority", "attached"),
        ("dep", "refused"),
        ("unknown", "refused"),
        ("prj", "refused"),
        ("awaiting", "refused"),
        ("stale", "refused"),
        ("repeat", "refused"),
        (None, "refused"),
    ],
)
def test_allow_scheduled_blocked_matrix(
    h: ClaimHarness, blocked_reason: str | None, expected_status: str
) -> None:
    h.vault.add(
        "bob.md",
        tagged(
            "Blocked task",
            block_id="b1",
            lane="blocked",
            blocked_reason=blocked_reason,
        ),
    )
    res = h.claim("bob.md#^b1")
    assert res.status == expected_status
    if expected_status == "refused":
        assert res.reason == "blocked"
        h.assert_zero_mutations()
    else:
        assert res.bead_id == "bob-cli-1"


def test_refuses_non_blocked_ineligible_lane(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Someday", block_id="s1", lane="someday"))
    res = h.claim("bob.md#^s1")
    assert res.status == "refused" and res.reason == "blocked"
    h.assert_zero_mutations()


# --------------------------------------------------------------------------- #
# Mode validation, routing, same-project, and privacy/exposure
# --------------------------------------------------------------------------- #


def test_mode_gating_against_config_and_swarm(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))

    h.block["modes"] = {"plan": False, "research": False}
    assert h.claim("bob.md#^t1", mode="plan").reason == "mode_disabled"
    assert h.claim("bob.md#^t1", mode="research").reason == "mode_disabled"

    h.block["modes"] = {"plan": True, "research": True}
    h.block["enforcement"] = {"enabled": False}
    assert h.claim("bob.md#^t1", mode="plan").reason == "plan_enforcement_required"
    assert h.claim("bob.md#^t1", mode="research").reason == "enforcement_required"

    h.block["enforcement"] = {"enabled": True}
    assert h.claim("bob.md#^t1", mode="research").reason == "research_requires_swarm"
    h.assert_zero_mutations()


def test_retired_tag_refuses_before_explicit_claim_mode(h: ClaimHarness) -> None:
    h.block["modes"] = {"plan": True, "research": True}
    h.block["enforcement"] = {"enabled": True}
    task = h.vault.add(
        "bob.md",
        tagged(
            "Retired research",
            block_id="retired1",
            mode="agent_research",
            sase_block=present_block("#research_swarm\n"),
        ),
    )[0]
    result = h.claim("bob.md#^retired1", mode="direct")
    assert result.status == "refused"
    assert result.reason == "retired_agent_tag"
    assert "block was left unchanged" in result.message
    assert task.sase_block == present_block("#research_swarm\n")
    h.assert_zero_mutations()


def test_routing_and_same_project_key_check(h: ClaimHarness) -> None:
    h.vault.add("unrouted.md", tagged("Unrouted", block_id="u1"), project="unrouted")
    h.vault.chains["unrouted.md"][0]["sase_project"] = None
    assert h.claim("unrouted.md#^u1").reason == "no_route"

    # Cross-project mismatch: task routes to sase, worker runs in bob-cli.
    h.vault.add("sase.md", tagged("Sase task", block_id="s1"), project="sase")
    mismatch = h.claim("sase.md#^s1")
    assert mismatch.status == "refused" and mismatch.reason == "project_mismatch"

    # Missing project_key on running worker.
    h.vault.add("bob.md", tagged("Bob task", block_id="b1"), project="bob-cli")
    no_proj = h.claim("bob.md#^b1", env={**h.env, "SASE_AGENT_PROJECT_FILE": ""})
    assert no_proj.status == "refused" and no_proj.reason == "project_mismatch"

    # Display-label collision check: project_key is authoritative, not display name.
    h.directory.projects_list.append(
        SaseProject(key="gh_other__bob-cli", name="bob-cli", aliases=())
    )
    h.vault.chains["bob.md"][0]["sase_project"] = "gh_other__bob-cli"
    label_collision = h.claim("bob.md#^b1")
    assert (
        label_collision.status == "refused"
        and label_collision.reason == "project_mismatch"
    )
    h.assert_zero_mutations()


def test_privacy_and_exposure_gates_apply_with_intake_off(h: ClaimHarness) -> None:
    sentinel = "PRIVATE_VAULT_SENTINEL_LEAK_CHECK"
    h.vault.add(
        "health.md",
        tagged(sentinel, block_id="h1", reqs=[{"text": sentinel}]),
        project="bob-cli",
    )
    h.block["private_sources"] = ["health"]

    # Unknown store refuses even when allow_public is on.
    h.block["allow_public"] = True
    h.directory.stores["bob-cli"] = UNKNOWN
    res_unknown = h.claim("health.md#^h1")
    assert res_unknown.status == "refused" and res_unknown.reason == "store_unknown"
    assert sentinel not in json.dumps(res_unknown.to_json())

    # Private source targeting public store refuses even with allow_public.
    h.directory.stores["bob-cli"] = PUBLIC
    res_priv = h.claim("health.md#^h1")
    assert res_priv.status == "refused" and res_priv.reason == "private_source"
    assert sentinel not in json.dumps(res_priv.to_json())

    # Public store without private_source still refuses without allow_public.
    h.vault.add("bob.md", tagged(sentinel, block_id="b1"), project="bob-cli")
    h.block["allow_public"] = False
    res_pub = h.claim("bob.md#^b1")
    assert res_pub.status == "refused" and res_pub.reason == "public_store"
    assert sentinel not in json.dumps(res_pub.to_json())
    h.assert_zero_mutations()

    # allow_public authorizes the claim even though intake is off.
    h.block["allow_public"] = True
    ok = h.claim("bob.md#^b1")
    assert ok.status == "attached" and ok.bead_id == "bob-cli-1"
    assert sentinel not in json.dumps(ok.to_json())


@pytest.mark.parametrize("state", ["private", "public", "unknown"])
@pytest.mark.parametrize("recipe", ["direct", *RECIPES, "bare plan", "bare research"])
def test_an_email_task_is_claimed_only_in_a_private_project(
    h: ClaimHarness, recipe: str, state: Any
) -> None:
    """With ``allow_public`` on, by a ``sase`` block and by the claim's own mode."""
    h.block["allow_public"] = True
    routed, other = ("sase", "bob-cli") if recipe == "override" else ("bob-cli", "sase")
    h.directory.stores[routed] = StoreVisibility("o/r", state, "gh", "why")
    h.directory.stores[other] = PUBLIC if state == "private" else PRIVATE
    if recipe == "override":
        h.env["SASE_AGENT_PROJECT_FILE"] = f"/tmp/{SASE}.gp"
    if recipe.endswith("research"):
        h.setup_swarm(members=("cdx", "final"))
    block = present_block(RECIPES[recipe]) if recipe in RECIPES else None
    h.vault.add("bob.md", gmail_task("line", sase_block=block))
    res = h.claim(
        "bob.md#^k7m2",
        mode=recipe.removeprefix("bare ") if " " in recipe else "auto",
        source="macro",
        analyzer=recipe_analyzer(),
    )
    assert leaked("line", json.dumps(res.to_json())) == []
    if state == "private":
        assert res.status == "attached"
        want = recipe.removeprefix("bare ")
        assert res.mode == (want if want in ("plan", "research") else "direct")
        return
    reason = "store_unknown" if state == "unknown" else "gmail_private_required"
    assert (res.status, res.reason) == ("refused", reason)
    h.assert_zero_mutations()


# --------------------------------------------------------------------------- #
# Dry-run behavior
# --------------------------------------------------------------------------- #


def test_dry_run_inspects_without_creating_lock_or_mutating(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Unanchored task"))
    loc = h.vault.locator("bob.md", h.vault.task("bob.md"))
    preview = h.claim(loc, dry_run=True)
    assert preview.status == "dry_run"
    assert preview.reason == "would_attach"
    assert preview.mode == "direct"
    assert preview.project == "bob-cli"
    assert preview.visibility == "private"
    assert not ledger_path(h.env).exists()
    assert not (h.sase_home / "bob_sase" / "dispatch.lock").exists()
    h.assert_zero_mutations()


def test_a_claim_starts_a_waiting_task_and_says_so(h: ClaimHarness) -> None:
    h.vault.wait_labels = ("starts after",)
    waits = [
        waits_on("waiting", "agent_active", title="SECRET errand"),
        waits_on("finished", "landed"),
        waits_on("refused", "loop"),
    ]
    h.vault.add("bob.md", tagged("Task 1", block_id="t1", waits_for=waits))

    def printed(result: ClaimResult) -> str:
        out = io.StringIO()
        _print_claim(result, code=0, out=out, err=out)
        return out.getvalue()

    line = "  waits  the task still waits for 2 other tasks; a claim starts it anyway\n"
    preview = h.claim("bob.md#^t1", dry_run=True)
    assert (preview.reason, preview.waits) == ("would_attach", 2)
    assert line in printed(preview)

    attached = h.claim("bob.md#^t1")
    assert (attached.status, attached.waits) == ("attached", 2)
    assert attached.to_json()["waits"] == 2
    assert line in printed(attached)
    assert "SECRET" not in json.dumps(attached.to_json()) + printed(attached)

    # The agent is at work now, so a replay has nothing to say about a wait.
    for replay in (h.claim("bob.md#^t1"), h.claim("bob.md#^t1", dry_run=True)):
        assert (replay.reason, replay.waits) == ("already_attached", 0)
        assert "waits" not in printed(replay)


def test_a_wrong_wait_label_refuses_a_claim_in_plain_words(h: ClaimHarness) -> None:
    def broken(locator: str) -> Any:
        raise BobCommandError(
            "“SECRET label” is no label",
            argv=("agents", "requests", "--task", locator),
            returncode=2,
            stderr="",
            payload={"ok": False, "error": {"code": "agent_wait_labels_invalid"}},
        )

    h.vault.request_for_task = broken  # type: ignore[method-assign]
    refused = h.claim("bob.md#^t1")
    assert (refused.status, refused.reason) == ("refused", "agent_wait_labels_invalid")
    assert "`sase bob doctor` names the entry" in json.dumps(refused.to_json())
    assert "SECRET" not in json.dumps(refused.to_json())
    h.assert_zero_mutations()


def test_dry_run_reports_trip_conflicts_and_replay(h: ClaimHarness) -> None:
    h.vault.add(
        "bob.md",
        tagged("Task 1", block_id="t1"),
        tagged("Task 2", block_id="t2", links=["agents/2026/manual-1"]),
    )
    assert h.claim("bob.md#^t2", dry_run=True).reason == "foreign_agent_link"

    with open_ledger(h.env, clock=h.clock) as ledger:
        ledger.trip("paused")
    tripped = h.claim("bob.md#^t1", dry_run=True)
    assert tripped.status == "refused" and tripped.reason == "dispatch_tripped"

    with open_ledger(h.env, clock=h.clock) as ledger:
        ledger.clear_trip()

    # Attach t1, then dry_run replay.
    attached = h.claim("bob.md#^t1")
    assert attached.status == "attached"
    writes_before = list(h.vault.writes())
    replay_preview = h.claim("bob.md#^t1", dry_run=True)
    assert replay_preview.status == "dry_run"
    assert replay_preview.reason == "already_attached"
    assert replay_preview.bead_id == attached.bead_id
    assert h.vault.writes() == writes_before


# --------------------------------------------------------------------------- #
# Atomic attach, modes, replay, crash recovery, and superseding
# --------------------------------------------------------------------------- #


def test_direct_attach_full_lifecycle_and_idempotent_replay(
    h: ClaimHarness,
) -> None:
    h.vault.add(
        "bob.md",
        tagged(
            "Fix [[Private Note]]",
            reqs=[{"n": 1, "state": "pending", "text": "step 1 ![[img/a.png]]"}],
            notes=[{"text": "SECRET_NOTE_TEXT"}],
        ),
    )
    raw_loc = h.vault.locator("bob.md", h.vault.task("bob.md"))
    res = h.claim(raw_loc, source="cli")
    assert res.status == "attached"
    assert res.bead_id == "bob-cli-1"
    assert res.note_stem == "bob-cli-1"
    assert res.mode == "direct"
    assert res.worker_agent == "worker-1"
    assert res.delivery_instructions is not None
    assert "sase bead return bob-cli-1" in res.delivery_instructions
    assert "If escalating to `/sase_plan`" in res.delivery_instructions
    assert "sase bead return bob-cli-1 -o … -s … -v … -e …" in res.delivery_instructions
    assert "approved coder inherits" in res.delivery_instructions
    assert "SECRET_NOTE_TEXT" not in json.dumps(res.to_json())

    # Ledger state: LAUNCHED, not counted for the day, note_state=running.
    with open_ledger(h.env, clock=h.clock) as ledger:
        req = ledger.request_for_bead("bob-cli-1")
        assert req is not None
        assert req.state is S.LAUNCHED
        assert req.claim_source == "cli"
        assert req.worker_agent == "worker-1"
        assert req.worker_run == "20261218120000"
        assert req.note_state == "running"
        assert req.enforced is True
        assert ledger.budget_used(new_york_day(NOON)) == 0

    # Bead state: sanitized (links stripped, cleaned notes preserved), in_progress.
    bead = h.beads.get("bob-cli-1")
    assert bead.status == "in_progress"
    assert bead.assignee == "worker-1"
    assert "Notes:\n- SECRET_NOTE_TEXT" in bead.fields["bob_task"]
    assert "Private Note" not in bead.fields["bob_task"]
    assert "img/a.png" not in bead.fields["bob_task"]
    assert "step 1" in bead.fields["bob_task"]

    # Vault state: anchored, linked, tag consumed, running chip with host/model/stamps.
    assert h.vault.note("bob-cli-1") == ("running", "")
    facts = h.vault.facts("bob-cli-1")
    assert facts["host"] == "athena"
    assert facts["model"] == "claude/opus"
    assert facts["launched_at"] and facts["observed_at"]
    # The ledger knows what the note has, so the next tick has nothing to add.
    assert req.note_observed_at == when(facts["observed_at"])
    assert req.note_facts == merged_facts(None, facts)
    assert h.read_meta()["bead_id"] == "bob-cli-1"

    # Idempotent replay on anchored locator: zero vault writes, single generation.
    writes_before = list(h.vault.writes())
    creates_before = h.beads.creates()
    anchored_loc = h.vault.locator("bob.md", h.vault.task("bob.md"))
    replay = h.claim(anchored_loc, source="skill")
    assert replay.status == "already_attached"
    assert replay.bead_id == "bob-cli-1"
    assert h.vault.writes() == writes_before
    assert h.beads.creates() == creates_before


def test_plan_mode_attach_uses_large_size_and_plan_instructions(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Plan big feature", block_id="p1"))
    res = h.claim("bob.md#^p1", mode="plan")
    assert res.status == "attached"
    assert res.mode == "plan"
    assert res.delivery_instructions is not None
    assert "/sase_plan" in res.delivery_instructions
    assert h.beads.get("bob-cli-1").size == "large"
    assert h.vault.claims["bob-cli-1"]["size"] == "large"
    assert h.vault.claims["bob-cli-1"]["mode"] == "plan"


ONE_TODO = "This task still has 1 TODO. Treat it as an open question"
TWO_TODOS = "This task still has 2 TODOs. Treat each as an open question"


@pytest.mark.parametrize(("count", "rule"), [(1, ONE_TODO), (2, TWO_TODOS)])
@pytest.mark.parametrize(
    ("mode", "enforced"), [("direct", True), ("direct", False), ("plan", True)]
)
@pytest.mark.parametrize("question", [None, UNANSWERED])
def test_a_claim_counts_the_todos_before_its_return_contract(
    tmp_path: Path,
    question: Any,
    mode: str,
    enforced: bool,
    count: int,
    rule: str,
) -> None:
    def instructions(todo_count: int) -> str:
        h = ClaimHarness(tmp_path / str(todo_count), Clock())
        h.block["enforcement"] = {"enabled": enforced}
        h.vault.add(
            "bob.md",
            tagged(
                "Pick a host", block_id="t1", question=question, todo_count=todo_count
            ),
        )
        first, replay = (h.claim("bob.md#^t1", mode=mode) for _ in range(2))
        assert (first.status, replay.status) == ("attached", "already_attached")
        text = first.delivery_instructions
        assert text is not None and replay.delivery_instructions == text
        return text

    plain = instructions(0)
    assert "TODO" not in plain
    where = "in a detail (`-n`) of your answer" if question else "in your return"
    line = f"{rule}, and say how you resolved it {where}."
    # One paragraph of its own, and not another byte moves.
    before, found, after = instructions(count).partition(f"\n{line}\n\n")
    assert found and before.endswith("\n")
    assert before + after == plain
    if question:
        assert "sase bob answer bob-cli-1" in after
    else:
        assert ("sase bead return bob-cli-1" if enforced else "bob-return") in after


POINTER = (
    "Follow the Instructions section of bob-cli-1 too: run "
    '`sase bead read bob-cli-1 -r "<why>"`.'
)


@pytest.mark.parametrize("mode", ["direct", "plan"])
def test_a_claim_points_its_owner_at_the_beads_instructions(
    tmp_path: Path, mode: str
) -> None:
    def claimed(name: str, value: dict[str, Any] | None) -> tuple[ClaimHarness, str]:
        h = ClaimHarness(tmp_path / name, Clock())
        h.vault.add("bob.md", tagged("Pick a host", block_id="t1"))
        h.vault.instruct("bob.md", "dev", value)
        res = h.claim("bob.md#^t1", mode=mode)
        assert res.status == "attached" and res.delivery_instructions is not None
        assert "SECRET" not in json.dumps(res.to_json())
        return h, res.delivery_instructions

    _, plain = claimed("plain", None)
    assert "Instructions section" not in plain
    h, text = claimed("told", told("SECRET rule"))
    # One sentence, right below the line that names the bead.
    first, rest = plain.split("\n", 1)
    assert text == f"{first}\n{POINTER}\n{rest}"
    assert "SECRET rule" in h.beads.get("bob-cli-1").fields["agent_instructions"]

    # The bead keeps its copy, so a replay still points at it after the note changes.
    h.vault.instruct("bob.md", "dev", None)
    replay = h.claim("bob.md#^t1", mode=mode)
    assert replay.status == "already_attached"
    assert replay.delivery_instructions == text


def test_a_replayed_claim_never_points_at_a_section_the_bead_lacks(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Pick a host", block_id="t1"))
    first = h.claim("bob.md#^t1").delivery_instructions
    h.vault.instruct("bob.md", "dev", told("Added after the claim."))
    replay = h.claim("bob.md#^t1")
    assert replay.status == "already_attached"
    assert replay.delivery_instructions == first
    assert "Instructions section" not in (first or "")


def test_an_attached_claim_survives_a_bead_store_it_cannot_read(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.vault.add("bob.md", tagged("Pick a host", block_id="t1"))
    h.vault.instruct("bob.md", "dev", told("Check the tests."))
    assert h.claim("bob.md#^t1").status == "attached"

    def fail(*_args: Any) -> None:
        raise SaseApiError("bead", RuntimeError("store is busy"))

    monkeypatch.setattr(h.beads, "bead", fail)
    replay = h.claim("bob.md#^t1")
    assert replay.status == "already_attached"
    assert POINTER in (replay.delivery_instructions or "")


@pytest.mark.parametrize(("stems", "count"), [("a", "1 note"), ("ab", "2 notes")])
def test_a_claim_counts_the_notes_bob_cannot_read(
    h: ClaimHarness, stems: str, count: str
) -> None:
    h.vault.add("bob.md", tagged("Pick a host", block_id="t1"))
    for stem in stems:
        h.vault.instruct("bob.md", f"hidden-{stem}", untellable())
    res = h.claim("bob.md#^t1")
    assert res.status == "attached"
    text = res.delivery_instructions or ""
    assert (
        f"\nbob cannot read the instructions on {count} above this task, so bob-cli-1 "
        "may lack them. `sase bob mirror <locator>` says why. Mention it in your "
        "return.\n"
    ) in text
    # The claim names no note, and points at no section the bead lacks.
    assert "hidden-" not in json.dumps(res.to_json())
    assert "Instructions section" not in text


def test_a_claim_points_only_a_swarms_delivering_members_at_the_instructions(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1"))
    h.vault.instruct("bob.md", "dev", told("Cite every source."))
    for member, delivers in (("cdx", False), ("final", True), ("linker", True)):
        h.setup_swarm(clan="research.s1", agent=f"research.s1.{member}")
        text = h.claim("bob.md#^r1", source="macro").delivery_instructions or ""
        assert (POINTER in text) is delivers


def test_a_claim_tells_only_the_owner_about_the_todos(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1", todo_count=2))
    texts = {}
    for member in ("cdx", "final", "linker"):
        h.setup_swarm(clan="research.s1", agent=f"research.s1.{member}")
        texts[member] = h.claim("bob.md#^r1", source="macro").delivery_instructions
    assert texts["cdx"] is None
    for member in ("final", "linker"):
        assert (texts[member] or "").count(TWO_TODOS) == 1


@pytest.mark.parametrize("mode", ["direct", "plan"])
def test_a_claimed_email_task_starts_with_the_email_rules(
    h: ClaimHarness, mode: str
) -> None:
    h.vault.add("bob.md", gmail_task("line", todo_count=2))
    first, replay = (h.claim("bob.md#^k7m2", mode=mode) for _ in range(2))
    assert (first.status, replay.status) == ("attached", "already_attached")
    text = first.delivery_instructions
    assert text is not None and replay.delivery_instructions == text
    rules = "\n".join(email_instructions("bob-cli-1"))
    attached = f"Attached bead: bob-cli-1 (mode: {mode})."
    assert text.startswith(f"{attached}\n\n{rules}\n")
    assert "\nsase bob mail bob-cli-1\n" in text
    assert TWO_TODOS in text.partition(rules)[2]

    bead = h.beads.get("bob-cli-1")
    assert bead.title == "Email task · k7m2"
    assert bead.description.count("sase bob mail <this-bead-id>") == 1
    stored = repr((bead.title, bead.description, bead.fields, first, replay))
    assert leaked("line", stored) == []


def test_a_claimed_email_swarm_gives_its_owners_the_email_rules(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", gmail_task("child"))
    rules = "\n".join(email_instructions("bob-cli-1"))
    texts = {}
    for member in ("cdx", "final", "linker"):
        h.setup_swarm(clan="research.s1", agent=f"research.s1.{member}")
        texts[member] = h.claim("bob.md#^plumber", source="macro").delivery_instructions
    assert texts["cdx"] is None
    for member in ("final", "linker"):
        assert (texts[member] or "").count(rules) == 1


def test_a_claimed_bead_never_takes_the_default_model(h: ClaimHarness) -> None:
    """The claiming agent already runs on a model of its own."""
    h.block["dispatch"] = {"default_model": "@xlarge"}
    h.vault.add("bob.md", tagged("Water the plants", block_id="m1"))
    assert h.claim("bob.md#^m1").status == "attached"
    assert h.beads.get("bob-cli-1").model == ""


def test_research_swarm_cdx_claims_then_final_and_linker_attach_turn(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1"))
    cdx_art = h.setup_swarm(clan="research.s1", agent="research.s1.cdx")
    cdx_res = h.claim("bob.md#^r1", source="macro")
    assert cdx_res.status == "attached"
    assert cdx_res.mode == "research"
    assert cdx_res.lead_agent == "research.s1.final"
    assert cdx_res.worker_agent == "research.s1.final"
    assert cdx_res.delivery_instructions is None
    # .cdx does NOT stamp agent_meta.json["bead_id"].
    assert "bead_id" not in json.loads((cdx_art / "agent_meta.json").read_text())
    assert h.beads.get("bob-cli-1").assignee == "research.s1.final"
    assert h.beads.get("bob-cli-1").fields["research_linker"] == "true"

    # .final replays: idempotent on vault, stamps bead_id, gets lead instructions.
    writes_before = list(h.vault.writes())
    final_art = h.setup_swarm(clan="research.s1", agent="research.s1.final")
    final_res = h.claim("bob.md#^r1", source="skill")
    assert final_res.status == "already_attached"
    assert final_res.bead_id == "bob-cli-1"
    assert h.vault.writes() == writes_before
    assert json.loads((final_art / "agent_meta.json").read_text())["bead_id"] == (
        "bob-cli-1"
    )
    assert final_res.delivery_instructions is not None
    assert "__final.md" in final_res.delivery_instructions

    # .linker replays: stamps bead_id, gets linker canonical instructions.
    linker_art = h.setup_swarm(clan="research.s1", agent="research.s1.linker")
    linker_res = h.claim("bob.md#^r1", source="macro")
    assert linker_res.status == "already_attached"
    assert json.loads((linker_art / "agent_meta.json").read_text())["bead_id"] == (
        "bob-cli-1"
    )
    assert linker_res.delivery_instructions is not None
    assert "sase artifact create" in linker_res.delivery_instructions


@pytest.mark.parametrize("mode", ["direct", "plan"])
def test_a_claimed_question_is_told_to_answer_on_every_replay(
    h: ClaimHarness, mode: str
) -> None:
    task = tagged("How do I pair it?", block_id="q1", question=UNANSWERED)
    if mode == "plan":
        h.block["modes"] = {"plan": True}
        task.sase_block = present_block("#plan\n")
    h.vault.add("bob.md", task)
    first = h.claim("bob.md#^q1")
    replay = h.claim("bob.md#^q1")
    assert (first.status, replay.status) == ("attached", "already_attached")
    assert first.mode == mode
    assert h.beads.get("bob-cli-1").fields["question"] == "true"
    text = first.delivery_instructions
    assert text is not None and replay.delivery_instructions == text
    assert "\nsase bob answer bob-cli-1 '<the answer, in one line>' " in text
    assert "`<foo>`" in text and "`<model>`" in text
    assert "single quotes" in text and "command substitution" in text
    assert "`'\\''`" in text
    if mode == "plan":
        assert "The agent that finishes the approved plan runs it" in text
    else:
        assert "Make the plan's final step run `sase bob answer bob-cli-1 …`" in text
    assert "sase bead return bob-cli-1 -o …" not in text
    assert "sase bead return bob-cli-1 -o done" not in text


def test_a_claimed_question_swarm_names_who_answers(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Which cache?", block_id="r1", question=UNANSWERED))
    texts = {}
    for member in ("cdx", "final", "linker"):
        h.setup_swarm(clan="research.s1", agent=f"research.s1.{member}")
        texts[member] = h.claim("bob.md#^r1", source="macro").delivery_instructions
    assert texts["cdx"] is None
    lead, linker = texts["final"] or "", texts["linker"] or ""
    assert "run `sase bob answer bob-cli-1`, and keep bob-cli-1 open" in lead
    assert "run `sase bob answer bob-cli-1` citing both" in linker
    for text in (lead, linker):
        assert "You run it, after registering the report." in text
        assert "record `sase bead return" not in text


def test_a_claimed_planning_swarm_question_goes_to_its_planner(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Which cache?", block_id="r1", question=UNANSWERED))
    h.setup_swarm(agent="research.s1.plan", members=PLANNING)
    text = h.claim("bob.md#^r1", source="macro").delivery_instructions or ""
    assert "The planner (.plan) runs it when the report settles the question." in text
    assert "No plan: when the report settles the question, run `sase bob" in text
    assert "record a done return" not in text


PLANNING = ("cdx", "final", "linker", "plan")


def _meta_bead(artifacts: Path) -> object:
    return json.loads((artifacts / "agent_meta.json").read_text()).get("bead_id")


def _assert_planner_contract(text: str | None, bead_id: str) -> None:
    assert text is not None
    flat = " ".join(text.split())
    assert f"Attached bead: {bead_id} (mode: research)." in flat
    assert 'Keep this bead open (`bead_action: "keep"`' in flat
    assert "propose the implementation plan through `/sase_plan`" in flat
    assert "No plan: when the report recommends not building" in flat
    assert f"sase bead return {bead_id}" in flat


@pytest.mark.parametrize("first", ["cdx", "final"])
def test_a_planning_swarm_is_claimed_once_for_its_unindexed_planner(
    h: ClaimHarness, first: str
) -> None:
    """The first member names the planner before the agent index sees it."""
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1"))
    members = PLANNING if first == "cdx" else ("final", "plan")
    owner = "research.s1.plan"
    early_art = h.setup_swarm(agent=f"research.s1.{first}", members=members)
    assert owner not in h.agents.by_name
    early = h.claim("bob.md#^r1", source="macro")
    assert early.status == "attached" and early.mode == "research"
    assert early.worker_agent == early.lead_agent == owner
    assert early.delivery_instructions is None
    assert _meta_bead(early_art) is None
    bead = h.beads.get("bob-cli-1")
    assert bead.assignee == owner
    assert "The planner (.plan) owns this bead" in bead.description
    request = _current(h, "bob.md#^r1")
    assert request.lead_agent == request.worker_agent == owner

    writes = list(h.vault.writes())
    for member in members:
        art = h.setup_swarm(agent=f"research.s1.{member}", members=members)
        replay = h.claim("bob.md#^r1", source="macro")
        assert replay.status == "already_attached"
        assert replay.lead_agent == owner
        if member == "plan":
            assert _meta_bead(art) == "bob-cli-1"
            _assert_planner_contract(replay.delivery_instructions, "bob-cli-1")
        else:
            assert _meta_bead(art) is None
            assert replay.delivery_instructions is None
    assert h.vault.writes() == writes
    assert h.beads.creates() == 1
    assert h.beads.get("bob-cli-1").assignee == owner


def test_a_launch_without_a_planner_never_looks_one_up(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1"))
    h.setup_swarm(agent="research.s1.cdx", members=("cdx", "final"))
    res = h.claim("bob.md#^r1", source="macro")
    assert res.lead_agent == "research.s1.final"
    assert h.agents.finds == ["research.s1.cdx"]
    assert h.beads.get("bob-cli-1").assignee == "research.s1.final"


@pytest.mark.parametrize(
    ("generation", "owner"), [("G1", "research.s1.plan"), ("G0", "research.s1.final")]
)
def test_an_older_sase_claims_for_a_planner_of_the_same_generation_only(
    h: ClaimHarness, generation: str, owner: str
) -> None:
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1"))
    h.setup_swarm(agent="research.s1.plan", generation=generation)
    h.setup_swarm(agent="research.s1.cdx", generation="G1")
    res = h.claim("bob.md#^r1", source="macro")
    assert res.status == "attached" and res.lead_agent == owner
    assert h.beads.get("bob-cli-1").assignee == owner


def test_an_unavailable_planner_lookup_refuses_the_claim(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1"))
    h.setup_swarm(agent="research.s1.final", generation="G1")
    h.agents.seed("research.s1.plan", unavailable=True)
    for source in ("macro", "skill"):
        res = h.claim("bob.md#^r1", source=source)
        assert res.status == "refused" and res.reason == "agent_lookup_unavailable"
    h.assert_zero_mutations()


def test_an_active_lead_claim_is_replayed_never_moved_to_a_later_planner(
    h: ClaimHarness,
) -> None:
    """The planner was not indexed yet when an older sase claimed for the lead."""
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1"))
    h.setup_swarm(agent="research.s1.cdx", generation="G1")
    first = h.claim("bob.md#^r1", source="macro")
    assert first.lead_agent == "research.s1.final"

    plan_art = h.setup_swarm(agent="research.s1.plan", generation="G1")
    planner = h.claim("bob.md#^r1", source="macro")
    assert planner.status == "already_attached"
    assert planner.lead_agent == "research.s1.final"
    assert planner.delivery_instructions is None
    assert _meta_bead(plan_art) is None

    final_art = h.setup_swarm(agent="research.s1.final", generation="G1")
    lead = h.claim("bob.md#^r1", source="macro")
    assert lead.status == "already_attached"
    assert "__final.md" in (lead.delivery_instructions or "")
    assert _meta_bead(final_art) == "bob-cli-1"
    assert h.beads.get("bob-cli-1").assignee == "research.s1.final"


@pytest.mark.parametrize("claimed_for_planner", [False, True])
def test_a_second_task_never_attaches_to_the_same_swarm_under_its_other_name(
    h: ClaimHarness, claimed_for_planner: bool
) -> None:
    h.vault.add(
        "bob.md", tagged("First", block_id="r1"), tagged("Second", block_id="r2")
    )
    with_planner, without = ("cdx", "final", "plan"), ("cdx", "final")
    first, second = (
        (with_planner, without) if claimed_for_planner else (without, with_planner)
    )
    h.setup_swarm(agent="research.s1.cdx", members=first)
    assert h.claim("bob.md#^r1", source="macro").status == "attached"
    h.setup_swarm(agent="research.s1.cdx", members=second)
    res = h.claim("bob.md#^r2", source="macro")
    assert res.status == "conflict" and res.reason == "worker_already_attached"
    assert h.beads.creates() == 1


@pytest.mark.parametrize(
    ("block", "reason"),
    [
        ({"modes": {"plan": False, "research": True}}, "mode_disabled"),
        ({"modes": {"plan": True, "research": False}}, "mode_disabled"),
        ({"enforcement": {"enabled": False}}, "enforcement_required"),
    ],
)
def test_a_planning_swarm_claim_needs_both_modes(
    h: ClaimHarness, block: dict[str, Any], reason: str
) -> None:
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1"))
    h.block.update(block)
    h.setup_swarm(agent="research.s1.cdx", members=PLANNING)
    res = h.claim("bob.md#^r1", source="macro")
    assert res.status == "refused" and res.reason == reason
    h.assert_zero_mutations()


@pytest.mark.parametrize("missing", ["delegated_close", "research_lookup"])
def test_a_planning_swarm_claim_needs_the_installed_support(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    from bob_sase.enforcement import (
        EnforcementSupport,
        ModeCapabilities,
        PlanSupport,
        ResearchSupport,
    )

    monkeypatch.setattr(
        "bob_sase.enforcement.detect_mode_capabilities",
        lambda **_kwargs: ModeCapabilities(
            enforcement=EnforcementSupport(bead_return=True, host_completion=True),
            plan=PlanSupport(delegated_parent_close=missing != "delegated_close"),
            research=ResearchSupport(
                lookup_clan=missing != "research_lookup", lookup_report=True
            ),
            research_swarm_macro=True,
        ),
    )
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1"))
    h.setup_swarm(agent="research.s1.cdx", members=PLANNING)
    res = h.claim("bob.md#^r1", source="macro")
    assert res.status == "refused" and res.reason == f"{missing}_unavailable"
    h.assert_zero_mutations()


@pytest.mark.parametrize("blocked", ["plans", "primary"])
@pytest.mark.parametrize("planner", [False, True])
def test_a_planning_swarm_claim_checks_the_stores_its_plan_writes(
    h: ClaimHarness, blocked: str, planner: bool
) -> None:
    def visibility(
        _project: Any, _mode: str = "direct", *, stores: Any = None
    ) -> StoreVisibility:
        # Research alone writes neither store, so only a planner exposes them.
        return PUBLIC if stores is not None and blocked in stores else PRIVATE

    h.directory.visibility = visibility  # type: ignore[method-assign,assignment]
    h.directory.beads_store = lambda _project: PRIVATE  # type: ignore[method-assign]
    h.vault.add("bob.md", tagged("Compare editors", block_id="r1"))
    h.setup_swarm(
        agent="research.s1.cdx", members=PLANNING if planner else ("cdx", "final")
    )
    res = h.claim("bob.md#^r1", source="macro")
    if planner:
        assert res.status == "refused" and res.reason == "public_store"
        h.assert_zero_mutations()
    else:
        assert res.status == "attached"


@pytest.mark.parametrize("block_plans", [False, True])
def test_a_block_that_disagrees_with_its_swarm_about_a_planner_is_refused(
    h: ClaimHarness, block_plans: bool
) -> None:
    text = f"#research_swarm(plan={str(block_plans).lower()}) Compare\n"
    h.vault.add(
        "bob.md", tagged("Swarm", block_id="sw1", sase_block=present_block(text))
    )
    members = ("cdx", "final") if block_plans else PLANNING
    h.setup_swarm(agent="research.s1.cdx", members=members)
    analyzer = _swarm_analyzer(text, plan=block_plans)
    res = h.claim("bob.md#^sw1", source="macro", analyzer=analyzer)
    assert res.status == "refused" and res.reason == "swarm_recipe_conflict"
    h.assert_zero_mutations()

    agreeing = PLANNING if block_plans else ("cdx", "final")
    h.setup_swarm(agent="research.s1.cdx", members=agreeing)
    res = h.claim("bob.md#^sw1", source="macro", analyzer=analyzer)
    assert res.status == "attached"
    assert _current(h, "bob.md#^sw1").planner_owned is block_plans


def test_not_writer_from_anchor_mutates_nothing(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Unanchored task"))
    loc = h.vault.locator("bob.md", h.vault.task("bob.md"))
    h.vault.writer_ok = False
    res = h.claim(loc)
    assert res.status == "skipped" and res.reason == "not_writer"
    assert [c for c in h.vault.writes() if c[0] != "anchor"] == []
    assert h.vault.task("bob.md").block_id is None
    assert h.beads.creates() == 0
    assert not ledger_path(h.env).exists()
    assert "bead_id" not in h.read_meta()


def test_wrong_machine_skips_without_mutation(h: ClaimHarness) -> None:
    h.vault = FakeVault(host="athena", machines=("athena", "apollo"), project="bob-cli")
    h.vault.add("bob.md", tagged("Theirs", machine="apollo", block_id="t1"))
    res = h.claim("bob.md#^t1")
    assert res.status == "skipped" and res.reason == "wrong_machine"
    assert res.message == "this host does not own the task"
    h.assert_zero_mutations()
    assert "bead_id" not in h.read_meta()


def test_anchor_changed_and_intent_or_link_verification(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Task"))
    loc = h.vault.locator("bob.md", h.vault.task("bob.md"))

    # Case 1: anchor_res.changed without digest/intent_digest re-reads task.
    orig_anchor = h.vault.anchor

    def anchor_without_digest(**kwargs: Any) -> AnchorResult:
        res = orig_anchor(**kwargs)
        return AnchorResult(
            schema_version=1,
            changed=True,
            locator=res.locator,
            block_id=res.block_id,
            block_id_minted=True,
            path=res.path,
            digest=None,
            intent_digest=None,
            note_revision=res.note_revision,
        )

    h.vault.anchor = anchor_without_digest  # type: ignore[method-assign]
    ok = h.claim(loc)
    assert ok.status == "attached" and ok.bead_id == "bob-cli-1"


def test_anchor_changed_refuses_intent_drift_or_foreign_link(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Task A", block_id="t1"))

    # Case 1: anchor reports a different intent_digest -> digest_mismatch.
    h.vault.anchor = lambda **_kw: AnchorResult(  # type: ignore[method-assign]
        schema_version=1,
        changed=True,
        locator="bob.md#^t1",
        block_id="t1",
        block_id_minted=False,
        path="bob.md",
        digest="deadbeef",
        intent_digest="different",
        note_revision="rev",
    )
    drift = h.claim("bob.md#^t1")
    assert drift.status == "conflict" and drift.reason == "digest_mismatch"
    assert h.beads.creates() == 0

    # Case 2: anchor lacks digest -> re-read discovers foreign link.
    h.vault.add("bob.md", tagged("Task B", block_id="t2"))
    orig_req = h.vault.request_for_task

    def anchor_no_digest(**_kw: Any) -> AnchorResult:
        h.vault.task("bob.md", 1).links.append("agents/2026/other-9")
        return AnchorResult(
            schema_version=1,
            changed=True,
            locator="bob.md#^t2",
            block_id="t2",
            block_id_minted=False,
            path="bob.md",
            digest=None,
            intent_digest=None,
            note_revision="rev",
        )

    h.vault.anchor = anchor_no_digest  # type: ignore[method-assign]
    h.vault.request_for_task = orig_req  # type: ignore[method-assign]
    foreign = h.claim("bob.md#^t2")
    assert foreign.status == "conflict" and foreign.reason == "foreign_agent_link"
    assert h.beads.creates() == 0


def test_claim_digest_mismatch_fails_closed_without_retry(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    h.vault.fail_next["claim"] = "digest_mismatch"
    res = h.claim("bob.md#^t1")
    assert res.status == "conflict" and res.reason == "digest_mismatch"
    claim_calls = [c for c in h.vault.calls if c[0] == "claim"]
    assert len(claim_calls) == 1
    assert "bead_id" not in h.read_meta()


def test_conflicts_active_generation_foreign_link_and_second_task(
    h: ClaimHarness,
) -> None:
    h.vault.add(
        "bob.md",
        tagged("Task 1", block_id="t1"),
        tagged("Task 2", block_id="t2"),
        tagged("Task 3", block_id="t3", links=["agents/2026/sase-x7"]),
    )
    assert h.claim("bob.md#^t3").reason == "foreign_agent_link"

    # Worker 1 claims t1.
    assert h.claim("bob.md#^t1").status == "attached"

    # Worker 1 cannot also claim t2 in the same run.
    second = h.claim("bob.md#^t2")
    assert second.status == "conflict" and second.reason == "worker_already_attached"

    # Explicit different mode on replay -> mode_conflict.
    mode_err = h.claim("bob.md#^t1", mode="plan")
    assert mode_err.status == "conflict" and mode_err.reason == "mode_conflict"

    # Another worker cannot claim t1 while worker-1's generation is active.
    art2 = h.root / "artifacts" / "worker2-run"
    art2.mkdir(parents=True)
    (art2 / "agent_meta.json").write_text('{"name": "worker-2"}')
    h.agents.seed("worker-2", artifacts_dir=art2, is_live=True)
    active_err = h.claim(
        "bob.md#^t1",
        env={
            **h.env,
            "SASE_AGENT_NAME": "worker-2",
            "SASE_ARTIFACTS_DIR": str(art2),
        },
    )
    assert active_err.status == "conflict" and active_err.reason == "active_generation"


def test_crash_recovery_after_reserved_drafted_and_claimed(
    h: ClaimHarness,
) -> None:
    # Crash after RESERVED
    h.vault.add("bob.md", tagged("T1", block_id="t1"))
    h.beads.fail_next = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^t1")
    with open_ledger(h.env, clock=h.clock) as ledger:
        assert ledger.current_request("bob.md#^t1").state is S.RESERVED  # type: ignore[union-attr]
    res1 = h.claim("bob.md#^t1")
    assert res1.status == "attached" and res1.bead_id == "bob-cli-1"

    # Crash after DRAFTED
    h.vault.add("bob.md", tagged("T2", block_id="t2"))
    art2 = h.root / "artifacts" / "w2-run"
    art2.mkdir(parents=True)
    (art2 / "agent_meta.json").write_text('{"name": "worker-2"}')
    h.agents.seed("worker-2", artifacts_dir=art2, is_live=True)
    env2 = {**h.env, "SASE_AGENT_NAME": "worker-2", "SASE_ARTIFACTS_DIR": str(art2)}
    h.vault.fail_next["claim"] = "lock_busy"
    with pytest.raises(BobCommandError):
        h.claim("bob.md#^t2", env=env2)
    with open_ledger(h.env, clock=h.clock) as ledger:
        assert ledger.current_request("bob.md#^t2").state is S.DRAFTED  # type: ignore[union-attr]
    res2 = h.claim("bob.md#^t2", env=env2)
    assert res2.status == "attached" and res2.bead_id == "bob-cli-2"

    # Crash after CLAIMED before LAUNCHED
    h.vault.add("bob.md", tagged("T3", block_id="t3"))
    art3 = h.root / "artifacts" / "w3-run"
    art3.mkdir(parents=True)
    (art3 / "agent_meta.json").write_text('{"name": "worker-3"}')
    h.agents.seed("worker-3", artifacts_dir=art3, is_live=True)
    env3 = {**h.env, "SASE_AGENT_NAME": "worker-3", "SASE_ARTIFACTS_DIR": str(art3)}
    h.vault.fail_next["update"] = "lock_busy"
    with pytest.raises(BobCommandError):
        h.claim("bob.md#^t3", env=env3)
    with open_ledger(h.env, clock=h.clock) as ledger:
        assert ledger.current_request("bob.md#^t3").state is S.CLAIMED  # type: ignore[union-attr]
    res3 = h.claim("bob.md#^t3", env=env3)
    assert res3.status == "attached" and res3.bead_id == "bob-cli-3"
    assert h.vault.note("bob-cli-3") == ("running", "")


def test_superseding_terminal_generation_sets_derives_from(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    first = h.claim("bob.md#^t1")
    assert first.bead_id == "bob-cli-1"
    with open_ledger(h.env, clock=h.clock) as ledger:
        assert first.request_id is not None
        ledger.transition(first.request_id, expect=S.LAUNCHED, to=S.REVIEW)

    # New worker run claims the same task after generation 1 reached REVIEW.
    art2 = h.root / "artifacts" / "20261218130000"
    art2.mkdir(parents=True)
    (art2 / "agent_meta.json").write_text('{"name": "worker-2"}')
    h.agents.seed("worker-2", artifacts_dir=art2, is_live=True)
    second = h.claim(
        "bob.md#^t1",
        env={
            **h.env,
            "SASE_AGENT_NAME": "worker-2",
            "SASE_ARTIFACTS_DIR": str(art2),
        },
    )
    assert second.status == "attached" and second.bead_id == "bob-cli-2"
    bead2 = h.beads.get("bob-cli-2")
    assert bead2.derives_from == "bob-cli-1"
    assert h.vault.claims["bob-cli-1"]["next"] == "bob-cli-2"
    with open_ledger(h.env, clock=h.clock) as ledger:
        req2 = ledger.request_for_bead("bob-cli-2")
        assert req2 is not None and req2.generation == 2


def test_turn_bead_conflict_and_host_errors_propagate(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))

    def failing_bind(_dir: Path, _bead: str, *, env: Any = None) -> bool:
        raise TurnBeadConflictError("bind_turn_bead", RuntimeError("conflict"))

    res = h.claim("bob.md#^t1", bind_bead=failing_bind)
    assert res.status == "conflict" and res.reason == "turn_bead_conflict"

    # Real bind_turn_bead works when SASE is available and agent_meta exists.
    art2 = h.root / "artifacts" / "20261218140000"
    art2.mkdir(parents=True)
    (art2 / "agent_meta.json").write_text('{"name": "worker-2"}')
    h.agents.seed("worker-2", artifacts_dir=art2, is_live=True)
    h.vault.add("bob.md", tagged("Task 2", block_id="t2"))
    # Test LedgerBusyError propagation when lock is held.
    with open_ledger(h.env, clock=h.clock), pytest.raises(LedgerBusyError):
        h.claim(
            "bob.md#^t2",
            env={
                **h.env,
                "SASE_AGENT_NAME": "worker-2",
                "SASE_ARTIFACTS_DIR": str(art2),
            },
        )
    # Test BobNotFoundError propagation when bob binary is missing.
    h.block["bob_bin"] = "/nonexistent/bob"
    with pytest.raises(BobNotFoundError):
        claim_for_running_agent(
            "bob.md#^t2",
            source="cli",
            env={
                **h.env,
                "SASE_AGENT_NAME": "worker-2",
                "SASE_ARTIFACTS_DIR": str(art2),
            },
            config=h.config,
            directory=h.directory,
            beads=h.beads,
            agents=h.agents,
            bind_bead=bind_turn_bead,
        )


def test_unenforced_direct_and_linkerless_research_instructions(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Direct unenforced", block_id="d1"))
    h.block["enforcement"] = {"enabled": False}
    direct_res = h.claim("bob.md#^d1")
    assert direct_res.status == "attached"
    assert direct_res.delivery_instructions is not None
    assert "bob-return" in direct_res.delivery_instructions

    h.vault.add("bob.md", tagged("Research no linker", block_id="r1"))
    h.block["enforcement"] = {"enabled": True}
    h.block["research"] = {"linker": False}
    h.setup_swarm(clan="research.s2", agent="research.s2.final", tribe=None)
    res = h.claim("bob.md#^r1", source="skill")
    assert res.status == "attached"
    assert res.delivery_instructions is not None
    assert "sase artifact create" in res.delivery_instructions
    assert "research_linker" not in h.beads.get("bob-cli-2").fields


def test_claim_and_dispatch_update_error_paths_and_live_trip(
    h: ClaimHarness,
) -> None:
    h.vault.add(
        "bob.md",
        tagged("T1", block_id="t1"),
        tagged("T2", block_id="t2"),
        tagged("T3", block_id="t3"),
    )
    with open_ledger(h.env, clock=h.clock) as ledger:
        ledger.trip("tripped")
    tripped = h.claim("bob.md#^t1")
    assert tripped.status == "refused" and tripped.reason == "dispatch_tripped"
    with open_ledger(h.env, clock=h.clock) as ledger:
        ledger.clear_trip()

    h.vault.fail_next["claim"] = "request_conflict"
    assert h.claim("bob.md#^t1").reason == "request_conflict"

    # Reset request from DRAFTED on t1 isn't needed if we test on t2 with new worker:
    art2 = h.root / "artifacts" / "w2"
    art2.mkdir(parents=True)
    (art2 / "agent_meta.json").write_text('{"name": "w2"}')
    h.agents.seed("w2", artifacts_dir=art2, is_live=True)
    env2 = {**h.env, "SASE_AGENT_NAME": "w2", "SASE_ARTIFACTS_DIR": str(art2)}
    h.vault.fail_next["claim"] = "not_writer"
    skipped_claim = h.claim("bob.md#^t2", env=env2)
    assert skipped_claim.status == "skipped" and skipped_claim.reason == "not_writer"

    art3 = h.root / "artifacts" / "w3"
    art3.mkdir(parents=True)
    (art3 / "agent_meta.json").write_text('{"name": "w3"}')
    h.agents.seed("w3", artifacts_dir=art3, is_live=True)
    env3 = {**h.env, "SASE_AGENT_NAME": "w3", "SASE_ARTIFACTS_DIR": str(art3)}
    h.vault.fail_next["update"] = "not_writer"
    skipped_update = h.claim("bob.md#^t3", env=env3)
    assert skipped_update.status == "skipped" and skipped_update.reason == "not_writer"


def test_unanchored_locator_resolving_to_existing_anchor_rechecks_ledger(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    first = h.claim("bob.md#^t1")
    assert first.status == "attached" and first.bead_id == "bob-cli-1"

    # Worker-2 passes an unanchored locator while anchor resolves to bob.md#^t1,
    # catching worker-1's active generation before reserve_attached.
    req = h.vault.request_for_task("bob.md#^t1")
    from dataclasses import replace

    stale_view = replace(req, locator="bob.md@oldkey", block_id=None, agent_links=())
    orig_request_for_task = h.vault.request_for_task
    orig_anchor = h.vault.anchor
    h.vault.request_for_task = lambda _loc: stale_view  # type: ignore[method-assign]
    h.vault.anchor = lambda **_kw: AnchorResult(  # type: ignore[method-assign]
        schema_version=1,
        changed=False,
        locator="bob.md#^t1",
        block_id="t1",
        block_id_minted=False,
        path="bob.md",
        digest=req.digest,
        intent_digest=req.intent_digest,
        note_revision=req.note_revision,
    )
    art2 = h.root / "artifacts" / "w2-stale"
    art2.mkdir(parents=True)
    (art2 / "agent_meta.json").write_text('{"name": "worker-2"}')
    h.agents.seed("worker-2", artifacts_dir=art2, is_live=True)
    env2 = {**h.env, "SASE_AGENT_NAME": "worker-2", "SASE_ARTIFACTS_DIR": str(art2)}
    conflict = h.claim("bob.md@oldkey", env=env2)
    assert conflict.status == "conflict" and conflict.reason == "active_generation"

    # Once generation 1 is terminal, the same post-anchor recheck picks up supersedes.
    with open_ledger(h.env, clock=h.clock) as ledger:
        assert first.request_id is not None
        ledger.transition(first.request_id, expect=S.LAUNCHED, to=S.REVIEW)
    h.vault.request_for_task = orig_request_for_task  # type: ignore[method-assign]
    # Still return stale_view for the @oldkey lookup only, normal otherwise.
    h.vault.request_for_task = (  # type: ignore[method-assign]
        lambda loc: stale_view if loc == "bob.md@oldkey" else orig_request_for_task(loc)
    )
    h.vault.anchor = orig_anchor  # type: ignore[method-assign]
    h.vault.anchor = lambda **_kw: AnchorResult(  # type: ignore[method-assign]
        schema_version=1,
        changed=False,
        locator="bob.md#^t1",
        block_id="t1",
        block_id_minted=False,
        path="bob.md",
        digest=req.digest,
        intent_digest=req.intent_digest,
        note_revision=req.note_revision,
    )
    superseded = h.claim("bob.md@oldkey", env=env2)
    assert superseded.status == "attached" and superseded.bead_id == "bob-cli-2"
    assert h.beads.get("bob-cli-2").derives_from == "bob-cli-1"


def test_resuming_generation_two_at_reserved_keeps_derives_from(
    h: ClaimHarness,
) -> None:
    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    first = h.claim("bob.md#^t1")
    assert first.request_id is not None and first.bead_id == "bob-cli-1"
    with open_ledger(h.env, clock=h.clock) as ledger:
        ledger.transition(first.request_id, expect=S.LAUNCHED, to=S.REVIEW)

    art2 = h.root / "artifacts" / "20261218150000"
    art2.mkdir(parents=True)
    (art2 / "agent_meta.json").write_text('{"name": "worker-2"}')
    h.agents.seed("worker-2", artifacts_dir=art2, is_live=True)
    env2 = {**h.env, "SASE_AGENT_NAME": "worker-2", "SASE_ARTIFACTS_DIR": str(art2)}

    h.beads.fail_next = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^t1", env=env2)

    second = h.claim("bob.md#^t1", env=env2)
    assert second.status == "attached" and second.bead_id == "bob-cli-2"
    assert h.beads.get("bob-cli-2").derives_from == "bob-cli-1"


def test_claim_edge_cases_readonly_corruption_and_post_anchor_resumes(
    h: ClaimHarness, tmp_path: Path
) -> None:
    h.vault.add("bob.md", tagged("T1", block_id="t1"), tagged("T2", block_id="t2"))

    # Empty / uninitialized dispatch.sqlite during --dry-run degrades cleanly.
    db_file = ledger_path(h.env)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_file.write_bytes(b"")
    assert h.claim("bob.md#^t1", dry_run=True).status == "dry_run"

    db_file.write_bytes(b"not a sqlite database")
    assert h.claim("bob.md#^t1", dry_run=True).status == "dry_run"
    db_file.unlink()

    # Record without artifacts_dir passes caller verification.
    h.agents.seed("worker-1", artifacts_dir=None, is_live=True)
    res_no_art = h.claim("bob.md#^t1", dry_run=True)
    assert res_no_art.status == "dry_run"

    # Research swarm already attached to t1 conflicts on t2.
    h.setup_swarm(clan="research.s9", agent="research.s9.final")
    assert h.claim("bob.md#^t1", source="macro").status == "attached"
    dup_swarm = h.claim("bob.md#^t2", source="macro")
    assert dup_swarm.status == "conflict" and dup_swarm.reason == (
        "worker_already_attached"
    )

    # Post-anchor recheck resuming LAUNCHED and DRAFTED via unanchored locator.
    req = h.vault.request_for_task("bob.md#^t1")
    from dataclasses import replace

    stale_view = replace(req, locator="bob.md@oldkey", block_id=None, agent_links=())
    orig_req = h.vault.request_for_task
    h.vault.request_for_task = (  # type: ignore[method-assign]
        lambda loc: stale_view if loc == "bob.md@oldkey" else orig_req(loc)
    )
    h.vault.anchor = lambda **_kw: AnchorResult(  # type: ignore[method-assign]
        schema_version=1,
        changed=False,
        locator="bob.md#^t1",
        block_id="t1",
        block_id_minted=False,
        path="bob.md",
        digest=req.digest,
        intent_digest=req.intent_digest,
        note_revision=req.note_revision,
    )
    # Same swarm .linker passes @oldkey -> pre_anchored resolves to LAUNCHED.
    h.setup_swarm(clan="research.s9", agent="research.s9.linker")
    assert h.claim("bob.md@oldkey", source="macro").status == "already_attached"

    # Different unanchored task still hits worker_already_attached on reinspect.
    t2_req = orig_req("bob.md#^t2")
    t2_stale = replace(t2_req, locator="bob.md@oldkey2", block_id=None, agent_links=())
    h.vault.request_for_task = (  # type: ignore[method-assign]
        lambda loc: t2_stale if loc == "bob.md@oldkey2" else orig_req(loc)
    )
    h.vault.anchor = lambda **_kw: AnchorResult(  # type: ignore[method-assign]
        schema_version=1,
        changed=False,
        locator="bob.md#^t2",
        block_id="t2",
        block_id_minted=False,
        path="bob.md",
        digest=t2_req.digest,
        intent_digest=t2_req.intent_digest,
        note_revision=t2_req.note_revision,
    )
    dup_unanchored = h.claim("bob.md@oldkey2", source="macro")
    assert dup_unanchored.status == "conflict" and (
        dup_unanchored.reason == "worker_already_attached"
    )

    # Unanchored locator resolving to a crashed DRAFTED row resumes pipeline.
    h.vault.add("bob.md", tagged("T4", block_id="t4"))
    t4_req = orig_req("bob.md#^t4")
    art_4 = tmp_path / "w-draft4"
    art_4.mkdir()
    (art_4 / "agent_meta.json").write_text('{"name": "w-draft4"}')
    h.agents.seed("w-draft4", artifacts_dir=art_4, is_live=True)
    env_4 = {**h.env, "SASE_AGENT_NAME": "w-draft4", "SASE_ARTIFACTS_DIR": str(art_4)}
    with open_ledger(env_4, clock=h.clock) as ledger:
        draft_req = ledger.reserve_attached(
            anchor="bob.md#^t4",
            block_id="t4",
            residence="bob.md",
            intent_digest=t4_req.intent_digest or "",
            destination=Destination(BOB_CLI, "bob-cli"),
            visibility="public",
            claim_source="skill",
            worker_agent="w-draft4",
            worker_run=art_4.name,
            lead_agent=None,
            mode="direct",
        ).request
        ledger.transition(
            draft_req.request_id, expect=S.RESERVED, to=S.DRAFTED, bead_id="bob-cli-99"
        )
    (art_4 / "agent_meta.json").write_text(
        '{"name": "w-draft4", "bead_id": "bob-cli-99"}'
    )
    h.beads.seed(
        BOB_CLI,
        StoredBead(
            id="bob-cli-99",
            title="T4",
            description="T4",
            external_ref="bob.md#^t4",
            fields={},
            size="xs",
        ),
    )
    t4_stale = replace(t4_req, locator="bob.md@oldkey4", block_id=None, agent_links=())
    h.vault.request_for_task = (  # type: ignore[method-assign]
        lambda loc: t4_stale if loc == "bob.md@oldkey4" else orig_req(loc)
    )
    h.vault.anchor = lambda **_kw: AnchorResult(  # type: ignore[method-assign]
        schema_version=1,
        changed=False,
        locator="bob.md#^t4",
        block_id="t4",
        block_id_minted=False,
        path="bob.md",
        digest=t4_req.digest,
        intent_digest=t4_req.intent_digest,
        note_revision=t4_req.note_revision,
    )
    resumed_4 = h.claim("bob.md@oldkey4", env=env_4)
    assert resumed_4.status == "attached" and resumed_4.bead_id == "bob-cli-99"

    # anchor_res.changed without digest where re-read sees intent drift -> conflict.
    h.vault.add("bob.md", tagged("T3", block_id="t3"))
    art_d = tmp_path / "w-drift"
    art_d.mkdir()
    (art_d / "agent_meta.json").write_text('{"name": "w-drift"}')
    h.agents.seed("w-drift", artifacts_dir=art_d, is_live=True)
    env_d = {**h.env, "SASE_AGENT_NAME": "w-drift", "SASE_ARTIFACTS_DIR": str(art_d)}
    t3_req = orig_req("bob.md#^t3")
    drifted_req = replace(t3_req, intent_digest="changed-intent")
    h.vault.request_for_task = (  # type: ignore[method-assign]
        lambda loc: t3_req if loc == "bob.md#^t3" else drifted_req
    )
    h.vault.anchor = lambda **_kw: AnchorResult(  # type: ignore[method-assign]
        schema_version=1,
        changed=True,
        locator="bob.md#^t3-re",
        block_id="t3-re",
        block_id_minted=True,
        path="bob.md",
        digest=None,
        intent_digest=None,
        note_revision="rev",
    )
    drift_res = h.claim("bob.md#^t3", env=env_d)
    assert drift_res.status == "conflict" and drift_res.reason == "digest_mismatch"

    # Host exit-1 BobCommandError without error_code propagates instead of refusing.
    def boom(_loc: str) -> Any:
        raise BobCommandError("boom", argv=("agents", "requests"), returncode=1)

    h.vault.request_for_task = boom  # type: ignore[method-assign]
    with pytest.raises(BobCommandError):
        h.claim("bob.md#^t3", env=env_d)


def test_claim_mirrors_task_notes_and_images_and_recovers_safely(
    h: ClaimHarness,
) -> None:
    from bob_sase.store import MemoryUploader

    uploader = MemoryUploader()
    task = tagged("Mirror notes and screenshot", block_id="img1")
    task.notes = [
        {"depth": 1, "text": "See ![[img/secret-path.png]] and [[private-note]]"},
        {"depth": 2, "text": "Keep nested detail", "stamp": "2026-12-19"},
    ]
    task.images = ["img/secret-path.png"]
    h.vault.add("bob.md", task)

    # Simulate crash right after bead create so retry exercises preflight recovery.
    h.beads.crash_after_create = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^img1", image_uploader=uploader)
    assert uploader.uploads == 1

    res = h.claim("bob.md#^img1", image_uploader=uploader)
    assert res.status == "attached" and res.bead_id == "bob-cli-1"
    # Content-addressed recovery did not upload a second time or create a second bead.
    assert uploader.uploads == 1
    assert len(h.beads.all()) == 1
    bead = h.beads.get("bob-cli-1")
    assert "Notes:" in bead.fields["bob_task"]
    assert "image-1.png" in bead.fields["bob_task"]
    assert "Keep nested detail" in bead.fields["bob_task"]
    assert "secret-path.png" not in bead.fields["bob_task"]
    assert "private-note" not in bead.fields["bob_task"]
    assert "@attachment:image-1.png" in bead.initial_note
    assert len(bead.attachments) == 1
    assert bead.attachments[0]["name"] == "image-1.png"
    assert bead.attachments[0]["visibility"] == "private"


def test_claim_image_refusals_leave_zero_mutations(h: ClaimHarness) -> None:
    from bob_sase.store import MemoryUploader

    # 1. Older bob without --image-index refuses before creating ledger/bead.
    t1 = tagged("Needs image export", block_id="ic1")
    t1.images = ["img/one.png"]
    h.vault.add("bob.md", t1)
    h.vault.image_export = False
    cap_res = h.claim("bob.md#^ic1", image_uploader=MemoryUploader())
    assert cap_res.status == "refused" and cap_res.reason == "attachment_capability"
    assert h.beads.creates() == 0
    assert not ledger_path(h.env).exists()

    # 2. Digest mismatch during image export refuses as conflict with zero ledger rows.
    h.vault.image_export = True
    h.vault.fail_next["requests_image"] = "digest_mismatch"
    orig_req_img = h.vault.request_image

    def _stale_image(locator: str, *, expect: str, index: int) -> Any:
        raise h.vault._error("requests", "digest_mismatch", "stale")

    h.vault.request_image = _stale_image  # type: ignore[method-assign]
    stale_res = h.claim("bob.md#^ic1", image_uploader=MemoryUploader())
    assert stale_res.status == "conflict" and stale_res.reason == "digest_mismatch"
    assert h.beads.creates() == 0
    assert not ledger_path(h.env).exists()
    h.vault.request_image = orig_req_img  # type: ignore[method-assign]

    # 3. Upload verification failure refuses as unpublished_bytes before claiming vault.
    bad_uploader = MemoryUploader(fail_verify=True)
    unpub_res = h.claim("bob.md#^ic1", image_uploader=bad_uploader)
    assert unpub_res.status == "refused" and unpub_res.reason == "unpublished_bytes"
    assert h.beads.creates() == 0
    assert h.vault.claims == {}

    # 4. Recovery with mismatched existing manifest refuses as manifest_mismatch.
    t2 = tagged("Mismatched recovery", block_id="ic2")
    t2.images = ["img/two.png"]
    h.vault.add("bob.md", t2)
    art2 = h.root / "artifacts" / "w-mm"
    art2.mkdir(parents=True)
    (art2 / "agent_meta.json").write_text('{"name": "w-mm"}')
    h.agents.seed("w-mm", artifacts_dir=art2, is_live=True)
    env2 = {**h.env, "SASE_AGENT_NAME": "w-mm", "SASE_ARTIFACTS_DIR": str(art2)}
    uploader2 = MemoryUploader()
    h.beads.crash_after_create = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^ic2", env=env2, image_uploader=uploader2)
    h.beads.get("bob-cli-1").attachments[0]["sha256"] = "0" * 64
    mm_res = h.claim("bob.md#^ic2", env=env2, image_uploader=uploader2)
    assert mm_res.status == "refused" and mm_res.reason == "manifest_mismatch"
    assert "bob-cli-1" not in h.vault.claims


def _image_task(title: str, block_id: str, *paths: str) -> Any:
    task = tagged(title, block_id=block_id)
    task.images = list(paths)
    return task


class _FlipStore:
    def __init__(self, first: StoreVisibility, then: StoreVisibility) -> None:
        self._n = 0
        self._first = first
        self._then = then

    def __call__(self, project: object | None = None) -> StoreVisibility:
        self._n += 1
        return self._first if self._n == 1 else self._then


@pytest.mark.parametrize("source", ["cli", "skill", "macro"])
def test_allow_public_claim_attaches_public_images_without_publish_gate(
    h: ClaimHarness, source: str
) -> None:
    from bob_sase.store import MemoryUploader

    h.block["allow_public"] = True
    h.directory.stores["bob-cli"] = PUBLIC
    uploader = MemoryUploader()
    h.vault.add("bob.md", _image_task("Public store shot", "pub1", "img/a.png"))

    h.beads.crash_after_create = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^pub1", source=source, image_uploader=uploader)
    assert uploader.uploads == 1

    res = h.claim("bob.md#^pub1", source=source, image_uploader=uploader)
    assert res.status == "attached" and res.bead_id == "bob-cli-1"
    assert res.visibility == "public"
    assert uploader.uploads == 1
    bead = h.beads.get("bob-cli-1")
    assert len(bead.attachments) == 1
    assert bead.attachments[0]["visibility"] == "public"
    assert bead.attachments[0]["name"] == "image-1.png"
    assert uploader.verify(bead.attachments[0])

    replay = h.claim("bob.md#^pub1", source=source, image_uploader=uploader)
    assert replay.status == "already_attached"
    assert uploader.uploads == 1
    for result in (res, replay):
        assert result.delivery_instructions
        assert "/sase_gate" not in result.delivery_instructions
        assert "attachment publish" not in result.delivery_instructions


def test_public_mode_private_beads_attaches_without_publish_reminder(
    h: ClaimHarness,
) -> None:
    from bob_sase.store import MemoryUploader

    h.block["allow_public"] = True
    h.directory.stores["bob-cli"] = PUBLIC
    h.directory.beads_store = lambda _project: PRIVATE  # type: ignore[method-assign]
    uploader = MemoryUploader()
    h.vault.add("bob.md", _image_task("Private beads shot", "privb", "img/a.png"))
    res = h.claim("bob.md#^privb", image_uploader=uploader)
    assert res.status == "attached" and res.visibility == "public"
    assert h.beads.get("bob-cli-1").attachments[0]["visibility"] == "private"
    instructions = res.delivery_instructions or ""
    assert "/sase_gate" not in instructions
    assert "attachment publish" not in instructions


def test_claim_without_injected_uploader_uses_agent_uploader(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bob_sase import sase_api
    from bob_sase.store import MemoryUploader

    monkeypatch.setattr(
        sase_api, "agent_task_attachment_import_available", lambda: True
    )

    def fail_host(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("claim must not call host_uploader_for")

    monkeypatch.setattr("bob_sase.store.host_uploader_for", fail_host)
    uploader = MemoryUploader()

    def agent(
        project: SaseProject, visibility: str, config: BobSaseConfig
    ) -> MemoryUploader:
        assert project.key == BOB_CLI
        assert visibility == "private"
        assert config == h.config
        return uploader

    monkeypatch.setattr("bob_sase.store.agent_uploader_for", agent)
    h.vault.add("bob.md", _image_task("Agent path", "ag1", "img/a.png"))
    res = h.claim("bob.md#^ag1")
    assert res.status == "attached" and res.bead_id == "bob-cli-1"
    assert uploader.uploads == 1
    assert h.beads.get("bob-cli-1").attachments[0]["visibility"] == "private"


def test_missing_sase_agent_import_is_attachment_capability_with_sase_hint(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bob_sase import sase_api

    monkeypatch.setattr(
        sase_api, "agent_task_attachment_import_available", lambda: False
    )

    def fail_host(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("missing sase support must not call host_uploader_for")

    def fail_agent(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("missing sase support must not call agent_uploader_for")

    monkeypatch.setattr("bob_sase.store.host_uploader_for", fail_host)
    monkeypatch.setattr("bob_sase.store.agent_uploader_for", fail_agent)
    h.vault.add("bob.md", _image_task("Needs sase import", "cap1", "img/a.png"))
    res = h.claim("bob.md#^cap1")
    assert res.status == "refused" and res.reason == "attachment_capability"
    assert res.message == "this sase cannot import task attachments"
    assert res.hint == "update sase so agent task-attachment import is available"
    assert h.beads.creates() == 0
    assert not ledger_path(h.env).exists()
    assert h.vault.claims == {}

    h.vault.add("bob.md", tagged("Text only", block_id="txt1"))
    text = h.claim("bob.md#^txt1")
    assert text.status == "attached" and text.bead_id == "bob-cli-1"


def test_two_images_second_verify_failure_then_retry_attaches_both(
    h: ClaimHarness,
) -> None:
    from bob_sase.store import MemoryUploader

    png_a = b"\x89PNG\r\n\x1a\n" + b"A" * 32
    png_b = b"\x89PNG\r\n\x1a\n" + b"B" * 32
    h.vault.image_payloads = {1: png_a, 2: png_b}
    h.vault.add("bob.md", _image_task("Two shots", "two1", "img/a.png", "img/b.png"))
    uploader = MemoryUploader(fail_verify_names={"image-2.png"})
    res = h.claim("bob.md#^two1", image_uploader=uploader)
    assert res.status == "refused" and res.reason == "unpublished_bytes"
    assert h.beads.creates() == 0
    assert h.vault.claims == {}
    assert ledger_path(h.env).exists()
    assert "bead_id" not in h.read_meta()

    uploader.fail_verify_names.clear()
    retry = h.claim("bob.md#^two1", image_uploader=uploader)
    assert retry.status == "attached" and retry.bead_id == "bob-cli-1"
    names = [item["name"] for item in h.beads.get("bob-cli-1").attachments]
    assert names == ["image-1.png", "image-2.png"]
    assert all(
        item["visibility"] == "private" for item in h.beads.get("bob-cli-1").attachments
    )


def test_unknown_beads_store_at_prepare_refuses_even_with_injected_uploader(
    h: ClaimHarness,
) -> None:
    from bob_sase.store import MemoryUploader

    h.directory.beads_store = lambda _project: UNKNOWN  # type: ignore[method-assign]
    h.vault.add("bob.md", _image_task("Unknown store", "unk1", "img/a.png"))
    res = h.claim("bob.md#^unk1", image_uploader=MemoryUploader())
    assert res.status == "refused" and res.reason == "store_unknown"
    assert h.beads.creates() == 0
    assert not ledger_path(h.env).exists()
    assert h.vault.claims == {}


def test_private_mode_public_beads_at_prepare_is_destination_changed(
    h: ClaimHarness,
) -> None:
    from bob_sase.store import MemoryUploader

    h.block["allow_public"] = True
    h.directory.beads_store = lambda _project: PUBLIC  # type: ignore[method-assign]
    h.vault.add("bob.md", _image_task("Mode private beads public", "chg1", "img/a.png"))
    res = h.claim("bob.md#^chg1", image_uploader=MemoryUploader())
    assert res.status == "refused" and res.reason == "destination_changed"
    assert h.beads.creates() == 0
    assert not ledger_path(h.env).exists()
    assert h.vault.claims == {}


def test_beads_store_flip_on_recheck_refuses_after_reservation(
    h: ClaimHarness,
) -> None:
    from bob_sase.store import MemoryUploader

    h.block["allow_public"] = True
    h.directory.stores["bob-cli"] = PUBLIC
    h.directory.beads_store = _FlipStore(PRIVATE, PUBLIC)  # type: ignore[method-assign]
    h.vault.add("bob.md", _image_task("Flip on recheck", "flip1", "img/a.png"))
    res = h.claim("bob.md#^flip1", image_uploader=MemoryUploader())
    assert res.status == "refused" and res.reason == "destination_changed"
    assert h.beads.creates() == 0
    assert h.vault.claims == {}
    with open_ledger(h.env, clock=h.clock) as ledger:
        req = ledger.current_request("bob.md#^flip1")
        assert req is not None and req.state is S.RESERVED


def test_unknown_beads_store_on_recheck_refuses_after_reservation(
    h: ClaimHarness,
) -> None:
    from bob_sase.store import MemoryUploader

    h.block["allow_public"] = True
    h.directory.stores["bob-cli"] = PUBLIC
    h.directory.beads_store = _FlipStore(PRIVATE, UNKNOWN)  # type: ignore[method-assign]
    h.vault.add("bob.md", _image_task("Unknown on recheck", "flipu", "img/a.png"))
    res = h.claim("bob.md#^flipu", image_uploader=MemoryUploader())
    assert res.status == "refused" and res.reason == "store_unknown"
    assert h.beads.creates() == 0
    assert h.vault.claims == {}
    with open_ledger(h.env, clock=h.clock) as ledger:
        req = ledger.current_request("bob.md#^flipu")
        assert req is not None and req.state is S.RESERVED


def test_crash_after_create_then_public_beads_does_not_adopt(
    h: ClaimHarness,
) -> None:
    from bob_sase.store import MemoryUploader

    uploader = MemoryUploader()
    h.directory.beads_store = lambda _project: PRIVATE  # type: ignore[method-assign]
    h.vault.add("bob.md", _image_task("Crash then flip", "cr1", "img/a.png"))
    h.beads.crash_after_create = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^cr1", image_uploader=uploader)
    assert len(h.beads.all()) == 1
    h.block["allow_public"] = True
    h.directory.beads_store = lambda _project: PUBLIC  # type: ignore[method-assign]
    res = h.claim("bob.md#^cr1", image_uploader=uploader)
    assert res.status == "refused" and res.reason == "destination_changed"
    assert h.vault.claims == {}
    with open_ledger(h.env, clock=h.clock) as ledger:
        req = ledger.current_request("bob.md#^cr1")
        assert req is not None and req.state is S.RESERVED
        assert req.bead_id is None


# --------------------------------------------------------------------------- #
# sase_block claims: invalid blocks, +project overrides, derived stores
# --------------------------------------------------------------------------- #


def test_invalid_sase_block_refuses_without_mutation(h: ClaimHarness) -> None:
    h.vault.add(
        "bob.md",
        tagged(
            "Broken", block_id="bad", sase_block=invalid_block("unclosed_sase_block")
        ),
    )
    res = h.claim("bob.md#^bad")
    assert res.status == "refused"
    assert res.reason == "unclosed_sase_block"
    h.assert_zero_mutations()


def test_project_override_mismatch_refuses(h: ClaimHarness) -> None:
    from bob_sase.sase_api import (
        FakeSaseBlockAnalyzer,
        SaseBlockAnalysisFacts,
        SaseBlockProjectRefFacts,
    )

    text = "+sase\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={
            text: SaseBlockAnalysisFacts(
                project_refs=(
                    SaseBlockProjectRefFacts(
                        form="plus_tag",
                        name="sase",
                        target="sase",
                        workflow=None,
                        leading=True,
                        nested=False,
                        identity="gh_sase-org__sase",
                        resolved=True,
                        disabled=False,
                        ambiguous=False,
                    ),
                )
            )
        },
        results={text: SaseBlockAnalysisFacts()},
    )
    h.vault.add(
        "bob.md", tagged("Other", block_id="o1", sase_block=present_block(text))
    )
    res = h.claim("bob.md#^o1", analyzer=analyzer)
    assert res.status == "refused"
    assert res.reason == "project_mismatch"
    assert "sase" in (res.message or "")
    assert "gh_" not in (res.message or "")
    h.assert_zero_mutations()


def test_matching_override_claims_in_derived_mode(h: ClaimHarness) -> None:
    from bob_sase.sase_api import (
        FakeSaseBlockAnalyzer,
        SaseBlockAnalysisFacts,
        SaseBlockProjectRefFacts,
    )

    text = "+bob-cli\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={
            text: SaseBlockAnalysisFacts(
                project_refs=(
                    SaseBlockProjectRefFacts(
                        form="plus_tag",
                        name="bob-cli",
                        target="bob-cli",
                        workflow=None,
                        leading=True,
                        nested=False,
                        identity="gh_bobs-org__bob-cli",
                        resolved=True,
                        disabled=False,
                        ambiguous=False,
                    ),
                )
            )
        },
        results={text: SaseBlockAnalysisFacts()},
    )
    h.vault.add("bob.md", tagged("Mine", block_id="m1", sase_block=present_block(text)))
    preview = h.claim("bob.md#^m1", dry_run=True, analyzer=analyzer)
    assert preview.status == "dry_run"
    assert preview.reason == "would_attach"
    assert preview.mode == "direct"
    assert preview.project == "bob-cli"
    h.assert_zero_mutations()


def test_derived_stores_drive_claim_exposure(h: ClaimHarness) -> None:
    from bob_sase.sase_api import (
        FakeSaseBlockAnalyzer,
        SaseBlockAnalysisFacts,
        SaseBlockMacroFacts,
    )
    from bob_sase.visibility import StoreVisibility

    text = "#research_swarm\n"
    swarm = SaseBlockMacroFacts(
        name="#research_swarm",
        is_dispatch=True,
        plan_requested=False,
        linker_requested=False,
        resolved_name="#research_swarm",
        task_dispatch=None,
    )
    research_facts = SaseBlockAnalysisFacts(
        macros=(swarm,),
        output_stores=("beads", "research", "agents"),
    )
    direct_facts = SaseBlockAnalysisFacts()
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: direct_facts}, results={text: research_facts}
    )
    h.vault.add(
        "bob.md", tagged("Swarmed", block_id="s1", sase_block=present_block(text))
    )
    seen: list[tuple[str, ...] | None] = []
    inner = h.directory

    def recording(project: Any, mode: str = "direct", **kwargs: Any) -> StoreVisibility:
        stores = kwargs.get("stores")
        seen.append(tuple(stores) if stores is not None else None)
        if stores is not None and "research" in stores:
            return StoreVisibility("o/r", "public", "gh")
        return StoreVisibility("o/r", "private", "gh")

    inner.visibility = recording  # type: ignore[method-assign]
    res = h.claim("bob.md#^s1", analyzer=analyzer)
    assert res.status == "refused"
    assert res.reason == "public_store"
    assert ("beads", "research", "agents") in seen
    h.assert_zero_mutations()


def test_private_authorization_with_public_beads_refuses_in_all_modes(
    h: ClaimHarness,
) -> None:
    """Private explicit stores plus public beads refuses without mutation.

    Covers plan mode, an explicit ``("beads", "agents")`` block, and ordinary
    direct mode. The authorized private scope must never admit a public bead
    store, even though only the beads sidecar probes public. Keeps the SASE
    block opaque in the quoted task.
    """

    from bob_sase.sase_api import FakeSaseBlockAnalyzer, SaseBlockAnalysisFacts
    from bob_sase.store import MemoryUploader
    from fakes.fake_vault import present_block

    block_text = "+bob-cli\n"
    block_facts = SaseBlockAnalysisFacts(output_stores=("beads", "agents"))
    analyzer = FakeSaseBlockAnalyzer(results={block_text: block_facts})

    for idx, (label, mode, use_block) in enumerate(
        [
            ("plan", "plan", False),
            ("explicit-block", "auto", True),
            ("direct", "auto", False),
        ]
    ):
        root = h.root / f"iso-{idx}"
        root.mkdir(parents=True, exist_ok=True)

        iso = ClaimHarness(root, Clock())
        iso.block["allow_public"] = False
        iso.directory.stores["bob-cli"] = PRIVATE
        # Fresh beads probes report public; mode-wide stays private.
        iso.directory.beads_store = lambda _project: PUBLIC  # type: ignore[method-assign]
        task = _image_task(f"Shot {label}", f"iso{idx}", "img/a.png")
        if use_block:
            from fakes.fake_vault import tagged

            task = tagged(
                f"Shot {label}",
                block_id=f"iso{idx}",
                sase_block=present_block(block_text),
            )
            task.images = ["img/a.png"]
        iso.vault.add("bob.md", task)
        uploader = MemoryUploader()
        res = iso.claim(
            f"bob.md#^iso{idx}",
            mode=mode,
            image_uploader=uploader,
            analyzer=analyzer if use_block else None,
        )
        assert res.status == "refused", label
        assert res.reason == "destination_changed", label
        assert iso.beads.creates() == 0, label
        assert uploader.uploads == 0, label
        assert iso.vault.claims == {}, label
        assert not ledger_path(iso.env).exists(), label
        assert "bead_id" not in iso.read_meta(), label
        # SASE block text never reaches the quoted task on refusal.
        if use_block:
            assert block_text.strip() not in (res.message or ""), label


def test_private_reservation_retry_with_public_scope_refuses_then_recovers(
    h: ClaimHarness,
) -> None:
    """A private reservation never adopts public beads; private recovery works."""

    from bob_sase.store import MemoryUploader

    uploader = MemoryUploader()
    h.directory.beads_store = lambda _project: PRIVATE  # type: ignore[method-assign]
    h.vault.add("bob.md", _image_task("Crash then flip", "cr2", "img/a.png"))
    h.beads.crash_after_create = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^cr2", image_uploader=uploader)
    assert len(h.beads.all()) == 1
    assert uploader.uploads == 1

    # Retry with mode and beads public plus allow_public must still refuse.
    h.block["allow_public"] = True
    h.directory.stores["bob-cli"] = PUBLIC
    h.directory.beads_store = lambda _project: PUBLIC  # type: ignore[method-assign]
    res = h.claim("bob.md#^cr2", image_uploader=uploader)
    assert res.status == "refused" and res.reason == "destination_changed"
    assert res.visibility == "private"
    assert h.vault.claims == {}
    with open_ledger(h.env, clock=h.clock) as ledger:
        req = ledger.current_request("bob.md#^cr2")
        assert req is not None and req.state is S.RESERVED
        assert req.bead_id is None
        assert req.visibility == "private"
    # No adoption and no further upload on the refused retry.
    assert uploader.uploads == 1
    assert len(h.beads.all()) == 1

    # Private stores return: idempotent recovery attaches once without re-upload.
    h.block["allow_public"] = False
    h.directory.stores["bob-cli"] = PRIVATE
    h.directory.beads_store = lambda _project: PRIVATE  # type: ignore[method-assign]
    retry = h.claim("bob.md#^cr2", image_uploader=uploader)
    assert retry.status == "attached"
    assert retry.visibility == "private"
    assert uploader.uploads == 1
    assert len(h.beads.all()) == 1


def test_text_only_replay_with_later_private_file_offers_nothing(
    h: ClaimHarness,
) -> None:
    """A later private file on a text-only bead never becomes a publish offer."""

    from bob_sase.store import MemoryUploader

    h.block["allow_public"] = True
    h.directory.stores["bob-cli"] = PUBLIC
    h.vault.add("bob.md", tagged("Text only", block_id="txt9"))
    res = h.claim("bob.md#^txt9", image_uploader=MemoryUploader())
    assert res.status == "attached"
    assert "/sase_gate" not in (res.delivery_instructions or "")

    bead = h.beads.get("bob-cli-1")
    bead.attachments.append(
        {
            "name": "later-report.txt",
            "sha256": "a" * 64,
            "size_bytes": 12,
            "visibility": "private",
            "mime_type": "text/plain",
        }
    )
    replay = h.claim("bob.md#^txt9", image_uploader=MemoryUploader())
    assert replay.status == "already_attached"
    assert "/sase_gate" not in (replay.delivery_instructions or "")
    assert "later-report" not in (replay.delivery_instructions or "")


def test_image_replay_ignores_unrelated_replaced_and_published(
    h: ClaimHarness,
) -> None:
    """Replaying a claim never publishes, replaces or offers later attachments."""

    from bob_sase.store import MemoryUploader

    h.block["allow_public"] = True
    h.directory.stores["bob-cli"] = PUBLIC
    h.vault.add("bob.md", _image_task("Shot", "img9", "img/a.png"))
    uploader = MemoryUploader()
    res = h.claim("bob.md#^img9", image_uploader=uploader)
    assert res.status == "attached"
    assert "attachment publish" not in (res.delivery_instructions or "")
    assert h.beads.get("bob-cli-1").attachments[0]["visibility"] == "public"

    # Unrelated PNGs and prose names never join the offer.
    bead = h.beads.get("bob-cli-1")
    bead.attachments.append(
        {
            "name": "unrelated.png",
            "sha256": "b" * 64,
            "size_bytes": 9,
            "visibility": "private",
            "mime_type": "image/png",
        }
    )
    replay = h.claim("bob.md#^img9", image_uploader=uploader)
    assert replay.status == "already_attached"
    instructions = replay.delivery_instructions or ""
    assert "image-1.png" not in instructions
    assert "unrelated.png" not in instructions

    # A replay must leave a replaced digest untouched.
    bead.attachments = [
        dict(item, sha256="c" * 64) if item["name"] == "image-1.png" else item
        for item in bead.attachments
    ]
    replaced = h.claim("bob.md#^img9", image_uploader=uploader)
    assert replaced.status == "already_attached"
    assert bead.attachments[0]["sha256"] == "c" * 64

    # Restore the digest from the initial descriptor.
    initial_sha = next(
        item["sha256"]
        for item in bead.initial_attachments or []
        if item["name"] == "image-1.png"
    )
    bead.attachments = [
        dict(item, sha256=initial_sha, visibility="private")
        if item["name"] == "image-1.png"
        else item
        for item in bead.attachments
    ]
    restored = h.claim("bob.md#^img9", image_uploader=uploader)
    assert restored.status == "already_attached"
    assert bead.attachments[0]["visibility"] == "private"
    bead.attachments = [
        dict(item, visibility="public") if item["name"] == "image-1.png" else item
        for item in bead.attachments
    ]
    published = h.claim("bob.md#^img9", image_uploader=uploader)
    assert published.status == "already_attached"
    for result in (replay, replaced, restored, published):
        assert result.delivery_instructions
        assert "attachment publish" not in result.delivery_instructions
        assert "/sase_gate" not in result.delivery_instructions
    assert uploader.uploads == 1


def test_sase_directory_cache_pollution_still_refuses_private_claim(
    h: ClaimHarness, tmp_path: Path
) -> None:
    """Real resolver cache plus fresh public beads refuses a private claim.

    Gives the project beads, agents and plans sidecars. Stubs only ``_lookup``
    to report private except for fresh probes of the beads slug, which report
    public. A fresh probe used to pollute the cached mode-wide answer and admit
    a public bead; the authorized private scope must refuse instead.
    """

    from bob_sase.intake import SaseDirectory
    from bob_sase.sase_api import FakeSaseBlockAnalyzer, SaseBlockAnalysisFacts
    from bob_sase.sase_client import SaseProject, SaseRepo
    from bob_sase.store import MemoryUploader
    from bob_sase.visibility import GH_TIMEOUT_SECONDS, VisibilityResolver

    project = SaseProject(key=BOB_CLI, name="bob-cli", aliases=(), raw={})
    repos = [
        SaseRepo(
            project="bob-cli",
            project_key=BOB_CLI,
            name="bob-cli",
            kind="primary",
            remote_url="https://github.com/testowner/test-primary",
            raw={},
        ),
        SaseRepo(
            project="bob-cli",
            project_key=BOB_CLI,
            name="beads",
            kind="sidecar",
            remote_url="https://github.com/testowner/test-beads",
            raw={},
        ),
        SaseRepo(
            project="bob-cli",
            project_key=BOB_CLI,
            name="agents",
            kind="sidecar",
            remote_url="https://github.com/testowner/test-agents",
            raw={},
        ),
        SaseRepo(
            project="bob-cli",
            project_key=BOB_CLI,
            name="plans",
            kind="sidecar",
            remote_url="https://github.com/testowner/test-plans",
            raw={},
        ),
    ]
    resolver = VisibilityResolver(repos, env={}, gh_bin="nonexistent-gh")

    def fake_lookup(
        slug: str, *, fresh: bool = False, timeout: float = GH_TIMEOUT_SECONDS
    ) -> StoreVisibility:
        assert timeout == GH_TIMEOUT_SECONDS
        if fresh and slug == "testowner/test-beads":
            return StoreVisibility(slug, "public", "gh")
        return StoreVisibility(slug, "private", "gh")

    resolver._lookup = fake_lookup  # type: ignore[method-assign]

    def load_projects():  # type: ignore[no-untyped-def]
        return [project]

    def load_visibility():  # type: ignore[no-untyped-def]
        return resolver

    # Explicit block selecting private (beads, agents) with public beads fresh.
    block_text = "+bob-cli\n"
    analyzer = FakeSaseBlockAnalyzer(
        results={block_text: SaseBlockAnalysisFacts(output_stores=("beads", "agents"))}
    )
    iso_root = tmp_path / "sase-dir-iso"
    iso_root.mkdir(parents=True, exist_ok=True)
    iso = ClaimHarness(iso_root, Clock())
    iso.block["allow_public"] = False
    iso.directory = SaseDirectory(load_projects, load_visibility)  # type: ignore[assignment]
    task = tagged("Shot", block_id="sd1", sase_block=present_block(block_text))
    task.images = ["img/a.png"]
    iso.vault.add("bob.md", task)
    uploader = MemoryUploader()
    res = iso.claim("bob.md#^sd1", image_uploader=uploader, analyzer=analyzer)
    assert res.status == "refused" and res.reason == "destination_changed"
    assert iso.beads.creates() == 0
    assert uploader.uploads == 0
    assert iso.vault.claims == {}
    assert not ledger_path(iso.env).exists()


def test_research_swarm_mirrors_publicly_without_publish_offer(h: ClaimHarness) -> None:
    from bob_sase.store import MemoryUploader

    h.block["allow_public"] = True
    h.directory.stores["bob-cli"] = PUBLIC
    h.vault.add("bob.md", _image_task("Research shot", "rs1", "img/a.png"))
    uploader = MemoryUploader()
    h.setup_swarm(clan="research.s7", agent="research.s7.cdx")
    cdx_res = h.claim("bob.md#^rs1", source="macro", image_uploader=uploader)
    assert cdx_res.status == "attached"
    assert h.beads.get("bob-cli-1").attachments[0]["visibility"] == "public"
    assert "/sase_gate" not in (cdx_res.delivery_instructions or "")

    h.setup_swarm(clan="research.s7", agent="research.s7.final")
    final_res = h.claim("bob.md#^rs1", source="skill", image_uploader=uploader)
    assert final_res.status == "already_attached"
    assert final_res.delivery_instructions

    h.setup_swarm(clan="research.s7", agent="research.s7.linker")
    linker_res = h.claim("bob.md#^rs1", source="macro", image_uploader=uploader)
    assert linker_res.status == "already_attached"
    assert "/sase_gate" not in (linker_res.delivery_instructions or "")
    for result in (cdx_res, final_res, linker_res):
        assert "attachment publish" not in (result.delivery_instructions or "")
        assert "/sase_gate" not in (result.delivery_instructions or "")
    assert uploader.uploads == 1
    # Linker delivery still arrives without the publish gate.
    assert linker_res.delivery_instructions is not None


@pytest.mark.parametrize(
    ("modern", "reason"),
    [(False, "media_capability"), (True, "attachment_unsupported")],
)
def test_incomplete_claim_mirrors_refuse_before_reservation(
    h: ClaimHarness, modern: bool, reason: str
) -> None:
    from fakes.fake_bob import fixture_json

    wire = fixture_json("mirror_flicker.json")["snapshot"] if modern else {}
    if modern:
        wire["attachments"][0].update(kind="file", ext="zip", path="file/private.zip")
    h.vault.add("bob.md", tagged("Flicker", block_id="video", mirror=wire))
    result = h.claim("bob.md#^video")
    assert result.status == "refused" and result.reason == reason
    assert "private.zip" not in json.dumps(result.to_json())
    assert not ledger_path(h.env).exists()
    assert not h.vault.claims and h.beads.creates() == 0


def test_claim_mirrors_flicker_video(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bob_sase.store import MemoryUploader
    from fakes.fake_bob import fixture_json
    from fakes.fake_vault import enable_video_export

    enable_video_export(h.vault, monkeypatch)
    wire = fixture_json("mirror_flicker.json")["snapshot"]
    h.vault.add("bob.md", tagged("Flicker", block_id="video", mirror=wire))
    uploader = MemoryUploader()
    result = h.claim("bob.md#^video", image_uploader=uploader)
    assert result.status == "attached" and result.bead_id
    bead = h.beads.get(result.bead_id)
    assert [item["name"] for item in bead.attachments] == ["video-1.mp4"]
    assert "Notes:\n- video-1.mp4" in bead.fields["bob_task"]
    assert "@attachment:video-1.mp4" in bead.initial_note
    assert uploader.uploads == 1 and uploader.verify(bead.attachments[0])
    assert "private.mp4" not in json.dumps(result.to_json())


# --------------------------------------------------------------------------- #
# Interrupted sase_block claims keep their reserved recipe
# --------------------------------------------------------------------------- #

ONE = "echo one\n"
TWO = "echo two\n"


def _block_analyzer() -> Any:
    from bob_sase.sase_api import FakeSaseBlockAnalyzer, SaseBlockAnalysisFacts

    return FakeSaseBlockAnalyzer(default=SaseBlockAnalysisFacts())


def _set_block(h: ClaimHarness, block: str | None) -> None:
    h.vault.task("bob.md").sase_block = None if block is None else present_block(block)


def _current(h: ClaimHarness, locator: str) -> Any:
    with open_ledger(h.env, clock=h.clock) as ledger:
        return ledger.current_request(locator)


@pytest.mark.parametrize(
    ("reserved", "drifted"),
    [(ONE, TWO), (ONE, None), (None, TWO)],
    ids=["edit", "remove", "add"],
)
def test_interrupted_claim_with_a_drifted_recipe_is_a_safe_conflict(
    h: ClaimHarness, reserved: str | None, drifted: str | None
) -> None:
    from bob_sase.models import sase_block_digest

    analyzer = _block_analyzer()
    h.vault.add("bob.md", tagged("Recipe", block_id="b1"))
    _set_block(h, reserved)
    h.beads.fail_next = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^b1", analyzer=analyzer)
    req = _current(h, "bob.md#^b1")
    assert req.state is S.RESERVED
    assert req.sase_block_digest == (
        None if reserved is None else sase_block_digest(reserved)
    )

    _set_block(h, drifted)
    res = h.claim("bob.md#^b1", analyzer=analyzer)

    assert res.status == "conflict" and res.reason == "reservation_changed"
    assert res.request_id == req.request_id
    assert "echo" not in res.message and "gh_" not in res.message
    assert h.beads.creates() == 0
    assert h.vault.claims == {}
    assert _current(h, "bob.md#^b1").state is S.RESERVED

    # Restoring the reserved recipe resumes the same generation.
    _set_block(h, reserved)
    retry = h.claim("bob.md#^b1", analyzer=analyzer)
    assert retry.status == "attached" and retry.request_id == req.request_id
    bead = h.beads.get("bob-cli-1")
    if reserved is None:
        assert "sase_block" not in bead.fields
    else:
        assert bead.fields["sase_block"] == reserved


@pytest.mark.parametrize("field", ["text", "digest", "none"])
def test_claim_adopts_a_recovered_bead_only_with_the_reserved_recipe(
    h: ClaimHarness, field: str
) -> None:
    analyzer = _block_analyzer()
    h.vault.add(
        "bob.md", tagged("Recovered", block_id="r1", sase_block=present_block(ONE))
    )
    h.beads.crash_after_create = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^r1", analyzer=analyzer)
    stored = h.beads.get("bob-cli-1")
    if field == "text":
        stored.fields["sase_block"] = "echo tampered\n"
    elif field == "digest":
        stored.fields["sase_block_digest"] = "sha256:" + "0" * 64

    res = h.claim("bob.md#^r1", analyzer=analyzer)

    assert h.beads.creates() == 1
    if field == "none":
        assert res.status == "attached" and res.bead_id == "bob-cli-1"
        return
    assert res.status == "conflict" and res.reason == "reservation_changed"
    assert "tampered" not in res.message
    assert h.vault.claims == {}
    assert _current(h, "bob.md#^r1").state is S.RESERVED


def test_interrupted_drafted_claim_never_binds_a_tampered_bead(
    h: ClaimHarness,
) -> None:
    analyzer = _block_analyzer()
    h.vault.add(
        "bob.md", tagged("Drafted", block_id="d1", sase_block=present_block(ONE))
    )
    h.vault.fail_next["claim"] = "lock_busy"
    with pytest.raises(BobCommandError):
        h.claim("bob.md#^d1", analyzer=analyzer)
    assert _current(h, "bob.md#^d1").state is S.DRAFTED
    h.beads.get("bob-cli-1").fields["sase_block"] = "echo tampered\n"

    res = h.claim("bob.md#^d1", analyzer=analyzer)

    assert res.status == "conflict" and res.reason == "reservation_changed"
    assert h.vault.claims == {}
    assert _current(h, "bob.md#^d1").state is S.DRAFTED


def _linkerless_swarm_analyzer(text: str) -> Any:
    return _swarm_analyzer(text, plan=False)


def _swarm_analyzer(text: str, *, plan: bool) -> Any:
    from bob_sase.sase_api import (
        FakeSaseBlockAnalyzer,
        SaseBlockAnalysisFacts,
        SaseBlockMacroFacts,
        SaseBlockTaskDispatchFacts,
    )

    swarm = SaseBlockMacroFacts(
        name="#research_swarm",
        is_dispatch=True,
        plan_requested=plan,
        linker_requested=False,
        resolved_name="#research_swarm",
        task_dispatch=SaseBlockTaskDispatchFacts(delivery_kind="research"),
    )
    facts = SaseBlockAnalysisFacts(
        macros=(swarm,),
        plan_requested=plan,
        linker_requested=False,
        output_stores=("beads", "research", "agents")
        + (("plans", "primary") if plan else ()),
    )
    return FakeSaseBlockAnalyzer(results={text: facts})


def test_block_swarm_delivery_uses_the_reserved_linker_not_config(
    h: ClaimHarness,
) -> None:
    assert h.config.research.linker is True
    text = "#research_swarm Compare editors\n"
    analyzer = _linkerless_swarm_analyzer(text)
    h.vault.add(
        "bob.md", tagged("Swarm", block_id="sw1", sase_block=present_block(text))
    )
    h.setup_swarm(clan="research.s9", agent="research.s9.final")

    first = h.claim("bob.md#^sw1", source="skill", analyzer=analyzer)

    assert first.status == "attached" and first.mode == "research"
    assert first.delivery_instructions is not None
    assert "__final.md" not in first.delivery_instructions
    assert "research_linker" not in h.beads.get("bob-cli-1").fields

    replay = h.claim("bob.md#^sw1", source="skill", analyzer=analyzer)
    assert replay.status == "already_attached"
    assert replay.delivery_instructions is not None
    assert "__final.md" not in replay.delivery_instructions
    assert replay.delivery_instructions == first.delivery_instructions


def test_legacy_research_claim_keeps_the_configured_linker(h: ClaimHarness) -> None:
    h.vault.add("bob.md", tagged("Compare editors", block_id="lg1"))
    h.setup_swarm(clan="research.s8", agent="research.s8.final")
    res = h.claim("bob.md#^lg1", source="skill")
    assert res.status == "attached" and res.mode == "research"
    assert "__final.md" in (res.delivery_instructions or "")


@pytest.mark.parametrize("previous", [True, False])
@pytest.mark.parametrize("resume", [True, False])
def test_hand_claim_skips_withdrawals_for_bob_but_supersedes_the_latest_row(
    h: ClaimHarness,
    previous: bool,
    resume: bool,
) -> None:
    from fakes.reservation import reserve

    anchor = "bob.md#^fern"
    (task,) = h.vault.add("bob.md", tagged("Water", block_id="fern"))
    with open_ledger(h.env, clock=h.clock) as ledger:
        if previous:
            first = reserve(ledger, anchor)
            ledger.transition(
                first.request_id, expect=S.RESERVED, to=S.DRAFTED, bead_id="run-1"
            )
            h.vault.claim(task=anchor, bead="run-1", request=first.request_id)
            ledger.transition(first.request_id, expect=S.DRAFTED, to=S.CLAIMED)
            ledger.transition(first.request_id, expect=S.CLAIMED, to=S.DROPPED)
        for number in (2, 3):
            unused = reserve(ledger, anchor)
            ledger.transition(
                unused.request_id,
                expect=S.RESERVED,
                to=S.DRAFTED,
                bead_id=f"run-{number}",
            )
            ledger.withdraw(unused.request_id, expect=S.DRAFTED, reason="gone")
            ledger.annotate(unused.request_id, expect=S.DROPPED, bead_settled="closed")
    if resume:
        h.beads.fail_next = True
        with pytest.raises(SaseApiError):
            h.claim(anchor)
    claimed = h.claim(anchor)
    assert claimed.status == "attached" and claimed.bead_id
    assert h.beads.get(claimed.bead_id).derives_from == ("run-1" if previous else None)
    assert task.links == [f"agents/2026/{claimed.bead_id}"]
    with open_ledger(h.env, clock=h.clock) as ledger:
        assert ledger.current_request(anchor).generation == unused.generation + 1
    if previous:
        # The old link was consumed. An exact retry may still finish the bind.
        h.vault.claim(
            task=anchor,
            bead=claimed.bead_id,
            request=claimed.request_id,
            supersedes="run-1",
        )


@pytest.mark.parametrize("resume", [False, True])
def test_claim_after_withdrawal_skips_the_unlinked_bead(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    from bob_sase.draft import run_draft
    from bob_sase.intake import run_intake

    h.vault.add("bob.md", tagged("Task", block_id="t1"))
    with open_ledger(h.env, clock=h.clock) as ledger:
        ledger.take_baseline([])
        args = {
            "ledger": ledger,
            "bob": h.vault,
            "directory": h.directory,
            "config": h.config,
            "beads": h.beads,
        }
        run_intake(**args)
        h.clock.advance(seconds=65)
        run_intake(**args)
        run_draft(**args)
        (old,) = ledger.requests(S.DRAFTED)
        ledger.withdraw(old.request_id, expect=S.DRAFTED, reason="tag removed")
    assert h.claim("bob.md#^t1").reason == "withdrawal_pending"
    with open_ledger(h.env, clock=h.clock) as ledger:
        h.beads.close(BOB_CLI, old.bead_id, reason="tag removed", withdrawal=old)
        ledger.annotate(old.request_id, expect=S.DROPPED, bead_settled="closed")

    claim = h.vault.claim

    def bind(**kwargs: Any) -> Any:
        assert kwargs["supersedes"] is None
        return claim(**kwargs)

    monkeypatch.setattr(h.vault, "claim", bind)
    if resume:
        h.vault.fail_next["claim"] = "lock_busy"
        with pytest.raises(BobCommandError):
            h.claim("bob.md#^t1")
    attached = h.claim("bob.md#^t1")
    assert attached.status == "attached" and attached.bead_id
    assert h.beads.get(attached.bead_id).derives_from is None


# --------------------------------------------------------------------------- #
# A logged run
# --------------------------------------------------------------------------- #


def _ran(h: ClaimHarness) -> Task:
    """A task whose first run, which an agent claimed by hand, is over."""
    (task,) = h.vault.add("bob.md", tagged("Task", block_id="t1"))
    first = h.claim("bob.md#^t1")
    assert first.request_id is not None
    with open_ledger(h.env, clock=h.clock) as ledger:
        ledger.transition(first.request_id, expect=S.LAUNCHED, to=S.REVIEW)
    return task


def _second_worker(h: ClaimHarness) -> dict[str, str]:
    artifacts = h.root / "artifacts" / "20261218130000"
    artifacts.mkdir(parents=True)
    (artifacts / "agent_meta.json").write_text('{"name": "worker-2"}')
    h.agents.seed("worker-2", artifacts_dir=artifacts, is_live=True)
    return {
        **h.env,
        "SASE_AGENT_NAME": "worker-2",
        "SASE_ARTIFACTS_DIR": str(artifacts),
    }


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("known", [True, False])
def test_an_agent_cannot_attach_while_a_logged_run_may_still_work(
    h: ClaimHarness, known: bool, dry_run: bool
) -> None:
    if known:
        task = _ran(h)
        env = _second_worker(h)
    else:  # The run is of another machine, and no ledger is here yet.
        (task,) = h.vault.add("bob.md", tagged("Task", block_id="t1"))
        env = h.env
    run = "bob-cli-1" if known else "bob-cli-9"
    note = h.vault.file_run(task, run, settled=False, dispatch_host="apollo")
    beads, writes = h.beads.creates(), h.vault.writes()
    held = h.claim("bob.md#^t1", env=env, dry_run=dry_run)
    assert (held.status, held.reason) == ("refused", "run_stopping")
    assert held.message == f"waiting for {run} to stop on apollo"
    assert h.beads.creates() == beads and h.vault.writes() == writes

    note["log_settled_at"] = "2026-12-18T18:00:00+00:00"
    done = h.claim("bob.md#^t1", env=env, dry_run=dry_run)
    assert done.status == ("dry_run" if dry_run else "attached")


@pytest.mark.parametrize("crash", [None, "reserved", "created", "drafted"])
def test_an_agent_takes_the_task_of_a_logged_run(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch, crash: str | None
) -> None:
    task = _ran(h)
    env = _second_worker(h)
    h.vault.claims["bob-cli-1"]["returned"] = {"outcome": "done", "summary": "Fixed"}
    h.vault.file_run(task, "bob-cli-1")
    claim, superseded = h.vault.claim, []

    def bind(**kwargs: Any) -> Any:
        superseded.append(kwargs["supersedes"])
        return claim(**kwargs)

    monkeypatch.setattr(h.vault, "claim", bind)
    if crash is not None:
        if crash == "drafted":
            h.vault.fail_next["claim"] = "lock_busy"
        else:
            h.beads.fail_next = crash == "reserved"
            h.beads.crash_after_create = crash == "created"
        with pytest.raises((SaseApiError, BobCommandError)):
            h.claim("bob.md#^t1", env=env)
    if crash == "created":
        lost = h.beads.get("bob-cli-2")
        lost.derives_from = None
        lost.links.clear()
    second = h.claim("bob.md#^t1", env=env)
    assert second.status == "attached" and second.bead_id == "bob-cli-2"
    bead = h.beads.get("bob-cli-2")
    assert bead.links == [("derives-from", "bob-cli-1", NEXT_RUN_REASON)]
    assert bead.fields["previous_run"] == (
        "Bead: bob-cli-1\nOutcome: done\nSummary: Fixed"
    )
    # bob would refuse to replace a link that is not on the line.
    assert set(superseded) == {None}
    assert task.links == ["agents/2026/bob-cli-2"]


def test_an_attached_agent_goes_on_unless_its_own_run_was_logged(
    h: ClaimHarness,
) -> None:
    (task,) = h.vault.add("bob.md", tagged("Task", block_id="t1"))
    first = h.claim("bob.md#^t1")
    h.vault.file_run(task, "bob-cli-0", settled=False)
    again = h.claim("bob.md#^t1")
    assert again.status == "already_attached" and again.bead_id == first.bead_id
    h.vault.file_run(task, "bob-cli-1", settled=False)
    assert h.claim("bob.md#^t1").reason == "run_stopping"


# --------------------------------------------------------------------------- #
# A task with the block ID of one that was archived or moved
# --------------------------------------------------------------------------- #


def _reused(
    h: ClaimHarness, *, at_work: bool = False, block_id: str | None = "t1"
) -> Task:
    """Worker 1 ran a task that has left ``bob.md``. Another one is there now."""
    if at_work:
        (old,) = h.vault.add("bob.md", tagged("Task", block_id="t1"))
        assert h.claim("bob.md#^t1").bead_id == "bob-cli-1"
    else:
        old = _ran(h)
    old.closed = not at_work
    h.vault.claims["bob-cli-1"]["task"] = h.vault.archive(old)
    (new,) = h.vault.add("bob.md", tagged("t1", block_id=block_id))
    return new


def _rows(h: ClaimHarness) -> dict[str | None, tuple[str, int]]:
    with open_ledger(h.env, clock=h.clock) as ledger:
        return {row.bead_id: (row.anchor, row.generation) for row in ledger.requests()}


def _left_over(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    """The unbound draft that a claim left before sase-bob knew of moved tasks."""
    from bob_sase import run_home

    with monkeypatch.context() as older:
        older.setattr(run_home, "displaced", lambda *_args, **_kwargs: None)
        refused = h.claim("bob.md#^t1", env=env)
    assert (refused.status, refused.reason) == ("conflict", "request_conflict")
    assert _rows(h)["bob-cli-2"] == ("bob.md#^t1", 2)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("at_work", [True, False])
def test_a_claim_of_a_new_task_ignores_the_run_of_an_archived_one(
    h: ClaimHarness, at_work: bool, dry_run: bool
) -> None:
    new = _reused(h, at_work=at_work)
    before = _rows(h)
    result = h.claim("bob.md#^t1", env=_second_worker(h), dry_run=dry_run)
    if dry_run:
        assert (result.status, result.reason) == ("dry_run", "would_attach")
        assert result.bead_id is None and _rows(h) == before
        return
    assert result.status == "attached" and result.bead_id == "bob-cli-2"
    assert new.links == ["agents/2026/bob-cli-2"]
    assert _rows(h) == {
        "bob-cli-1": ("done/bob_done.md#^t1", 1),
        "bob-cli-2": ("bob.md#^t1", 1),
    }
    bead = h.beads.get("bob-cli-2")
    assert bead.derives_from is None and "previous_run" not in bead.fields
    assert "next" not in h.vault.claims["bob-cli-1"]


def test_a_claim_of_a_task_that_bob_gives_the_freed_id(h: ClaimHarness) -> None:
    new = _reused(h, block_id=None)
    at = h.vault.locator("bob.md", new)
    env = _second_worker(h)
    assert h.claim(at, env=env, dry_run=True).reason == "would_attach"
    result = h.claim(at, env=env)
    assert new.block_id == "t1"
    assert result.status == "attached" and result.bead_id == "bob-cli-2"
    assert _rows(h)["bob-cli-2"] == ("bob.md#^t1", 1)
    assert h.beads.get("bob-cli-2").derives_from is None


def test_an_agent_at_work_on_the_moved_task_cannot_claim_the_new_one(
    h: ClaimHarness,
) -> None:
    _reused(h, at_work=True)
    for dry_run in (True, False):
        result = h.claim("bob.md#^t1", dry_run=dry_run)
        assert (result.status, result.reason) == ("conflict", "worker_already_attached")
    assert h.beads.creates() == 1


def test_a_swarm_at_work_on_the_moved_task_cannot_claim_the_new_one(
    h: ClaimHarness,
) -> None:
    (old,) = h.vault.add("bob.md", tagged("Compare editors", block_id="t1"))
    h.setup_swarm(agent="research.s1.cdx", generation="G1")
    first = h.claim("bob.md#^t1", source="macro")
    assert first.lead_agent == "research.s1.final"
    h.vault.claims["bob-cli-1"]["task"] = h.vault.archive(old)
    h.vault.add("bob.md", tagged("Compare shells", block_id="t1"))
    h.setup_swarm(agent="research.s1.plan", generation="G1")
    for dry_run in (True, False):
        result = h.claim("bob.md#^t1", source="macro", dry_run=dry_run)
        assert (result.status, result.reason) == ("conflict", "worker_already_attached")
        # Its old claim is another task's, so it does not choose the owner here.
        assert result.lead_agent == "research.s1.plan"


def test_a_retry_finishes_the_draft_that_an_older_claim_left(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = _reused(h)
    env = _second_worker(h)
    _left_over(h, monkeypatch, env)
    before = _rows(h)
    assert h.claim("bob.md#^t1", env=env, dry_run=True).bead_id == "bob-cli-2"
    assert _rows(h) == before

    claim, superseded = h.vault.claim, []

    def bind(**kwargs: Any) -> Any:
        superseded.append(kwargs["supersedes"])
        return claim(**kwargs)

    monkeypatch.setattr(h.vault, "claim", bind)
    result = h.claim("bob.md#^t1", env=env)
    assert result.status == "attached" and result.bead_id == "bob-cli-2"
    assert superseded == [None] and h.beads.creates() == 2
    assert new.links == ["agents/2026/bob-cli-2"]
    assert _rows(h) == {
        "bob-cli-1": ("done/bob_done.md#^t1", 1),
        "bob-cli-2": ("bob.md#^t1", 2),
    }


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("retry", [True, False])
def test_a_claim_says_when_the_old_run_cannot_make_way(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch, retry: bool, dry_run: bool
) -> None:
    _reused(h)
    env = _second_worker(h)
    if retry:
        _left_over(h, monkeypatch, env)
    with open_ledger(h.env, clock=h.clock) as ledger:
        old = ledger.request_for_bead("bob-cli-1")
        assert old is not None
        ledger.reserve_attached(
            anchor="done/bob_done.md#^t1",
            block_id="t1",
            residence="done/bob_done.md",
            intent_digest="x",
            destination=old.destination,
            visibility="private",
            claim_source="cli",
            worker_agent="worker-3",
            worker_run="run-3",
        )
    before, creates, writes = _rows(h), h.beads.creates(), h.vault.writes()
    result = h.claim("bob.md#^t1", env=env, dry_run=dry_run)
    assert (result.status, result.reason) == ("conflict", "block_id_reused")
    assert "another block ID" in (result.hint or "")
    assert _rows(h) == before
    assert h.beads.creates() == creates and h.vault.writes() == writes


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_tripped_ledger_moves_nothing(h: ClaimHarness, dry_run: bool) -> None:
    _reused(h)
    with open_ledger(h.env, clock=h.clock) as ledger:
        ledger.trip("incident")
    before = _rows(h)
    result = h.claim("bob.md#^t1", env=_second_worker(h), dry_run=dry_run)
    assert result.reason == "dispatch_tripped" and _rows(h) == before


def test_a_claim_passes_on_why_bob_cannot_read_the_old_run(
    h: ClaimHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reused(h)
    env = _second_worker(h)
    before = _rows(h)
    for code, exit_code in (("invalid_config", 2), ("lock_busy", 1)):

        def show(_stem: str, code: str = code, exit_code: int = exit_code) -> Any:
            raise h.vault._error("show", code, "no", exit=exit_code)

        monkeypatch.setattr(h.vault, "show_agent", show)
        if exit_code == 2:
            assert h.claim("bob.md#^t1", env=env).reason == code
        else:
            with pytest.raises(BobCommandError):
                h.claim("bob.md#^t1", env=env)
    assert _rows(h) == before and h.beads.creates() == 1
