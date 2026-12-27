"""Real-binary E2E proofs for v2 ``sase_block`` dispatch (phase 4).

Runs against a debug ``bob`` and the real source ``sase`` / ``sase-core`` in
the enforced mixed sandbox (private ``body``, public ``sase``). Each proof
writes vault task notes with direct-child ``sase`` fences, ticks the real
dispatch loop, and checks ledger, bead, gate, and privacy surfaces.

Proofs:

1. ``blocks_dispatch``: modifier-only, planning, declared-swarm, and planning
   swarm blocks settle and bind. Each bead carries Bob's exact payload (the
   structural dedent with the single framing newline removed, meaningful
   whitespace kept), its digest, size, and linker facts, which survive
   binding and launch. Scan and preview agree on the planning swarm (research
   delivery, large, plans and research stores), and every case compiles
   through the real dry-run ``compile_sase_block_task_prompt``. The sandbox's
   ``default_model`` is ``@small``, which no bead size maps to: the planning
   block launches on it, a block's own ``%m:@xlarge`` beats it, and swarm beads
   store none. Preview names the same winner for every case.
2. ``project_override``: a private-source note whose recipe overrides to the
   public project is refused (``private_source``). A distinct marker lives only
   inside that recipe; the exact v2 Bob ``sase_block.text`` leaf is the one
   allowance, and the public project's real stores plus the shared ledger,
   gates, logs, and notifications are scanned strictly with zero drafts on the
   refusal and on retick. Unknown, disabled, and multi-project overrides
   refuse; a valid private override routes.
3. ``malformed``: unclosed and duplicate blocks refuse with rows, zero beads.
4. ``digest_race``: editing the vault block after staging holds admission as
   ``changed`` with zero launches.
5. ``cmdsub_gate``: a ``$(...)`` block under approved authority is never
   granted; it receives an individual confirmation gate whose notes and
   preview hold the raw payload plus both the exact ``sase_block_digest`` and
   Bob's live ``block_digest``, and launches only after answering ``launch``.
6. ``retired_tags``: old tags refuse with and without recipes while a plain
   ``#agent`` control remains dispatchable.
7. ``plan_mode_required``: a planning swarm refuses with zero drafts while
   plan mode is disabled, even though research mode stays enabled.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

#: The sandbox's ``bob_sase.dispatch.default_model``. It differs from both size
#: aliases (``@medium``, ``@large``) and from the modifier block's ``@xlarge``.
_DEFAULT_MODEL = "@small"

#: Ledger states a request reaches only after Bob bound its claim.
_BOUND_STATES = frozenset({"gated", "launching", "launched"})


def _sase_digest(text: str) -> str:
    return f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


def _bob_payload(authored: str) -> str:
    """Bob's ``sase_block.text`` for an authored recipe.

    ``_fenced_block`` indents each recipe line beneath the task, Bob removes
    that structural indent and the single framing newline before the closing
    fence, and keeps every other byte (blank lines, deeper indents, trailing
    spaces) exactly.
    """
    return authored[:-1] if authored.endswith("\n") else authored


def _write_note(
    mixed: Any,
    *,
    stem: str,
    project_name: str,
    lines: list[str],
) -> Path:
    note_path = mixed.vault / "areas" / f"{stem}.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "---\n"
        'type: "[[project]]"\n'
        f"sase_project: {project_name}\n"
        "---\n\n"
        f"# {project_name}\n\n" + "".join(lines)
    )
    note_path.write_text(body, encoding="utf-8")
    return note_path


def _fenced_block(task: str, block: str) -> str:
    """``task`` owning a direct-child ``sase`` fence of ``block``.

    Recipe lines sit at the list item's content column (two spaces), as an
    author writes them; blank lines stay blank.
    """
    body = "".join(
        f"  {line}" if line.strip() else line
        for line in block.splitlines(keepends=True)
    )
    return f"{task}  ```sase\n{body}  ```\n"


def _tick(mixed: Any, label: str) -> Any:
    result = mixed.tick()
    if result.errors:
        raise AssertionError(f"{label} tick failed: {result.errors}")
    return result


def _settle(mixed: Any, label: str) -> None:
    _tick(mixed, f"{label} observe")
    mixed.advance(61)
    _tick(mixed, f"{label} dispatch")


def _request_with_block_text(mixed: Any, needle: str) -> Any:
    """The ledger request whose bead carries a block containing ``needle``."""
    for request in mixed.requests():
        if not request.sase_block_digest or request.bead_id is None:
            continue
        bead = mixed.beads.bead(request.destination.key, str(request.bead_id))
        if bead is None:
            continue
        text = (bead.fields or {}).get("sase_block")
        if isinstance(text, str) and needle in text:
            return request
    detail = [(r.bead_id, r.sase_block_digest) for r in mixed.requests()]
    raise AssertionError(f"no dispatched block contains {needle!r}: {detail}")


def _warning_rows(note_path: Path) -> list[str]:
    return [
        line
        for line in note_path.read_text(encoding="utf-8").splitlines()
        if "AGENT:" in line
    ]


def _task_line(note_path: Path, needle: str) -> int:
    """The 1-based line of the task whose text contains ``needle``."""
    for number, text in enumerate(
        note_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if "#task" in text and needle in text:
            return number
    raise AssertionError(f"no task line contains {needle!r}")


def _bead_ids(mixed: Any) -> set[tuple[str, str]]:
    """Every bead in both mixed stores, plus every ledger bead."""
    found: set[tuple[str, str]] = set()
    for key in (mixed.body_key, mixed.sase_key):
        for issue in mixed.beads.issues(key):
            bead_id = str(issue.get("id") or "")
            if bead_id:
                found.add((key, bead_id))
    for request in mixed.requests():
        if request.bead_id:
            found.add((request.destination.key, str(request.bead_id)))
    return found


def _drain_pending_gates(mixed: Any) -> list[str]:
    """Answer ``launch`` on every pending launch gate; return their beads."""
    drained: list[str] = []
    answered: set[str] = set()
    for request in mixed.requests():
        gate_id = request.gate_request_id
        if not gate_id or str(gate_id) in answered:
            continue
        if mixed.gates.state(str(gate_id)) != "pending":
            continue
        outcome = mixed.answer_launch(str(gate_id))
        status = getattr(outcome, "status", "")
        detail = getattr(outcome, "detail", "")
        if status != "ok" and "already answered" not in str(detail):
            raise AssertionError(f"drain Launch answer failed: {outcome!r}")
        answered.add(str(gate_id))
        drained.append(str(request.bead_id))
    return drained


def _cli_json(mixed: Any, *args: str) -> Mapping[str, Any]:
    proc = mixed.cli(*args, "-f", "json", cwd=mixed.sase_root)
    if proc.returncode != 0:
        raise AssertionError(f"sase {' '.join(args)} failed: {proc.stderr}")
    data = json.loads(proc.stdout)
    if not isinstance(data, Mapping):
        raise AssertionError(f"sase {' '.join(args)} did not print an object")
    return data


#: name -> what ``sase bob preview`` says picks the model.
_PREVIEW_MODELS: dict[str, dict[str, str | None]] = {
    "modifier": {"source": "recipe", "value": None},
    "plan": {"source": "default", "value": _DEFAULT_MODEL},
    "swarm": {"source": "swarm", "value": None},
    "planning_swarm": {"source": "swarm", "value": None},
}

#: name -> (authored recipe, unique needle, mode, size, linker, plan stores).
_DISPATCH_CASES: dict[str, tuple[str, str, str, str, bool, bool]] = {
    "modifier": ("%m:@xlarge\n", "%m:@xlarge", "direct", "medium", False, False),
    "plan": (
        "#plan\nMap the cache layers\n\n  keep this indented line  \nlast line\n",
        "Map the cache layers",
        "plan",
        "large",
        False,
        True,
    ),
    "swarm": (
        "#research_swarm(linker=true) Investigate caching\n",
        "Investigate caching",
        "research",
        "medium",
        True,
        False,
    ),
    "planning_swarm": (
        "#research_swarm(plan=true) Check the docs index\n",
        "Check the docs index",
        "research",
        "large",
        False,
        True,
    ),
}


def _set_default_model(mixed: Any) -> None:
    """Configure ``bob_sase.dispatch.default_model`` in the sandbox's sase.yml."""
    config_path = mixed.home / ".config" / "sase" / "sase.yml"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["bob_sase"]["dispatch"]["default_model"] = _DEFAULT_MODEL
    config_path.write_text(json.dumps(config) + "\n", encoding="utf-8")
    from sase.config.core import clear_config_cache

    clear_config_cache()


def _model_directives(prompt: str) -> list[str]:
    """Every line of a compiled worker prompt that sets a model."""
    return [
        line
        for line in prompt.splitlines()
        if line.lstrip().startswith(("%m:", "%m(", "%model:", "%model("))
    ]


def _check_bead_facts(mixed: Any, name: str, request: Any, stage: str) -> Any:
    """The bead and ledger carry the case's exact payload, size, and linker."""
    authored, _needle, mode, size, linker, _plans = _DISPATCH_CASES[name]
    expected_text = _bob_payload(authored)
    bead = mixed.beads.bead(mixed.sase_key, str(request.bead_id))
    if bead is None:
        raise AssertionError(f"{stage}: {name} bead is not durable")
    fields = bead.fields or {}
    if fields.get("sase_block") != expected_text:
        raise AssertionError(
            f"{stage}: {name} bead payload is not Bob's exact block: "
            f"{fields.get('sase_block')!r}"
        )
    digest = _sase_digest(expected_text)
    from bob_sase.models import sase_block_digest as model_digest

    if request.sase_block_digest != digest or model_digest(expected_text) != digest:
        raise AssertionError(f"{stage}: {name} digest mismatch")
    if fields.get("sase_block_digest") != digest:
        raise AssertionError(f"{stage}: {name} bead digest does not match")
    if request.mode != mode or fields.get("mode") != mode:
        raise AssertionError(
            f"{stage}: {name} mode {request.mode!r}/{fields.get('mode')!r}"
        )
    if request.effective_size != size or bead.size != size:
        raise AssertionError(
            f"{stage}: {name} size {request.effective_size!r}/{bead.size!r}"
        )
    stored_model = "" if mode == "research" else _DEFAULT_MODEL
    if bead.model != stored_model:
        raise AssertionError(f"{stage}: {name} bead model {bead.model!r}")
    stored_linker = fields.get("research_linker") == "true"
    if bool(request.research_linker) is not linker or stored_linker is not linker:
        raise AssertionError(
            f"{stage}: {name} linker {request.research_linker!r}/{stored_linker!r}"
        )
    if request.requires_cmdsub_gate:
        raise AssertionError(f"{stage}: {name} must not require a cmdsub gate")
    return bead


def _prove_blocks_dispatch(mixed: Any) -> dict[str, Any]:
    """Every block kind dispatches with exact, binding-stable bead facts."""
    lines = [
        _fenced_block(f"- [ ] #task Sase block {name} errand #agent\n", authored)
        for name, (authored, *_rest) in _DISPATCH_CASES.items()
    ]
    note_path = _write_note(
        mixed, stem="sase-blocks", project_name=mixed.sase_name, lines=lines
    )
    relative = note_path.relative_to(mixed.vault).as_posix()

    # Bob reads each recipe exactly; scan and preview agree with dispatch.
    scan = _cli_json(mixed, "bob", "scan", "--dry-run")
    scan_items = {
        str(item.get("title") or ""): item
        for item in scan.get("tasks", [])
        if isinstance(item, Mapping)
    }
    previews: dict[str, Any] = {}
    for name, (
        authored,
        _needle,
        mode,
        size,
        _linker,
        plans,
    ) in _DISPATCH_CASES.items():
        line = _task_line(note_path, f"Sase block {name} errand")
        live = mixed.bob().request_for_note_line(relative, line)
        if live.schema_version < 2 or not live.sase_block.is_present:
            raise AssertionError(f"{name}: Bob did not report a present v2 block")
        if live.sase_block.text != _bob_payload(authored):
            raise AssertionError(
                f"{name}: Bob payload {live.sase_block.text!r} is not exact"
            )
        if live.sase_block.revision != _sase_digest(_bob_payload(authored)):
            raise AssertionError(f"{name}: Bob revision is not the exact digest")
        item = scan_items.get(f"Sase block {name} errand")
        if item is None or item.get("launchable") is not True:
            raise AssertionError(f"{name}: scan did not allow the block: {item}")
        stores = set(item.get("output_stores") or ())
        if (
            item.get("effective_mode") != mode
            or item.get("size") != size
            or item.get("sase_block_digest") != live.sase_block.revision
            or ("plans" in stores) is not plans
            or ("research" in stores) is not (mode == "research")
        ):
            raise AssertionError(f"{name}: scan disagrees with dispatch: {item}")
        preview = _cli_json(mixed, "bob", "preview", "--task", live.locator)
        if preview.get("model") != _PREVIEW_MODELS[name]:
            raise AssertionError(f"{name}: preview model {preview.get('model')}")
        if name == "planning_swarm":
            block = preview.get("sase_block")
            if not isinstance(block, Mapping):
                raise AssertionError(f"planning swarm preview has no block: {preview}")
            preview_stores = set(block.get("output_stores") or ())
            if (
                block.get("mode") != "research"
                or block.get("size") != "large"
                or not {"plans", "research"} <= preview_stores
                or block.get("digest") != live.sase_block.revision
            ):
                raise AssertionError(f"planning swarm preview disagrees: {block}")
            previews[name] = {
                "mode": block.get("mode"),
                "size": block.get("size"),
                "output_stores": sorted(preview_stores),
            }

    _settle(mixed, "sase blocks")
    requests = {
        name: _request_with_block_text(mixed, needle)
        for name, (_authored, needle, *_rest) in _DISPATCH_CASES.items()
    }
    bead_proofs: dict[str, Any] = {}
    for name, request in requests.items():
        if str(request.state) not in _BOUND_STATES:
            raise AssertionError(f"{name} did not bind: {request.state}")
        agent = mixed.bob().show_agent(str(request.bead_id))
        if agent is None:
            raise AssertionError(f"{name}: Bob has no bound agent note")
        _check_bead_facts(mixed, name, request, "after binding")
        compiled = _compile_proof(mixed, name, request)
        _authored, _needle, mode, size, linker, plans = _DISPATCH_CASES[name]
        bead_proofs[name] = {
            "bead_id": str(request.bead_id),
            "mode": mode,
            "size": size,
            "research_linker": linker,
            "plans_store": plans,
            "model_directives": compiled.get("model_directives"),
        }

    # Launch them and prove binding and launch keep every bead fact intact.
    # The sandbox submit boundary records the hand-off; with no live worker the
    # request stays ``launching`` (harvest proves ``launched`` from a worker).
    _drain_pending_gates(mixed)
    _settle(mixed, "sase blocks launch")
    submitted = {str(attempt.get("bead_id")) for attempt in mixed.submit_attempts}
    by_bead = {str(r.bead_id): r for r in mixed.requests() if r.bead_id}
    for name, request in requests.items():
        launched = by_bead.get(str(request.bead_id))
        if (
            launched is None
            or str(launched.state) not in {"launching", "launched"}
            or launched.launch_submitted_at is None
            or str(request.bead_id) not in submitted
        ):
            state = None if launched is None else str(launched.state)
            raise AssertionError(f"{name} was not handed to sase: {state}")
        _check_bead_facts(mixed, name, launched, "after launch")
        bead_proofs[name]["state_after_launch"] = str(launched.state)
        bead_proofs[name]["submitted"] = True
    return {
        "note": "areas/sase-blocks.md",
        "beads": bead_proofs,
        "previews": previews,
        "note_path": str(note_path),
    }


def _compile_proof(mixed: Any, name: str, request: Any) -> dict[str, Any]:
    """Compile one dispatched block through the real dry-run work compiler."""
    from types import SimpleNamespace

    from sase.bead.model import IssueType, PhaseSize
    from sase.bead.work_sase_block import compile_sase_block_task_prompt
    from sase.bead.work_types import VCSLaunchContext

    bead = mixed.beads.bead(mixed.sase_key, str(request.bead_id))
    if bead is None:
        raise AssertionError(f"{name} compile proof bead is missing")
    fields = dict(bead.fields or {})
    text = fields.get("sase_block")
    if not isinstance(text, str) or not text:
        raise AssertionError(f"{name} compile proof bead has no sase_block text")
    size = PhaseSize.LARGE if request.effective_size == "large" else PhaseSize.MEDIUM
    issue = SimpleNamespace(
        id=str(request.bead_id),
        issue_type=IssueType.TASK,
        task_type="bob",
        task_type_fields=fields,
        model=bead.model,
        size=size,
        title=bead.title,
        description=bead.description,
    )
    compiled = compile_sase_block_task_prompt(
        issue,
        vcs_context=VCSLaunchContext(vcs_workflow="git", project_name=mixed.sase_key),
        macro_project=mixed.sase_key,
        dry_run=True,
    )
    if not compiled.query:
        raise AssertionError(f"{name}: real sase_block compiler returned no prompt")
    _authored, _needle, mode, _size, linker, _plans = _DISPATCH_CASES[name]
    if mode == "research":
        plan = compiled.swarm_plan
        if plan is None or len(plan.segments) < 2:
            raise AssertionError(f"{name}: swarm did not compile to a clan prompt")
        if (plan.linker_name is not None) is not linker:
            raise AssertionError(f"{name}: compiled linker {plan.linker_name!r}")
        # The planner owns a planning swarm's bead; otherwise its lead does.
        # An older `#research_swarm` puts `research.` before the bead's ID.
        role = "plan" if name == "planning_swarm" else "final"
        slug = str(request.bead_id).replace(".", "_")
        owners = (f"{request.bead_id}.{role}", f"research.{slug}.{role}")
        if plan.lead_name not in owners:
            raise AssertionError(f"{name}: compiled bead owner {plan.lead_name!r}")
        return {"segments": len(plan.segments), "linker": plan.linker_name}
    if f"%id(!{request.bead_id}" not in compiled.query:
        raise AssertionError(f"{name}: compiled prompt lacks the bead identity")
    if compiled.is_planner is not (mode == "plan"):
        raise AssertionError(f"{name}: compiled planner flag {compiled.is_planner}")
    if mode == "plan" and "#plan" not in compiled.query.split():
        raise AssertionError(f"{name}: compiled prompt lost its #plan marker")
    # The block's own model wins; otherwise the bead's stored default runs.
    expected = "%m:@xlarge" if name == "modifier" else f"%m:{_DEFAULT_MODEL}"
    directives = _model_directives(compiled.query)
    if directives != [expected] or compiled.query.count("%m:") != 1:
        raise AssertionError(f"{name}: compiled model directives {directives!r}")
    return {"planner": compiled.is_planner, "model_directives": directives}


def _plain_agent_proof(mixed: Any, request: Any) -> list[str]:
    """Render a block-less ``#agent`` bead as ``sase bead work`` would."""
    from sase.bead.macros import resolve_work_task_macro
    from sase.bead.work_prompt import render_task_prompt
    from sase.bead.work_types import VCSLaunchContext

    bead = mixed.beads.bead(mixed.sase_key, str(request.bead_id))
    if bead is None or bead.model != _DEFAULT_MODEL or bead.size != "medium":
        raise AssertionError(f"plain #agent bead facts are wrong: {bead!r}")
    query = render_task_prompt(
        bead.id,
        model=bead.model,
        size=bead.size,
        work_task_macro=resolve_work_task_macro(project=mixed.sase_key),
        vcs_context=VCSLaunchContext(vcs_workflow="git", project_name=mixed.sase_key),
    )
    directives = _model_directives(query)
    if directives != [f"%m:{_DEFAULT_MODEL}"] or query.count("%m:") != 1:
        raise AssertionError(f"plain #agent model directives {directives!r}")
    return directives


def _register_disabled_project(mixed: Any) -> str:
    """Register a third project, then disable it; return its display name."""
    display = "Attic Lab"
    bare = mixed.root / "attic-lab.git"
    seed = mixed.seed_root / "attic-lab"
    seed.mkdir(parents=True, exist_ok=True)
    (seed / "README.md").write_text("Synthetic disabled project.\n", encoding="utf-8")
    mixed._run(
        ["git", "init", "--quiet", "--bare", "--initial-branch=main", str(bare)],
        cwd=mixed.root,
    )
    mixed._run(["git", "init", "--quiet", "--initial-branch=main"], cwd=seed)
    mixed._run(["git", "remote", "add", "origin", str(bare)], cwd=seed)
    mixed._run(["git", "add", "README.md"], cwd=seed)
    mixed._run(["git", "commit", "--quiet", "-m", "fixture"], cwd=seed)
    mixed._run(["git", "push", "--quiet", "--set-upstream", "origin", "main"], cwd=seed)
    mixed.cli(
        "project",
        "add",
        f"git:{bare}",
        "--no-setup",
        "--yes",
        "--name",
        display,
        cwd=mixed.root,
        check=True,
    )
    mixed.cli("project", "disable", display, "--force", cwd=mixed.root, check=True)
    from bob_sase.sase_client import SaseClient

    names = {
        project.name
        for project in SaseClient(
            sase_bin=mixed.env["SASE_BIN"], env=mixed.env
        ).projects()
    }
    if display in names:
        raise AssertionError("disabled fixture project is still listed as enabled")
    return display


def _prove_project_override(
    mixed: Any,
    public_roots: dict[str, Path],
    *,
    log_records: list[str],
    expected_bob_requests: dict[tuple[str, str], Any],
) -> dict[str, Any]:
    """Private-to-public refusal without leakage; other overrides fail closed."""
    from e2e.privacy import PRIVATE_BLOCK_MARKER, BobRequestExpectation
    from e2e.real_sase_privacy import _public_store_fingerprints, _scan_stage

    disabled = _register_disabled_project(mixed)
    marker = PRIVATE_BLOCK_MARKER
    titles = {
        "override-public": "Override to the public project",
        "override-unknown": "Override to an unknown project",
        "override-disabled": "Override to a disabled project",
        "override-multi": "Override to two projects",
    }
    recipes = {
        "override-public": f"+{mixed.sase_key}\nSummarize {marker} for the lab\n",
        "override-unknown": "+no-such-project-xyz\n",
        "override-disabled": f"+{disabled}\n",
        "override-multi": f"+{mixed.body_key}\n+{mixed.sase_key}\n",
    }
    if any(marker in title for title in titles.values()):
        raise AssertionError("the private block marker must stay out of titles")
    config_path = mixed.home / ".config" / "sase" / "sase.yml"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["bob_sase"]["private_sources"] = ["sase-override-priv"]
    config_path.write_text(json.dumps(config) + "\n", encoding="utf-8")
    from sase.config.core import clear_config_cache

    clear_config_cache()
    note_path = mixed.vault / "sase-override-priv.md"
    note_path.write_text(
        "---\n"
        'type: "[[project]]"\n'
        "---\n\n"
        "# Override privacy root\n\n"
        + "".join(
            _fenced_block(f"- [ ] #task {titles[name]} #agent\n", recipes[name])
            for name in titles
        ),
        encoding="utf-8",
    )
    relative = note_path.relative_to(mixed.vault).as_posix()
    public_line = _task_line(note_path, titles["override-public"])
    public_request = mixed.bob().request_for_note_line(relative, public_line)
    if (
        public_request.schema_version < 2
        or public_request.sase_block.text != _bob_payload(recipes["override-public"])
        or not public_request.intent_digest
        or marker in public_request.snapshot.title
    ):
        raise AssertionError("private override request identity was incomplete")
    identity = (public_request.residence, str(public_request.intent_digest))
    if identity in expected_bob_requests:
        raise AssertionError("private override request identity was not unique")
    # The exact v2 Bob input leaf is the only place the marker may appear.
    expected_bob_requests[identity] = BobRequestExpectation(
        label="private_override_block",
        mode="agent",
        sase_block=marker,
    )

    beads_before = _bead_ids(mixed)
    fingerprints_before = _public_store_fingerprints(public_roots)
    submits_before = len(mixed.submit_attempts)
    _settle(mixed, "override refusal")
    if _bead_ids(mixed) != beads_before:
        raise AssertionError("refused overrides drafted beads on the first pass")
    rows = _warning_rows(note_path)
    if len(rows) < len(titles):
        raise AssertionError(f"expected {len(titles)} override refusals, got: {rows}")
    texts = "\n".join(rows)
    if "is a private source" not in texts:
        raise AssertionError(f"private-to-public override did not refuse: {rows}")
    if "names no project" not in texts and "not an enabled SASE project" not in texts:
        raise AssertionError(f"unknown or disabled override did not refuse: {rows}")
    if "more than one +project" not in texts and "ambiguous" not in texts:
        raise AssertionError(f"multi-project override did not refuse: {rows}")
    if marker in texts:
        raise AssertionError("a refusal row quoted the private recipe")
    refused_scan = _scan_stage(
        mixed,
        public_roots,
        log_records=log_records,
        stage="private override refused",
        expected_bob_requests=expected_bob_requests,
    )
    _settle(mixed, "override stillness")
    if _bead_ids(mixed) != beads_before:
        raise AssertionError("refused overrides drafted beads on retick")
    if _public_store_fingerprints(public_roots) != fingerprints_before:
        raise AssertionError("refused overrides changed a public store")
    if len(mixed.submit_attempts) != submits_before:
        raise AssertionError("refused overrides reached the submit boundary")
    retick_scan = _scan_stage(
        mixed,
        public_roots,
        log_records=log_records,
        stage="private override retick",
        expected_bob_requests=expected_bob_requests,
    )
    for stage in (refused_scan, retick_scan):
        coverage = stage["bob_request_coverage"]
        if "private_override_block.sase_block" not in coverage.get(
            "seen_private_fields", []
        ):
            raise AssertionError(
                f"{stage['stage']}: the v2 block leaf was never matched: {coverage}"
            )

    valid = _write_note(
        mixed,
        stem="sase-override-valid",
        project_name=mixed.sase_name,
        lines=[
            _fenced_block(
                f"- [ ] #task Valid override to {mixed.body_name} #agent\n",
                f"+{mixed.body_key}\n",
            )
        ],
    )
    _settle(mixed, "valid override")
    routed = [r for r in mixed.requests() if r.destination.key == mixed.body_key]
    if not routed:
        raise AssertionError("valid +project override did not route")
    return {
        "refusal_rows": len(rows),
        "zero_drafts": True,
        "public_stores_unchanged": True,
        "scans": [refused_scan["stage"], retick_scan["stage"]],
        "public_store_count": refused_scan["public_store_count"],
        "valid_note": str(valid),
    }


def _prove_malformed(mixed: Any) -> dict[str, Any]:
    """Unclosed and duplicate blocks refuse with rows and draft zero beads."""
    unclosed_path = _write_note(
        mixed,
        stem="sase-malformed-unclosed",
        project_name=mixed.sase_name,
        lines=[
            "- [ ] #task Unclosed sase block errand #agent\n",
            "  ```sase\n",
            "  #plan\n",
        ],
    )
    duplicate_path = _write_note(
        mixed,
        stem="sase-malformed-duplicate",
        project_name=mixed.sase_name,
        lines=[
            "- [ ] #task Duplicate sase block errand #agent\n",
            "  ```sase\n",
            "  #plan\n",
            "  ```\n",
            "  ```sase\n",
            "  #plan\n",
            "  ```\n",
        ],
    )
    before = _bead_ids(mixed)
    _settle(mixed, "malformed")
    rows = _warning_rows(unclosed_path) + _warning_rows(duplicate_path)
    if len(rows) < 2:
        raise AssertionError(f"expected 2 malformed refusals, got: {rows}")
    texts = "\n".join(rows)
    for needle in ("its sase block is not closed", "more than one sase block"):
        if needle not in texts:
            raise AssertionError(f"malformed refusals miss {needle}: {rows}")
    if _bead_ids(mixed) != before:
        raise AssertionError("malformed blocks drafted beads")
    return {"refusal_rows": len(rows)}


def _prove_cmdsub_gate(mixed: Any) -> dict[str, Any]:
    """A $(...) block is never granted; it launches only via its own gate."""
    from e2e.real_sase_authority import enable_approved_launch, handoff_cli

    drained = _drain_pending_gates(mixed)
    _settle(mixed, "drain earlier gates")
    enable_approved_launch(mixed)
    applied = handoff_cli(mixed, "apply")
    if applied.get("status") != "ok" or applied.get("authority") != "approved":
        raise AssertionError(f"approved launch handoff failed: {applied}")
    block = "#plan\nRUN ::= $(echo hi)\n"
    _write_note(
        mixed,
        stem="sase-cmdsub",
        project_name=mixed.sase_name,
        lines=[
            _fenced_block("- [ ] #task Cmdsub sase block errand #agent\n", block),
        ],
    )
    _settle(mixed, "cmdsub stage")
    request = _request_with_block_text(mixed, "$(echo hi)")
    payload = _bob_payload(block)
    digest = str(request.sase_block_digest)
    if digest != _sase_digest(payload):
        raise AssertionError("cmdsub digest is not the exact payload digest")
    if not request.requires_cmdsub_gate:
        raise AssertionError("cmdsub block missed its gate flag")
    if request.bead_id is None:
        raise AssertionError("cmdsub block has no bead")
    if request.grant_state is not None:
        raise AssertionError("approved authority recorded a grant for $(...)")
    submits_before = list(mixed.submit_attempts)
    _settle(mixed, "cmdsub approved stillness")
    if len(mixed.submit_attempts) != len(submits_before):
        raise AssertionError("approved authority granted a $(...) block")
    gate_id = str(request.gate_request_id or "")
    if not gate_id:
        raise AssertionError("cmdsub block has no confirmation gate")
    live = mixed.bob().request_for_task(request.anchor)
    block_digest = str(live.digest)
    if live.sase_block.revision != digest:
        raise AssertionError("Bob's live block no longer matches the reservation")
    presentation = mixed.gates.presentation(gate_id)
    rendered = "\n".join(presentation)
    for needle in (
        "Confirm $(...) launch",
        f"sase_block_digest: {digest}",
        f"block_digest: {block_digest}",
    ):
        if needle not in rendered:
            raise AssertionError(f"cmdsub gate notes miss {needle!r}: {rendered!r}")
    from sase.notification_gates.paths import bundle_paths as _bundle_paths

    bundle = _bundle_paths("custom", gate_id)
    try:
        gate_data = json.loads(bundle.request.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AssertionError(f"cmdsub gate bundle unreadable: {exc}") from exc
    gate_payload = gate_data.get("payload")
    if not isinstance(gate_payload, Mapping) or (
        gate_payload.get("sase_block_digest") != digest
        or gate_payload.get("block_digest") != block_digest
        or gate_payload.get("requires_cmdsub_gate") is not True
    ):
        raise AssertionError(f"cmdsub gate payload misses digests: {gate_payload}")
    beads = gate_payload.get("beads")
    if beads != [str(request.bead_id)]:
        raise AssertionError(f"cmdsub gate is not individual: {beads}")
    raw_texts: list[str] = []
    resources = gate_data.get("resources", [])
    if not isinstance(resources, list):
        raise AssertionError("cmdsub gate bundle has no resources list")
    for resource in resources:
        if not isinstance(resource, dict) or resource.get("role") != "preview":
            continue
        content = resource.get("content")
        if isinstance(content, str):
            raw_texts.append(content)
            continue
        path = resource.get("path")
        if isinstance(path, str) and path:
            preview_file = bundle.root / path
            if preview_file.is_file():
                raw_texts.append(preview_file.read_text(encoding="utf-8"))
    preview = "\n".join(raw_texts)
    for needle in (
        f"sase_block_digest: {digest}",
        f"block_digest: {block_digest}",
        f"```\n{payload}\n```",
    ):
        if needle not in preview:
            raise AssertionError(f"cmdsub preview resource misses {needle!r}")
    outcome = mixed.answer_launch(gate_id)
    if getattr(outcome, "status", "") != "ok":
        raise AssertionError("cmdsub Launch answer failed")
    _settle(mixed, "cmdsub launch")
    if len(mixed.submit_attempts) <= len(submits_before):
        raise AssertionError("answered cmdsub gate did not launch")
    return {
        "bead_id": str(request.bead_id),
        "gate_id": gate_id,
        "block_digest": block_digest,
        "drained_gates": len(drained),
    }


def _prove_digest_race(mixed: Any) -> dict[str, Any]:
    """Post-approval edits hold admission as changed with zero launches."""
    block = "#plan\nRace the digest gate\n"
    note_path = _write_note(
        mixed,
        stem="sase-race",
        project_name=mixed.sase_name,
        lines=[_fenced_block("- [ ] #task Race sase block errand #agent\n", block)],
    )
    _settle(mixed, "race stage")
    raced = _request_with_block_text(mixed, "Race the digest gate")
    if raced.bead_id is None:
        raise AssertionError("race block did not stage")
    submits_before = list(mixed.submit_attempts)
    text = note_path.read_text(encoding="utf-8")
    edited = text.replace("Race the digest gate\n", "Race the digest gate revised\n")
    if edited == text:
        raise AssertionError("race edit did not change the vault note")
    note_path.write_text(edited, encoding="utf-8")
    _tick(mixed, "race edited")
    gate_id = str(raced.gate_request_id or "")
    if not gate_id:
        raise AssertionError("race block has no confirmation gate")
    mixed.answer_launch(gate_id)
    _tick(mixed, "race held")
    if len(mixed.submit_attempts) != len(submits_before):
        raise AssertionError("edited sase_block launched instead of holding")
    fresh = [r for r in mixed.requests() if r.bead_id == raced.bead_id]
    if not fresh or str(fresh[0].state) != "held":
        detail = [(r.bead_id, str(r.state)) for r in mixed.requests()]
        raise AssertionError(f"edited block did not hold as changed: {detail}")
    return {"held_state": str(fresh[0].state), "reason": fresh[0].reason}


def _prove_retired_tags(mixed: Any) -> dict[str, Any]:
    """Retired tags refuse with or without recipes; plain #agent stays healthy."""
    note_path = _write_note(
        mixed,
        stem="sase-retired-tags",
        project_name=mixed.sase_name,
        lines=[
            "- [ ] #task Legacy plan errand #agent_plan\n",
            "- [ ] #task Legacy research errand #agent_research\n",
            _fenced_block(
                "- [ ] #task Combined plan tag and block errand #agent_plan\n",
                "#plan\n",
            ),
            _fenced_block(
                "- [ ] #task Combined research tag and block errand #agent_research\n",
                "#research_swarm\n",
            ),
            "- [ ] #task Healthy direct control #agent\n",
        ],
    )
    prior_ids = {r.request_id for r in mixed.requests()}
    prior_beads = _bead_ids(mixed)
    prior_submits = len(mixed.submit_attempts)
    relative = note_path.relative_to(mixed.vault).as_posix()
    retired_requests = [
        mixed.bob().request_for_note_line(relative, _task_line(note_path, label))
        for label in (
            "Legacy plan errand",
            "Legacy research errand",
            "Combined plan tag",
            "Combined research tag",
        )
    ]
    healthy_live = mixed.bob().request_for_note_line(
        relative, _task_line(note_path, "Healthy direct control")
    )
    retired_intents = {request.intent_digest for request in retired_requests}
    if (
        len(retired_intents) != 4
        or any(not intent for intent in retired_intents)
        or not healthy_live.intent_digest
    ):
        raise AssertionError("Bob did not return stable locators for tag controls")

    _settle(mixed, "retired tags")
    requests = mixed.requests()
    new_requests = [r for r in requests if r.request_id not in prior_ids]
    if (
        len(new_requests) != 1
        or new_requests[0].intent_digest != healthy_live.intent_digest
    ):
        raise AssertionError(
            "retired tags reserved work or healthy #agent was not accepted: "
            f"{[(r.anchor, r.mode) for r in new_requests]!r}"
        )
    if new_requests[0].mode != "direct":
        raise AssertionError(
            f"healthy #agent did not dispatch directly: {new_requests[0]}"
        )
    if _bead_ids(mixed) - prior_beads != {
        (new_requests[0].destination.key, str(new_requests[0].bead_id))
    }:
        raise AssertionError("retired tags created an unexpected bead")
    if len(mixed.submit_attempts) != prior_submits:
        raise AssertionError("retired tags submitted a worker")
    if any(r.intent_digest in retired_intents for r in new_requests):
        raise AssertionError("a retired tag created a request generation")

    lines = note_path.read_text(encoding="utf-8").splitlines()
    rows = _warning_rows(note_path)
    if len(rows) != 4 or any("retired" not in row for row in rows):
        raise AssertionError(f"expected four stable retired-tag rows, got {rows!r}")
    if "#plan" not in "\n".join(lines) or "#research_swarm" not in "\n".join(lines):
        raise AssertionError("a conflicting authored recipe was changed")
    _settle(mixed, "retired tags retick")
    if len(_warning_rows(note_path)) != 4:
        raise AssertionError("retired-tag retick duplicated a refusal row")
    if len([r for r in mixed.requests() if r.request_id not in prior_ids]) != 1:
        raise AssertionError("retired-tag retick created a request")
    return {
        "retired_refusals": len(rows),
        "healthy_control_mode": new_requests[0].mode,
        "healthy_control_model_directives": _plain_agent_proof(mixed, new_requests[0]),
        "requests_created_for_retired_tags": 0,
        "worker_submissions": len(mixed.submit_attempts) - prior_submits,
    }


def _prove_plan_mode_required(mixed: Any) -> dict[str, Any]:
    """A planning swarm refuses while plan mode is off (research stays on)."""
    config_path = mixed.home / ".config" / "sase" / "sase.yml"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["bob_sase"]["modes"] = {"plan": False, "research": True}
    config_path.write_text(json.dumps(config) + "\n", encoding="utf-8")
    from sase.config.core import clear_config_cache

    clear_config_cache()
    note_path = _write_note(
        mixed,
        stem="sase-plan-mode-off",
        project_name=mixed.sase_name,
        lines=[
            _fenced_block(
                "- [ ] #task Planning swarm without plan mode #agent\n",
                "#research_swarm(plan=true) Plan without plan mode\n",
            )
        ],
    )
    before = _bead_ids(mixed)
    _settle(mixed, "plan mode off")
    rows = _warning_rows(note_path)
    if not rows:
        raise AssertionError("planning swarm dispatched with plan mode disabled")
    if _bead_ids(mixed) != before:
        raise AssertionError("planning swarm drafted a bead with plan mode disabled")
    _settle(mixed, "plan mode off retick")
    if _bead_ids(mixed) != before:
        raise AssertionError("planning swarm drafted a bead on retick")
    return {"refusal_rows": len(rows)}


def run_sase_blocks_proofs(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], Any]:
    """Drive every phase-4 proof and return the report plus the world."""
    from e2e.privacy import BobRequestExpectation, LogCapture
    from e2e.real_sase_privacy import (
        _prepare_attachment_sidecars,
        _public_repositories,
        _scan_stage,
    )
    from e2e.real_sase_research import setup_research_sidecars
    from e2e.real_sase_sandbox import MixedSaseWorld

    mixed = MixedSaseWorld(world_root, bob_bin)
    mixed.setup_mixed(enforcement=True)
    _set_default_model(mixed)
    sidecars = setup_research_sidecars(mixed, include_agents=True)
    _prepare_attachment_sidecars(mixed, sidecars)
    public_roots = _public_repositories(mixed, sidecars)
    logs = LogCapture()
    logs.attach()
    expected: dict[tuple[str, str], BobRequestExpectation] = {}
    try:
        blocks = _prove_blocks_dispatch(mixed)
        override = _prove_project_override(
            mixed,
            public_roots,
            log_records=logs.records,
            expected_bob_requests=expected,
        )
        malformed = _prove_malformed(mixed)
        race = _prove_digest_race(mixed)
        cmdsub = _prove_cmdsub_gate(mixed)
        retired = _prove_retired_tags(mixed)
        plan_mode = _prove_plan_mode_required(mixed)
        final_scan = _scan_stage(
            mixed,
            public_roots,
            log_records=logs.records,
            stage="sase blocks final",
            expected_bob_requests=expected,
        )
    finally:
        logs.detach()
    report = {
        "driver_mode": "sase_blocks",
        "blocks_dispatch": blocks,
        "project_override": override,
        "malformed": malformed,
        "cmdsub_gate": cmdsub,
        "digest_race": race,
        "retired_tags": retired,
        "plan_mode_required": plan_mode,
        "privacy_scan": {
            "stage": final_scan["stage"],
            "private_marker_hits": final_scan["private_marker_hits"],
            "public_store_count": final_scan["public_store_count"],
            "surface_coverage": final_scan["surface_coverage"],
        },
        "bob_request_coverage": final_scan["bob_request_coverage"],
        "submit_attempts": len(mixed.submit_attempts),
    }
    mixed.assert_paths_isolated()
    json.dumps(report, default=str)
    return report, mixed


__all__ = ["run_sase_blocks_proofs"]
