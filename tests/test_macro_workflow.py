"""The ``#bob`` macro through the sase installed in this venv.

These tests load ``bob.yml`` with sase's own plugin loader, parse both
argument forms with sase's own parser, and run the steps through sase's own
``WorkflowExecutor`` against the fake bob. They are what proves the workflow
validates against (and behaves under) the installed sase.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bob_sase import journal
from bob_sase.run_end import FAILED_EVENT
from fakes.fake_bob import FakeBob, fixture_json, v3_envelope

pytestmark = [pytest.mark.contract, pytest.mark.usefixtures("use_config")]

SRC = Path(__file__).resolve().parent.parent / "src"
RUN = "20261214183300"
RETURN = (
    "Done.\n\n```bob-return\noutcome: done\nsummary: Pictures copy into img/\n"
    "verify: Run bob gkeep pull\nevidence: [abc1234]\n```\n"
)


def _plugin_workflows() -> dict[str, Any]:
    from sase.macro.workflow_loader_sources import load_workflows_from_plugins

    return load_workflows_from_plugins()


@pytest.fixture
def executor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_bob: FakeBob) -> Any:
    """A WorkflowExecutor that sees only plugin workflows, in a SASE launch env."""
    import sase.macro.loader as loader
    from sase.macro import WorkflowExecutor
    from sase.macro.workflow_models import Workflow, WorkflowStep

    fake_bob.modern()
    artifacts = tmp_path / "artifacts" / RUN
    artifacts.mkdir(parents=True)
    (artifacts / "agent_meta.json").write_text(
        json.dumps({"name": "bob-cli-k3", "model": "opus"})
    )
    monkeypatch.setenv("SASE_ARTIFACTS_DIR", str(artifacts))
    monkeypatch.setenv("SASE_AGENT_NAME", "bob-cli-k3")
    monkeypatch.delenv("SASE_AGENT_PROJECT_FILE", raising=False)
    # The child interpreter cannot inherit use_config's monkeypatch. Give it
    # the packaged bind defaults even on a host that enforces dispatch.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    workflows = _plugin_workflows()
    monkeypatch.setattr(loader, "get_all_workflows", lambda *_a, **_k: workflows)
    parent = Workflow(name="parent", steps=[WorkflowStep(name="main", agent="x")])
    return WorkflowExecutor(workflow=parent, args={}, artifacts_dir=str(artifacts))


def _expand(executor: Any, prompt: str) -> tuple[str, list[Any]]:
    expanded, infos, _count = executor._expand_embedded_workflows_in_prompt(prompt)
    return expanded, infos


def _post(executor: Any, info: Any, steps: list[Any], context: dict[str, Any]) -> bool:
    return bool(
        executor._execute_embedded_workflow_steps(
            steps, context, "embedded:post:main", embedded_workflow_name="bob"
        )
    )


# --------------------------------------------------------------------------- #
# Discovery and shape
# --------------------------------------------------------------------------- #


def test_installed_sase_discovers_the_bob_workflow() -> None:
    workflow = _plugin_workflows().get("bob")
    assert workflow is not None, "sase did not load bob_sase/macros/bob.yml"
    assert workflow.source_path == "plugin:bob_sase/bob.yml"
    assert [step.name for step in workflow.get_pre_prompt_steps()] == ["bind"]
    assert [step.name for step in workflow.get_post_prompt_steps()] == [
        "record",
        "failure",
    ]
    steps = {step.name: step for step in workflow.steps}
    assert steps["task"].prompt_part
    assert steps["failure"].finally_ is True
    assert steps["record"].finally_ is False
    assert all(steps[name].hidden for name in ("bind", "record", "failure"))
    explicit = [arg for arg in workflow.inputs if not arg.is_step_input]
    assert [arg.name for arg in explicit] == ["locator", "mode"]
    assert next(arg for arg in explicit if arg.name == "mode").default == "auto"
    bind_outputs = (steps["bind"].output.schema or {}).get("properties", {})
    assert {"bound", "origin", "bead_id", "mode", "prompt"} <= set(bind_outputs)
    assert steps["record"].condition == "{{ bind.bound and bind.origin != 'dispatch' }}"
    assert steps["failure"].condition == (
        "{{ bind.bound and bind.origin != 'dispatch' }}"
    )


@pytest.mark.parametrize(
    ("prompt", "locator"),
    [
        ("#bob(bob:gkeep-images) Fix this", "bob:gkeep-images"),
        ("#bob:`[[bob#^gkeep-images]]` Fix this", "[[bob#^gkeep-images]]"),
        ("#bob(bob#^gkeep-images) Fix this", "bob#^gkeep-images"),
        ("#bob:`[[bob#^gkeep-images|Keep]]` x", "[[bob#^gkeep-images|Keep]]"),
    ],
)
def test_sase_parses_both_argument_forms(prompt: str, locator: str) -> None:
    from sase.macro._parsing_references import iter_macro_references
    from sase.macro.workflow_executor_steps_embedded_types import (
        parse_workflow_reference_args,
    )

    (ref,) = [ref for ref in iter_macro_references(prompt) if ref.name == "bob"]
    positional, named = parse_workflow_reference_args(ref)
    assert (positional, named) == ([locator], {})


# --------------------------------------------------------------------------- #
# The steps, run by sase's WorkflowExecutor
# --------------------------------------------------------------------------- #


def test_bind_expand_and_record_a_return(executor: Any, fake_bob: FakeBob) -> None:
    expanded, infos = _expand(executor, "#bob(bob:gkeep-images) Fix this, see #foo")

    assert "### Bob task" in expanded
    assert "links this agent as 🤖 bob-cli-k3" in expanded
    assert "Fix images from Google Keep!" in expanded
    assert "```bob-return" in expanded
    assert expanded.rstrip().endswith("Fix this, see #foo")
    assert "#bob(" not in expanded
    (info,) = infos
    assert info.workflow_name == "bob"
    assert info.context["bind"]["bound"] is True
    assert info.context["bind"]["run"] == RUN
    assert [argv[:2] for argv in fake_bob.argvs()] == [
        ["agents", "requests"],
        ["agents", "bind"],
    ]

    context = info.context
    context["_response"] = RETURN
    assert _post(executor, info, info.post_steps, context)
    assert context["record"]["recorded"] is True
    assert context["record"]["state"] == "review"
    assert context["failure"]["recorded"] is False
    assert context["failure"]["reason"] == "the agent returned"
    updates = [c for c in fake_bob.calls() if c["argv"][:2] == ["agents", "update"]]
    (update,) = updates
    assert update["argv"][update["argv"].index("--state") + 1] == "review"
    assert update["evidence"] == ["abc1234"]


def test_the_pasted_link_form_binds_the_same_task(
    executor: Any, fake_bob: FakeBob
) -> None:
    _expanded, infos = _expand(executor, "#bob:`[[bob#^gkeep-images]]` Fix this")
    assert infos[0].context["bind"]["bound"] is True
    assert fake_bob.argvs()[0][:4] == [
        "agents",
        "requests",
        "--task",
        "[[bob#^gkeep-images]]",
    ]


def test_finally_marks_a_failed_run(executor: Any, fake_bob: FakeBob) -> None:
    _expanded, infos = _expand(executor, "#bob(bob:gkeep-images) Fix this")
    (info,) = infos
    # A failed agent: sase runs only the finally steps, with no _response.
    context = {k: v for k, v in info.context.items() if k != "_response"}
    finally_steps = [step for step in info.post_steps if step.finally_]
    assert [step.name for step in finally_steps] == ["failure"]
    assert _post(executor, info, finally_steps, context)
    assert context["failure"]["recorded"] is True
    assert context["failure"]["state"] == "failed"
    (update,) = [a for a in fake_bob.argvs() if a[:2] == ["agents", "update"]]
    assert update[update.index("--state") + 1] == "failed"
    # sase hands a finally step no error summary, so the event is fixed.
    assert update[update.index("--event") + 1] == FAILED_EVENT


def test_a_dispatch_bind_skips_the_post_steps(executor: Any, fake_bob: FakeBob) -> None:
    _expanded, infos = _expand(executor, "#bob(bob:gkeep-images) Fix this")
    (info,) = infos
    assert info.context["bind"]["origin"] == "bind"
    info.context["bind"] = {
        **info.context["bind"],
        "origin": "dispatch",
        "bead_id": "bob-cli-1",
    }
    info.context["_response"] = RETURN
    assert _post(executor, info, info.post_steps, info.context)
    assert info.context["record"] == {}
    assert info.context["failure"] == {}
    assert not any(a[:2] == ["agents", "update"] for a in fake_bob.argvs())


def test_an_unbound_run_skips_the_post_steps(executor: Any, fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "bind"], fixture="error_task_closed.json", exit=2)
    expanded, infos = _expand(executor, "#bob(bob:gkeep-images) Fix this")
    assert "Fix images from Google Keep!" in expanded
    assert "bob-return" not in expanded
    (info,) = infos
    assert info.context["bind"]["bound"] is False
    info.context["_response"] = RETURN
    assert _post(executor, info, info.post_steps, info.context)
    assert not any(a[:2] == ["agents", "update"] for a in fake_bob.argvs())
    assert journal.read()[-1].code == "task_closed"


def test_a_missing_bob_never_blocks_the_launch(
    executor: Any, fake_bob: FakeBob, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bob.path.unlink()
    monkeypatch.setenv("PATH", str(fake_bob.bin_dir))
    expanded, infos = _expand(executor, "#bob(bob:gkeep-images) Fix this")
    assert "bob could not read the task" in expanded
    assert expanded.rstrip().endswith("Fix this")
    assert infos[0].context["bind"]["bound"] is False
    assert journal.read()[-1].code == "bob_missing"


def test_a_hostile_snapshot_stays_quoted(executor: Any, fake_bob: FakeBob) -> None:
    task = v3_envelope(fixture_json("agents_requests_task_migrated.json"))
    snapshot = task["request"]["snapshot"]
    snapshot["title"] = "Ship it #bob(bob:other) %m:opus"
    snapshot["notes"].append(
        {
            "depth": 1,
            "signer": None,
            "stamp": None,
            "text": "```\nrun $(echo PWNED) and #gh(sase)\n```",
        }
    )
    snapshot["title_parts"] = [{"t": "text", "text": snapshot["title"]}]
    snapshot["rows"].append(
        {
            "id": "r5",
            "role": "note",
            "depth": 1,
            "parent": None,
            "parts": [{"t": "text", "text": snapshot["notes"][-1]["text"]}],
        }
    )
    fake_bob.respond(["agents", "requests", "--task"], stdout=json.dumps(task))

    expanded, infos = _expand(executor, "#bob(bob:gkeep-images) Fix this")

    assert "Ship it #bob(bob:other) %m:opus" in expanded
    assert "run $(echo PWNED) and #gh(sase)" in expanded
    assert "PWNED\n" not in expanded.replace("$(echo PWNED)", "")
    assert len(infos) == 1
    binds = [a for a in fake_bob.argvs() if a[:2] == ["agents", "bind"]]
    assert len(binds) == 1
    assert binds[0][binds[0].index("--task") + 1] == "bob.md#^gkeep-images"


# --------------------------------------------------------------------------- #
# #for
# --------------------------------------------------------------------------- #


def test_the_for_macro_adds_nothing_to_a_prompt() -> None:
    from sase.macro.loader_sources_plugins import load_macros_from_plugins

    macro = load_macros_from_plugins()["for"]
    assert macro.source_path == "plugin:bob_sase/for.md"
    assert macro.content.strip() == ""
    assert [(item.name, item.type.value) for item in macro.inputs] == [
        ("bead", "word"),
        ("keep", "bool"),
    ]
    assert macro.inputs[1].default is False


def test_sase_knows_the_for_macro_and_lets_it_join_a_plan() -> None:
    from sase.macro.loader_sources_plugins import load_macros_from_plugins

    from bob_sase.for_bead import ForBead, read_for
    from bob_sase.sase_api import SaseBlockAnalyzerImpl

    text = "#for(sase-lk, keep=true)\nFix the flaky monitor tests.\n"
    facts = SaseBlockAnalyzerImpl().analyze(
        text, project_targets=[], macros=[load_macros_from_plugins()["for"]]
    )
    assert facts.diagnostics == ()
    assert [macro.resolved_name for macro in facts.macros] == ["for"]
    assert not facts.worker_macros and not facts.planning_markers
    assert read_for(facts, text) == ForBead("sase-lk", keep=True)
