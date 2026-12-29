"""The #bob macro's steps, run against the fake bob."""

from __future__ import annotations

import io
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bob_sase import journal, macro_steps
from bob_sase.config import parse_config
from bob_sase.ledger import ledger_path
from bob_sase.macro_steps import (
    FAILED_EVENT,
    bind_step,
    failure_step,
    normalize_locator,
    record_step,
)
from bob_sase.sase_client import SaseProject
from bob_sase.visibility import StoreVisibility
from fakes.fake_agents import FakeAgents
from fakes.fake_beads import FakeBeads
from fakes.fake_bob import FakeBob, fixture_json, v3_envelope
from fakes.fake_vault import FakeVault, calls_of, tagged, waits_on
from fakes.mail import MAIL_WORDS, gmail_task, leaked, request_envelope
from fakes.sase_data import PROJECTS

RUN = "20261214183300"
DONE = (
    "Fixed.\n\n```bob-return\noutcome: done\nsummary: Pictures copy into img/\n"
    "verify: Run bob gkeep pull\nevidence:\n  - abc1234\n```\n"
)

Launch = Callable[..., Path]


@pytest.fixture
def launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_config: Any) -> Launch:
    """Point the SASE launch env at a fresh artifacts dir with agent_meta.json."""

    def setup(
        name: str | None = "bob-cli-k3",
        *,
        env_name: bool = True,
        clan: str | None = None,
        tribe: str | None = None,
        run: str = RUN,
        members: list[str] | None = None,
    ) -> Path:
        artifacts = tmp_path / "artifacts" / run
        artifacts.mkdir(parents=True, exist_ok=True)
        meta: dict[str, Any] = {"model": "opus"}
        if name is not None:
            meta["name"] = name
        if clan is not None:
            meta["agent_clan"] = clan
        if tribe is not None:
            meta["clan_tribe"] = tribe
        if members is not None:
            meta["agent_clan_members"] = members
        (artifacts / "agent_meta.json").write_text(json.dumps(meta))
        monkeypatch.setenv("SASE_ARTIFACTS_DIR", str(artifacts))
        monkeypatch.setenv(
            "SASE_AGENT_PROJECT_FILE",
            "/p/gh_bobs-org__bob-cli/gh_bobs-org__bob-cli.sase",
        )
        if env_name and name is not None:
            monkeypatch.setenv("SASE_AGENT_NAME", name)
        else:
            monkeypatch.delenv("SASE_AGENT_NAME", raising=False)
        return artifacts

    return setup


def _run(step: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any) -> Any:
    """Run a step, check it printed exactly its payload, and return both."""
    out = io.StringIO()
    payload = step(*args, out=out, **kwargs)
    assert out.getvalue().count("\n") == 1
    assert json.loads(out.getvalue()) == payload
    return payload


def _entries() -> list[journal.JournalEntry]:
    return journal.read()


def _bob_calls(fake: FakeBob) -> list[list[str]]:
    return [argv[:2] for argv in fake.argvs()]


# --------------------------------------------------------------------------- #
# bind_step
# --------------------------------------------------------------------------- #


def test_bind_binds_and_quotes_the_task(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern()
    launch()

    payload = _run(bind_step, "bob:gkeep-images")

    assert payload["bound"] is True
    assert payload["agent"] == "bob-cli-k3"
    assert payload["stem"] == "bob-cli-k3"
    assert payload["run"] == RUN
    assert payload["locator"] == "bob.md#^gkeep-images"
    assert payload["reason"] == "bound"
    assert "links this agent as 🤖 bob-cli-k3" in payload["prompt"]
    assert "```bob-return" in payload["prompt"]
    assert fake_bob.argvs() == [
        ["agents", "requests", "--task", "bob:gkeep-images", "-f", "json"],
        [
            "agents",
            "bind",
            "--task",
            "bob.md#^gkeep-images",
            "--agent",
            "bob-cli-k3",
            "--expect",
            "234ada6d5833",
            "--run",
            RUN,
            "--model",
            "opus",
            "--project",
            "bob-cli",
            "-f",
            "json",
        ],
    ]
    (entry,) = _entries()
    assert (entry.step, entry.level, entry.code) == ("bind", "ok", "bound")
    assert entry.message == "bound as bob-cli-k3 · lane ready -> in_progress"


@pytest.mark.parametrize("bound", [True, False])
def test_only_a_bound_agent_hears_about_the_todos(
    fake_bob: FakeBob, launch: Launch, bound: bool
) -> None:
    fake_bob.modern()
    answer = v3_envelope(fixture_json("agents_requests_task_migrated.json"))
    answer["request"]["todo_count"] = 2
    fake_bob.respond(["agents", "requests", "--task"], json_data=answer)
    launch("bob-cli-k3" if bound else None, env_name=bound)

    payload = _run(bind_step, "bob:gkeep-images")

    assert payload["bound"] is bound
    assert "Fix images from Google Keep!" in payload["prompt"]
    rule = "This task still has 2 TODOs. Treat each as an open question"
    assert payload["prompt"].count(rule) == int(bound)


def test_bind_notes_that_the_task_still_waits_for_another(
    fake_bob: FakeBob, launch: Launch
) -> None:
    waits = [waits_on("waiting", "agent_active"), waits_on("finished", "landed")]
    fake_bob.modern().requests_v4(waits, task=True)
    launch()

    payload = _run(bind_step, "bob:gkeep-images")

    assert payload["bound"] is True
    assert payload["reason"] == "bound · still waits for 1 other task"
    assert _entries()[-1].message == (
        "bound as bob-cli-k3 · lane ready -> in_progress · still waits for 1 other task"
    )

    fake_bob.respond(["agents", "bind"], fixture="agents_bind_replay.json")
    assert _run(bind_step, "bob:gkeep-images")["reason"] == "already bound (replay)"


def test_bind_waits_for_a_logged_run_that_may_still_work(
    fake_bob: FakeBob, launch: Launch
) -> None:
    from fakes.fake_bob import fixture_json, v4_envelope

    wire = v4_envelope(fixture_json("agents_requests_task_v2.json"))
    request = wire["request"]
    request["logged_runs"] = [
        {
            "stem": "bob-cli-7",
            "agent": "bob-cli-7",
            "bead": "bob-cli-7",
            "owner": "apollo",
            "logged_at": "2026-12-24T17:30:00+00:00",
            "log_settled_at": None,
            "logged_state": "failed",
            "evidence": [],
        }
    ]
    fake_bob.modern().respond(["agents", "requests", "--task"], stdout=json.dumps(wire))
    launch()
    payload = _run(bind_step, "bob:gkeep-images")
    assert payload["bound"] is False
    assert "waiting for bob-cli-7 to stop on apollo" in payload["reason"]
    assert _entries()[-1].code == "run_stopping"
    assert not any(argv[:2] == ["agents", "bind"] for argv in fake_bob.argvs())

    # An agent that is on the line already goes on.
    request["agent_links"] = [{"target": "agents/2026/bob-cli-k3"}]
    fake_bob.respond(["agents", "requests", "--task"], stdout=json.dumps(wire))
    assert _run(bind_step, "bob:gkeep-images")["bound"] is True


def test_bind_replay_is_reported(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern().respond(["agents", "bind"], fixture="agents_bind_replay.json")
    launch()
    payload = _run(bind_step, "bob:gkeep-images")
    assert payload["bound"] is True
    assert payload["reason"] == "already bound (replay)"


def test_bind_names_the_link_it_replaced(fake_bob: FakeBob, launch: Launch) -> None:
    from fakes.fake_bob import fixture_json

    replaced = fixture_json("agents_bind.json")
    replaced["replaced"] = "sase-x7"
    fake_bob.modern().respond(["agents", "bind"], stdout=json.dumps(replaced))
    launch()
    assert _run(bind_step, "bob:gkeep-images")["reason"] == "bound, replacing sase-x7"


def test_agent_name_falls_back_to_agent_meta(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern()
    launch(env_name=False)
    payload = _run(bind_step, "bob:gkeep-images")
    assert payload["bound"] is True
    assert fake_bob.argvs()[1][5] == "bob-cli-k3"


def test_no_agent_name_runs_unbound(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern()
    launch(name=None)
    payload = _run(bind_step, "bob:gkeep-images")
    assert payload["bound"] is False
    assert payload["reason"].startswith("no agent name")
    assert "Fix images from Google Keep!" in payload["prompt"]
    assert _bob_calls(fake_bob) == [["agents", "requests"]]
    assert _entries()[-1].code == "no_agent_name"


@pytest.mark.parametrize(
    ("setup", "code", "snapshot"),
    [
        # bob missing: nothing answers on PATH.
        (lambda fake: fake.path.unlink(), "bob_missing", False),
        # an old bob without `bob agents`.
        (lambda fake: fake.legacy(), "bob_too_old", False),
        # the vault is absent.
        (
            lambda fake: fake.respond(
                ["agents", "requests"],
                stdout=json.dumps(
                    {
                        "ok": False,
                        "schema_version": 1,
                        "error": {"code": "vault_missing", "message": "no vault"},
                    }
                ),
                exit=2,
            ),
            "vault_missing",
            False,
        ),
        # a bad locator.
        (
            lambda fake: fake.respond(
                ["agents", "requests"], fixture="error_invalid_locator.json", exit=2
            ),
            "invalid_locator",
            False,
        ),
        # the task is closed: readable, but bind refuses.
        (
            lambda fake: fake.modern().respond(
                ["agents", "bind"], fixture="error_task_closed.json", exit=2
            ),
            "task_closed",
            True,
        ),
        # bob answers garbage.
        (
            lambda fake: fake.respond(["agents", "requests"], stdout="{not json"),
            "contract",
            False,
        ),
    ],
)
def test_bind_failures_never_block_the_launch(
    fake_bob: FakeBob,
    launch: Launch,
    setup: Callable[[FakeBob], object],
    code: str,
    snapshot: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup(fake_bob)
    if code == "bob_missing":
        monkeypatch.setenv("PATH", str(fake_bob.bin_dir))
    launch()

    payload = _run(bind_step, "bob:gkeep-images")

    assert payload["bound"] is False
    assert payload["stem"] == payload["run"] == ""
    assert payload["prompt"].startswith("### Bob task")
    assert "bob-return" not in payload["prompt"]
    assert ("Fix images from Google Keep!" in payload["prompt"]) is snapshot
    if not snapshot:
        assert "bob could not read the task" in payload["prompt"]
    entry = _entries()[-1]
    assert (entry.step, entry.level, entry.code) == ("bind", "error", code)
    assert entry.hint
    assert entry.locator


def test_bind_retries_once_when_the_block_just_changed(
    fake_bob: FakeBob, launch: Launch
) -> None:
    fake_bob.modern().respond_sequence(
        ["agents", "bind"],
        [
            {"fixture": "error_digest_mismatch.json", "exit": 3},
            {"fixture": "agents_bind.json"},
        ],
    )
    launch()
    payload = _run(bind_step, "bob:gkeep-images")
    assert payload["bound"] is True
    assert _bob_calls(fake_bob) == [
        ["agents", "requests"],
        ["agents", "bind"],
        ["agents", "requests"],
        ["agents", "bind"],
    ]


def test_bind_gives_up_after_one_retry(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern().respond(
        ["agents", "bind"], fixture="error_digest_mismatch.json", exit=3
    )
    launch()
    payload = _run(bind_step, "bob:gkeep-images")
    assert payload["bound"] is False
    assert len([c for c in _bob_calls(fake_bob) if c == ["agents", "bind"]]) == 2
    assert _entries()[-1].code == "digest_mismatch"


def test_bind_retry_stops_when_the_task_vanishes(
    fake_bob: FakeBob, launch: Launch
) -> None:
    fake_bob.modern()
    fake_bob.respond_sequence(
        ["agents", "requests", "--task"],
        [
            {
                "json_data": v3_envelope(
                    fixture_json("agents_requests_task_migrated.json")
                )
            },
            {"fixture": "error_task_not_found.json", "exit": 2},
        ],
    )
    fake_bob.respond(["agents", "bind"], fixture="error_digest_mismatch.json", exit=3)
    launch()
    assert _run(bind_step, "bob:gkeep-images")["bound"] is False
    assert _entries()[-1].code == "task_not_found"


@pytest.mark.parametrize(
    ("clan", "tribe", "listed"),
    [
        ("research.6t", "research", False),
        ("research.6t", None, False),
        ("dev-7.2", "research", False),
        ("dev-7.2", None, True),
        ("km", "research", False),
        ("km", None, True),
    ],
)
def test_a_research_swarm_binds_exactly_once(
    fake_bob: FakeBob, launch: Launch, clan: str, tribe: str | None, listed: bool
) -> None:
    fake_bob.modern()
    members = [
        f"{clan}.{name}" for name in ("cdx", "cld", "grk", "mus", "final", "linker")
    ]
    bound = []
    for index, member in enumerate(members):
        launch(
            member,
            clan=clan,
            tribe=tribe,
            run=f"2026121418330{index}",
            members=members if listed else None,
        )
        payload = _run(bind_step, "bob:gkeep-images")
        if payload["bound"]:
            bound.append(payload["agent"])
        assert "Fix images from Google Keep!" in payload["prompt"]
    assert bound == [f"{clan}.final"]
    binds = [argv for argv in fake_bob.argvs() if argv[:2] == ["agents", "bind"]]
    assert len(binds) == 1
    assert binds[0][5] == f"{clan}.final"
    skipped = [entry for entry in _entries() if entry.code == "fanout_member"]
    assert len(skipped) == 5
    assert all(entry.level == "info" for entry in skipped)


@pytest.mark.parametrize("enforced_off_writer", [False, True])
def test_a_planning_swarm_binds_exactly_once_through_its_planner(
    fake_bob: FakeBob,
    launch: Launch,
    monkeypatch: pytest.MonkeyPatch,
    enforced_off_writer: bool,
) -> None:
    """Both legacy bind paths follow the claim engine's owner rule."""
    from bob_sase.claim import ClaimResult

    if enforced_off_writer:
        monkeypatch.setattr(macro_steps, "_enforcement_enabled", lambda *_a: True)
        monkeypatch.setattr(
            "bob_sase.claim.claim_for_running_agent",
            lambda *_a, **_k: ClaimResult(status="skipped", reason="not_writer"),
        )
    fake_bob.modern()
    clan = "research.6t"
    members = [f"{clan}.{name}" for name in ("cdx", "final", "linker", "plan")]
    bound = []
    for index, member in enumerate(members):
        launch(
            member,
            clan=clan,
            tribe="research",
            run=f"2026121418330{index}",
            members=members,
        )
        # The planner is known from the launch, before any index sees it.
        payload = _run(bind_step, "bob:gkeep-images", agents=FakeAgents())
        if payload["bound"]:
            bound.append(payload["agent"])
    assert bound == [f"{clan}.plan"]
    skipped = [entry for entry in _entries() if entry.code == "fanout_member"]
    assert len(skipped) == 3
    assert all("its planner research.6t.plan binds" in e.message for e in skipped)


def test_a_legacy_bind_stays_fail_open_when_the_planner_lookup_is_unavailable(
    fake_bob: FakeBob, launch: Launch
) -> None:
    fake_bob.modern()
    clan = "research.6t"
    launch(f"{clan}.final", clan=clan, tribe="research")
    payload = _run(bind_step, "bob:gkeep-images", agents=FakeAgents(unavailable=True))
    assert payload["bound"] is True and payload["agent"] == f"{clan}.final"


@pytest.mark.parametrize(
    ("agent", "clan", "tribe"),
    [
        ("beads-2.land", "beads-2", "epic"),
        ("dev-7.1.2", "dev-7.1", "epic"),  # planned by the swarm dev-7
        ("triage.4", "triage", "chop"),
    ],
)
def test_an_epic_or_chop_clan_member_binds(
    fake_bob: FakeBob, launch: Launch, agent: str, clan: str, tribe: str
) -> None:
    fake_bob.modern()
    launch(agent, clan=clan, tribe=tribe)
    payload = _run(bind_step, "bob:gkeep-images")
    assert payload["bound"] is True
    assert payload["agent"] == agent
    binds = [argv for argv in fake_bob.argvs() if argv[:2] == ["agents", "bind"]]
    assert len(binds) == 1
    assert binds[0][binds[0].index("--agent") + 1] == agent
    assert not any(entry.code == "fanout_member" for entry in _entries())


def test_empty_locator(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern()
    launch()
    payload = _run(bind_step, "  ")
    assert payload["bound"] is False
    assert fake_bob.argvs() == []
    assert _entries()[-1].code == "invalid_locator"


def test_an_unexpected_crash_still_prints_a_payload(
    fake_bob: FakeBob, launch: Launch, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bob.modern()
    launch()

    def boom(*_args: object, **_kwargs: object) -> object:
        print("noise that must not reach stdout")
        raise RuntimeError("kaboom")

    monkeypatch.setattr(macro_steps, "resolve_launch", boom)
    payload = _run(bind_step, "bob:gkeep-images")
    assert payload["bound"] is False
    assert "kaboom" in payload["reason"]
    assert "sase-bob error: kaboom" in payload["prompt"]

    monkeypatch.setattr(macro_steps, "_bind_crash", boom)
    assert _run(bind_step, "bob:x")["reason"] == "sase-bob error"


def test_bind_step_prints_to_stdout_by_default(
    fake_bob: FakeBob, launch: Launch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    launch()
    payload = bind_step("bob:gkeep-images")
    assert json.loads(capsys.readouterr().out) == payload


@pytest.mark.parametrize(
    ("raw", "locator"),
    [
        ("bob:gkeep-images", "bob:gkeep-images"),
        (" `[[bob#^gkeep-images]]` ", "[[bob#^gkeep-images]]"),
        ("![[bob#^gkeep-images|x]]", "[[bob#^gkeep-images|x]]"),
        ("bob#^gkeep-images", "bob#^gkeep-images"),
        ("a\nb", ""),
        ("", ""),
    ],
)
def test_normalize_locator(raw: str, locator: str) -> None:
    assert normalize_locator(raw) == locator


# --------------------------------------------------------------------------- #
# record_step
# --------------------------------------------------------------------------- #


def _update_call(fake: FakeBob) -> dict[str, Any]:
    (call,) = [c for c in fake.calls() if c["argv"][:2] == ["agents", "update"]]
    return call


def test_record_review_with_evidence(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern()
    launch()
    payload = _run(
        record_step, stem="bob-cli-k3", run=RUN, locator="bob.md#^x", response=DONE
    )
    assert payload == {"recorded": True, "state": "review", "reason": ""}
    call = _update_call(fake_bob)
    argv = call["argv"]
    assert argv[:6] == ["agents", "update", "--agent", "bob-cli-k3", "--run", RUN]
    assert argv[argv.index("--state") + 1] == "review"
    assert argv[argv.index("--outcome") + 1] == "done"
    assert argv[argv.index("--summary") + 1] == "Pictures copy into img/"
    assert argv[argv.index("--verify") + 1] == "Run bob gkeep pull"
    assert "--event" not in argv
    assert call["evidence"] == ["abc1234"]
    assert _entries()[-1].message == "recorded review"


def test_record_without_a_block_is_review_thin(
    fake_bob: FakeBob, launch: Launch
) -> None:
    fake_bob.modern()
    launch()
    payload = _run(record_step, stem="bob-cli-k3", run=RUN, response="Done!")
    assert payload == {
        "recorded": True,
        "state": "review_thin",
        "reason": "no return block",
    }
    argv = _update_call(fake_bob)["argv"]
    assert argv[argv.index("--event") + 1] == "no return block"
    for flag in ("--outcome", "--summary", "--verify", "--evidence-json"):
        assert flag not in argv


def test_record_declined_and_no_evidence(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern()
    launch()
    declined = "```bob-return\noutcome: declined\nno_evidence: out of scope\n```"
    assert (
        _run(record_step, stem="s", run=RUN, response=declined)["state"] == "declined"
    )
    assert _update_call(fake_bob)["evidence"] == {"no_evidence": "out of scope"}


def test_record_skips_an_unbound_agent(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern()
    launch()
    payload = _run(record_step, stem="", run="", response=DONE)
    assert payload["recorded"] is False
    assert fake_bob.argvs() == []


def test_record_failure_is_journaled(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern().respond(
        ["agents", "update"], fixture="error_note_missing.json", exit=2
    )
    launch()
    payload = _run(record_step, stem="nobody", run=RUN, response=DONE)
    assert payload["recorded"] is False
    assert payload["state"] == "review"
    entry = _entries()[-1]
    assert (entry.step, entry.level, entry.code) == (
        "record",
        "error",
        "agent_note_missing",
    )
    assert entry.agent == "nobody"
    assert entry.hint is not None and "sase bob refresh" in entry.hint


def test_record_crash_falls_back(
    fake_bob: FakeBob, launch: Launch, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch()

    def boom(_response: object) -> object:
        raise RuntimeError("parse bug")

    monkeypatch.setattr(macro_steps, "read_return", boom)
    payload = _run(record_step, stem="s", run=RUN, response=DONE)
    assert payload == {
        "recorded": False,
        "state": "",
        "reason": "sase-bob error: parse bug",
    }
    assert _entries()[-1].code == "internal_error"


# --------------------------------------------------------------------------- #
# failure_step (the finally step)
# --------------------------------------------------------------------------- #


def test_failure_marks_the_note_failed(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern()
    launch()
    payload = _run(failure_step, stem="bob-cli-k3", run=RUN, returned=False)
    assert payload == {"recorded": True, "state": "failed", "reason": FAILED_EVENT}
    argv = _update_call(fake_bob)["argv"]
    assert argv[argv.index("--state") + 1] == "failed"
    assert argv[argv.index("--event") + 1] == FAILED_EVENT
    assert _entries()[-1].level == "info"


def test_failure_does_nothing_after_a_return(fake_bob: FakeBob, launch: Launch) -> None:
    fake_bob.modern()
    launch()
    payload = _run(failure_step, stem="bob-cli-k3", run=RUN, returned=True)
    assert payload["recorded"] is False
    assert payload["reason"] == "the agent returned"
    assert fake_bob.argvs() == []
    assert _run(failure_step, stem="", run="")["reason"] == "the agent was not bound"


def test_failure_leaves_a_suspended_run_alone(
    fake_bob: FakeBob, launch: Launch
) -> None:
    fake_bob.modern()
    artifacts = launch()
    (artifacts / "workflow_state.json").write_text('{"status": "waiting_hitl"}')
    payload = _run(failure_step, stem="bob-cli-k3", run=RUN)
    assert payload["recorded"] is False
    assert fake_bob.argvs() == []
    assert _entries()[-1].code == "suspended"
    (artifacts / "workflow_state.json").write_text("{broken")
    assert _run(failure_step, stem="bob-cli-k3", run=RUN)["recorded"] is True


def test_failure_update_error_is_journaled(
    fake_bob: FakeBob, launch: Launch, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bob.path.unlink()
    monkeypatch.setenv("PATH", str(fake_bob.bin_dir))
    launch()
    payload = _run(failure_step, stem="bob-cli-k3", run=RUN)
    assert payload["recorded"] is False
    entry = _entries()[-1]
    assert (entry.step, entry.code) == ("failure", "bob_missing")


def test_failure_without_artifacts_dir(
    fake_bob: FakeBob, monkeypatch: pytest.MonkeyPatch, use_config: Any
) -> None:
    fake_bob.modern()
    monkeypatch.delenv("SASE_ARTIFACTS_DIR", raising=False)
    assert _run(failure_step, stem="s", run=RUN, env=dict(os.environ))["recorded"]


# --------------------------------------------------------------------------- #
# bind_step through the claim engine (enforcement on -> origin: dispatch)
# --------------------------------------------------------------------------- #


class _ClaimDirectory:
    """Project routing for claim-engine macro tests (mirrors test_claim)."""

    def __init__(self) -> None:
        self.projects_list = [
            SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)
        ]
        self.stores: dict[str, StoreVisibility] = {}

    def projects(self) -> list[SaseProject]:
        return self.projects_list

    def visibility(self, project: SaseProject) -> StoreVisibility:
        return self.stores.get(project.name, StoreVisibility("o/r", "private", "gh"))


class _MacroClaimHarness:
    """Drive ``bind_step`` through ``claim_for_running_agent`` against fakes."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.vault = FakeVault(project="bob-cli")
        self.beads = FakeBeads()
        self.directory = _ClaimDirectory()
        self.agents = FakeAgents()
        self.root = tmp_path
        self.monkeypatch = monkeypatch
        self.block: dict[str, Any] = {
            "enforcement": {"enabled": True},
            "modes": {"plan": True, "research": True},
            "research": {"linker": True},
            "dispatch": {"enabled": False},
        }
        self.run_as("bob-cli-k3")

    def run_as(
        self,
        agent: str,
        *,
        clan: str | None = None,
        tribe: str | None = None,
        run: str = RUN,
        members: list[str] | None = None,
    ) -> Path:
        artifacts = self.root / "artifacts" / f"{agent}-{run}"
        artifacts.mkdir(parents=True, exist_ok=True)
        meta: dict[str, Any] = {"name": agent, "model": "opus"}
        if clan is not None:
            meta["agent_clan"] = clan
        if tribe is not None:
            meta["clan_tribe"] = tribe
        if members is not None:
            meta["agent_clan_members"] = members
        (artifacts / "agent_meta.json").write_text(json.dumps(meta))
        self.agents.seed(agent, artifacts_dir=artifacts, is_live=True)
        self.monkeypatch.setenv("SASE_ARTIFACTS_DIR", str(artifacts))
        self.monkeypatch.setenv("SASE_AGENT_NAME", agent)
        self.monkeypatch.setenv(
            "SASE_AGENT_PROJECT_FILE",
            "/p/gh_bobs-org__bob-cli/gh_bobs-org__bob-cli.sase",
        )
        self.monkeypatch.setenv("HOSTNAME", "athena")
        for key in (
            "SASE_BEAD_ID",
            "SASE_PHASE_BEAD_ID",
            "SASE_EPIC_BEAD_ID",
            "SASE_NATIVE_HELPER",
        ):
            self.monkeypatch.delenv(key, raising=False)
        return artifacts

    @property
    def config(self):  # type: ignore[no-untyped-def]
        return parse_config(self.block, source="test")

    def bind(self, artifacts_dir: Path, bead_id: str, *, env: Any = None) -> bool:
        from bob_sase.sase_api import TurnBeadConflictError

        meta = dict(json.loads((artifacts_dir / "agent_meta.json").read_text()))
        existing = meta.get("bead_id")
        if existing and existing != bead_id:
            raise TurnBeadConflictError("bind_turn_bead", RuntimeError("conflict"))
        if existing == bead_id:
            return False
        meta["bead_id"] = bead_id
        (artifacts_dir / "agent_meta.json").write_text(json.dumps(meta))
        return True

    def bind_step(self, locator: str, **kwargs: Any) -> Any:
        return _run(
            bind_step,
            locator,
            client=self.vault,
            config=self.config,
            directory=self.directory,
            beads=self.beads,
            agents=self.agents,
            bind_bead=self.bind,
            **kwargs,
        )

    def read_meta(self, agent: str, run: str = RUN) -> dict[str, Any]:
        path = self.root / "artifacts" / f"{agent}-{run}" / "agent_meta.json"
        return dict(json.loads(path.read_text(encoding="utf-8")))


@pytest.fixture
def claim_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _MacroClaimHarness:
    return _MacroClaimHarness(tmp_path, monkeypatch)


def test_bind_claims_through_the_engine_on_the_writer_host(
    claim_harness: _MacroClaimHarness,
) -> None:
    claim_harness.vault.add("bob.md", tagged("Pictures copy", block_id="t1"))

    payload = claim_harness.bind_step("bob.md#^t1")

    assert payload["bound"] is True
    assert payload["origin"] == "dispatch"
    assert payload["bead_id"] == "bob-cli-1"
    assert payload["mode"] == "direct"
    assert payload["run"] == f"bob-cli-k3-{RUN}"
    assert "Pictures copy" in payload["prompt"]
    assert "Attached bead: bob-cli-1" in payload["prompt"]
    assert "sase bead return bob-cli-1" in payload["prompt"]
    assert "```bob-return" not in payload["prompt"]
    assert claim_harness.read_meta("bob-cli-k3")["bead_id"] == "bob-cli-1"
    assert calls_of(claim_harness.vault, "bind") == []
    assert _entries()[-1].code == "attached"


def test_a_claimed_task_that_still_waits_is_noted_once(
    claim_harness: _MacroClaimHarness,
) -> None:
    claim_harness.vault.wait_labels = ("starts after",)
    waits = [waits_on("not_started", "no_agent")]
    claim_harness.vault.add(
        "bob.md", tagged("Pictures copy", block_id="t1", waits_for=waits)
    )

    reasons = [claim_harness.bind_step("bob.md#^t1")["reason"] for _ in range(2)]

    assert reasons == [
        "attached · still waits for 1 other task",
        "already attached (replay)",
    ]
    assert _entries()[0].message == (
        "attached to bob-cli-1 · still waits for 1 other task"
    )


TWO_TODOS = "This task still has 2 TODOs. Treat each as an open question"


def test_a_claimed_task_tells_its_agent_about_the_todos(
    claim_harness: _MacroClaimHarness,
) -> None:
    claim_harness.vault.add(
        "bob.md", tagged("Pictures copy", block_id="t1", todo_count=2)
    )

    for _ in ("attached", "replayed"):
        payload = claim_harness.bind_step("bob.md#^t1")
        assert payload["origin"] == "dispatch"
        assert payload["prompt"].count(TWO_TODOS) == 1

    (bead,) = claim_harness.beads.all()
    assert bead.description.count(TWO_TODOS) == 1


def test_bind_replay_is_already_attached(
    claim_harness: _MacroClaimHarness,
) -> None:
    claim_harness.vault.add("bob.md", tagged("Pictures copy", block_id="t1"))

    first = claim_harness.bind_step("bob.md#^t1")
    second = claim_harness.bind_step("bob.md#^t1")

    assert second["bound"] is True
    assert second["origin"] == "dispatch"
    assert second["bead_id"] == first["bead_id"] == "bob-cli-1"
    assert second["reason"] == "already attached (replay)"
    assert claim_harness.beads.creates() == 1


def test_off_writer_degrades_fail_open_to_epic1_bind(
    claim_harness: _MacroClaimHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim_harness.vault.add("bob.md", tagged("Pictures copy", block_id="t1"))
    claim_harness.vault.writer_ok = False
    seen: dict[str, Any] = {}

    def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen["args"] = args
        return {
            "bound": True,
            "origin": "bind",
            "agent": "bob-cli-k3",
            "stem": "bob-cli-k3",
            "run": RUN,
            "locator": "bob.md#^t1",
            "bead_id": "",
            "mode": "auto",
            "reason": "bound",
            "prompt": "fallback",
        }

    monkeypatch.setattr(macro_steps, "_bind_epic1", spy)
    payload = claim_harness.bind_step("bob.md#^t1")

    assert payload["origin"] == "bind"
    assert seen["args"][0] == "bob.md#^t1"
    assert _entries()[-1].code == "not_writer"
    assert [call[0] for call in claim_harness.vault.calls] == [
        "requests",
        "anchor",
    ]
    assert calls_of(claim_harness.vault, "claim") == []
    assert claim_harness.beads.creates() == 0
    assert not ledger_path(dict(os.environ)).exists()


def test_claim_refusal_falls_back_to_an_unbound_prompt(
    claim_harness: _MacroClaimHarness,
) -> None:
    claim_harness.vault.add(
        "sase.md", tagged("Other project", block_id="s1"), project="sase"
    )

    payload = claim_harness.bind_step("sase.md#^s1")

    assert payload["bound"] is False
    assert payload["origin"] == "bind"
    assert "Other project" in payload["prompt"]
    assert "```bob-return" not in payload["prompt"]
    assert calls_of(claim_harness.vault, "bind") == []
    assert calls_of(claim_harness.vault, "claim") == []
    assert claim_harness.beads.creates() == 0
    assert "bead_id" not in claim_harness.read_meta("bob-cli-k3")
    assert _entries()[-1].code == "project_mismatch"


def test_research_swarm_claims_once_for_the_lead(
    claim_harness: _MacroClaimHarness,
) -> None:
    claim_harness.vault.add(
        "bob.md", tagged("Swarm report", block_id="t1", todo_count=2)
    )
    clan = "research.s1"
    cdx = claim_harness.run_as(f"{clan}.cdx", clan=clan, tribe="research")
    final = claim_harness.run_as(f"{clan}.final", clan=clan, tribe="research")
    linker = claim_harness.run_as(f"{clan}.linker", clan=clan, tribe="research")

    claim_harness.run_as(f"{clan}.cdx", clan=clan, tribe="research")
    early = claim_harness.bind_step("bob.md#^t1", env=dict(os.environ))
    assert early["bound"] is True
    assert early["origin"] == "dispatch"
    assert early["mode"] == "research"
    assert "Swarm report" in early["prompt"]
    assert "Attached bead" not in early["prompt"]
    assert TWO_TODOS not in early["prompt"]

    claim_harness.monkeypatch.setenv("SASE_ARTIFACTS_DIR", str(final))
    claim_harness.monkeypatch.setenv("SASE_AGENT_NAME", f"{clan}.final")
    final_payload = claim_harness.bind_step("bob.md#^t1", env=dict(os.environ))
    assert final_payload["reason"] == "already attached (replay)"
    assert "__final.md" in final_payload["prompt"]
    assert final_payload["prompt"].count(TWO_TODOS) == 1

    claim_harness.monkeypatch.setenv("SASE_ARTIFACTS_DIR", str(linker))
    claim_harness.monkeypatch.setenv("SASE_AGENT_NAME", f"{clan}.linker")
    linker_payload = claim_harness.bind_step("bob.md#^t1", env=dict(os.environ))
    assert "Publish canonical" in linker_payload["prompt"]
    assert linker_payload["prompt"].count(TWO_TODOS) == 1
    assert json.loads((cdx / "agent_meta.json").read_text()).get("bead_id") is None


def test_planning_swarm_claims_once_for_the_planner(
    claim_harness: _MacroClaimHarness,
) -> None:
    claim_harness.vault.add("bob.md", tagged("Swarm report", block_id="t1"))
    clan = "research.s1"
    members = [f"{clan}.{name}" for name in ("cdx", "final", "linker", "plan")]
    prompts: dict[str, str] = {}
    for member in members:
        claim_harness.run_as(member, clan=clan, tribe="research", members=members)
        payload = claim_harness.bind_step("bob.md#^t1", env=dict(os.environ))
        assert payload["bound"] is True and payload["origin"] == "dispatch"
        assert "Swarm report" in payload["prompt"]
        prompts[member] = payload["prompt"]

    owner = f"{clan}.plan"
    assert [name for name, text in prompts.items() if "Attached bead" in text] == [
        owner
    ]
    assert "No plan: when the report recommends not building" in prompts[owner]
    bound = [name for name in members if claim_harness.read_meta(name).get("bead_id")]
    assert bound == [owner]
    assert claim_harness.beads.creates() == 1
    assert claim_harness.beads.get("bob-cli-1").assignee == owner


def test_record_and_failure_steps_noop_on_dispatch(
    fake_bob: FakeBob, launch: Launch
) -> None:
    fake_bob.modern()
    launch()

    recorded = _run(record_step, stem="bob-cli-1", run=RUN, origin="dispatch")
    assert recorded == {
        "recorded": False,
        "state": "",
        "reason": "harvest owns origin: dispatch notes",
    }
    failed = _run(failure_step, stem="bob-cli-1", run=RUN, origin="dispatch")
    assert failed == {
        "recorded": False,
        "state": "",
        "reason": "harvest owns origin: dispatch notes",
    }
    assert fake_bob.argvs() == []


# --------------------------------------------------------------------------- #
# A Gmail Task's prompt never holds its email
# --------------------------------------------------------------------------- #

#: What each recorded task's title reads like in a prompt.
MAIL_TITLES = {
    "line": "[private link]",
    "child": "Pick a plumber",
    "bare": "Answer [private link]",
    "missing": "[private link] [private link]",
}


@pytest.mark.parametrize("form", MAIL_WORDS)
@pytest.mark.parametrize("bound", [True, False])
def test_a_plain_bind_hides_the_email(
    fake_bob: FakeBob, launch: Launch, form: str, bound: bool
) -> None:
    fake_bob.modern()
    fake_bob.respond(["agents", "requests", "--task"], json_data=request_envelope(form))
    if not bound:
        fake_bob.respond(["agents", "bind"], fixture="error_task_closed.json", exit=2)
    launch()
    payload = _run(bind_step, "bob:mail-task")
    assert payload["bound"] is bound and payload["origin"] == "bind"
    assert f"\n{MAIL_TITLES[form]}\n" in payload["prompt"]
    assert leaked(form, json.dumps(payload) + repr(_entries())) == []
    # A plain bind has no bead to read the email from.
    assert "sase bob mail" not in payload["prompt"]


@pytest.mark.parametrize("form", MAIL_WORDS)
def test_a_machine_that_does_not_own_the_task_hides_the_email(
    fake_bob: FakeBob, launch: Launch, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    from bob_sase.claim import ClaimResult

    monkeypatch.setattr(macro_steps, "_enforcement_enabled", lambda *_a: True)
    monkeypatch.setattr(
        "bob_sase.claim.claim_for_running_agent",
        lambda *_a, **_k: ClaimResult(status="skipped", reason="wrong_machine"),
    )
    fake_bob.modern()
    fake_bob.respond(["agents", "requests", "--task"], json_data=request_envelope(form))
    launch()
    payload = _run(bind_step, "bob:mail-task")
    assert payload["bound"] is True and payload["origin"] == "bind"
    assert f"\n{MAIL_TITLES[form]}\n" in payload["prompt"]
    assert leaked(form, json.dumps(payload)) == []


@pytest.mark.parametrize("form", MAIL_WORDS)
def test_a_refused_claim_hides_the_email(
    claim_harness: _MacroClaimHarness, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    public = StoreVisibility("o/r", "public", "gh")
    monkeypatch.setattr(claim_harness.directory, "visibility", lambda *_: public)
    (task,) = claim_harness.vault.add("bob.md", gmail_task(form))
    payload = claim_harness.bind_step(f"bob.md#^{task.block_id}")
    assert payload["bound"] is False
    assert _entries()[-1].code == "gmail_private_required"
    assert f"\n{MAIL_TITLES[form]}\n" in payload["prompt"]
    assert leaked(form, json.dumps(payload)) == []


@pytest.mark.parametrize("owner", [True, False])
def test_a_claimed_email_task_names_the_command_that_reads_it(
    claim_harness: _MacroClaimHarness, monkeypatch: pytest.MonkeyPatch, owner: bool
) -> None:
    """A swarm member that does not own the bead still has to read the email."""
    from bob_sase.claim import ClaimResult

    claim_harness.vault.add("bob.md", gmail_task("line"), tagged("Dig", block_id="d1"))

    def claim(locator: str, **_: Any) -> ClaimResult:
        return ClaimResult(
            status="attached",
            bead_id="bob-cli-1",
            locator=locator,
            delivery_instructions="OWNER RULES" if owner else None,
        )

    monkeypatch.setattr("bob_sase.claim.claim_for_running_agent", claim)
    prompt = claim_harness.bind_step("bob.md#^k7m2")["prompt"]
    assert "[private link]" in prompt and leaked("line", prompt) == []
    assert ("OWNER RULES" in prompt) is owner
    assert prompt.count("\nsase bob mail bob-cli-1\n") == int(not owner)
    # Delivery is the owner's: the others only read.
    assert "final response" not in prompt
    ordinary = claim_harness.bind_step("bob.md#^d1")["prompt"]
    assert "sase bob mail" not in ordinary
