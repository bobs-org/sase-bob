"""Packaging contracts: entry points, the sase_commands adapter, and sase itself."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from importlib.metadata import entry_points
from pathlib import Path

import pytest

import bob_sase.cli as cli

ROOT = Path(__file__).resolve().parent.parent


def _pyproject() -> dict[str, object]:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)


def test_pyproject_declares_the_plugin_entry_points() -> None:
    groups = _pyproject()["project"]["entry-points"]  # type: ignore[index]
    assert groups == {
        "sase_commands": {"bob": "bob_sase.cli"},
        "sase_macros": {"bob_sase": "bob_sase"},
        "sase_config": {"bob_sase": "bob_sase"},
        "sase_plugin_manifest": {"bob_sase": "bob_sase"},
        "sase_task_types": {"bob": "bob_sase.task_types:BOB_TASK_TYPES"},
        "sase_standing_review": {"bob": "bob_sase.standing_review:StandingReview"},
    }


def test_installed_metadata_matches_pyproject() -> None:
    for group, name, value in (
        ("sase_commands", "bob", "bob_sase.cli"),
        ("sase_macros", "bob_sase", "bob_sase"),
        ("sase_config", "bob_sase", "bob_sase"),
        ("sase_plugin_manifest", "bob_sase", "bob_sase"),
        ("sase_task_types", "bob", "bob_sase.task_types:BOB_TASK_TYPES"),
        ("sase_standing_review", "bob", "bob_sase.standing_review:StandingReview"),
    ):
        (ep,) = [ep for ep in entry_points(group=group) if ep.name == name]
        assert ep.value == value
        assert ep.load() is not None


def test_sase_command_adapter_contract() -> None:
    assert cli.SASE_COMMAND_API == 1
    assert isinstance(cli.SUMMARY, str) and cli.SUMMARY
    parser = cli.build_parser("sase bob")
    assert parser.prog == "sase bob"
    assert parser.parse_args(["doctor", "-f", "json"]).format == "json"
    assert parser.parse_args(["status"]).format == "text"
    claim_defaults = parser.parse_args(["claim", "bob.md#^t1"])
    assert claim_defaults.locator == "bob.md#^t1"
    assert claim_defaults.mode == "auto"
    assert claim_defaults.dry_run is False
    assert claim_defaults.if_writer is False
    assert claim_defaults.format == "text"
    claim_opts = parser.parse_args(
        ["claim", "bob.md#^t1", "-m", "plan", "--dry-run", "--if-writer", "-f", "json"]
    )
    assert claim_opts.mode == "plan"
    assert claim_opts.dry_run is True
    assert claim_opts.if_writer is True
    assert claim_opts.format == "json"
    with pytest.raises(SystemExit):
        parser.parse_args(["claim", "bob.md#^t1", "-m", "invalid"])
    assert parser.parse_args(["dispatch"]).dispatch_command is None
    assert parser.parse_args(["dispatch", "pause"]).dispatch_command == "pause"
    assert parser.parse_args(["dispatch", "resume", "-r", "ok"]).reason == "ok"
    assert parser.parse_args(["dispatch", "handoff"]).handoff_action == "check"
    assert parser.parse_args(["dispatch", "handoff", "-a"]).handoff_action == "apply"
    assert parser.parse_args(["dispatch", "handoff", "-r"]).handoff_action == "revert"
    with pytest.raises(SystemExit):
        parser.parse_args(["dispatch", "handoff", "-a", "-r"])


def test_skill_file_ships_as_package_data() -> None:
    import importlib.resources

    import bob_sase

    assert (importlib.resources.files(bob_sase) / "skills" / "bob_claim.md").is_file()
    groups = _pyproject()["project"]["entry-points"]
    assert groups["sase_macros"] == {"bob_sase": "bob_sase"}
    wheel = _pyproject()["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["packages"] == ["src/bob_sase"]


def test_command_module_import_stays_cheap() -> None:
    code = (
        "import json, sys, bob_sase.cli, bob_sase; "
        "print(json.dumps(sorted(m for m in ('sase', 'yaml') if m in sys.modules)))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    ).stdout
    assert json.loads(out) == []


def test_python_dash_m_runs_the_same_tree() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "bob_sase", "--help"],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    assert "usage: python -m bob_sase" in proc.stdout


@pytest.mark.contract
def test_plugin_ships_the_bob_claim_skill() -> None:
    from sase.macro.loader_skills import load_skills_from_plugins

    skills = load_skills_from_plugins()
    skill = skills.get("skill/bob_claim")
    assert skill is not None, sorted(skills)
    assert skill.skill_name == "bob_claim"
    assert skill.skill
    assert skill.source_path == "plugin:bob_sase/bob_claim.md"
    assert "sase bob claim" in (skill.description or "")


@pytest.mark.contract
def test_skill_init_dry_run_plans_bob_claim_without_writing(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run(
        [sys.executable, "-m", "sase", "skill", "init", "--dry-run"],
        check=False,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "SASE_HOME": str(tmp_path / "sase-home"),
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "bob_claim/SKILL.md" in proc.stdout
    assert "no files written" in proc.stdout
    assert list(home.rglob("SKILL.md")) == []


@pytest.mark.contract
def test_installed_sase_mounts_sase_bob() -> None:
    from sase.plugin_commands.adapter import load_plugin_command
    from sase.plugin_commands.registry import discover_plugin_commands

    commands = discover_plugin_commands()
    record = commands.mounted_by_name().get("bob")
    assert record is not None, commands.problem_by_name("bob")
    assert record.distribution == "sase-bob"
    loaded = load_plugin_command(record)
    assert loaded is not None


@pytest.mark.contract
def test_installed_sase_merges_the_plugin_defaults(tmp_path: Path) -> None:
    # A fresh HOME keeps the developer's own ~/.config/sase/sase.yml out.
    code = (
        "import json; from bob_sase.config import load_config; "
        "print(json.dumps(load_config().summary()))"
    )
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "SASE_HOME": str(tmp_path / "sase-home"),
        },
    )
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {
        "source": "sase config",
        "bob_bin": "bob",
        "allow_public": False,
        "routes": {},
        "private_sources": [],
        "dispatch": {
            "enabled": False,
            "tick_launch_cap": 5,
            "batch_gate_over": 5,
            "settle_seconds": 10,
            "heartbeat_seconds": 600,
            "rest_seconds": 300,
            "held_revoke_hours": 24,
            "max_failed_launches": 2,
            "default_model": "",
        },
        "enforcement": {"enabled": False},
        "modes": {"plan": False, "research": False},
        "research": {"linker": False},
        "gateway": {"gate_id": False},
        "evidence_links": {"enabled": True, "budget_seconds": 30},
        "linked_tasks": {"enabled": True},
        "live_updates": {"enabled": False},
        "standing_tasks": {"agent": True},
        "swarms": {"enabled": False, "ask_over": 8},
        "issues": [],
    }


@pytest.mark.contract
def test_installed_sase_composes_and_uses_the_plugin_config_schema(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    config_dir = home / ".config" / "sase"
    config_dir.mkdir(parents=True)
    (config_dir / "sase.yml").write_text(
        """bob_sase:
  allow_public: true
  routes: {gkeep: sase}
  private_sources: [health]
  dispatch: {enabled: true}
  enforcement: {enabled: true}
""",
        encoding="utf-8",
    )
    (config_dir / "sase_test.yml").write_text(
        """bob_sase:
  routes: {journal: sase}
  modes: {plan: true}
""",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "SASE_HOME": str(tmp_path / "sase-home"),
        "SASE_DISABLE_PLUGIN_CONFIG": "",
        "SASE_DISABLE_PLUGINS": "",
    }
    code = """
import json
from sase.config.edit import ConfigEditOp, plan_config_edit
from sase.config.inventory import build_config_inventory, load_config_schema

schema = load_config_schema()
assert "bob_sase" in schema["properties"]
inventory = build_config_inventory()
errors = [item for item in inventory.diagnostics if item.severity == "error"]
assert errors == [], errors
core_edit = plan_config_edit(
    inventory, "llm_provider.model_aliases.builtin.medium", "user",
    ConfigEditOp.set_value("contract-model"), use_chezmoi=False,
)
plugin_edit = plan_config_edit(
    inventory, "bob_sase.bob_bin", "user",
    ConfigEditOp.set_value("bob-test"), use_chezmoi=False,
)
assert core_edit.is_valid, core_edit.diagnostics
assert plugin_edit.is_valid, plugin_edit.diagnostics
print(json.dumps({"schema_has_bob_sase": True, "errors": []}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
    )
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {
        "schema_has_bob_sase": True,
        "errors": [],
    }

    schema_path = subprocess.run(
        [sys.executable, "-m", "sase", "path", "config-schema"],
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
    ).stdout.strip()
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    from jsonschema import Draft7Validator
    from jsonschema.exceptions import ValidationError

    validator = Draft7Validator(schema)
    validator.validate(
        {
            "bob_sase": {
                "allow_public": True,
                "routes": {"gkeep": "sase"},
                "private_sources": ["health"],
                "dispatch": {"enabled": True},
                "enforcement": {"enabled": True},
            }
        }
    )
    # Retired lists still validate when well-formed.
    validator.validate({"bob_sase": {"public_ok": ["sase"]}})
    validator.validate({"bob_sase": {"dispatch_ok": ["sase"]}})
    with pytest.raises(ValidationError):
        validator.validate({"bob_sase": {"public_ok": "sase"}})
    with pytest.raises(ValidationError):
        validator.validate({"bob_sase": {"dispatch_ok": "sase"}})
    with pytest.raises(ValidationError):
        validator.validate({"bob_sase": {"unknown": True}})
