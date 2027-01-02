"""``sase bob status`` and ``sase bob doctor`` against the fake ``bob``."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bob_sase import __version__
from bob_sase.cli import main
from bob_sase.commands import _print_dispatch_status
from bob_sase.harvest import DispatchStatus
from bob_sase.start_times import StartTimes
from fakes.fake_bob import FakeBob, fixture_json, v3_envelope, v4_envelope

pytestmark = pytest.mark.usefixtures("use_config")

WRITE_VERBS = (["agents", "bind"], ["agents", "update"])


@pytest.fixture(autouse=True)
def _analyzer_ready(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Doctor is green when the installed sase analyzes blocks and attaches beads.

    The sandbox sase here lacks the analyzer, so pretend it is ready except
    for the test that proves the warning.
    """
    from bob_sase import health as doctor

    monkeypatch.setattr(doctor, "bead_attach_available", lambda: True)
    if "lacks_the_sase_block_analyzer" in request.node.name:
        return
    from bob_sase import health
    from bob_sase.sase_api import SaseBlockSupport

    monkeypatch.setattr(
        health, "detect_sase_block_support", lambda: SaseBlockSupport(available=True)
    )


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    code = main(list(argv), prog="sase bob")
    return code, capsys.readouterr().out


def _json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any]:
    code, out = _run(capsys, *argv, "-f", "json")
    return code, json.loads(out)


def _assert_read_only(fake_bob: FakeBob) -> None:
    for argv in fake_bob.argvs():
        if argv == ["agents", "update", "--help"]:
            continue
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
    assert (
        "agents requests v3/v4 (bob: v3) · agents list v1 (bob: v1) · agents show v1"
        in out
    )
    assert f"✓ {vault}" in out
    assert "test config · bob_bin=bob · allow_public off · routes: 0 overrides" in out
    assert "intake off · private_sources: 0 notes" in out
    assert "1 agent not yet returned (running 1) · 3 agent notes" in out
    assert "tagged 4 · 3 eligible" in out
    assert "waiting on other machines" not in out
    assert "✓ no #bob macro problems in 7 days" in out
    assert "sase bob doctor" not in out  # nothing to report
    assert fake_bob.argvs() == [
        ["--version"],
        ["agents", "--help"],
        ["agents", "list", "-f", "json"],
        ["agents", "requests", "-f", "json"],
        # The fixture has an email task: can this bob read its email?
        ["agents", "requests", "--help"],
    ]


def test_status_counts_the_tasks_other_machines_own(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    envelope = v3_envelope(fixture_json("agents_requests_migrated.json"))
    envelope["requests"][0]["machine"] = {
        "name": "apollo",
        "source": "block",
        "known": True,
        "owner": "apollo",
        "owned": False,
    }
    fake_bob.respond(["agents", "requests"], json_data=envelope)
    code, out = _run(capsys, "status")
    assert code == 0
    assert "tagged 4 · 3 eligible · 1 waiting on other machines" in out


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
    assert data["requests"]["total"] == 4
    assert data["requests"]["eligible"] == 3
    assert data["requests"]["foreign"] == 0
    assert data["requests"]["machines"]["current_host"] == "athena"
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
        ["agents", "requests", "-f", "json"],
        # The fixture has an email task: can this bob read its email?
        ["agents", "requests", "--help"],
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
            "allow_public": True,
            "routes": {"gkeep": "bob-cli"},
            "private_sources": ["health"],
            "dispatch": {"enabled": True},
        }
    )
    _, out = _run(capsys, "status")
    assert "allow_public on · routes: 1 override" in out
    assert "intake on · private_sources: 1 note" in out


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #


def test_doctor_warns_about_an_old_artifact_reader(
    fake_bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bob_sase.health.detect_project_read", lambda: False)
    fake_bob.modern().requests_v3()
    code, out = _run(capsys, "doctor")
    assert code == 0 and "sase artifact read -p" in out


def test_doctor_all_clear(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern().requests_v3()
    code, out = _run(capsys, "doctor")
    assert code == 0
    assert "✓ contract.agents-requests" in out
    assert "(4 tagged, 3 eligible)" in out
    assert "0 errors, 0 warnings (report-only; nothing was changed)" in out
    assert ["agents", "requests", "-f", "json"] in fake_bob.argvs()
    _assert_read_only(fake_bob)


@pytest.mark.parametrize(
    ("labels", "line"),
    [
        (
            None,
            "⚠ bob.agent_wait_labels this bob ignores relations.agent_wait_labels: a "
            "tagged task that has to wait for another one would launch at once",
        ),
        ([], "✓ bob.agent_wait_labels no link label keeps an agent waiting"),
        (
            ["starts after", "blocked by"],
            "✓ bob.agent_wait_labels links that keep an agent waiting: “starts "
            "after”, “blocked by”",
        ),
    ],
)
def test_doctor_says_whether_bob_can_keep_a_task_waiting(
    fake_bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
    labels: list[str] | None,
    line: str,
) -> None:
    data = fixture_json("agents_requests_v2.json")
    answer = v4_envelope(data, labels=labels) if labels else v3_envelope(data)
    if labels is None:
        del answer["agent_wait_labels"]
    fake_bob.modern().respond(["agents", "requests"], json_data=answer)
    code, out = _run(capsys, "doctor")
    assert code == 0
    assert line in " ".join(out.split())
    assert ("update bob-cli before you set that key" in out) is (labels is None)
    assert ("0 errors, 0 warnings" in out) is (labels is not None)


def test_doctor_names_a_wrong_wait_label(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    """bob answers no request at all until the entry is mended."""
    fake_bob.modern().respond(
        ["agents", "requests"], fixture="error_wait_labels_invalid.json", exit=2
    )
    code, out = _run(capsys, "doctor")
    assert code == 1
    assert "invalid relations.agent_wait_labels entry 2 in /fixture/bob-config.yml" in (
        " ".join(out.split())
    )


def test_doctor_json_reports_requests(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern().requests_v3()
    code, data = _json(capsys, "doctor")
    assert code == 0
    assert data["command"] == "doctor"
    assert data["requests"]["total"] == 4
    assert data["requests"]["eligible"] == 3
    assert data["requests"]["foreign"] == 0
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
    fake_bob.dev_build().requests_v3()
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
    fake_bob.dev_build(missing=["bind"]).requests_v3()
    code, out = _run(capsys, "doctor")
    assert code == 0  # a warning; `bob agents` itself is there
    assert "⚠ bob.version" in out
    assert (
        "bob 0.9.1+17.g2a10fd6 is older than 0.10.0 and lacks the `bob agents` "
        "verb bind"
    ) in out
    assert "hint: update bob-cli to 0.10.0 or newer" in out
    assert "0 errors, 1 warning" in out

    fake_bob.dev_build(missing=["bind", "update"]).requests_v3()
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
    fake_bob.modern().requests_v3()
    use_config({"allow_publicc": True})
    code, out = _run(capsys, "doctor")
    assert code == 0  # warnings only
    assert "⚠ config" in out
    assert "did you mean `allow_public`?" in out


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
    fake_bob.modern().respond(["agents", "requests"], fixture="agents_requests_v5.json")
    code, out = _run(capsys, "doctor")
    assert code == 1
    assert "✗ contract.agents-requests" in out
    assert "answered schema_version 5" in out
    assert "understands only 3, 4" in out
    assert "hint: update sase-bob" in out


def test_doctor_errors_when_intake_host_is_not_configured(
    fake_bob: FakeBob,
    use_config: Callable[[Any], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    envelope = v3_envelope(
        {"schema_version": 2, "requests": [], "warnings": []},
        machines={
            "current_host": "athena",
            "default": "apollo",
            "configured": ["apollo"],
        },
    )
    fake_bob.modern().respond(["agents", "requests"], json_data=envelope)
    use_config({"dispatch": {"enabled": True}})
    code, data = _json(capsys, "status")
    assert code == 0
    assert all(check["id"] != "dispatch.host" for check in data["checks"])
    code, data = _json(capsys, "doctor")
    assert code == 1
    host = next(check for check in data["checks"] if check["id"] == "dispatch.host")
    assert host["status"] == "error"
    assert "athena" in host["summary"]


def test_doctor_accepts_a_v3_requests_contract(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern().requests_v3()
    code, out = _run(capsys, "doctor")
    assert code == 0
    assert "✓ contract.agents-requests" in out
    assert "speaks schema_version 3" in out
    assert "✓ sase_block.requests" in out
    assert "reports task-owned sase blocks (schema_version 3)" in out
    assert "0 errors, 0 warnings" in out


def test_doctor_errors_while_bob_still_speaks_requests_v1(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern().requests_v1()
    code, out = _run(capsys, "doctor")
    assert code == 1
    assert "✗ contract.agents-requests" in out
    assert "answered schema_version 1" in out
    assert "understands only 3" in out
    assert "answers schema_version 3" in out


def test_doctor_reports_the_sase_block_analyzer(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    code, data = _json(capsys, "doctor")
    assert code == 0
    checks = {check["id"]: check for check in data["checks"]}
    assert checks["sase_block.analyzer"]["status"] == "ok"
    assert data["contracts"][0]["supported"] == [3, 4]


@pytest.mark.parametrize("attaches", [True, False])
def test_doctor_says_whether_a_task_can_work_on_an_existing_bead(
    fake_bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    attaches: bool,
) -> None:
    from bob_sase import health

    monkeypatch.setattr(health, "bead_attach_available", lambda: attaches)
    fake_bob.modern()
    code, data = _json(capsys, "doctor")
    assert code == 0
    (check,) = [item for item in data["checks"] if item["id"] == "sase_block.for"]
    assert check["status"] == ("ok" if attaches else "warn")
    assert check["hint"] == (None if attaches else "update sase")


@pytest.mark.parametrize(
    "help_text",
    [
        "--for-bead <ID>",
        "--for-bead-state <STATE>",
        "--for-bead <ID>\n--for-bead-state <STATE> [closed, open, working]",
        None,
    ],
)
def test_doctor_checks_bead_note_flags_and_closed_elsewhere(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str], help_text: str | None
) -> None:
    fake_bob.modern()
    if help_text is not None:
        fake_bob.respond(["agents", "update", "--help"], stdout=help_text)
    code, data = _json(capsys, "doctor")
    assert code == 0
    (check,) = [c for c in data["checks"] if c["id"] == "bob.for_bead"]
    assert check["status"] == ("ok" if help_text is None else "warn")
    assert check["hint"] == (None if help_text is None else "update bob-cli")
    if help_text and "working" in help_text:
        assert "closed_elsewhere" in check["summary"]
    _assert_read_only(fake_bob)


def test_doctor_warns_when_sase_lacks_the_sase_block_analyzer(
    fake_bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bob_sase import health
    from bob_sase.sase_api import SaseBlockSupport

    monkeypatch.setattr(
        health, "detect_sase_block_support", lambda: SaseBlockSupport(available=False)
    )
    fake_bob.modern()
    code, out = _run(capsys, "doctor")
    assert code == 0
    assert "⚠ sase_block.analyzer" in out
    assert "lacks `sase.macro.sase_block.analyze_sase_block`" in out
    assert "hint: upgrade sase" in out


def _default_model_row(
    use_config: Callable[[Any], None], capsys: pytest.CaptureFixture[str], model: str
) -> tuple[int, dict[str, Any] | None]:
    use_config({"dispatch": {"default_model": model}})
    code, data = _json(capsys, "doctor")
    checks = {check["id"]: check for check in data["checks"]}
    return code, checks.get("dispatch.default_model")


def test_doctor_checks_the_default_model_with_sase(
    fake_bob: FakeBob,
    use_config: Callable[[Any], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    code, row = _default_model_row(use_config, capsys, "@xlarge")
    assert code == 0 and row is not None
    assert row["status"] == "ok" and "@xlarge" in row["summary"]

    code, row = _default_model_row(use_config, capsys, "@no-such-alias")
    assert code == 1 and row is not None
    assert row["status"] == "error"
    # sase's own message, naming the config key.
    assert "`bob_sase.dispatch.default_model`" in row["summary"]
    assert "`@no-such-alias`" in row["summary"]

    code, row = _default_model_row(use_config, capsys, "")
    assert code == 0 and row is None


@pytest.mark.parametrize("error", [ImportError, AttributeError, RuntimeError])
def test_doctor_survives_a_sase_that_cannot_check_the_default_model(
    fake_bob: FakeBob,
    use_config: Callable[[Any], None],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
) -> None:
    import sase.core.rust

    def missing(name: str) -> Any:
        raise error(name)

    monkeypatch.setattr(sase.core.rust, "require_rust_binding", missing)
    fake_bob.modern()
    code, row = _default_model_row(use_config, capsys, "@xlarge")
    assert code == 0 and row is not None
    assert row["status"] == "warn" and "could not check" in row["summary"]


def test_status_skips_the_sase_block_analyzer_probe(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    code, data = _json(capsys, "status")
    assert code == 0
    assert "sase_block.analyzer" not in {check["id"] for check in data["checks"]}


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


def test_answer_help_teaches_backticks_and_single_quotes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["answer", "--help"], prog="sase bob")
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    flat = " ".join(out.split())
    assert "`<foo>`" in flat and "every -n detail" in flat
    assert "single quotes" in flat and "passes the backticks literally" in flat
    assert (
        "  sase bob answer bob-cli-x7 'Replace `<model>` with the model ID.' \\\n"
        "    -n 'Don'\\''t use the display name for `<model>`.'"
    ) in out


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
    assert data["schema_version"] == 2
    assert set(data["budget"]) == {"day", "used"}
    code, out = _run(capsys, "dispatch", "status")
    assert code == 0
    assert f"  today   0 requests ({data['budget']['day']})\n" in out
    assert "cap" not in out and "left" not in out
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


@pytest.mark.parametrize(
    ("used", "line"),
    [
        (1, "  today   1 request (2026-12-21)\n"),
        (11, "  today   11 requests (2026-12-21)\n"),
    ],
)
def test_dispatch_status_prints_the_days_requests(used: int, line: str) -> None:
    status = DispatchStatus(
        intake="on",
        trip_reason=None,
        trip_at=None,
        budget_day="2026-12-21",
        budget_used=used,
        counts={},
        last_tick=None,
    )
    out = io.StringIO()
    _print_dispatch_status(status, out)
    assert line in out.getvalue()


@pytest.mark.parametrize(
    ("waits", "line"),
    [
        (
            {"waiting": 2, "needs_you": 1},
            "  waits   3 · 1 needs you · `sase bob scan --dry-run` lists them\n",
        ),
        ({"not_started": 1}, "  waits   1 · `sase bob scan --dry-run` lists them\n"),
        ({}, None),
    ],
)
def test_dispatch_status_counts_the_tags_that_wait(
    waits: dict[str, int], line: str | None
) -> None:
    status = DispatchStatus(
        intake="on",
        trip_reason=None,
        trip_at=None,
        budget_day="2026-12-21",
        budget_used=0,
        counts={},
        last_tick=None,
        waits=waits,
    )
    out = io.StringIO()
    _print_dispatch_status(status, out)
    if line is None:
        assert "waits" not in out.getvalue()
    else:
        assert line in out.getvalue()
    assert status.to_json()["waits"] == {
        "total": sum(waits.values()),
        "by_state": waits,
        "stopping": [],
    }


@pytest.mark.parametrize("picking", [0, 2])
def test_dispatch_status_counts_the_tags_without_a_machine(picking: int) -> None:
    status = DispatchStatus(
        intake="on",
        trip_reason=None,
        trip_at=None,
        budget_day="2026-12-21",
        budget_used=0,
        counts={},
        last_tick=None,
        picking=picking,
    )
    out = io.StringIO()
    _print_dispatch_status(status, out)
    line = "  picks   2 · Bob will pick a machine\n"
    assert (line in out.getvalue()) is bool(picking)
    assert status.to_json()["picking"] == picking


def test_dispatch_status_names_the_runs_that_have_to_stop() -> None:
    status = DispatchStatus(
        intake="on",
        trip_reason=None,
        trip_at=None,
        budget_day="2026-12-21",
        budget_used=0,
        counts={},
        last_tick=None,
        waits={"waiting": 1, "stopping": 2},
        stopping=(("bob-cli-1", "apollo"), ("bob-cli-2", None)),
    )
    out = io.StringIO()
    _print_dispatch_status(status, out)
    assert (
        "  waits   3 · waiting for bob-cli-1 to stop on apollo · waiting for bob-cli-2 "
        "to stop · `sase bob scan --dry-run` lists them\n"
    ) in out.getvalue()
    assert status.to_json()["waits"]["stopping"] == [
        {"agent": "bob-cli-1", "machine": "apollo"},
        {"agent": "bob-cli-2", "machine": None},
    ]


def test_dispatch_status_prints_how_fast_tags_start() -> None:
    status = DispatchStatus(
        intake="on",
        trip_reason=None,
        trip_at=None,
        budget_day="2026-12-21",
        budget_used=1,
        counts={},
        last_tick={"outcome": "ok", "intake": "on", "reason": None},
    )
    out = io.StringIO()
    _print_dispatch_status(status, out)
    assert "  starts  none from a tag in 7 days\n" in out.getvalue()
    assert "  last    outcome=ok intake=on reason=-\n" in out.getvalue()
    assert "lane" not in out.getvalue()  # it never ran here
    out = io.StringIO()
    _print_dispatch_status(
        replace(
            status,
            start_times=StartTimes(starts=12, median=41.6, slowest_tenth=95.0),
            last_lane={"outcome": "no_op", "intake": "on", "reason": "quiet"},
        ),
        out,
    )
    assert (
        "  starts  12 from a tag in 7 days: half within 42s of it, slowest tenth "
        "over 95s\n"
    ) in out.getvalue()
    assert "  lane    outcome=no_op intake=on reason=quiet\n" in out.getvalue()


def test_doctor_reports_dispatch_checks(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    code, out = _run(capsys, "doctor")
    assert code == 0
    assert "✓ dispatch.ledger" in out
    assert "✓ dispatch.trip" in out
    assert "✓ dispatch.intake" in out
    assert "✓ dispatch.start_times" in out
    assert "✓ dispatch.routine" in out
    assert "bob_dispatch_lane.dispatch_lane" in out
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


# --------------------------------------------------------------------------- #
# claim
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("status", "reason", "extra_args", "expected_code", "expected_ok"),
    [
        ("attached", "attached", (), 0, True),
        ("already_attached", "already_attached", (), 0, True),
        ("dry_run", "would_attach", ("--dry-run",), 0, True),
        ("skipped", "not_writer", ("--if-writer",), 0, True),
        ("skipped", "not_writer", (), 2, False),
        ("conflict", "foreign_agent_link", (), 2, False),
        ("conflict", "digest_mismatch", (), 3, False),
        ("refused", "private_source", (), 2, False),
    ],
)
def test_claim_cli_exit_codes_and_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
    reason: str,
    extra_args: tuple[str, ...],
    expected_code: int,
    expected_ok: bool,
) -> None:
    import bob_sase.commands as commands
    from bob_sase.claim import ClaimResult

    captured_kwargs: dict[str, Any] = {}

    def fake_claim(locator: str, **kwargs: Any) -> ClaimResult:
        captured_kwargs["locator"] = locator
        captured_kwargs.update(kwargs)
        return ClaimResult(
            status=status,  # type: ignore[arg-type]
            reason=reason,
            message=f"msg:{reason}",
            hint="do x" if status == "refused" else None,
            bead_id="bob-1" if status in ("attached", "already_attached") else None,
            request_id="req-1" if status in ("attached", "already_attached") else None,
            mode="direct",
            project="bob-cli",
            visibility="private",
            note_stem="bob-1" if status in ("attached", "already_attached") else None,
            worker_agent="worker-1",
            delivery_instructions=(
                "sase bead return bob-1"
                if status in ("attached", "already_attached")
                else None
            ),
        )

    monkeypatch.setattr(commands, "claim_for_running_agent", fake_claim)
    code, data = _json(capsys, "claim", "bob.md#^t1", *extra_args)
    assert code == expected_code
    assert data["schema_version"] == 1
    assert data["command"] == "claim"
    assert data["ok"] is expected_ok
    assert data["status"] == status
    assert data["reason"] == reason
    assert captured_kwargs["locator"] == "bob.md#^t1"
    assert captured_kwargs["source"] == "cli"


def test_claim_cli_text_outputs_all_branches(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import bob_sase.commands as commands
    from bob_sase.claim import ClaimResult

    results = [
        ClaimResult(
            status="attached",
            reason="attached",
            bead_id="bob-1",
            note_stem="bob-1",
            mode="direct",
            project="bob-cli",
            visibility="private",
            worker_agent="worker-1",
            delivery_instructions="run return",
        ),
        ClaimResult(
            status="already_attached",
            reason="already_attached",
            bead_id="bob-1",
            note_stem="bob-1",
            mode="direct",
            project="bob-cli",
            visibility="private",
            worker_agent="worker-1",
            delivery_instructions="run return",
        ),
        ClaimResult(
            status="dry_run",
            reason="would_attach",
            mode="direct",
            project="bob-cli",
            visibility="private",
            worker_agent="worker-1",
        ),
        ClaimResult(
            status="dry_run",
            reason="already_attached",
            bead_id="bob-1",
            mode="direct",
            project="bob-cli",
            visibility="private",
            worker_agent="worker-1",
        ),
        ClaimResult(
            status="skipped",
            reason="not_writer",
            message="not writer host",
        ),
        ClaimResult(
            status="skipped",
            reason="not_writer",
            message="not writer host",
        ),
        ClaimResult(
            status="refused",
            reason="blocked",
            message="blocked by dep",
            hint="unblock it",
        ),
        ClaimResult(
            status="attached",
            reason="attached",
            bead_id="bob-2",
            note_stem="bob-2",
            mode="research",
            project="bob-cli",
            visibility="private",
            worker_agent="research.s1.final",
            delivery_instructions=None,
        ),
        ClaimResult(
            status="already_attached",
            reason="already_attached",
            bead_id="bob-2",
            note_stem="bob-2",
            mode="research",
            project="bob-cli",
            visibility="private",
            worker_agent="research.s1.final",
            delivery_instructions=None,
        ),
        ClaimResult(
            status="conflict",
            reason="active_generation",
            message="active generation exists",
            hint=None,
        ),
    ]
    args_list = [
        ("claim", "bob.md#^t1"),
        ("claim", "bob.md#^t1"),
        ("claim", "bob.md#^t1", "--dry-run"),
        ("claim", "bob.md#^t1", "--dry-run"),
        ("claim", "bob.md#^t1", "--if-writer"),
        ("claim", "bob.md#^t1"),
        ("claim", "bob.md#^t1"),
        ("claim", "bob.md#^t1"),
        ("claim", "bob.md#^t1"),
        ("claim", "bob.md#^t1"),
    ]
    expected_codes = [0, 0, 0, 0, 0, 2, 2, 0, 0, 2]

    for res, argv, exp_code in zip(results, args_list, expected_codes, strict=True):
        monkeypatch.setattr(
            commands, "claim_for_running_agent", lambda *_a, _r=res, **_kw: _r
        )
        code = main(list(argv), prog="sase bob")
        captured = capsys.readouterr()
        assert code == exp_code
        if exp_code == 0:
            assert captured.err == ""
            assert captured.out
        else:
            assert captured.err


def test_claim_cli_host_errors_sanitize_bob_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import bob_sase.commands as commands
    from bob_sase.errors import (
        BobAgentsUnavailableError,
        BobCommandError,
        BobNotFoundError,
    )

    def raise_cmd(*_a: Any, **_kw: Any) -> Any:
        raise BobCommandError(
            "SECRET_TASK_BODY",
            argv=("agents", "requests"),
            returncode=1,
            stderr="SECRET_TASK_BODY",
            payload={
                "ok": False,
                "error": {"code": "vault_locked", "message": "SECRET_TASK_BODY"},
            },
        )

    monkeypatch.setattr(commands, "claim_for_running_agent", raise_cmd)
    code, data = _json(capsys, "claim", "bob.md#^t1")
    assert code == 1
    assert data["ok"] is False
    assert "SECRET_TASK_BODY" not in json.dumps(data)
    assert "vault_locked" in data["error"]["message"]

    monkeypatch.setattr(
        commands,
        "claim_for_running_agent",
        lambda *_a, **_kw: (_ for _ in ()).throw(BobNotFoundError("bob missing")),
    )
    code, data = _json(capsys, "claim", "bob.md#^t1")
    assert code == 1
    assert data["ok"] is False

    monkeypatch.setattr(
        commands,
        "claim_for_running_agent",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            BobAgentsUnavailableError("old bob", argv=("agents",), returncode=2)
        ),
    )
    code, data = _json(capsys, "claim", "bob.md#^t1")
    assert code == 1
    assert data["ok"] is False


def test_claim_cli_dry_run_end_to_end_with_fake_bob_and_sase(
    fake_bob: FakeBob,
    fake_sase: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fakes.sase_data import project_row, repo_row

    fake_bob.modern()
    key = "gh_bobs-org__bob-cli"
    fake_sase.respond(
        ["project", "list", "--json"],
        json_data=[project_row(key, "bob-cli")],
    )
    fake_sase.respond(
        ["repo", "list", "--all", "--json"],
        json_data={
            "repos": [
                repo_row(
                    "bob-cli",
                    key,
                    name="primary",
                    kind="primary",
                    visibility="private",
                ),
                repo_row("bob-cli", key, name="beads", visibility="private"),
                repo_row("bob-cli", key, name="agents", visibility="private"),
            ]
        },
    )

    art = tmp_path / "20261218160000"
    art.mkdir()
    (art / "agent_meta.json").write_text('{"name": "worker-1"}')
    for var in (
        "SASE_BEAD_ID",
        "SASE_PHASE_BEAD_ID",
        "SASE_EPIC_BEAD_ID",
        "SASE_NATIVE_HELPER",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SASE_AGENT_NAME", "worker-1")
    monkeypatch.setenv("SASE_ARTIFACTS_DIR", str(art))
    monkeypatch.setenv("SASE_AGENT_PROJECT_FILE", f"/tmp/{key}.gp")

    import bob_sase.claim as claim_mod
    from bob_sase.sase_api import AgentLookup, NamedAgentRecord

    class _LiveAgents:
        def lookup(self, name: str) -> AgentLookup:
            return AgentLookup(
                agent=NamedAgentRecord(
                    name=name,
                    artifacts_dir=art,
                    is_done=False,
                    outcome=None,
                    is_live=True,
                ),
                live_count=1,
            )

    monkeypatch.setattr(claim_mod, "SaseAgents", _LiveAgents)
    code, data = _json(capsys, "claim", "bob.md#^gkeep-images", "--dry-run")
    assert code == 0
    assert data["ok"] is True
    assert data["status"] == "dry_run"
    assert data["reason"] == "would_attach"
    assert data["project"] == "bob-cli"
    assert data["visibility"] == "private"
    assert "Fix images from Google Keep!" not in json.dumps(data)


def test_claim_cli_source_flag_and_skill_document(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import bob_sase.commands as commands
    from bob_sase.claim import ClaimResult

    seen: list[str] = []

    def fake_claim(locator: str, **kwargs: Any) -> ClaimResult:
        seen.append(str(kwargs["source"]))
        return ClaimResult(status="dry_run", reason="would_attach")

    monkeypatch.setattr(commands, "claim_for_running_agent", fake_claim)
    code_default, _ = _json(capsys, "claim", "bob.md#^t1", "--dry-run")
    code_skill, _ = _json(
        capsys, "claim", "bob.md#^t1", "--source", "skill", "--dry-run"
    )
    assert code_default == 0 and code_skill == 0
    assert seen == ["cli", "skill"]

    skill_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "bob_sase"
        / "skills"
        / "bob_claim.md"
    )
    skill_text = skill_path.read_text(encoding="utf-8")
    assert "--source skill" in skill_text
