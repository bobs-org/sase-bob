"""``sase bob status`` and ``sase bob doctor`` against the fake ``bob``."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bob_sase import __version__
from bob_sase.cli import main
from fakes.fake_bob import FakeBob

pytestmark = pytest.mark.usefixtures("use_config")

WRITE_VERBS = (["agents", "bind"], ["agents", "update"])


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    code = main(list(argv), prog="sase bob")
    return code, capsys.readouterr().out


def _json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any]:
    code, out = _run(capsys, *argv, "-f", "json")
    return code, json.loads(out)


def _assert_read_only(fake_bob: FakeBob) -> None:
    for argv in fake_bob.argvs():
        assert argv[:2] not in WRITE_VERBS, argv


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #


def test_status_with_a_modern_bob(
    fake_bob: FakeBob, vault: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    code, out = _run(capsys, "status")
    assert code == 0
    assert out.splitlines()[0] == f"sase-bob {__version__}"
    assert f"{fake_bob.path} · 0.10.0" in out
    assert "`bob agents` is available" in out
    assert "agents requests v1 · agents list v1 (bob: v1) · agents show v1" in out
    assert f"✓ {vault}" in out
    assert (
        "test config · bob_bin=bob · public_ok: 0 projects · routes: 0 overrides" in out
    )
    assert "intake off · dispatch_ok: 0 projects · private_sources: 0 notes" in out
    assert "1 agent not yet returned (running 1) · 3 agent notes" in out
    assert "✓ no #bob macro problems in 7 days" in out
    assert "sase bob doctor" not in out  # nothing to report
    # status is cheap: it never runs the vault-wide requests scan.
    assert fake_bob.argvs() == [
        ["--version"],
        ["agents", "--help"],
        ["agents", "list", "-f", "json"],
    ]


def test_no_command_means_status(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    code, out = _run(capsys)
    assert code == 0
    assert "not yet returned" in out


def test_status_json(
    fake_bob: FakeBob, vault: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    code, data = _json(capsys, "status")
    assert code == 0
    assert data["schema_version"] == 1
    assert data["command"] == "status"
    assert data["ok"] is True
    assert data["bob"] == {
        "path": str(fake_bob.path),
        "version": "0.10.0",
        "agents_available": True,
        "agents_release": "0.10.0",
    }
    assert data["vault"] == {"path": str(vault), "exists": True}
    assert data["agents"] == {
        "total": 3,
        "active": 1,
        "by_state": {"failed": 1, "review": 1, "running": 1},
    }
    assert data["requests"] is None
    contracts = {c["verb"]: c for c in data["contracts"]}
    assert contracts["agents list"] == {
        "verb": "agents list",
        "supported": [1],
        "writes": False,
        "observed": 1,
    }
    assert contracts["agents bind"]["writes"] is True
    assert contracts["agents bind"]["observed"] is None


def test_status_with_todays_bob(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.legacy()
    code, out = _run(capsys, "status")
    assert code == 0  # status informs; doctor is the gate
    assert f"⚠ {fake_bob.path} · 0.9.0+24.g2f5437d" in out
    assert "✗ this bob has no `bob agents` noun" in out
    assert "unknown (bob agents unavailable)" in out
    assert "1 problem found, 1 warning; run `sase bob doctor`." in out


def test_status_with_a_dev_build_that_has_every_verb(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.dev_build()
    code, out = _run(capsys, "status")
    assert code == 0
    assert f"✓ {fake_bob.path} · 0.9.1+17.g2a10fd6" in out
    assert "sase bob doctor" not in out  # nothing to report
    # One `bob agents --help` serves both the version and the agents checks.
    assert fake_bob.argvs() == [
        ["--version"],
        ["agents", "--help"],
        ["agents", "list", "-f", "json"],
    ]


def test_status_with_a_dev_build_missing_a_verb(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.dev_build(missing=["bind"])
    code, out = _run(capsys, "status")
    assert code == 0
    assert f"⚠ {fake_bob.path} · 0.9.1+17.g2a10fd6" in out
    assert "1 warning; run `sase bob doctor`." in out
    assert "problems found" not in out


def test_status_without_bob(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    code, out = _run(capsys, "status")
    assert code == 0
    assert "✗ not found (bob)" in out


def test_status_counts_no_active_agents(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern().respond(["agents", "list"], fixture="agents_list_empty.json")
    _, out = _run(capsys, "status")
    assert "0 agents not yet returned · 0 agent notes" in out


def test_status_shows_configured_values(
    fake_bob: FakeBob,
    use_config: Callable[[Any], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    use_config(
        {
            "public_ok": ["sase"],
            "routes": {"gkeep": "bob-cli"},
            "dispatch_ok": ["sase"],
            "private_sources": ["health"],
            "dispatch": {"enabled": True},
        }
    )
    _, out = _run(capsys, "status")
    assert "public_ok: 1 project · routes: 1 override" in out
    assert "intake on · dispatch_ok: 1 project · private_sources: 1 note" in out


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #


def test_doctor_all_clear(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    code, out = _run(capsys, "doctor")
    assert code == 0
    assert "✓ contract.agents-requests" in out
    assert "(4 tagged, 3 eligible)" in out
    assert "0 errors, 0 warnings (report-only; nothing was changed)" in out
    assert ["agents", "requests", "-f", "json"] in fake_bob.argvs()
    _assert_read_only(fake_bob)


def test_doctor_json_reports_requests(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    code, data = _json(capsys, "doctor")
    assert code == 0
    assert data["command"] == "doctor"
    assert data["requests"] == {"total": 4, "eligible": 3}
    assert {c["status"] for c in data["checks"]} == {"ok"}


def test_doctor_with_todays_bob_explains_the_fix(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.legacy()
    code, out = _run(capsys, "doctor")
    assert code == 1
    assert "⚠ bob.version" in out
    assert "older than 0.10.0" in out
    assert "✗ bob.agents" in out
    assert "hint: update bob-cli to 0.10.0 or newer" in out
    assert "1 error, 1 warning" in out
    _assert_read_only(fake_bob)


def test_doctor_passes_a_dev_build_that_has_every_verb(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.dev_build()
    code, out = _run(capsys, "doctor")
    assert code == 0
    assert "✓ bob.version" in out
    assert "0.9.1+17.g2a10fd6 (older than 0.10.0, but it ships every" in out
    assert "0 errors, 0 warnings" in out
    _assert_read_only(fake_bob)

    code, data = _json(capsys, "doctor")
    assert data["bob"]["version"] == "0.9.1+17.g2a10fd6"
    assert {c["status"] for c in data["checks"]} == {"ok"}


def test_doctor_names_the_verbs_a_dev_build_lacks(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.dev_build(missing=["bind"])
    code, out = _run(capsys, "doctor")
    assert code == 0  # a warning; `bob agents` itself is there
    assert "⚠ bob.version" in out
    assert (
        "bob 0.9.1+17.g2a10fd6 is older than 0.10.0 and lacks the `bob agents` "
        "verb bind"
    ) in out
    assert "hint: update bob-cli to 0.10.0 or newer" in out
    assert "0 errors, 1 warning" in out

    fake_bob.dev_build(missing=["bind", "update"])
    _code, out = _run(capsys, "doctor")
    assert "lacks the `bob agents` verbs bind, update" in out


def test_doctor_with_an_old_bob_and_a_failing_probe(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.dev_build().respond(["agents", "--help"], stderr="kaboom\n", exit=101)
    code, out = _run(capsys, "doctor")
    assert code == 1
    assert "⚠ bob.version" in out
    assert "`bob agents --help` failed, so its verbs are unknown" in out
    assert "✗ bob.agents" in out


def test_doctor_json_is_not_ok_with_todays_bob(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.legacy()
    code, data = _json(capsys, "doctor")
    assert code == 1
    assert data["ok"] is False
    assert data["agents"] is None


def test_doctor_missing_vault(
    fake_bob: FakeBob,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    missing = tmp_path / "no-vault"
    monkeypatch.setenv("BOB_DIR", str(missing))
    code, out = _run(capsys, "doctor")
    assert code == 1
    assert "✗ vault" in out
    assert f"no Bob vault at {missing}" in out
    assert "hint: set BOB_DIR" in out


def test_doctor_missing_bob(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    code, out = _run(capsys, "doctor")
    assert code == 1
    assert "✗ bob.executable" in out
    assert "bob_sase.bob_bin" in out


def test_doctor_reports_config_issues(
    fake_bob: FakeBob,
    use_config: Callable[[Any], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    use_config({"publc_ok": ["sase"]})
    code, out = _run(capsys, "doctor")
    assert code == 0  # warnings only
    assert "⚠ config" in out
    assert "did you mean `public_ok`?" in out
    assert "0 errors, 1 warning" in out


def test_doctor_flags_unknown_agent_states(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern().respond(
        ["agents", "list"], fixture="agents_list_unknown_state.json"
    )
    code, out = _run(capsys, "doctor")
    assert code == 0
    assert "⚠ agents.states" in out
    assert "teleported" in out


def test_doctor_teaches_on_a_newer_contract(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern().respond(["agents", "requests"], fixture="agents_requests_v2.json")
    code, out = _run(capsys, "doctor")
    assert code == 1
    assert "✗ contract.agents-requests" in out
    assert "answered schema_version 2" in out
    assert "hint: update sase-bob" in out


def test_doctor_reports_a_broken_list(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern().respond(
        ["agents", "list"], stderr="error: vault locked\n", exit=1
    )
    code, out = _run(capsys, "doctor")
    assert code == 1
    assert "✗ contract.agents-list" in out
    assert "vault locked" in out


def test_doctor_survives_a_broken_version_and_probe(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.respond(["--version"], stdout="bob, the builder\n")
    fake_bob.respond(["agents", "--help"], stderr="kaboom\n", exit=101)
    code, out = _run(capsys, "doctor")
    assert code == 1
    assert "could not parse `bob --version` output" in out
    assert "✗ bob.agents" in out
    assert "kaboom" in out


def test_doctor_reports_a_failing_version(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern().respond(["--version"], stderr="bad\n", exit=1)
    code, out = _run(capsys, "doctor")
    assert code == 0
    assert "⚠ bob.version" in out


def _journal_problem(message: str = "bob not found") -> None:
    from bob_sase import journal

    journal.append(
        journal.JournalEntry(
            step="bind",
            level="error",
            message=message,
            agent="bob-cli-k3",
            run="20261214183300",
            locator="bob:gkeep-images",
            code="bob_missing",
        )
    )


def test_doctor_surfaces_macro_problems(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    from bob_sase import journal

    fake_bob.modern()
    journal.append(journal.JournalEntry(step="bind", level="ok", message="bound"))
    _journal_problem("first")
    _journal_problem("`bob` is not installed or not on PATH")
    code, out = _run(capsys, "doctor")
    assert code == 0  # a macro problem warns; it never fails doctor
    assert "⚠ macro.journal" in out
    assert (
        "2 #bob macro problems in 7 days; latest: bind for bob-cli-k3 on "
        "bob:gkeep-images: `bob` is not installed or not on PATH"
    ) in out
    assert f"see {journal.journal_path()} for each one" in out

    code, data = _json(capsys, "doctor")
    assert data["macro"]["journal"] == str(journal.journal_path())
    assert data["macro"]["window_days"] == 7
    assert [p["message"] for p in data["macro"]["problems"]] == [
        "first",
        "`bob` is not installed or not on PATH",
    ]
    assert data["macro"]["problems"][0]["code"] == "bob_missing"


def test_status_surfaces_macro_problems(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    _journal_problem()
    code, out = _run(capsys, "status")
    assert code == 0
    assert "macro      ⚠ 1 #bob macro problem in 7 days; latest: bind" in out
    assert "1 warning; run `sase bob doctor`." in out
    assert "problem found" not in out


def test_help_lists_both_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"], prog="sase bob")
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "usage: sase bob" in out
    assert "status" in out and "doctor" in out
    assert "dispatch" in out


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #


def test_dispatch_status_and_pause_resume(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    code, data = _json(capsys, "dispatch", "status")
    assert code == 0
    assert data["command"] == "dispatch.status"
    assert data["ok"] is True
    assert data["intake"] == "off"
    assert data["trip"] is None
    code, out = _run(capsys, "dispatch", "pause")
    assert code == 0
    assert "Dispatch paused" in out
    code, data = _json(capsys, "dispatch", "status")
    assert data["intake"] == "tripped"
    assert data["trip"]["reason"] == "paused"
    code, out = _run(capsys, "dispatch", "resume", "--reason", "cleared")
    assert code == 0
    assert "Dispatch resumed" in out
    code, data = _json(capsys, "dispatch", "status")
    assert data["intake"] == "off"
    assert data["trip"] is None


def test_doctor_reports_dispatch_checks(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    code, out = _run(capsys, "doctor")
    assert code == 0
    assert "✓ dispatch.ledger" in out
    assert "✓ dispatch.trip" in out
    assert "✓ dispatch.intake" in out
    assert "✓ dispatch.routine" in out
    assert "✓ dispatch.writer" in out
    assert "✓ enforcement.sase" in out
    assert "enforcement is off" in out
    assert "✓ gateway.gate_id" in out
    assert "gate_id harvest is off" in out


def test_doctor_errors_when_enforcement_is_on_without_sase(fake_bob: FakeBob) -> None:
    from bob_sase.bob_client import BobClient
    from bob_sase.config import parse_config
    from bob_sase.enforcement import EnforcementSupport
    from bob_sase.health import collect

    fake_bob.modern()
    report = collect(
        parse_config({"enforcement": {"enabled": True}}, source="test"),
        client=BobClient(),
        support=EnforcementSupport(bead_return=False, host_completion=False),
    )
    check = next(item for item in report.checks if item.id == "enforcement.sase")
    assert check.status == "error"
    assert "`sase bead return`" in check.summary
    assert "`sase.agent.host_completion`" in check.summary
    assert report.worst == "error"


def test_doctor_is_ok_when_enforcement_is_on_and_sase_is_ready(
    fake_bob: FakeBob,
) -> None:
    from bob_sase.bob_client import BobClient
    from bob_sase.config import parse_config
    from bob_sase.enforcement import EnforcementSupport
    from bob_sase.health import collect

    fake_bob.modern()
    report = collect(
        parse_config({"enforcement": {"enabled": True}}, source="test"),
        client=BobClient(),
        support=EnforcementSupport(bead_return=True, host_completion=True),
    )
    check = next(item for item in report.checks if item.id == "enforcement.sase")
    assert check.status == "ok"
    assert "host_completion" in check.summary


def test_doctor_checks_research_and_plan_mode_prerequisites(
    fake_bob: FakeBob,
) -> None:
    from bob_sase.bob_client import BobClient
    from bob_sase.config import parse_config
    from bob_sase.enforcement import EnforcementSupport, ResearchSupport
    from bob_sase.health import collect

    fake_bob.modern()
    # Modes off by default.
    off = collect(parse_config({}, source="test"), client=BobClient())
    off_check = next(item for item in off.checks if item.id == "modes.research")
    assert off_check.status == "ok"
    assert "off" in off_check.summary

    # Research/plan on without enforcement -> error checks (Rule 10).
    no_enf = collect(
        parse_config({"modes": {"research": True, "plan": True}}, source="test"),
        client=BobClient(),
    )
    res_err = next(item for item in no_enf.checks if item.id == "modes.research")
    plan_err = next(item for item in no_enf.checks if item.id == "modes.plan")
    assert res_err.status == "error" and "enforcement is off" in res_err.summary
    assert plan_err.status == "error" and "enforcement is off" in plan_err.summary

    # Research on with enforcement but missing sase helpers -> error.
    no_helpers = collect(
        parse_config(
            {"enforcement": {"enabled": True}, "modes": {"research": True}},
            source="test",
        ),
        client=BobClient(),
        support=EnforcementSupport(bead_return=True, host_completion=True),
        research_support=ResearchSupport(lookup_clan=False, lookup_report=False),
    )
    helper_err = next(item for item in no_helpers.checks if item.id == "modes.research")
    assert helper_err.status == "error"
    assert "lookup_research_clan" in helper_err.summary
    assert "lookup_research_report" in helper_err.summary

    # Research on with enforcement + ready helpers -> ok.
    ready = collect(
        parse_config(
            {"enforcement": {"enabled": True}, "modes": {"research": True}},
            source="test",
        ),
        client=BobClient(),
        support=EnforcementSupport(bead_return=True, host_completion=True),
        research_support=ResearchSupport(lookup_clan=True, lookup_report=True),
        research_swarm_macro=True,
    )
    ready_check = next(item for item in ready.checks if item.id == "modes.research")
    assert ready_check.status == "ok"


def test_doctor_errors_when_gate_id_is_on_without_support(fake_bob: FakeBob) -> None:
    from bob_sase.bob_client import BobClient
    from bob_sase.config import parse_config
    from bob_sase.gateway import GatewaySupport
    from bob_sase.health import collect

    fake_bob.modern()
    report = collect(
        parse_config({"gateway": {"gate_id": True}}, source="test"),
        client=BobClient(),
        gateway_support=GatewaySupport(bob_gate_id=False, pending_gate=False),
    )
    check = next(item for item in report.checks if item.id == "gateway.gate_id")
    assert check.status == "error"
    assert "bob --gate-id" in check.summary
    assert "HostCompletion.pending_notification_id" in check.summary
    assert report.worst == "error"

    bob_only = collect(
        parse_config({"gateway": {"gate_id": True}}, source="test"),
        client=BobClient(),
        gateway_support=GatewaySupport(bob_gate_id=False, pending_gate=True),
    )
    bob_check = next(item for item in bob_only.checks if item.id == "gateway.gate_id")
    assert bob_check.status == "error"
    assert bob_check.summary.endswith("bob --gate-id")
    assert "HostCompletion.pending_notification_id" not in bob_check.summary


def test_doctor_is_ok_when_gate_id_is_on_and_support_is_ready(
    fake_bob: FakeBob,
) -> None:
    from bob_sase.bob_client import BobClient
    from bob_sase.config import parse_config
    from bob_sase.gateway import GatewaySupport
    from bob_sase.health import collect

    fake_bob.modern()
    report = collect(
        parse_config({"gateway": {"gate_id": True}}, source="test"),
        client=BobClient(),
        gateway_support=GatewaySupport(bob_gate_id=True, pending_gate=True),
    )
    check = next(item for item in report.checks if item.id == "gateway.gate_id")
    assert check.status == "ok"
    assert "pending_notification_id" in check.summary
