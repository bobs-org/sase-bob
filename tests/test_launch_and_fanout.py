"""Launch facts (with the agent_meta.json fallback) and the bind-once rule."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bob_sase.fanout import LEAD_SUFFIX, decide, lead_of
from bob_sase.launch import project_label, resolve_launch, run_key_for

PROJECT_FILE = "/p/gh_bobs-org__bob-cli/gh_bobs-org__bob-cli.sase"


def _artifacts(tmp_path: Path, meta: object | None = None) -> Path:
    artifacts = tmp_path / "artifacts" / "20261214183300"
    artifacts.mkdir(parents=True)
    if meta is not None:
        text = meta if isinstance(meta, str) else json.dumps(meta)
        (artifacts / "agent_meta.json").write_text(text)
    return artifacts


def test_facts_from_env_and_agent_meta(tmp_path: Path) -> None:
    artifacts = _artifacts(
        tmp_path,
        {
            "name": "from-meta",
            "model": "opus",
            "agent_clan": "research.6t",
            "workspace_num": 3,
        },
    )
    facts = resolve_launch(
        {
            "SASE_AGENT_NAME": "bob-cli-k3",
            "SASE_ARTIFACTS_DIR": str(artifacts),
            "SASE_AGENT_PROJECT_FILE": PROJECT_FILE,
        }
    )
    assert facts.agent == "bob-cli-k3"
    assert facts.agent_source == "env"
    assert facts.run == "20261214183300"
    assert facts.model == "opus"
    assert facts.project == "bob-cli"
    assert facts.clan == "research.6t"
    assert facts.artifacts_dir == artifacts
    assert facts.meta["workspace_num"] == 3


def test_agent_name_falls_back_to_agent_meta(tmp_path: Path) -> None:
    artifacts = _artifacts(
        tmp_path, {"name": "bob-cli-k3", "project_file": "/p/home/home.sase"}
    )
    facts = resolve_launch(
        {"SASE_ARTIFACTS_DIR": str(artifacts), "SASE_AGENT_NAME": ""}
    )
    assert facts.agent == "bob-cli-k3"
    assert facts.agent_source == "agent_meta.json"
    assert facts.project == "home"


@pytest.mark.parametrize("meta", [None, "not json", "[1, 2]", {"name": "  "}])
def test_no_name_anywhere(tmp_path: Path, meta: object | None) -> None:
    artifacts = _artifacts(tmp_path, meta)
    facts = resolve_launch({"SASE_ARTIFACTS_DIR": str(artifacts)})
    assert facts.agent is None
    assert facts.agent_source is None
    assert facts.clan is None and facts.model is None


def test_without_artifacts_dir_the_timestamp_is_the_run() -> None:
    facts = resolve_launch(
        {"SASE_AGENT_NAME": "a", "SASE_AGENT_TIMESTAMP": "20261214183300"}
    )
    assert facts.run == "20261214183300"
    assert facts.artifacts_dir is None
    assert resolve_launch({}).run is None


def test_run_key_and_project_label() -> None:
    assert run_key_for(Path("/x/ace-run/202612/14/20261214183300")) == "20261214183300"
    assert project_label("gh_bbugyi200__dev") == "dev"
    assert project_label("gh_sase-org__sase") == "sase"
    assert project_label("home") == "home"
    assert project_label("odd__") == "odd__"


# --------------------------------------------------------------------------- #
# The bind-once rule
# --------------------------------------------------------------------------- #


def test_a_single_launch_binds_itself() -> None:
    decision = decide("bob-cli-k3", None)
    assert decision.binds
    assert decision.lead == "bob-cli-k3"
    assert decision.clan is None


def test_a_research_swarm_binds_exactly_once_through_its_final() -> None:
    clan = "research.6t"
    members = ["cdx", "cld", "grk", "mus", "final", "image", "linker", "plan"]
    decisions = [decide(f"{clan}.{member}", clan) for member in members]
    binders = [d for d in decisions if d.binds]
    assert len(binders) == 1
    assert binders[0].lead == f"{clan}.{LEAD_SUFFIX}" == lead_of(clan)
    skipped = [d for d in decisions if not d.binds]
    assert all(d.lead == "research.6t.final" for d in skipped)
    assert "fan-out member of clan research.6t" in skipped[0].reason


def test_a_clan_without_a_final_never_binds_automatically() -> None:
    assert not decide("beads-2.7", "beads-2").binds
