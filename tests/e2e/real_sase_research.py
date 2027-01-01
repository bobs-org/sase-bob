"""Real-SASE research delivery and refusal e2e scenarios.

Exercises ``mode="research"`` across separate ``MixedSaseWorld`` sandboxes:

- approved-launch vs compatibility Launch gate for both default
  (``research.linker=false``) and linker (``research.linker=true``) clans;
- ``launch_task_bead_work`` compiling the task's own ``#research_swarm`` recipe
  through its declared ``task_dispatch`` contract, with real
  ``sase-research-artifacts`` installed and ``spawn_agent_subprocess``
  intercepted;
- live clan progression (``Running`` -> ``Needs you`` on pending gate), real
  ``lookup_research_clan`` / ``lookup_research_report`` readback, real
  ``sase artifact create`` publication in the routed ``research`` Git sidecar,
  ``sase bead return`` + ``sase bead close``, and settled ``Review`` with
  ``report_artifact: file:explicit:<id>``;
- negative/refusal histories: missing registration, intermediate-only
  ``__final.md``, linker missing its own registration (citing lead's artifact),
  linker failure / finalizer failure, and awaited researcher failure when lead
  never started.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Any, Literal

from e2e.real_sase_authority import (
    _AdmissionRuntime,
    enable_approved_launch,
    handoff_cli,
)
from e2e.real_sase_completion import (
    _assert_failure_notification,
    _timestamp,
    _trip_facts,
    seal_finalizer_files,
    upsert_agent_index_row,
)
from e2e.real_sase_sandbox import (
    BODY_KEY,
    BODY_SLUG,
    SASE_KEY,
    SASE_SLUG,
    SIDECAR_ROLES,
    MixedSaseWorld,
)

MemberState = Literal[
    "running",
    "waiting",
    "needs_you",
    "settled",
    "failed",
    "finalizer_failed",
]

_EXPLICIT_REF_RE = re.compile(r"^ref:\s*(file:explicit:[^\s]+)\s*$", re.MULTILINE)


def _git_excludes(checkout: Path) -> None:
    exclude = checkout / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    lines = [line for line in existing.splitlines() if line]
    for pattern in (".sase/", "sase/", "sdd/"):
        if pattern not in lines:
            lines.append(pattern)
    exclude.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _seed_bare_sidecar(
    mixed: MixedSaseWorld,
    *,
    bare: Path,
    role: str,
    slug: str,
    scratch: Path,
) -> None:
    bare.parent.mkdir(parents=True, exist_ok=True)
    if bare.exists():
        shutil.rmtree(bare)
    mixed._run(
        ["git", "init", "--bare", "-q", "--initial-branch=main", str(bare)],
        cwd=bare.parent,
    )
    seed = scratch / role
    if seed.exists():
        shutil.rmtree(seed)
    seed.mkdir(parents=True, exist_ok=True)
    mixed._run(["git", "init", "-q", "--initial-branch=main"], cwd=seed)
    (seed / "README.md").write_text(
        f"# {slug}--{role}\n\nSeeded {role} sidecar.\n",
        encoding="utf-8",
    )
    mixed._run(["git", "add", "README.md"], cwd=seed)
    mixed._run(
        ["git", "commit", "-q", "-m", f"Initialize {slug} {role} sidecar"],
        cwd=seed,
    )
    mixed._run(["git", "remote", "add", "origin", str(bare)], cwd=seed)
    mixed._run(["git", "push", "-q", "--set-upstream", "origin", "main"], cwd=seed)


def _install_extended_gh_responder(mixed: MixedSaseWorld) -> None:
    tools_bin = mixed.root / "tools-bin"
    tools_bin.mkdir(parents=True, exist_ok=True)
    gh = tools_bin / "gh"
    log_path = mixed.root / "gh-queries.jsonl"
    python_exe = mixed.fixture_python() if hasattr(mixed, "fixture_python") else ""
    shebang = python_exe or "/usr/bin/env python3"
    body_prefixes = (BODY_SLUG, *(f"{BODY_SLUG}--{r}" for r in SIDECAR_ROLES))
    sase_prefixes = (SASE_SLUG, *(f"{SASE_SLUG}--{r}" for r in SIDECAR_ROLES))
    script = f"""#!{shebang}
import json
import sys
from pathlib import Path

args = sys.argv[1:]
log = Path({str(log_path)!r})
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args}}) + "\\n")

body_repos = {set(body_prefixes)!r}
sase_repos = {set(sase_prefixes)!r}
if (
    len(args) == 5
    and args[0:2] == ["repo", "view"]
    and args[3:5] == ["--json", "visibility"]
):
    repo = args[2]
    if repo in body_repos:
        print(json.dumps({{"visibility": "PRIVATE"}}))
        sys.exit(0)
    if repo in sase_repos:
        print(json.dumps({{"visibility": "PUBLIC"}}))
        sys.exit(0)
sys.stderr.write(f"unexpected sandbox gh call: {{args!r}}\\n")
sys.exit(2)
"""
    gh.write_text(script, encoding="utf-8")
    gh.chmod(0o755)


def _install_git_ssh_shim(mixed: MixedSaseWorld, repo_map_path: Path) -> Path:
    """Install a sandbox-only SSH shim routing GitHub SSH to bare repos."""
    tools_bin = mixed.root / "tools-bin"
    tools_bin.mkdir(parents=True, exist_ok=True)
    ssh_shim = tools_bin / "git-ssh"
    python_exe = mixed.fixture_python() if hasattr(mixed, "fixture_python") else ""
    shebang = python_exe or "/usr/bin/env python3"
    script = f"""#!{shebang}
import json
import os
import shlex
import sys
from pathlib import Path

repo_map = json.loads(Path({str(repo_map_path)!r}).read_text(encoding="utf-8"))
if len(sys.argv) < 2:
    sys.stderr.write("sandbox git-ssh: missing command\\n")
    sys.exit(2)

parts = shlex.split(sys.argv[-1])
if len(parts) != 2 or parts[0] not in {{
    "git-upload-pack",
    "git-receive-pack",
    "git-upload-archive",
}}:
    sys.stderr.write(f"unexpected sandbox ssh command: {{sys.argv[1:]!r}}\\n")
    sys.exit(2)

verb, target = parts[0], parts[1].lstrip("/")
bare = repo_map.get(target)
if bare is None and not target.endswith(".git"):
    bare = repo_map.get(f"{{target}}.git")
if bare is None:
    sys.stderr.write(f"unexpected sandbox ssh repo: {{target!r}}\\n")
    sys.exit(2)

os.execvp(verb, [verb, bare])
"""
    ssh_shim.write_text(script, encoding="utf-8")
    ssh_shim.chmod(0o755)
    return ssh_shim


def setup_research_sidecars(
    mixed: MixedSaseWorld,
    *,
    include_agents: bool = False,
    shared_sase_beads: Path | None = None,
) -> dict[str, dict[str, Path]]:
    """Materialize research sidecars, optionally including a private agent store."""
    from sase.bead.config import get_default_config
    from sase.core import bead_mutation_facade as rust_beads
    from sase.sdd._bead_ignore import ensure_bead_store_gitignore
    from sase.sdd._store_records import (
        SddSidecar,
        SddStoreRecord,
        write_sdd_store_record,
    )

    assert mixed.body_root is not None and mixed.sase_root is not None
    bares_root = mixed.root / "sidecar-bares"
    scratch_root = mixed.root / "sidecar-seed"
    repo_map_path = mixed.root / "ssh-repos.json"
    ssh_shim = _install_git_ssh_shim(mixed, repo_map_path)
    repo_map: dict[str, str] = {}
    sidecar_paths: dict[str, dict[str, Path]] = {}
    roles = tuple(role for role in SIDECAR_ROLES if include_agents or role != "agents")

    gitconfig = mixed.root / "gitconfig"
    existing_cfg = (
        gitconfig.read_text(encoding="utf-8").rstrip()
        if gitconfig.is_file() and gitconfig.read_text(encoding="utf-8").strip()
        else ""
    )
    ssh_block = f"[core]\n\tsshCommand = {ssh_shim}\n"
    if f"sshCommand = {ssh_shim}" not in existing_cfg:
        content = f"{existing_cfg}\n{ssh_block}" if existing_cfg else ssh_block
        gitconfig.write_text(content, encoding="utf-8")
    mixed.env["GIT_SSH_COMMAND"] = str(ssh_shim)
    os.environ["GIT_SSH_COMMAND"] = str(ssh_shim)

    # Configure complete sandbox owner identity so name reservation batches succeed.
    from sase.config.core import clear_config_cache

    overlay = mixed.home / ".config" / "sase" / "sase_athena.yml"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text(
        "id:\n  username: e2e\n  machine_name: athena\n",
        encoding="utf-8",
    )
    clear_config_cache()

    for key, slug, checkout in (
        (BODY_KEY, BODY_SLUG, mixed.body_root),
        (SASE_KEY, SASE_SLUG, mixed.sase_root),
    ):
        _git_excludes(checkout)
        old_sdd = checkout / "sdd"
        if old_sdd.exists():
            shutil.rmtree(old_sdd)
        sase_cfg = checkout / "sase" / "sase.yml"
        sase_cfg.parent.mkdir(parents=True, exist_ok=True)
        agent_store_config = (
            f"      agents:\n        description: Agent prompts and archives.\n"
            f"        repo: {slug}--agents\n"
            if include_agents
            else ""
        )
        sase_cfg.write_text(
            "is_sase_managed: true\n"
            "default_linked_repos: false\n"
            "repos:\n"
            "  sidecar:\n"
            "    builtin:\n"
            "      plans: {}\n"
            "      beads: {}\n"
            + agent_store_config
            + "    custom:\n"
            + "      research:\n"
            + "        description: Durable SASE research reports.\n"
            + "        ref:\n"
            + "          use: sase-research-artifacts@research\n",
            encoding="utf-8",
        )

        role_paths: dict[str, Path] = {}
        sidecars: dict[str, SddSidecar] = {}
        for role in roles:
            bare = bares_root / key / f"{role}.git"
            if key == SASE_KEY and role == "beads" and shared_sase_beads is not None:
                # A second machine clones the already initialized store.
                bare = shared_sase_beads
            else:
                _seed_bare_sidecar(
                    mixed,
                    bare=bare,
                    role=role,
                    slug=slug,
                    scratch=scratch_root / key,
                )
            repo_map[f"{slug}--{role}.git"] = str(bare)
            repo_map_path.write_text(
                json.dumps(repo_map, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            if role == "agents":
                from sase.linked_repos import hidden_sidecar_clone_dir

                dest = Path(hidden_sidecar_clone_dir(key, role))
            else:
                dest = checkout / "sase" / "repos" / role
            if dest.exists():
                shutil.rmtree(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            mixed._run(["git", "clone", "-q", str(bare), str(dest)], cwd=checkout)
            ssh_url = f"git@github.com:{slug}--{role}.git"
            mixed._run(
                ["git", "remote", "set-url", "origin", ssh_url],
                cwd=dest,
            )
            remote_url = ssh_url
            role_paths[role] = dest
            sidecars[role] = SddSidecar(repo=f"{slug}--{role}", remote_url=remote_url)

        write_sdd_store_record(
            checkout,
            SddStoreRecord(
                schema_version=3,
                storage="sidecar_repos",
                provider="github",
                host="github.com",
                discovery="found",
                sidecars=sidecars,
            ),
        )
        sidecar_paths[key] = role_paths
        if key == SASE_KEY and shared_sase_beads is not None:
            continue
        beads_repo = role_paths["beads"]
        cfg = get_default_config(checkout)
        rust_beads.init_store(
            beads_repo.parent,
            "beads",
            issue_prefix=str(cfg.get("issue_prefix", slug.rsplit("/", 1)[-1])),
            owner=str(cfg.get("owner", "")),
        )
        ensure_bead_store_gitignore(beads_repo, prefix="")
        status = mixed._run(["git", "status", "--porcelain"], cwd=beads_repo)
        if status.stdout.strip():
            mixed._run(["git", "add", "-A"], cwd=beads_repo)
            mixed._run(
                ["git", "commit", "-q", "-m", f"Initialize {slug} beads store"],
                cwd=beads_repo,
            )
            mixed._run(["git", "push", "-q", "origin", "main"], cwd=beads_repo)

    shutil.rmtree(scratch_root, ignore_errors=True)
    mixed._open_mixed_store_contexts()
    from bob_sase.sase_api import SaseBeads

    mixed.beads = SaseBeads()

    # Seed visibility cache for all project and sidecar slugs, plus gh responder.
    cache = mixed.sase_home / "bob_sase" / "store_visibility.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    now = mixed.clock.now.isoformat()
    payload: dict[str, Any] = {"schema_version": 1, "repos": {}}
    if cache.is_file():
        loaded = json.loads(cache.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            payload.update(loaded)
    repos = payload.setdefault("repos", {})
    for role in roles:
        repos[f"{BODY_SLUG}--{role}"] = {"visibility": "private", "checked_at": now}
        repos[f"{SASE_SLUG}--{role}"] = {"visibility": "public", "checked_at": now}
    cache.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    _install_extended_gh_responder(mixed)

    # Verify ``sase repo path research`` resolves to our cloned research sidecar.
    for key, checkout in ((BODY_KEY, mixed.body_root), (SASE_KEY, mixed.sase_root)):
        path_proc = mixed._run(["sase", "repo", "path", "research"], cwd=checkout)
        resolved = Path(path_proc.stdout.strip()).resolve()
        expected = sidecar_paths[key]["research"].resolve()
        if resolved != expected:
            raise AssertionError(
                f"sase repo path research resolved {resolved} != {expected}"
            )

    return sidecar_paths


def ensure_research_providers_enabled(mixed: MixedSaseWorld) -> None:
    """Assert ``cdx`` (codex) and ``cld`` (claude) are enabled in the fixture."""
    from sase.llm_provider.provider_disable import (
        enable_provider,
        get_active_provider_disables,
    )
    from sase.macro.jinja_filters import _provider_enabled

    active = get_active_provider_disables()
    for provider in ("codex", "claude"):
        if provider in active:
            enable_provider(provider)
    for provider in ("codex", "claude"):
        if not _provider_enabled(provider, "hard"):
            raise AssertionError(
                f"expected research provider {provider!r} enabled in {mixed.sase_home}"
            )


def _remove_lifecycle_markers(artifacts: Path) -> None:
    for filename in (
        "running.json",
        "waiting.json",
        ".sase_gate_pending",
        "done.json",
        "finalizer_plan.json",
        "finalizer_result.json",
    ):
        target = artifacts / filename
        if target.exists():
            target.unlink()


def materialize_clan_member(
    mixed: MixedSaseWorld,
    *,
    project_key: str,
    project_file: Path,
    workspace_dir: Path,
    clan_name: str,
    member: str,
    timestamp: str,
    state: MemberState,
    model: str,
    started_at: str = "2026-12-15T17:00:00+00:00",
    gate_id: str | None = None,
    artifacts_dir: Path | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    """Materialize a host clan member dir and index row without forging verdicts."""
    from sase.agent.host_completion import lookup as host_lookup
    from sase.core.agent_artifact_paths import canonical_agent_artifact_path

    agent_name = f"{clan_name}.{member}"
    artifacts = (
        artifacts_dir
        if artifacts_dir is not None
        else Path(canonical_agent_artifact_path(project_key, "ace-run", timestamp))
    )
    artifacts.mkdir(parents=True, exist_ok=True)
    _remove_lifecycle_markers(artifacts)

    now = time.time()
    meta: dict[str, Any] = {
        "name": agent_name,
        "agent_session": agent_name,
        "agent_clan": clan_name,
        "agent_clan_generation": 1,
        "clan_tribe": "research",
        "model": model,
        "source_machine": "athena",
        "hostname": "athena",
        "started_at": started_at,
        "project_file": str(project_file),
        "workspace_dir": str(workspace_dir),
    }
    if gate_id:
        meta["gate_id"] = gate_id

    if state == "running":
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        (artifacts / "running.json").write_text(
            json.dumps({"name": agent_name, "started_at": started_at}, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
    elif state == "waiting":
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        (artifacts / "waiting.json").write_text(
            json.dumps(
                {
                    "name": agent_name,
                    "waiting_for": [f"{clan_name}.cdx", f"{clan_name}.cld"],
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    elif state == "needs_you":
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        (artifacts / "running.json").write_text(
            json.dumps({"name": agent_name, "started_at": started_at}, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        gate_payload = json.dumps({"gate_id": gate_id or f"gate-{timestamp}"})
        (artifacts / ".sase_gate_pending").write_text(gate_payload, encoding="utf-8")
    elif state in {"settled", "failed", "finalizer_failed"}:
        finalizer_status = "failed" if state == "finalizer_failed" else "success"
        run_id = f"e2e-research-{timestamp}-{member}"
        meta["finalizer_status"] = seal_finalizer_files(
            artifacts,
            run_id=run_id,
            finalizer_status=finalizer_status,
            started_at=now,
            allow_empty_failed_instances=True,
        )
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        done: dict[str, Any] = {
            "outcome": "failed" if state == "failed" else "completed",
            "finished_at": now + 5.0,
            "model": model,
            "name": agent_name,
        }
        if error_message and state == "failed":
            done["error"] = error_message
        (artifacts / "done.json").write_text(
            json.dumps(done, sort_keys=True) + "\n", encoding="utf-8"
        )
    else:
        raise AssertionError(f"unsupported member state: {state!r}")

    upsert_agent_index_row(artifacts, context="research artifact index upsert")
    completion = host_lookup(agent_name)
    return {
        "agent_name": agent_name,
        "artifacts_dir": artifacts,
        "timestamp": timestamp,
        "verdict": getattr(completion, "verdict", None),
        "outcome": getattr(completion, "outcome", None),
        "gate_id": gate_id,
    }


def _agent_note_body(mixed: MixedSaseWorld, bead_id: str) -> str:
    notes = [path for path in mixed.agent_notes() if path.stem == bead_id]
    if len(notes) != 1:
        raise AssertionError(
            f"expected one Bob agent note for {bead_id}, got {[p.name for p in notes]}"
        )
    return notes[0].read_text(encoding="utf-8")


def _sync_sase_beads(mixed: MixedSaseWorld, action: Literal["pull", "push"]) -> None:
    from sase.bead.sync import bead_store_git_root

    assert mixed.sase_beads_dir is not None
    git_root = bead_store_git_root(mixed.sase_beads_dir)
    assert git_root is not None
    if action == "pull":
        mixed._run(["git", "pull", "--ff-only", "-q", "origin", "main"], cwd=git_root)
    else:
        mixed._run(["git", "push", "-q", "origin", "main"], cwd=git_root)


def _run_research_admission(mixed: MixedSaseWorld) -> dict[str, int]:
    from sase.scripts._bead_task_triage_admission import run_approved_launch_admission

    assert mixed.sase_beads_dir is not None and mixed.body_beads_dir is not None
    _sync_sase_beads(mixed, "pull")
    runtime = _AdmissionRuntime()
    counters = run_approved_launch_admission(
        runtime,
        inventory_stores=[
            (SASE_KEY, mixed.sase_beads_dir),
            (BODY_KEY, mixed.body_beads_dir),
        ],
    )
    return dict(counters)


def _dispatch_research_request(
    mixed: MixedSaseWorld,
    *,
    title: str,
    authority: Literal["approved", "gate"],
    linker: bool,
) -> dict[str, Any]:
    if authority == "approved":
        enable_approved_launch(mixed)
        applied = handoff_cli(mixed, "apply")
        if applied.get("status") != "ok" or applied.get("authority") != "approved":
            raise AssertionError(f"approved launch handoff failed: {applied}")

    note_path = mixed.vault / "areas" / "sase-lab.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    recipe = "#research_swarm(linker=true)\n" if linker else "#research_swarm\n"
    line = f"- [ ] #task {title} #agent\n  ```sase\n  {recipe}  ```\n"
    if note_path.exists():
        note_path.write_text(
            note_path.read_text(encoding="utf-8") + line,
            encoding="utf-8",
        )
    else:
        note_path.write_text(
            "---\n"
            'type: "[[project]]"\n'
            f"sase_project: {mixed.sase_name}\n"
            "---\n\n"
            f"# {mixed.sase_name}\n\n"
            f"{line}",
            encoding="utf-8",
        )

    # Settle (60s) -> anchor -> reserve -> draft -> claim -> launch decision.
    t1 = mixed.tick()
    mixed.advance(61)
    t2 = mixed.tick()

    requests = mixed.requests()
    if len(requests) != 1:
        raise AssertionError(
            f"expected one research request, got {len(requests)}: "
            f"ticks={(t1.to_json(), t2.to_json())} "
            f"note={note_path.read_text(encoding='utf-8')!r}"
        )
    req = requests[0]
    if req.mode != "research":
        raise AssertionError(f"expected mode='research', got {req.mode!r}")
    if req.destination.key != SASE_KEY:
        raise AssertionError(f"expected route {SASE_KEY}, got {req.destination}")

    if authority == "approved":
        if req.grant_state not in {"granted", "admitted"}:
            t3 = mixed.tick()
            req = mixed.requests()[0]
            if req.grant_state not in {"granted", "admitted"}:
                raise AssertionError(
                    f"approved launch did not grant/admit: req={req}, "
                    f"tick={t3.to_json()}"
                )
        # Ensure admission + submit finished.
        if not mixed.submit_attempts:
            _run_research_admission(mixed)
            mixed.tick()
        req = mixed.requests()[0]
        if req.gate_request_id:
            raise AssertionError(f"approved mode created gate: {req.gate_request_id}")
        if len(mixed.submit_attempts) != 1:
            raise AssertionError(
                f"expected one approved submit, got {mixed.submit_attempts}"
            )
        # Retry must remain idempotent: still one submit, zero duplicates.
        _run_research_admission(mixed)
        mixed.tick()
        if len(mixed.submit_attempts) != 1:
            raise AssertionError(
                f"approved retry duplicated submit: {mixed.submit_attempts}"
            )
    else:
        if not req.gate_request_id or req.gate_state != "pending":
            raise AssertionError(f"expected pending Launch gate, got {req}")
        if req.grant_state is not None:
            raise AssertionError(f"gate mode recorded competing grant: {req}")
        if mixed.submit_attempts:
            raise AssertionError(
                f"gate mode submitted before answer: {mixed.submit_attempts}"
            )
        outcome = mixed.answer_launch(req.gate_request_id)
        if outcome.status != "ok":
            raise AssertionError(f"gate answer failed: {outcome.to_json()}")
        if len(mixed.submit_attempts) != 1:
            raise AssertionError(
                f"expected one gate submit, got {mixed.submit_attempts}"
            )
        mixed.answer_launch(req.gate_request_id)
        mixed.tick()
        req = mixed.requests()[0]
        if req.gate_state not in {"answered", "closed"} or req.grant_state is not None:
            raise AssertionError(f"unexpected gate post-answer state: {req}")
        if len(mixed.submit_attempts) != 1:
            raise AssertionError(
                f"gate retry duplicated submit: {mixed.submit_attempts}"
            )

    bead_id = str(req.bead_id or "")
    if not bead_id:
        raise AssertionError(f"request has no drafted bead: {req}")

    from sase.bead.store_locator import open_bead_project_for_beads_dir

    _sync_sase_beads(mixed, "pull")
    assert mixed.sase_op is not None
    with open_bead_project_for_beads_dir(mixed.sase_op.beads_dir) as proj:
        issue = proj.show(bead_id)

    bead = mixed.beads.bead(SASE_KEY, bead_id)
    if bead is None:
        raise AssertionError(f"bead {bead_id} missing from store {SASE_KEY}")
    if bead.task_type != "bob":
        raise AssertionError(f"expected task_type='bob', got {bead.task_type!r}")
    if bead.size != "medium":
        raise AssertionError(f"expected size='medium', got {bead.size!r}")
    if not getattr(issue, "close_requires_return", False):
        raise AssertionError(
            f"expected close_requires_return=True on {bead_id}, got {issue!r}"
        )
    if linker:
        if bead.fields.get("research_linker") != "true":
            raise AssertionError(
                f"expected research_linker='true', got {bead.fields!r}"
            )
    else:
        if "research_linker" in bead.fields:
            raise AssertionError(
                f"unexpected research_linker in default fields: {bead.fields!r}"
            )

    ledger = mixed.peek()
    try:
        budget_used = ledger.budget_used(req.budget_day)
    finally:
        ledger.close()
    if budget_used != 1:
        raise AssertionError(f"expected daily budget debit 1, got {budget_used}")

    if len(mixed.agent_notes()) != 1:
        raise AssertionError(f"expected 1 agent note, got {mixed.agent_notes()}")
    bob_note = mixed.bob().show_agent(bead_id)
    if bob_note.size != "medium" or bob_note.mode != "research":
        raise AssertionError(f"unexpected debug bob AgentNote: {bob_note}")

    return {
        "request_id": req.request_id,
        "bead_id": bead_id,
        "grant_state": req.grant_state,
        "gate_request_id": req.gate_request_id,
        "gate_state": req.gate_state,
        "budget_used": budget_used,
        "submit_attempts": len(mixed.submit_attempts),
        "bob_note_size": bob_note.size,
        "close_requires_return": bool(getattr(issue, "close_requires_return", False)),
        "bead_fields": dict(bead.fields),
    }


@contextmanager
def _intercepted_spawn(
    *,
    projects_root_dir: Path,
    timestamp_counter_start: int = 10,
) -> Iterator[list[dict[str, Any]]]:
    import sase.agent.launcher as launcher_mod
    from sase.agent.launch_types import AgentLaunchResult
    from sase.core.agent_artifact_paths import canonical_agent_artifact_path

    captured: list[dict[str, Any]] = []
    real_spawn = launcher_mod.spawn_agent_subprocess
    counter = [timestamp_counter_start]

    def fake_spawn(
        *,
        cl_name: str,
        project_file: str,
        workspace_dir: str,
        workspace_num: int,
        workflow_name: str,
        prompt: str,
        timestamp: str,
        update_target: str = "",
        project_name: str = "",
        history_sort_key: str = "",
        is_home_mode: bool = False,
        vcs_ref: tuple[str, str] | None = None,
        deferred_workspace: bool = False,
        local_macros_file: str | None = None,
        extra_env: dict[str, str] | None = None,
        retry_transfer_from_pid: int | None = None,
        latch_guard: Any = None,
    ) -> AgentLaunchResult:
        from sase.macro.directives import extract_prompt_directives

        counter[0] += 1
        ts = timestamp or _timestamp(counter[0])
        _, directives = extract_prompt_directives(prompt)
        planned = (extra_env or {}).get("SASE_AGENT_PLANNED_NAME")
        agent_name = planned or directives.name
        if not agent_name:
            attach = (extra_env or {}).get("SASE_AGENT_SESSION_ATTACH")
            if attach:
                try:
                    payload = json.loads(attach)
                except json.JSONDecodeError:
                    payload = None
                if isinstance(payload, dict):
                    recovered = payload.get("agent_name")
                    if isinstance(recovered, str) and recovered.strip():
                        agent_name = recovered.strip()
        artifacts = Path(
            canonical_agent_artifact_path(
                project_name or SASE_KEY, "ace-run", ts, projects_root=projects_root_dir
            )
        )
        artifacts.mkdir(parents=True, exist_ok=True)
        captured.append(
            {
                "cl_name": cl_name,
                "project_file": project_file,
                "workspace_dir": workspace_dir,
                "workspace_num": workspace_num,
                "workflow_name": workflow_name,
                "prompt": prompt,
                "timestamp": ts,
                "project_name": project_name,
                "vcs_ref": list(vcs_ref) if vcs_ref is not None else None,
                "deferred_workspace": deferred_workspace,
                "extra_env": dict(extra_env or {}),
                "agent_name": agent_name,
                "directive_name": directives.name,
                "directive_bead_id": directives.bead_id,
                "directive_wait": list(directives.wait),
                "artifacts_dir": str(artifacts),
            }
        )
        return AgentLaunchResult(
            pid=900000 + counter[0],
            workspace_num=workspace_num,
            workspace_dir=workspace_dir,
            output_path=str(artifacts / "output.txt"),
            project_file=project_file,
            project_name=project_name,
            workflow_name=workflow_name,
            cl_name=cl_name,
            timestamp=ts,
            artifacts_dir=str(artifacts),
            agent_name=agent_name,
        )

    launcher_mod.spawn_agent_subprocess = fake_spawn
    try:
        yield captured
    finally:
        launcher_mod.spawn_agent_subprocess = real_spawn


def _exercise_work_research(
    mixed: MixedSaseWorld,
    *,
    bead_id: str,
    linker: bool,
) -> dict[str, Any]:
    from sase.agent.names._lookup_artifacts import projects_root
    from sase.bead.cli_work_task import launch_task_bead_work
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    ensure_research_providers_enabled(mixed)
    assert mixed.sase_root is not None and mixed.sase_op is not None

    prev_cwd = Path.cwd()
    _sync_sase_beads(mixed, "pull")
    proj = open_bead_project_for_beads_dir(mixed.sase_op.beads_dir)
    os.chdir(mixed.sase_root)
    captured_stdout = io.StringIO()
    try:
        with (
            redirect_stdout(captured_stdout),
            _intercepted_spawn(projects_root_dir=projects_root()) as segments,
            proj,
        ):
            launch_task_bead_work(
                proj,
                bead_id,
                dry_run=False,
                yes=True,
                no_push=False,
                yes_to_all=True,
                bead_context=mixed.sase_op,
            )
    finally:
        os.chdir(prev_cwd)

    expected_owners = (
        ["cdx", "cld", "final", "linker"] if linker else ["cdx", "cld", "final"]
    )
    actual_names = [str(seg.get("agent_name") or "") for seg in segments]
    # `#research_swarm` names its clan after the bead. An older one declares
    # `research.<bead_id>` with dots replaced. State both contracts here instead
    # of asking the compiler for the name.
    slug = bead_id.replace(".", "_")
    legacy = f"research.{slug}"
    clan = legacy if actual_names[0].startswith(f"{legacy}.") else bead_id
    lead_name = f"{clan}.final"
    expected_names = [f"{clan}.{owner}" for owner in expected_owners]
    if actual_names != expected_names:
        raise AssertionError(
            f"unexpected research segments {actual_names!r} != {expected_names!r}"
        )

    by_owner = dict(zip(expected_owners, segments, strict=True))

    # Check routed VCS prefix on every segment, wait edges, %id bead=, SASE_BEAD_ID.
    from sase.bead.cli_work_context import resolve_task_vcs_launch_context
    from sase.bead.work_prompt import vcs_launch_prefix

    vcs_ctx = resolve_task_vcs_launch_context(bead_context=mixed.sase_op)
    expected_vcs_prefix = vcs_launch_prefix(vcs_ctx.vcs_workflow, vcs_ctx.project_name)
    for owner, seg in by_owner.items():
        prompt = str(seg["prompt"])
        if Path(seg["project_file"]).parent.name != SASE_KEY:
            raise AssertionError(
                f"segment {owner} routed to the wrong project: {seg['project_file']}"
            )
        if not prompt.startswith(f"{expected_vcs_prefix}\n"):
            raise AssertionError(
                f"segment {owner} missing routed VCS prefix {expected_vcs_prefix!r}: "
                f"prompt={prompt[:240]!r}"
            )
        wait_targets = [str(w).strip().lstrip("!") for w in seg["directive_wait"]]
        directive_bead = seg["directive_bead_id"]
        extra_env = dict(seg["extra_env"])
        if owner in {"cdx", "cld"}:
            if wait_targets:
                raise AssertionError(
                    f"researcher {owner} unexpectedly waits: {wait_targets}"
                )
            if "SASE_BEAD_ID" in extra_env:
                raise AssertionError(f"non-lead {owner} got SASE_BEAD_ID: {extra_env}")
            if directive_bead is not None or f"bead={bead_id}" in prompt:
                raise AssertionError(
                    f"non-lead {owner} got bead= ({directive_bead!r}): {prompt[:240]}"
                )
        elif owner == "final":
            want_waits = [f"{clan}.cdx", f"{clan}.cld"]
            if sorted(wait_targets) != sorted(want_waits):
                raise AssertionError(
                    f"final wait targets {wait_targets!r} != {want_waits!r} "
                    f"(prompt={prompt[:320]!r})"
                )
            if directive_bead != bead_id:
                raise AssertionError(
                    f"lead %id missing bead={bead_id}: {directive_bead!r} "
                    f"({prompt[:280]!r})"
                )
            if extra_env.get("SASE_BEAD_ID") != bead_id:
                raise AssertionError(
                    f"lead missing SASE_BEAD_ID={bead_id}: {extra_env}"
                )
            if not linker and "sase artifact create" not in prompt:
                raise AssertionError(
                    "default lead prompt missing explicit registration guidance: "
                    f"{prompt[:400]}"
                )
        elif owner == "linker":
            if wait_targets != [lead_name]:
                raise AssertionError(
                    f"linker wait targets {wait_targets!r} != [{lead_name!r}]"
                )
            if "SASE_BEAD_ID" in extra_env:
                raise AssertionError(f"linker got SASE_BEAD_ID: {extra_env}")
            if directive_bead is not None or f"bead={bead_id}" in prompt:
                raise AssertionError(
                    f"linker got bead= ({directive_bead!r}): {prompt[:240]}"
                )

    preclaimed = mixed.beads.bead(SASE_KEY, bead_id)
    if preclaimed is None:
        raise AssertionError("preclaimed bead missing")
    if preclaimed.status != "in_progress" or preclaimed.assignee != lead_name:
        raise AssertionError(
            f"unexpected preclaim: status={preclaimed.status!r} "
            f"assignee={preclaimed.assignee!r}"
        )

    return {
        "slug": slug,
        "clan": clan,
        "lead_name": lead_name,
        "owners": expected_owners,
        "preclaim_status": preclaimed.status,
        "preclaim_assignee": preclaimed.assignee,
        "segments": [
            {
                "owner": owner,
                "agent_name": by_owner[owner]["agent_name"],
                "project_file": by_owner[owner]["project_file"],
                "workspace_dir": by_owner[owner]["workspace_dir"],
                "timestamp": by_owner[owner]["timestamp"],
                "artifacts_dir": by_owner[owner]["artifacts_dir"],
                "extra_env": by_owner[owner]["extra_env"],
            }
            for owner in expected_owners
        ],
    }


def _publish_and_register_report(
    mixed: MixedSaseWorld,
    *,
    publisher_name: str,
    publisher_artifacts_dir: Path,
    ym: str,
    topic: str,
    filename: str,
    body: str,
    bead_id: str | None = None,
    expect_canonical: bool = True,
) -> dict[str, Any]:
    from sase.agent.host_completion import lookup_research_report
    from sase.workflows.utils import get_project_file_path

    assert mixed.sase_root is not None
    open_proc = mixed._run(
        ["sase", "repo", "open", "research", "-r", "Publish research report"],
        cwd=mixed.sase_root,
    )
    research_checkout = Path(open_proc.stdout.strip().splitlines()[-1]).resolve()
    expected_checkout = (mixed.sase_root / "sase" / "repos" / "research").resolve()
    if research_checkout != expected_checkout:
        raise AssertionError(
            f"routed research checkout {research_checkout} != {expected_checkout}"
        )

    rel_path = Path(ym) / topic / filename
    target_file = research_checkout / rel_path
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text(body, encoding="utf-8")

    mixed._run(["git", "add", str(rel_path)], cwd=research_checkout)
    mixed._run(
        ["git", "commit", "-q", "-m", f"Publish {rel_path} by {publisher_name}"],
        cwd=research_checkout,
    )
    mixed._run(["git", "push", "-q", "origin", "main"], cwd=research_checkout)
    sha = mixed._run(["git", "rev-parse", "HEAD"], cwd=research_checkout).stdout.strip()

    label = f"research:{rel_path.as_posix()}"
    cmd = ["sase", "artifact", "create", "-p", str(target_file), "-l", label]
    # Artifact hooks resolve the owning project from the publisher's launch
    # context. The research sidecar's own Git remote identifies a different repo.
    meta = json.loads((publisher_artifacts_dir / "agent_meta.json").read_text())
    extra = {
        "SASE_AGENT": "1",
        "SASE_ARTIFACTS_DIR": str(publisher_artifacts_dir),
        # Detached runners omit the project file that the seeded clan supplies.
        "SASE_AGENT_PROJECT_FILE": meta.get("project_file")
        or str(get_project_file_path(SASE_KEY)),
        "SASE_PROJECT_DIR": meta["workspace_dir"],
    }
    if bead_id:
        extra["SASE_BEAD_ID"] = bead_id
    prev_env = {k: mixed.env.get(k) for k in extra}
    mixed.env.update(extra)
    try:
        proc = mixed._run(cmd, cwd=research_checkout)
    finally:
        for k, v in prev_env.items():
            if v is None:
                mixed.env.pop(k, None)
            else:
                mixed.env[k] = v

    if proc.returncode != 0:
        raise AssertionError(
            f"sase artifact create failed for {publisher_name}: "
            f"{proc.stderr or proc.stdout}"
        )
    m = _EXPLICIT_REF_RE.search(proc.stdout)
    if not m:
        raise AssertionError(f"artifact create output missing ref: {proc.stdout!r}")
    explicit_ref = m.group(1)

    from sase.agent.names import find_named_agent
    from sase.core.artifact_file_query_facade import query_artifact_file_associations

    records = lookup_research_report(publisher_name)
    matching = [
        rec
        for rec in records
        if explicit_ref in {rec.ref, rec.artifact_id} or rec.ref == explicit_ref
    ]
    if expect_canonical and not matching:
        named = find_named_agent(publisher_name, include_dead=True)
        assoc_rows, _ = query_artifact_file_associations(
            agent_artifacts_dir=str(publisher_artifacts_dir),
            explicit_only=True,
        )
        raise AssertionError(
            f"lookup_research_report({publisher_name!r}) missed {explicit_ref}: "
            f"records={records!r}, named={named!r}, assoc_rows={assoc_rows!r}"
        )
    if not expect_canonical and matching:
        raise AssertionError(
            "non-canonical report unexpectedly returned by "
            f"lookup_research_report: {matching}"
        )

    return {
        "publisher": publisher_name,
        "label": label,
        "artifact_id": explicit_ref,
        "commit_sha": sha,
        "checkout": str(research_checkout),
        "relpath": rel_path.as_posix(),
        "lookup_labels": [rec.label for rec in records],
        "canonical_match": bool(matching),
    }


def _research_trips(mixed: MixedSaseWorld) -> dict[str, Any]:
    trips = _trip_facts(mixed)
    return {**trips, "total_count": len(trips["history"])}


def _assert_no_early_review(mixed: MixedSaseWorld, bead_id: str, req_id: str) -> None:
    req = next(row for row in mixed.requests() if row.request_id == req_id)
    if req.note_state in {"review", "review_thin"} or req.report_artifact is not None:
        raise AssertionError(f"early Review recorded on {req}")
    note = mixed.bob().show_agent(bead_id)
    if note.state in {"review", "review_thin"} or note.report_artifact is not None:
        raise AssertionError(f"early Review in Bob AgentNote: {note}")
    trips = _research_trips(mixed)
    if trips["active"] or trips["total_count"] > 0:
        raise AssertionError(f"unexpected trip history: {trips}")


def _return_and_close_bead(
    mixed: MixedSaseWorld,
    *,
    bead_id: str,
    summary: str,
    verify: str,
    evidence: tuple[str, ...] = (),
    no_evidence: str | None = None,
) -> None:
    assert mixed.sase_root is not None
    cmd = ["sase", "bead", "return", bead_id, "-o", "done", "-s", summary, "-v", verify]
    if evidence:
        for item in evidence:
            cmd.extend(["-e", item])
    elif no_evidence is not None:
        cmd.extend(["--no-evidence", no_evidence])
    ret_proc = mixed._run(cmd, cwd=mixed.sase_root)
    if ret_proc.returncode != 0:
        raise AssertionError(
            f"sase bead return failed: {ret_proc.stderr or ret_proc.stdout}"
        )
    close_proc = mixed._run(["sase", "bead", "close", bead_id], cwd=mixed.sase_root)
    if close_proc.returncode != 0:
        raise AssertionError(
            f"sase bead close failed: {close_proc.stderr or close_proc.stdout}"
        )
    _sync_sase_beads(mixed, "push")


def _assert_negative_invariants(
    mixed: MixedSaseWorld,
    *,
    bead_id: str,
    request_id: str,
    expected_reason: str,
    require_notification: bool = True,
) -> dict[str, Any]:
    req = next(row for row in mixed.requests() if row.request_id == request_id)
    if req.note_state != "failed" or req.report_artifact is not None:
        raise AssertionError(f"expected Failed ledger row, got {req}")
    if expected_reason not in (req.note_reason or ""):
        raise AssertionError(
            f"expected note_reason containing {expected_reason!r}, "
            f"got {req.note_reason!r}"
        )
    bob_note = mixed.bob().show_agent(bead_id)
    if bob_note.state != "failed" or bob_note.report_artifact is not None:
        raise AssertionError(f"expected Failed Bob AgentNote, got {bob_note}")
    if bob_note.state in {"review", "review_thin"}:
        raise AssertionError(f"unexpected Review state on negative path: {bob_note}")
    note_text = _agent_note_body(mixed, bead_id)
    if "report_artifact:" in note_text:
        raise AssertionError(f"unexpected report_artifact in note text: {note_text}")
    trips = _research_trips(mixed)
    if trips["active"] or trips["total_count"] > 0:
        raise AssertionError(f"unexpected trip in negative path: {trips}")
    if require_notification:
        _assert_failure_notification(mixed, request_id, reason=expected_reason)
    return {
        "request_id": request_id,
        "bead_id": bead_id,
        "ledger_note_state": req.note_state,
        "ledger_note_reason": req.note_reason,
        "bob_state": bob_note.state,
        "report_artifact": bob_note.report_artifact,
        "trips": trips,
    }


def run_delivery_scenario(
    world_root: Path,
    bob_bin: Path,
    *,
    authority: Literal["approved", "gate"],
    linker: bool,
    capture_script: Path | None = None,
    capture_url_result: str = "failure",
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Run one end-to-end research delivery scenario in an isolated world."""
    from sase.agent.host_completion import lookup_research_clan

    mixed = MixedSaseWorld(world_root, bob_bin)
    mixed.setup_mixed(enforcement=True)
    capture_proof = None
    if capture_script is not None:
        from e2e.real_sase_capture import ResearchCaptureProof

        capture_proof = ResearchCaptureProof(
            mixed,
            script=capture_script,
            url_result=capture_url_result,
        )
    mixed.configure_research(
        linker=linker,
        capture_command=(capture_proof.command if capture_proof is not None else None),
    )
    sidecars = setup_research_sidecars(mixed)

    dispatched = _dispatch_research_request(
        mixed,
        title=(
            f"Map cache invalidation ({authority}, {'linker' if linker else 'default'})"
        ),
        authority=authority,
        linker=linker,
    )
    bead_id = str(dispatched["bead_id"])
    request_id = str(dispatched["request_id"])

    work_info = _exercise_work_research(mixed, bead_id=bead_id, linker=linker)
    clan = work_info["clan"]
    lead_name = work_info["lead_name"]
    seg_by_owner = {seg["owner"]: seg for seg in work_info["segments"]}
    proj_file = Path(seg_by_owner["final"]["project_file"])
    ws_dir = Path(seg_by_owner["final"]["workspace_dir"])

    # Stage 1: researchers active (waiting + running), lead not started -> Running.
    cdx_art = materialize_clan_member(
        mixed,
        project_key=SASE_KEY,
        project_file=proj_file,
        workspace_dir=ws_dir,
        clan_name=clan,
        member="cdx",
        timestamp=str(seg_by_owner["cdx"]["timestamp"]),
        state="waiting",
        model="codex/gpt-6.3-astra@xhigh",
        started_at="2026-12-15T17:00:01+00:00",
        artifacts_dir=Path(seg_by_owner["cdx"]["artifacts_dir"]),
    )
    cld_art = materialize_clan_member(
        mixed,
        project_key=SASE_KEY,
        project_file=proj_file,
        workspace_dir=ws_dir,
        clan_name=clan,
        member="cld",
        timestamp=str(seg_by_owner["cld"]["timestamp"]),
        state="running",
        model="claude/opus@xhigh",
        started_at="2026-12-15T17:00:02+00:00",
        artifacts_dir=Path(seg_by_owner["cld"]["artifacts_dir"]),
    )
    clan_stage1 = lookup_research_clan(clan)
    if (
        clan_stage1 is None
        or sorted(clan_stage1.researchers) != [f"{clan}.cdx", f"{clan}.cld"]
        or clan_stage1.lead is not None
    ):
        raise AssertionError(f"unexpected stage1 clan: {clan_stage1}")

    mixed.tick()
    req1 = mixed.requests()[0]
    bob1 = mixed.bob().show_agent(bead_id)
    if req1.note_state != "running" or bob1.state != "running":
        raise AssertionError(
            f"expected Running in stage1, got ledger={req1} bob={bob1}"
        )
    _assert_no_early_review(mixed, bead_id, request_id)

    # Stage 2: researchers settled, pending gate on lead (or linker) -> Needs you.
    materialize_clan_member(
        mixed,
        project_key=SASE_KEY,
        project_file=proj_file,
        workspace_dir=ws_dir,
        clan_name=clan,
        member="cdx",
        timestamp=cdx_art["timestamp"],
        state="settled",
        model="codex/gpt-6.3-astra@xhigh",
        started_at="2026-12-15T17:00:01+00:00",
        artifacts_dir=cdx_art["artifacts_dir"],
    )
    materialize_clan_member(
        mixed,
        project_key=SASE_KEY,
        project_file=proj_file,
        workspace_dir=ws_dir,
        clan_name=clan,
        member="cld",
        timestamp=cld_art["timestamp"],
        state="settled",
        model="claude/opus@xhigh",
        started_at="2026-12-15T17:00:02+00:00",
        artifacts_dir=cld_art["artifacts_dir"],
    )
    lead_art = materialize_clan_member(
        mixed,
        project_key=SASE_KEY,
        project_file=proj_file,
        workspace_dir=ws_dir,
        clan_name=clan,
        member="final",
        timestamp=str(seg_by_owner["final"]["timestamp"]),
        state="needs_you",
        model="claude/claude-fable-5@xhigh",
        started_at="2026-12-15T17:00:03+00:00",
        gate_id=f"gate-{bead_id}-final",
        artifacts_dir=Path(seg_by_owner["final"]["artifacts_dir"]),
    )
    clan_stage2 = lookup_research_clan(clan)
    if (
        clan_stage2 is None
        or sorted(clan_stage2.researchers) != [f"{clan}.cdx", f"{clan}.cld"]
        or clan_stage2.lead is None
        or clan_stage2.lead.verdict != "needs_you"
    ):
        raise AssertionError(f"unexpected stage2 clan: {clan_stage2}")

    mixed.tick()
    req2 = mixed.requests()[0]
    bob2 = mixed.bob().show_agent(bead_id)
    if req2.note_state != "needs_you" or bob2.state != "needs_you":
        raise AssertionError(
            f"expected Needs you in stage2, got ledger={req2} bob={bob2}"
        )
    _assert_no_early_review(mixed, bead_id, request_id)

    # Stage 3: Publish synthetic report(s) + register via sase artifact create.
    ym = "202612"
    safe_slug = re.sub(
        r"_+", "_", re.sub(r"[^a-zA-Z0-9]+", "_", work_info["slug"])
    ).strip("_")
    topic = f"{safe_slug}_cache"
    published: list[dict[str, Any]] = []
    if capture_proof is not None:
        capture_proof.add_researcher_draft(
            checkout=sidecars[SASE_KEY]["research"],
            project_file=proj_file,
            workspace_dir=ws_dir,
            topic=topic,
            clan=clan,
        )

    if not linker:
        lead_pub = _publish_and_register_report(
            mixed,
            publisher_name=lead_name,
            publisher_artifacts_dir=lead_art["artifacts_dir"],
            ym=ym,
            topic=topic,
            filename=f"{topic}.md",
            body=f"# Cache Invalidation Research ({authority})\n\nLead report.\n",
            bead_id=bead_id,
        )
        published.append(lead_pub)
        if capture_proof is not None:
            capture_proof.capture_published_report(
                published=lead_pub,
                project_file=proj_file,
                workspace_dir=ws_dir,
                expected_match=True,
            )
        canonical_pub = lead_pub
        materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="final",
            timestamp=lead_art["timestamp"],
            state="settled",
            model="claude/claude-fable-5@xhigh",
            started_at="2026-12-15T17:00:03+00:00",
            artifacts_dir=lead_art["artifacts_dir"],
        )
    else:
        lead_pub = _publish_and_register_report(
            mixed,
            publisher_name=lead_name,
            publisher_artifacts_dir=lead_art["artifacts_dir"],
            ym=ym,
            topic=topic,
            filename=f"{topic}__final.md",
            body=(
                f"# Cache Invalidation Intermediate ({authority})\n\n"
                "Intermediate final draft.\n"
            ),
            bead_id=bead_id,
            expect_canonical=False,
        )
        published.append(lead_pub)
        if capture_proof is not None:
            capture_proof.capture_published_report(
                published=lead_pub,
                project_file=proj_file,
                workspace_dir=ws_dir,
                expected_match=False,
            )
        if lead_pub["canonical_match"]:
            raise AssertionError(
                f"__final.md unexpectedly flagged canonical: {lead_pub}"
            )
        materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="final",
            timestamp=lead_art["timestamp"],
            state="settled",
            model="claude/claude-fable-5@xhigh",
            started_at="2026-12-15T17:00:03+00:00",
            artifacts_dir=lead_art["artifacts_dir"],
        )
        # Keep bead open while linker runs.
        kept = mixed.beads.bead(SASE_KEY, bead_id)
        if kept is None or kept.status == "closed":
            raise AssertionError(f"expected bead kept open before linker, got {kept}")

        linker_art = materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="linker",
            timestamp=str(seg_by_owner["linker"]["timestamp"]),
            state="running",
            model="claude/opus@high",
            started_at="2026-12-15T17:00:04+00:00",
            artifacts_dir=Path(seg_by_owner["linker"]["artifacts_dir"]),
        )
        mixed.tick()
        _assert_no_early_review(mixed, bead_id, request_id)

        linker_name = f"{clan}.linker"
        linker_pub = _publish_and_register_report(
            mixed,
            publisher_name=linker_name,
            publisher_artifacts_dir=linker_art["artifacts_dir"],
            ym=ym,
            topic=topic,
            filename=f"{topic}.md",
            body=(
                f"# Cache Invalidation Canonical Report ({authority})\n\n"
                "Linked report.\n"
            ),
            bead_id=None,
        )
        published.append(linker_pub)
        if capture_proof is not None:
            capture_proof.capture_published_report(
                published=linker_pub,
                project_file=proj_file,
                workspace_dir=ws_dir,
                expected_match=True,
            )
        canonical_pub = linker_pub
        materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="linker",
            timestamp=linker_art["timestamp"],
            state="settled",
            model="claude/opus@high",
            started_at="2026-12-15T17:00:04+00:00",
            artifacts_dir=linker_art["artifacts_dir"],
        )

    assert mixed.sase_root is not None
    explicit_id = canonical_pub["artifact_id"]
    canonical_label = canonical_pub["label"]
    _return_and_close_bead(
        mixed,
        bead_id=bead_id,
        summary=(
            f"Completed {authority} "
            f"{'linker' if linker else 'default'} research report."
        ),
        verify=f"Registered {explicit_id} at {canonical_label}.",
        evidence=(explicit_id, canonical_label),
    )

    clan_final = lookup_research_clan(clan)
    expected_publisher = f"{clan}.linker" if linker else lead_name
    if (
        clan_final is None
        or clan_final.lead is None
        or clan_final.lead.verdict != "settled"
        or clan_final.canonical_report is None
        or clan_final.canonical_report.ref != explicit_id
        or clan_final.canonical_report.agent_name != expected_publisher
    ):
        raise AssertionError(f"unexpected settled clan status: {clan_final}")
    if linker and (clan_final.linker is None or clan_final.linker.verdict != "settled"):
        raise AssertionError(f"expected settled linker in clan status: {clan_final}")

    mixed.tick()
    req_final = mixed.requests()[0]
    bob_final = mixed.bob().show_agent(bead_id)
    note_text = _agent_note_body(mixed, bead_id)
    trips = _research_trips(mixed)

    if req_final.note_state != "review" or req_final.report_artifact != explicit_id:
        raise AssertionError(
            f"ledger did not reach Review with report_artifact: {req_final}"
        )
    if bob_final.state != "review" or bob_final.report_artifact != explicit_id:
        raise AssertionError(f"Bob AgentNote did not reach Review: {bob_final}")
    if f"report_artifact: {explicit_id}" not in note_text:
        raise AssertionError(
            f"persisted AgentNote missing report_artifact: {note_text}"
        )
    if trips["active"] or trips["total_count"] > 0:
        raise AssertionError(f"unexpected trip history: {trips}")

    capture_report = (
        capture_proof.report(
            mixed=mixed,
            linker=linker,
            lead_name=lead_name,
            bead_id=bead_id,
            canonical_report_artifact=explicit_id,
        )
        if capture_proof is not None
        else None
    )

    mixed.assert_paths_isolated()
    return (
        {
            "authority": authority,
            "linker": linker,
            "dispatch": dispatched,
            "work_research": work_info,
            "published": published,
            "canonical_report_artifact": explicit_id,
            "canonical_label": canonical_label,
            "final_ledger": {
                "state": str(req_final.state),
                "note_state": req_final.note_state,
                "report_artifact": req_final.report_artifact,
            },
            "final_bob_note": {
                "state": bob_final.state,
                "size": bob_final.size,
                "report_artifact": bob_final.report_artifact,
                "evidence_items": list(bob_final.evidence_items),
            },
            "trips": trips,
            "capture": capture_report,
            "sidecars": {
                k: {r: str(p) for r, p in v.items()} for k, v in sidecars.items()
            },
        },
        mixed,
    )


def run_refusal_scenario(
    world_root: Path,
    bob_bin: Path,
    *,
    case: str,
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Exercise negative/refusal research completion histories in an isolated world."""
    linker = case in {
        "linker_missing_own_registration",
        "linker_failed",
        "linker_finalizer_failed",
    }
    mixed = MixedSaseWorld(world_root, bob_bin)
    mixed.setup_mixed(enforcement=True)
    mixed.configure_research(linker=linker)
    setup_research_sidecars(mixed)

    dispatched = _dispatch_research_request(
        mixed,
        title=f"Negative case {case}",
        authority="gate",
        linker=linker,
    )
    bead_id = str(dispatched["bead_id"])
    request_id = str(dispatched["request_id"])
    work_info = _exercise_work_research(mixed, bead_id=bead_id, linker=linker)
    clan = work_info["clan"]
    lead_name = work_info["lead_name"]
    seg_by_owner = {seg["owner"]: seg for seg in work_info["segments"]}
    proj_file = Path(seg_by_owner["final"]["project_file"])
    ws_dir = Path(seg_by_owner["final"]["workspace_dir"])
    ym = "202612"
    safe_slug = re.sub(
        r"_+", "_", re.sub(r"[^a-zA-Z0-9]+", "_", work_info["slug"])
    ).strip("_")
    topic = f"{safe_slug}_{case}"

    assert mixed.sase_root is not None

    if case == "researcher_failed_lead_unstarted":
        materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="cdx",
            timestamp=str(seg_by_owner["cdx"]["timestamp"]),
            state="failed",
            model="codex/gpt-6.3-astra@xhigh",
            error_message="researcher crashed before consolidation",
            artifacts_dir=Path(seg_by_owner["cdx"]["artifacts_dir"]),
        )
        materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="cld",
            timestamp=str(seg_by_owner["cld"]["timestamp"]),
            state="settled",
            model="claude/opus@xhigh",
            artifacts_dir=Path(seg_by_owner["cld"]["artifacts_dir"]),
        )
        mixed.tick()
        summary = _assert_negative_invariants(
            mixed,
            bead_id=bead_id,
            request_id=request_id,
            expected_reason="run failed",
        )
        mixed.assert_paths_isolated()
        return {"case": case, **summary}, mixed

    # All remaining negative cases settle both researchers cleanly first.
    materialize_clan_member(
        mixed,
        project_key=SASE_KEY,
        project_file=proj_file,
        workspace_dir=ws_dir,
        clan_name=clan,
        member="cdx",
        timestamp=str(seg_by_owner["cdx"]["timestamp"]),
        state="settled",
        model="codex/gpt-6.3-astra@xhigh",
        artifacts_dir=Path(seg_by_owner["cdx"]["artifacts_dir"]),
    )
    materialize_clan_member(
        mixed,
        project_key=SASE_KEY,
        project_file=proj_file,
        workspace_dir=ws_dir,
        clan_name=clan,
        member="cld",
        timestamp=str(seg_by_owner["cld"]["timestamp"]),
        state="settled",
        model="claude/opus@xhigh",
        artifacts_dir=Path(seg_by_owner["cld"]["artifacts_dir"]),
    )

    if case == "absent_registration":
        materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="final",
            timestamp=str(seg_by_owner["final"]["timestamp"]),
            state="settled",
            model="claude/claude-fable-5@xhigh",
            artifacts_dir=Path(seg_by_owner["final"]["artifacts_dir"]),
        )
        _return_and_close_bead(
            mixed,
            bead_id=bead_id,
            summary="Settled without registering canonical artifact.",
            verify="No registration performed.",
            no_evidence="No report artifact registered.",
        )
        mixed.tick()
        summary = _assert_negative_invariants(
            mixed,
            bead_id=bead_id,
            request_id=request_id,
            expected_reason="report not registered",
        )
        mixed.assert_paths_isolated()
        return {"case": case, **summary}, mixed

    if case == "intermediate_only":
        lead_art = materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="final",
            timestamp=str(seg_by_owner["final"]["timestamp"]),
            state="running",
            model="claude/claude-fable-5@xhigh",
            artifacts_dir=Path(seg_by_owner["final"]["artifacts_dir"]),
        )
        _publish_and_register_report(
            mixed,
            publisher_name=lead_name,
            publisher_artifacts_dir=lead_art["artifacts_dir"],
            ym=ym,
            topic=topic,
            filename=f"{topic}__final.md",
            body="# Intermediate only draft\n",
            bead_id=bead_id,
            expect_canonical=False,
        )
        materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="final",
            timestamp=lead_art["timestamp"],
            state="settled",
            model="claude/claude-fable-5@xhigh",
            artifacts_dir=lead_art["artifacts_dir"],
        )
        _return_and_close_bead(
            mixed,
            bead_id=bead_id,
            summary="Only intermediate __final.md was registered.",
            verify="Attempted return without canonical report.",
            no_evidence="Intermediate draft only.",
        )
        mixed.tick()
        summary = _assert_negative_invariants(
            mixed,
            bead_id=bead_id,
            request_id=request_id,
            expected_reason="report not registered",
        )
        mixed.assert_paths_isolated()
        return {"case": case, **summary}, mixed

    # Linker negative histories: lead publishes intermediate __final.md and settles.
    lead_art = materialize_clan_member(
        mixed,
        project_key=SASE_KEY,
        project_file=proj_file,
        workspace_dir=ws_dir,
        clan_name=clan,
        member="final",
        timestamp=str(seg_by_owner["final"]["timestamp"]),
        state="running",
        model="claude/claude-fable-5@xhigh",
        artifacts_dir=Path(seg_by_owner["final"]["artifacts_dir"]),
    )
    lead_pub = _publish_and_register_report(
        mixed,
        publisher_name=lead_name,
        publisher_artifacts_dir=lead_art["artifacts_dir"],
        ym=ym,
        topic=topic,
        filename=f"{topic}__final.md",
        body="# Intermediate final draft for linker refusal test\n",
        bead_id=bead_id,
        expect_canonical=False,
    )
    materialize_clan_member(
        mixed,
        project_key=SASE_KEY,
        project_file=proj_file,
        workspace_dir=ws_dir,
        clan_name=clan,
        member="final",
        timestamp=lead_art["timestamp"],
        state="settled",
        model="claude/claude-fable-5@xhigh",
        artifacts_dir=lead_art["artifacts_dir"],
    )

    if case == "linker_missing_own_registration":
        # Even if lead also created a canonical-looking file, linker itself
        # never registered anything and the return cites the lead's artifact.
        lead_canon = _publish_and_register_report(
            mixed,
            publisher_name=lead_name,
            publisher_artifacts_dir=lead_art["artifacts_dir"],
            ym=ym,
            topic=topic,
            filename=f"{topic}.md",
            body="# Mistaken lead-published report while linker enabled\n",
            bead_id=bead_id,
        )
        materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="linker",
            timestamp=str(seg_by_owner["linker"]["timestamp"]),
            state="settled",
            model="claude/opus@high",
            artifacts_dir=Path(seg_by_owner["linker"]["artifacts_dir"]),
        )
        _return_and_close_bead(
            mixed,
            bead_id=bead_id,
            summary="Returned lead artifact without linker registration.",
            verify=f"Cited lead {lead_canon['artifact_id']}.",
            evidence=(lead_canon["artifact_id"], lead_pub["label"]),
        )
        mixed.tick()
        summary = _assert_negative_invariants(
            mixed,
            bead_id=bead_id,
            request_id=request_id,
            expected_reason="report not registered",
        )
        mixed.assert_paths_isolated()
        return {"case": case, **summary}, mixed

    if case == "linker_failed":
        materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="linker",
            timestamp=str(seg_by_owner["linker"]["timestamp"]),
            state="failed",
            model="claude/opus@high",
            error_message="linker failed before registering report",
            artifacts_dir=Path(seg_by_owner["linker"]["artifacts_dir"]),
        )
        mixed.tick()
        summary = _assert_negative_invariants(
            mixed,
            bead_id=bead_id,
            request_id=request_id,
            expected_reason="run failed",
        )
        mixed.assert_paths_isolated()
        return {"case": case, **summary}, mixed

    if case == "linker_finalizer_failed":
        materialize_clan_member(
            mixed,
            project_key=SASE_KEY,
            project_file=proj_file,
            workspace_dir=ws_dir,
            clan_name=clan,
            member="linker",
            timestamp=str(seg_by_owner["linker"]["timestamp"]),
            state="finalizer_failed",
            model="claude/opus@high",
            artifacts_dir=Path(seg_by_owner["linker"]["artifacts_dir"]),
        )
        mixed.tick()
        summary = _assert_negative_invariants(
            mixed,
            bead_id=bead_id,
            request_id=request_id,
            expected_reason="finalizer failed",
        )
        mixed.assert_paths_isolated()
        return {"case": case, **summary}, mixed

    raise ValueError(f"unknown negative research scenario: {case!r}")


def run_research_driver(
    world_root: Path,
    bob_bin: Path,
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Dispatch entry point selected by ``E2E_RESEARCH_SCENARIO``."""
    scenario = os.environ.get("E2E_RESEARCH_SCENARIO", "approved_default").strip()
    delivery_map: dict[str, tuple[Literal["approved", "gate"], bool]] = {
        "approved_default": ("approved", False),
        "gate_default": ("gate", False),
        "approved_linker": ("approved", True),
        "gate_linker": ("gate", True),
    }
    if scenario in delivery_map:
        authority, linker = delivery_map[scenario]
        return run_delivery_scenario(
            world_root,
            bob_bin,
            authority=authority,
            linker=linker,
        )
    return run_refusal_scenario(world_root, bob_bin, case=scenario)
