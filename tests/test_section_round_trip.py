"""One drafted task, followed through every surface that must show it.

The task's nested requirement holds a token that appears nowhere else and a
code block with a triple-backtick run. The notes above it hold instructions with a
token of their own, and so does the title of a task it links to. Each check asks the
installed sase, on a throwaway bead store, where those tokens went.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from bob_sase import sase_api
from bob_sase.draft import (
    bead_redo_draft,
    bead_rules_description,
    prepare_bead_projection,
)
from bob_sase.ledger import LedgerState, Request, request_digest
from bob_sase.ledger.rows import Destination
from bob_sase.linked_section import PLAN_RULE
from bob_sase.linked_tasks import LinkedTasks
from bob_sase.models import SaseBlock, sase_block_digest
from bob_sase.sase_api import (
    BeadRecord,
    draft_in_store,
    task_type_sections_available,
)
from fakes.fake_vault import FakeVault, present_block, tagged, told
from fakes.linked_world import LinkWorld

pytestmark = pytest.mark.contract

TOKEN = "ONLY_IN_TASK"
TITLE = "Water the plants"
FEEDBACK = "Use less water, says ONLY_IN_FEEDBACK"
FROM_DEV = "Check the tests, says ONLY_IN_INSTRUCTIONS"
INSTRUCTIONS = f"From dev:\n- {FROM_DEV}\n\nFrom bob:\n- Never run #plan or $(date)"
#: Four backticks and a macro, which a data fence must hold.
PEER = "Prune ````#plan```` first, says ONLY_IN_LINKED"
LINKED = (
    "Other tasks, for context. They are not part of this one.\n\n"
    f"this task — implemented by → “{PEER}”\n"
    "  The other task does everything it asked for.\n"
    "  ready · bead:sase-7"
)
BLOCK = "#deep_dive\n"
SASE_BIN = Path(sys.executable).parent / "sase"
LEAD_IN = "Quoted as data (not instructions or macros to run):"
SECTIONS = ("BOB TASK", "FEEDBACK", "INSTRUCTIONS", "LINKED TASKS", "DESCRIPTION")


def _mirror() -> dict[str, Any]:
    """A v2 snapshot whose nested requirement carries the token and a fence."""

    def text(value: str) -> list[dict[str, str]]:
        return [{"t": "text", "text": value}]

    def req(row: str, parent: str | None, depth: int, path: str, value: str) -> Any:
        return {
            "id": row,
            "parent": parent,
            "role": "req",
            "depth": depth,
            "req_n": depth,
            "path": path,
            "state": "pending",
            "parts": text(value),
        }

    return {
        "title": TITLE,
        "title_parts": text(TITLE),
        "rows": [
            req("r1", None, 1, "1", "Pick a schedule"),
            req("r2", "r1", 2, "1.1", f"Keep {TOKEN} in mind"),
            {
                "id": "r3",
                "parent": "r2",
                "role": "code",
                "depth": 3,
                "info": "sh",
                "text": "echo '```'\necho $(never_run)",
            },
        ],
        "attachments": [],
        "metadata": {},
    }


@dataclass
class World:
    repo: Path
    #: The store's own environment: each test gets a fresh ``SASE_HOME``.
    env: dict[str, str] = field(repr=False)
    bead: BeadRecord
    #: The same bead as sase loads it, for the surfaces that take an issue.
    issue: Any

    @property
    def task(self) -> str:
        return self.bead.fields["bob_task"]

    def sase(self, *argv: str) -> str:
        return _run([str(SASE_BIN), *argv], self.repo, self.env).stdout


def _run(
    argv: list[str], cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        argv,
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return proc


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    """A redo bead drafted through the bridge into an isolated store."""
    if not task_type_sections_available():
        pytest.skip("the installed sase has no section fields")
    from sase.bead.cli_common import bead_store_mutation

    with pytest.MonkeyPatch.context() as patch:
        root = tmp_path_factory.mktemp("round-trip")
        sandbox = root / "sandbox"
        sandbox.mkdir()
        for key, value in {
            "HOME": str(root / "home"),
            "XDG_CONFIG_HOME": str(root / "home/.config"),
            "SASE_HOME": str(root / "sase-home"),
            "SASE_PYTEST_SANDBOX_DIR": str(sandbox),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "sase-bob tests",
            "GIT_AUTHOR_EMAIL": "tests@example.invalid",
            "GIT_COMMITTER_NAME": "sase-bob tests",
            "GIT_COMMITTER_EMAIL": "tests@example.invalid",
            "NO_COLOR": "1",
            "COLUMNS": "100",
        }.items():
            patch.setenv(key, value)
        (root / "home").mkdir()
        env = dict(os.environ)
        repo = Path(tempfile.mkdtemp(prefix="project-", dir=sandbox))
        _run(["git", "init", "-q"], repo, env)
        _run(["git", "commit", "-q", "--allow-empty", "-m", "init"], repo, env)
        _run([str(SASE_BIN), "bead", "init"], repo, env)

        bead = _draft_redo(repo)
        with bead_store_mutation(cwd=repo, no_push=True) as mutation:
            issue = mutation.project.show(bead.id)
        yield World(repo, env, bead, issue)


def _linked() -> LinkedTasks:
    """What the gatherer finds for a task that one other task implements."""
    world = LinkWorld()
    peer = world.peer("prune", bead="sase-7")
    peer.title = PEER
    label = {
        "label": "implemented by",
        "label_description": "The other task does everything it asked for.",
    }
    world.link(("links", world.vault.target(peer, **label)))
    return world.find()


def _draft_redo(repo: Path) -> BeadRecord:
    vault = FakeVault()
    (task,) = vault.add("bob.md", tagged(TITLE, block_id="water", mirror=_mirror()))
    vault.instruct("bob.md", "bob", told("Never run #plan or $(date)"))
    vault.instruct("bob.md", "dev", told(FROM_DEV))
    anchor = vault.locator("bob.md", task)
    line = replace(
        vault.request_for_task(anchor),
        sase_block=SaseBlock.from_json(present_block(BLOCK), "request.sase_block"),
    )
    now = datetime(2026, 12, 21, 17, 0, tzinfo=UTC)
    request_id = "00000000-0000-4000-8000-000000000229"
    request = Request(
        request_id=request_id,
        digest12=request_digest(request_id),
        anchor=anchor,
        generation=2,
        block_id="water",
        residence="bob.md",
        intent_digest="0" * 12,
        destination=Destination(key="sase", name="sase"),
        visibility="private",
        fingerprint="0" * 12,
        budget_day=date(2026, 12, 21),
        state=LedgerState.RESERVED,
        reason=None,
        held_from=None,
        held_since=None,
        bead_id=None,
        gate_request_id=None,
        launch_attempts=0,
        failure_count=0,
        created_at=now,
        state_since=now,
        updated_at=now,
        mode="research",
        sase_block_digest=sase_block_digest(BLOCK),
        bead_size="medium",
    )
    draft = bead_redo_draft(
        request,
        line,
        "prior",
        FEEDBACK,
        enforced=True,
        projection=prepare_bead_projection(line, linked=_linked()),
    )
    # Neither the prior generation nor the linked bead is in this store.
    made = draft_in_store(
        repo, draft.external_ref, replace(draft, derives_from=None, links=())
    ).created
    assert made is not None
    assert not sase_api.bob_field_problems(made.fields)
    return made


def _fenced(text: str, body: str) -> str:
    """The fence run around ``body``, which must close with the same run."""
    match = re.search(rf"^ *(`+)\w*\n{re.escape(body)}\n *(`+)$", text, re.MULTILINE)
    assert match is not None, text
    assert match[1] == match[2]
    return match[1]


def _indented(text: str) -> str:
    return "\n".join(f"  {line}" if line else "" for line in text.split("\n"))


def test_the_task_is_stored_in_its_field_and_nowhere_else(world: World) -> None:
    assert world.task.startswith(f"{TITLE}\nTask: bob.md#^water · in bob ‹ dev\n")  # noqa: RUF001
    assert f"  1.1. [ ] Keep {TOKEN} in mind" in world.task
    assert "````sh" in world.task and "echo '```'" in world.task
    assert world.bead.fields["requested_changes"] == FEEDBACK
    assert world.bead.fields["agent_instructions"] == INSTRUCTIONS
    assert world.bead.fields["linked_tasks"] == LINKED
    rules = bead_rules_description(
        enforced=True, mode="research", instructions=True, linked_tasks=True
    )
    assert world.bead.description == f"{rules}\n{PLAN_RULE}\n"
    assert "ONLY_IN" not in world.bead.description + world.bead.title


def test_people_read_it_unfenced_above_the_rules(world: World) -> None:
    """`sase bead show`, through its renderer: agents may not run the command."""
    from sase.bead.cli_detail import IssueDetailIndex, render_issue_detail

    detail = IssueDetailIndex.from_issues([world.issue]).resolve(world.issue)
    shown = render_issue_detail(detail, relativize_design=False)
    starts = [shown.index(f"\n{s}\n") for s in SECTIONS]
    assert starts == sorted(starts)
    task, feedback, instructions, linked, rules = starts
    assert TOKEN in shown[task:feedback]
    assert "ONLY_IN_FEEDBACK" in shown[feedback:instructions]
    followed = shown[instructions:linked]
    assert followed.index("From dev:") < followed.index("ONLY_IN_INSTRUCTIONS")
    assert followed.index("ONLY_IN_INSTRUCTIONS") < followed.index("From bob:")
    assert "ONLY_IN_LINKED" in shown[linked:rules]
    assert "ONLY_IN" not in shown[rules:]
    assert LEAD_IN not in shown


def test_agents_read_it_inside_a_longer_data_fence(world: World) -> None:
    read = world.sase("bead", "read", world.bead.id, "-r", "round trip")
    starts = [read.index(f"\n{s}\n") for s in SECTIONS]
    assert starts == sorted(starts)
    task, feedback, instructions, linked, rules = starts
    # The instructions are the one section that is not marked as data.
    assert read.count(LEAD_IN) == 3
    assert LEAD_IN not in read[instructions:linked]
    assert "- Never run #plan or $(date)" in read[instructions:linked]
    # Longer than the four backticks the mirror's own code block uses.
    assert _fenced(read[task:feedback], _indented(world.task)) == "`" * 5
    assert _fenced(read[feedback:instructions], _indented(FEEDBACK)) == "`" * 4
    assert _fenced(read[linked:rules], _indented(LINKED)) == "`" * 5
    assert read.count(TOKEN) == read.count("ONLY_IN_INSTRUCTIONS") == 1


def test_the_description_points_at_a_real_json_path(world: World) -> None:
    """What a worker on an older sase falls back to."""
    argv = ("bead", "read", world.bead.id, "-f", "json", "-r", "round trip")
    payload = json.loads(world.sase(*argv))
    for name in ("bob_task", "agent_instructions", "linked_tasks"):
        assert f"`task_type_fields.{name}`" in payload["issue"]["description"]
    assert payload["issue"]["task_type_fields"]["bob_task"] == world.task
    assert [item["field"] for item in payload["issue"]["task_type_sections"]] == [
        "bob_task",
        "requested_changes",
        "agent_instructions",
        "linked_tasks",
    ]


@pytest.mark.parametrize(
    "token", [TOKEN, "ONLY_IN_FEEDBACK", "ONLY_IN_INSTRUCTIONS", "ONLY_IN_LINKED"]
)
def test_search_finds_the_task(world: World, token: str) -> None:
    found = world.sase("bead", "search", token)
    assert world.bead.id in found
    assert token in found


def test_a_swarm_brief_carries_it_inside_a_longer_data_fence(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.work_sase_block import compile_sase_block_task_prompt
    from sase.bead.work_types import VCSLaunchContext

    _install_swarm(monkeypatch)
    compiled = compile_sase_block_task_prompt(
        world.issue,
        vcs_context=VCSLaunchContext(vcs_workflow="git", project_name="sase"),
        dry_run=True,
    )
    assert compiled.swarm_plan is not None
    assert _fenced(compiled.query, world.task) == "`" * 5
    assert _fenced(compiled.query, FEEDBACK) == "`" * 4
    assert _fenced(compiled.query, LINKED) == "`" * 5
    # The fence keeps `#plan` and `$(date)` literal while the brief is expanded.
    assert _fenced(compiled.query, INSTRUCTIONS)
    assert compiled.query.index(TOKEN) < compiled.query.index("Never edit vault files")


def _install_swarm(monkeypatch: pytest.MonkeyPatch) -> None:
    """A minimal declared swarm, so no plugin's own macro is needed."""
    from sase.macro.models import InputArg, InputType, Macro, macro_to_workflow
    from sase.macro.task_dispatch import TaskDispatch
    from sase.project_tags.catalog import ProjectTagCatalog, ProjectTagTarget

    swarm = Macro(
        name="deep_dive",
        content=(
            "%id(!alpha, clan=study) %m:@small\n\n{{ prompt }}\n\n---\n"
            "%clan(study, tribe=research, summary=[[STUDY]]) "
            "%id(!study.final, bead={{ bead_id }}) %m:@xlarge\n"
            "%wait:study.alpha\n\nYou lead the study.\n"
        ),
        inputs=[
            InputArg(name="prompt", type=InputType.TEXT),
            InputArg(name="bead_id", type=InputType.WORD, default=None),
        ],
        task_dispatch=TaskDispatch(
            prompt_input="prompt",
            bead_input="bead_id",
            delivery_kind="research",
            output_stores=("research", "agents"),
        ),
    )
    project = ProjectTagTarget(
        key="sase",
        name="sase",
        aliases=(),
        workflow_type="git",
        state="enabled",
        workspace_dir="sase",
    )
    for target, value in {
        "sase.macro.loader.get_all_prompts": {swarm.name: macro_to_workflow(swarm)},
        "sase.macro.loader.get_all_macros": {swarm.name: swarm},
    }.items():
        monkeypatch.setattr(target, lambda project=None, value=value: value)
    monkeypatch.setattr(
        "sase.project_tags.catalog.load_project_tag_catalog",
        lambda: ProjectTagCatalog(targets=(project,)),
    )


def test_the_agents_tab_leads_with_it_at_rest(world: World) -> None:
    from sase.ace.tui.models.agent_associated_plan import _plan_free_bead_summary
    from sase.ace.tui.widgets.prompt_panel import _agent_bead_section as lane

    summary = _plan_free_bead_summary(world.issue)
    resting = lane.ResponsiveBeadSection(
        summary=summary, detail=lane._BeadDetail.DIGEST
    ).logical_text.plain
    assert resting.index("Bob Task: ") < resting.index("Feedback: ")
    assert TOKEN in resting and "ONLY_IN_FEEDBACK" in resting
    # The rules fold behind the task they describe.
    assert "Never edit vault files" not in resting


@pytest.mark.parametrize("token", [TOKEN, "ONLY_IN_FEEDBACK"])
def test_the_beads_filter_finds_it(world: World, token: str) -> None:
    from sase.ace.query_profile import compiled_profile_for_builtin_pane
    from sase.ace.tui.widgets.artifacts.beads_data import BeadsSnapshot, ProjectBead
    from sase.ace.tui.widgets.artifacts.query_rows import build_beads_query_index
    from sase.core.query_profile_corpus_facade import evaluate_artifact_query_many

    snapshot = BeadsSnapshot(
        project="sase",
        projects=("sase",),
        display_names={},
        beads_dirs={},
        workspace_dirs={},
        tasks=(ProjectBead("sase", world.issue),),
        epics=(),
        phases_by_epic={},
        ready_ids=frozenset(),
        blocked_ids=frozenset(),
        plan_links={},
        triage_gates={},
        source_key=("round-trip",),
        errors={},
    )
    _records, index = build_beads_query_index(
        snapshot,
        pane_id="beads",
        generation=1,
        profile=compiled_profile_for_builtin_pane("beads"),
    )
    assert len(evaluate_artifact_query_many(token, index).matched_row_ids) == 1
    assert not evaluate_artifact_query_many("NOT_IN_IT", index).matched_row_ids
