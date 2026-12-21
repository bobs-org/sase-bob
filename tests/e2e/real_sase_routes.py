"""Real-SASE proofs for mounted preview and per-store area checks (proof 4).

Runs the mounted ``sase bob preview`` and ``sase bob area-check`` commands
through the source venv CLI against debug Bob and real SASE inventory in the
enforced mixed sandbox (private ``body``, public ``sase``), with research
sidecars plus a routes-local ``agents`` sidecar so every output store resolves
through its own slug.

Scenarios (``E2E_ROUTES_SCENARIO``):

- ``preview_parity``: note-vs-task preview agreement, vault byte invariance,
  hygiene (no keys, no task text), and agreement with subsequent dispatch for
  every mode and both projects.
- ``preview_refusals``: disabled modes, an unknown required store, and a
  blocked (``[?]``) task refuse with matching in-process refusals and no
  unintended delegation.
- ``area_check_clean``: ``area-check Body Lab`` passes with five private
  stores, the public project fails, and unknown areas stay key-free.
- ``area_check_matrix``: each of the five stores varies through public and
  unknown against a primed private cache, plus attachments absent/private/
  public. Every run asserts fresh ``gh`` queries, the failing store, and no
  sentinel bytes in the output.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from e2e.real_sase_authority import enable_approved_launch, handoff_cli
from e2e.real_sase_research import (
    _install_extended_gh_responder,
    _run_research_admission,
    _seed_bare_sidecar,
    setup_research_sidecars,
)
from e2e.real_sase_sandbox import (
    BODY_KEY,
    BODY_SLUG,
    SASE_KEY,
    SASE_SLUG,
    MixedSaseWorld,
)

SENTINEL = "SASE_PRIVATE_SENTINEL_SYNTHETIC"
MODES: tuple[str, str, str] = ("direct", "plan", "research")
TAG_FOR_MODE = {
    "direct": "#agent",
    "plan": "#agent",
    "research": "#agent",
}
SIZE_FOR_MODE = {"direct": "medium", "plan": "large", "research": "medium"}
STORES = ("primary", "beads", "plans", "research", "agents")


def _setup_routes_world(world_root: Path, bob_bin: Path) -> MixedSaseWorld:
    """Build the enforced mixed sandbox with research sidecars and ssh remotes."""
    from sase.sdd._store_records import (
        SddSidecar,
        SddStoreRecord,
        read_sdd_store_record,
        write_sdd_store_record,
    )

    mixed = MixedSaseWorld(world_root, bob_bin)
    mixed.setup_mixed(enforcement=True)
    sidecars = setup_research_sidecars(mixed)
    _install_extended_gh_responder(mixed)

    # Point every sidecar at its sandbox SSH remote (mapped by git-ssh and the
    # extended gh responder) so each output store resolves its own slug.
    for key, slug, checkout in (
        (BODY_KEY, BODY_SLUG, mixed.body_root),
        (SASE_KEY, SASE_SLUG, mixed.sase_root),
    ):
        assert checkout is not None
        plans_dest = sidecars[key]["plans"]
        ssh_url = f"git@github.com:{slug}--plans.git"
        mixed._run(["git", "remote", "set-url", "origin", ssh_url], cwd=plans_dest)
        existing = read_sdd_store_record(checkout)
        assert existing is not None
        updated_sidecars = dict(existing.sidecars)
        updated_sidecars["plans"] = SddSidecar(
            repo=f"{slug}--plans", remote_url=ssh_url
        )
        write_sdd_store_record(
            checkout,
            SddStoreRecord(
                schema_version=existing.schema_version,
                storage=existing.storage,
                provider=existing.provider,
                host=existing.host,
                discovery=existing.discovery,
                sidecars=updated_sidecars,
            ),
        )
    # Preview scenarios use the primary fallback for agents (no real sidecar)
    # so dispatch matches the original sandbox behavior. The area-check matrix
    # materializes real agents sidecars itself (it must vary agents through
    # public/unknown against a primed cache).

    # The shared extended responder only knows plans/beads/research. Replace it
    # with a routes-local responder covering all five stores (body PRIVATE,
    # sase PUBLIC) so area-check resolves agents via gh when present.
    _install_mapped_gh_responder(
        mixed,
        {
            **dict.fromkeys(
                (
                    BODY_SLUG,
                    f"{BODY_SLUG}--beads",
                    f"{BODY_SLUG}--plans",
                    f"{BODY_SLUG}--research",
                    f"{BODY_SLUG}--agents",
                ),
                "PRIVATE",
            ),
            **dict.fromkeys(
                (
                    SASE_SLUG,
                    f"{SASE_SLUG}--beads",
                    f"{SASE_SLUG}--plans",
                    f"{SASE_SLUG}--research",
                    f"{SASE_SLUG}--agents",
                ),
                "PUBLIC",
            ),
        },
    )

    cfg = mixed.config()
    if not cfg.enforcement.enabled:
        raise AssertionError("expected enforcement enabled in mixed sandbox")
    return mixed


def _ensure_custom_sidecar(
    mixed: MixedSaseWorld, key: str, slug: str, role: str
) -> Path:
    """Materialize one extra sidecar (agents/attachments) with an SSH remote."""
    from sase.sdd._store_records import (
        SddSidecar,
        read_sdd_store_record,
        write_sdd_store_record,
    )

    checkout = mixed.body_root if key == BODY_KEY else mixed.sase_root
    assert checkout is not None
    bares_root = mixed.root / "sidecar-bares"
    scratch_root = mixed.root / "sidecar-seed"
    bare = bares_root / key / f"{role}.git"
    _seed_bare_sidecar(
        mixed, bare=bare, role=role, slug=slug, scratch=scratch_root / key
    )
    repo_map_path = mixed.root / "ssh-repos.json"
    repo_map = json.loads(repo_map_path.read_text(encoding="utf-8"))
    repo_map[f"{slug}--{role}.git"] = str(bare)
    repo_map_path.write_text(
        json.dumps(repo_map, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    dest = checkout / "sase" / "repos" / role
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    ssh_url = f"git@github.com:{slug}--{role}.git"
    mixed._run(["git", "clone", "-q", str(bare), str(dest)], cwd=checkout)
    mixed._run(["git", "remote", "set-url", "origin", ssh_url], cwd=dest)
    existing = read_sdd_store_record(checkout)
    assert existing is not None
    updated_sidecars = dict(existing.sidecars)
    updated_sidecars[role] = SddSidecar(repo=f"{slug}--{role}", remote_url=ssh_url)
    write_sdd_store_record(
        checkout,
        type(existing)(
            schema_version=existing.schema_version,
            storage=existing.storage,
            provider=existing.provider,
            host=existing.host,
            discovery=existing.discovery,
            sidecars=updated_sidecars,
        ),
    )
    _register_sidecar_config(checkout, slug=slug, role=role)
    shutil.rmtree(scratch_root, ignore_errors=True)
    return dest


def _register_sidecar_config(checkout: Path, *, slug: str, role: str) -> None:
    """Declare one builtin sidecar in sase/sase.yml so CLI inventory sees it.

    Hidden roles (agents, attachments) are skipped by the SDD branch of the
    repo inventory (sase-f3); their authoritative row comes from the config
    entries. Point the entry at the sandbox slug so the stored SSH remote
    (picked up via the matching SDD record) drives gh visibility.
    """
    import yaml

    cfg_path = checkout / "sase" / "sase.yml"
    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except OSError:
        raw = {}
    if not isinstance(raw, dict):
        raise AssertionError(f"sase config is not a mapping: {cfg_path}")
    repos = raw.get("repos")
    if not isinstance(repos, dict):
        repos = {}
        raw["repos"] = repos
    sidecar = repos.get("sidecar")
    if not isinstance(sidecar, dict):
        sidecar = {}
        repos["sidecar"] = sidecar
    builtin = sidecar.get("builtin")
    if not isinstance(builtin, dict):
        builtin = {}
        sidecar["builtin"] = builtin
    entry = builtin.get(role)
    if not isinstance(entry, dict):
        entry = {}
    entry["repo"] = f"{slug}--{role}"
    builtin[role] = entry
    cfg_path.write_text(yaml.safe_dump(raw, sort_keys=True), encoding="utf-8")


def _remove_custom_sidecar(mixed: MixedSaseWorld, key: str, role: str) -> None:
    """Drop one extra sidecar from the SDD record, config, and checkout."""
    from sase.sdd._store_records import read_sdd_store_record, write_sdd_store_record

    checkout = mixed.body_root if key == BODY_KEY else mixed.sase_root
    assert checkout is not None
    dest = checkout / "sase" / "repos" / role
    if dest.exists():
        shutil.rmtree(dest)
    existing = read_sdd_store_record(checkout)
    assert existing is not None
    if role in existing.sidecars:
        updated_sidecars = dict(existing.sidecars)
        del updated_sidecars[role]
        write_sdd_store_record(
            checkout,
            type(existing)(
                schema_version=existing.schema_version,
                storage=existing.storage,
                provider=existing.provider,
                host=existing.host,
                discovery=existing.discovery,
                sidecars=updated_sidecars,
            ),
        )
    _unregister_sidecar_config(checkout, role=role)


def _unregister_sidecar_config(checkout: Path, *, role: str) -> None:
    """Remove one builtin sidecar entry added by _register_sidecar_config."""
    import yaml

    cfg_path = checkout / "sase" / "sase.yml"
    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except OSError:
        return
    if not isinstance(raw, dict):
        return
    repos = raw.get("repos")
    if not isinstance(repos, dict):
        return
    sidecar = repos.get("sidecar")
    if not isinstance(sidecar, dict):
        return
    builtin = sidecar.get("builtin")
    if not isinstance(builtin, dict) or role not in builtin:
        return
    del builtin[role]
    cfg_path.write_text(yaml.safe_dump(raw, sort_keys=True), encoding="utf-8")


def _vault_snapshot(vault: Path) -> dict[str, str]:
    """Map every vault-relative file path to its SHA-256 hex digest."""
    snapshot: dict[str, str] = {}
    for path in sorted(vault.rglob("*")):
        if path.is_file():
            snapshot[str(path.relative_to(vault))] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    if not snapshot:
        raise AssertionError(f"vault snapshot is empty: {vault}")
    return snapshot


def _run_mounted(mixed: MixedSaseWorld, *argv: str) -> subprocess.CompletedProcess[str]:
    """Run one mounted ``sase bob ...`` command and keep the raw streams."""
    return mixed.cli_capture("bob", *argv, cwd=mixed.root)


def _preview_json(
    mixed: MixedSaseWorld, *argv: str
) -> tuple[dict[str, Any], subprocess.CompletedProcess[str]]:
    proc = _run_mounted(mixed, "preview", *argv, "-f", "json")
    if proc.returncode != 0:
        raise AssertionError(
            f"sase bob preview {' '.join(argv)} exited {proc.returncode}: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return json.loads(proc.stdout), proc


def _mode_rows(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    modes = report.get("modes")
    if not isinstance(modes, dict) or set(modes) != set(MODES):
        raise AssertionError(f"preview report lacks all three modes: {report}")
    return modes


def _write_preview_note(
    mixed: MixedSaseWorld, *, stem: str, project_name: str, lines: list[str]
) -> tuple[Path, str]:
    """Write one vault area note with frontmatter routing and task lines."""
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
    return note_path, f"areas/{stem}.md"


def _line_number(note_path: Path, needle: str) -> int:
    for number, line in enumerate(
        note_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if needle in line:
            return number
    raise AssertionError(f"task line not found in {note_path}: {needle!r}")


def _locator_for(mixed: MixedSaseWorld, note: str, line: int) -> str:
    request = mixed.bob().request_for_note_line(note, line)
    if not request.locator:
        raise AssertionError("debug bob returned a task without a locator")
    return request.locator


def _check_preview_hygiene(
    proc: subprocess.CompletedProcess[str],
    *,
    report: dict[str, Any],
    forbidden: list[str],
) -> None:
    combined = proc.stdout + proc.stderr
    for marker in ("gh_", "project_key", SENTINEL, *forbidden):
        if marker and marker in combined:
            raise AssertionError(
                f"preview output leaked {marker!r}: {combined[:2000]!r}"
            )
    route = report.get("route") or {}
    for marker in ("gh_", SENTINEL):
        for value in (route.get("project"), route.get("via"), route.get("note")):
            if isinstance(value, str) and marker in value:
                raise AssertionError(f"preview route leaked {marker!r}: {route!r}")


def _run_preview_parity(mixed: MixedSaseWorld) -> dict[str, Any]:
    """Prove note/task preview parity and agreement with dispatch, both projects."""
    from bob_sase.visibility import dispatch_mode

    enable_approved_launch(mixed)
    applied = handoff_cli(mixed, "apply")
    if applied.get("status") != "ok" or applied.get("authority") != "approved":
        raise AssertionError(f"approved launch handoff failed: {applied}")

    parity: dict[str, Any] = {}
    submitted_before = len(mixed.submit_attempts)
    for stem, project_name, project_key, glyph, expected_label, visibility in (
        (
            "body-lab",
            mixed.body_name,
            BODY_KEY,
            "🔒",
            f"→ {mixed.body_name} 🔒",
            "private",
        ),
        (
            "sase-lab",
            mixed.sase_name,
            SASE_KEY,
            "🌐",
            f"→ {mixed.sase_name} 🌐",
            "public",
        ),
    ):
        lines = [
            f"- [ ] #task Route the {stem} direct errand #agent\n",
            f"- [ ] #task Route the {stem} plan errand #agent\n"
            "  ```sase\n  #plan\n  ```\n",
            f"- [ ] #task Route the {stem} research errand #agent\n"
            "  ```sase\n  #research_swarm\n  ```\n",
        ]
        note_path, note_rel = _write_preview_note(
            mixed, stem=stem, project_name=project_name, lines=lines
        )
        case: dict[str, Any] = {"note": note_rel, "modes": {}}
        vault_before = _vault_snapshot(mixed.vault)
        for mode, task_word in (
            ("direct", "direct"),
            ("plan", "plan"),
            ("research", "research"),
        ):
            line_no = _line_number(note_path, f"{stem} {task_word} errand")
            note_report, note_proc = _preview_json(
                mixed, "--note", note_rel, "--line", str(line_no)
            )
            locator = _locator_for(mixed, note_rel, line_no)
            task_report, task_proc = _preview_json(mixed, "--task", locator)
            for name, report in (("note", note_report), ("task", task_report)):
                if report.get("ok") is not True:
                    raise AssertionError(f"{stem}/{mode} {name} preview failed")
                route = report["route"]
                if route["project"] != project_name:
                    raise AssertionError(f"{stem}/{mode} {name} routed to {route!r}")
                if report["visibility_glyph"] != glyph:
                    raise AssertionError(
                        f"{stem}/{mode} {name} glyph {report['visibility_glyph']!r}"
                    )
                if report["destination_label"] != expected_label:
                    raise AssertionError(
                        f"{stem}/{mode} {name} label {report['destination_label']!r}"
                    )
                rows = _mode_rows(report)
                row = rows[mode]
                if row["allowed"] is not True or row["refusal"] is not None:
                    raise AssertionError(
                        f"{stem}/{mode} {name} did not allow dispatch: {row!r}"
                    )
                if row["visibility"] != visibility:
                    raise AssertionError(
                        f"{stem}/{mode} {name} visibility {row['visibility']!r}"
                    )
                if row["tag"] != TAG_FOR_MODE[mode]:
                    raise AssertionError(f"{stem}/{mode} {name} tag {row!r}")
                if row["size"] != SIZE_FOR_MODE[mode]:
                    raise AssertionError(f"{stem}/{mode} {name} size {row!r}")
                _check_preview_hygiene(
                    note_proc if name == "note" else task_proc,
                    report=report,
                    forbidden=[f"{stem} {task_word} errand"],
                )
            # The two preview forms must agree on every routing field.
            for field in (
                "route",
                "visibility",
                "visibility_glyph",
                "destination_label",
                "modes",
            ):
                if note_report[field] != task_report[field]:
                    raise AssertionError(
                        f"{stem}/{mode} note/task preview mismatch on {field!r}: "
                        f"{note_report[field]!r} != {task_report[field]!r}"
                    )
            live = mixed.bob().request_for_task(locator)
            if live.eligible is not True:
                raise AssertionError(f"{stem}/{mode} live request ineligible")
            effective = (
                report.get("sase_block", {}).get("mode")
                if report.get("sase_block", {}).get("present")
                else dispatch_mode(live.mode)
            )
            if live.mode != "agent" or effective != mode:
                raise AssertionError(
                    f"{stem}/{mode} live tag/effective mode {live.mode!r}/{effective!r}"
                )
            case["modes"][mode] = {
                "line": line_no,
                "locator": locator,
                "eligible": live.eligible,
                "live_mode": live.mode,
                "effective_mode": effective,
                "visibility": note_report["visibility"],
                "allowed": _mode_rows(note_report)[mode]["allowed"],
                "refusal": _mode_rows(note_report)[mode]["refusal"],
                "tag": _mode_rows(note_report)[mode]["tag"],
                "size": _mode_rows(note_report)[mode]["size"],
                "destination": project_name,
            }
        vault_after = _vault_snapshot(mixed.vault)
        if vault_before != vault_after:
            raise AssertionError(
                f"{stem} vault changed across read-only previews: "
                f"{sorted(set(vault_after) ^ set(vault_before))}"
            )
        case["vault_files"] = len(vault_after)
        parity[project_key] = case

    # Dispatch each project's three tasks in its own wave to stay within the
    # default five-task launch cap. Admission reads body beads from the local
    # clone, so pull before each admission pass.
    from sase.bead.sync import bead_store_git_root

    assert mixed.body_beads_dir is not None
    for _project_key in (BODY_KEY, SASE_KEY):
        mixed.tick()
        mixed.advance(61)
        mixed.tick()
        _body_git_root = bead_store_git_root(mixed.body_beads_dir)
        assert _body_git_root is not None
        mixed._run(
            ["git", "pull", "--ff-only", "-q", "origin", "main"], cwd=_body_git_root
        )
        _run_research_admission(mixed)
        mixed.tick()

    dispatched: dict[str, Any] = {}
    for request in mixed.requests():
        bead_id = str(request.bead_id or "")
        if not bead_id or request.mode not in {"direct", "plan", "research"}:
            continue
        bead = mixed.beads.bead(request.destination.key, bead_id)
        if bead is None:
            raise AssertionError(f"cannot reopen dispatched bead {bead_id}")
        project_key = request.destination.key
        mode = request.mode
        preview = parity[project_key]["modes"][mode]
        if preview["destination"] != request.destination.name:
            raise AssertionError(
                f"{project_key}/{mode} display route mismatch: "
                f"{preview['destination']!r} != {request.destination.name!r}"
            )
        if preview["allowed"] is not True:
            raise AssertionError(f"{project_key}/{mode} preview refused dispatch")
        if preview["visibility"] != (
            "private" if project_key == BODY_KEY else "public"
        ):
            raise AssertionError(f"{project_key}/{mode} preview visibility mismatch")
        info = {
            "bead_id": bead_id,
            "request_mode": request.mode,
            "mode": bead.fields.get("mode"),
            "size": bead.size,
            "destination": request.destination.name,
            "visibility": preview["visibility"],
            "allowed": preview["allowed"],
        }
        if preview["effective_mode"] != request.mode:
            raise AssertionError(
                f"{project_key}/{mode} request mode mismatch: {request}"
            )
        if info["mode"] != mode or info["size"] != SIZE_FOR_MODE[mode]:
            raise AssertionError(
                f"{project_key}/{mode} durable bead mismatch: {info!r}"
            )
        dispatched[f"{project_key}:{mode}"] = info
    expected_pairs = {
        f"{project_key}:{mode}"
        for project_key in (BODY_KEY, SASE_KEY)
        for mode in ("direct", "plan", "research")
    }
    if set(dispatched) != expected_pairs:
        raise AssertionError(
            f"expected all six project/mode dispatches, got {sorted(dispatched)}: "
            f"requests={[str(r) for r in mixed.requests()]}"
        )
    submitted_beads = {attempt["bead_id"] for attempt in mixed.submit_attempts}
    for key, info in dispatched.items():
        if info["bead_id"] not in submitted_beads:
            raise AssertionError(
                f"dispatched bead for {key} {info['bead_id']} has no submit: "
                f"{mixed.submit_attempts[submitted_before:]}"
            )
        info["submitted"] = True
    mixed.assert_paths_isolated()
    return {
        "scenario": "preview_parity",
        "parity": parity,
        "dispatched": dispatched,
        "submit_attempts": mixed.submit_attempts,
    }


def _set_modes(mixed: MixedSaseWorld, *, plan: bool, research: bool) -> None:
    from sase.config.core import clear_config_cache

    config_path = mixed.home / ".config" / "sase" / "sase.yml"
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    raw["bob_sase"]["modes"] = {"plan": plan, "research": research}
    config_path.write_text(json.dumps(raw) + "\n", encoding="utf-8")
    clear_config_cache()


def _in_process_refusals(
    mixed: MixedSaseWorld, locator: str, *, mode: str
) -> list[dict[str, str]]:
    from bob_sase.config import load_config
    from bob_sase.sase_client import SaseClient
    from bob_sase.scan import (
        Refusal,
        qualify_exposure,
        route_request,
        task_refusals,
    )
    from bob_sase.visibility import VisibilityResolver

    request = mixed.bob().request_for_task(locator)
    config = load_config()
    client = SaseClient(sase_bin=mixed.env["SASE_BIN"], env=mixed.env)
    projects = list(client.projects())
    routed = route_request(request, projects, config.routes)
    refusals = list(task_refusals(request, config, mode=mode))
    if isinstance(routed, Refusal):
        refusals.append(routed)
    else:
        resolver = VisibilityResolver(client.repos(), env=mixed.env)
        store = resolver.for_project_mode(routed.project, mode)
        refusals.extend(qualify_exposure(request, routed, store, config, mode=mode))
    return [{"code": refusal.code, "message": refusal.message} for refusal in refusals]


def _bead_store_state(mixed: MixedSaseWorld) -> dict[str, tuple[str, str]]:
    """Return stable HEAD/status facts for the two fixture bead stores."""
    from sase.bead.sync import bead_store_git_root

    assert mixed.body_beads_dir is not None and mixed.sase_op is not None
    roots = {
        "body": bead_store_git_root(mixed.body_beads_dir),
        "sase": bead_store_git_root(mixed.sase_op.beads_dir),
    }
    state: dict[str, tuple[str, str]] = {}
    for name, root in roots.items():
        if root is None:
            raise AssertionError(f"{name} bead store has no Git root")
        head = mixed._run(["git", "rev-parse", "HEAD"], cwd=root).stdout.strip()
        status = mixed._run(["git", "status", "--porcelain"], cwd=root).stdout
        state[name] = (head, status)
    return state


def _run_preview_refusals(mixed: MixedSaseWorld) -> dict[str, Any]:
    """Prove disabled modes, unknown stores, and blocked tasks refuse cleanly."""
    _set_modes(mixed, plan=False, research=False)
    lines = [
        "- [ ] #task Route the disabled plan errand #agent\n"
        "  ```sase\n  #plan\n  ```\n",
        "- [ ] #task Route the disabled research errand #agent\n"
        "  ```sase\n  #research_swarm\n  ```\n",
        "- [?] #task The blocked errand waits on nothing #agent\n",
        "- [ ] #task The unknown store errand stays open #agent\n",
    ]
    note_path, note_rel = _write_preview_note(
        mixed, stem="body-lab", project_name=mixed.body_name, lines=lines
    )
    vault_before = _vault_snapshot(mixed.vault)
    submits_before = len(mixed.submit_attempts)
    refused: dict[str, Any] = {}

    for mode, word in (("plan", "disabled plan"), ("research", "disabled research")):
        line_no = _line_number(note_path, f"disabled {word.split()[1]} errand")
        locator = _locator_for(mixed, note_rel, line_no)
        report, proc = _preview_json(mixed, "--task", locator)
        rows = _mode_rows(report)
        if rows[mode]["allowed"] is not False:
            raise AssertionError(f"{mode} preview allowed with modes off: {rows}")
        refusal = rows[mode]["refusal"] or {}
        if "recipes are disabled" not in (refusal.get("message") or ""):
            raise AssertionError(f"{mode} refusal message mismatch: {refusal!r}")
        expected = _in_process_refusals(mixed, locator, mode=mode)
        if not expected:
            raise AssertionError(f"{mode} has no in-process refusal to match")
        if (
            refusal.get("code") != expected[0]["code"]
            or refusal.get("message") != expected[0]["message"]
        ):
            raise AssertionError(
                f"{mode} refusal mismatch: {refusal!r} vs {expected!r}"
            )
        _check_preview_hygiene(proc, report=report, forbidden=[f"disabled {word}"])
        refused[mode] = {"refusal": refusal, "expected": expected}

    # An unknown required store refuses the direct mode too.
    line_no = _line_number(note_path, "blocked errand")
    locator = _locator_for(mixed, note_rel, line_no)
    report, proc = _preview_json(mixed, "--task", locator)
    rows = _mode_rows(report)
    if rows["direct"]["allowed"] is not False:
        raise AssertionError(f"blocked task preview allowed: {rows}")
    if "Blocked" not in (rows["direct"]["refusal"] or {}).get("message", ""):
        raise AssertionError(f"blocked refusal mismatch: {rows['direct']!r}")
    refused["blocked"] = {"refusal": rows["direct"]["refusal"]}

    # Hide gh and drop the cache: every required store turns unknown.
    gh_path = mixed.root / "tools-bin" / "gh"
    hidden = mixed.root / "tools-bin" / "gh.hidden"
    cache_path = mixed.sase_home / "bob_sase" / "store_visibility.json"
    cache_backup = mixed.root / "store_visibility.backup.json"
    gh_path.rename(hidden)
    try:
        if cache_path.is_file():
            cache_path.rename(cache_backup)
        direct_line = _line_number(note_path, "unknown store errand")
        direct_locator = _locator_for(mixed, note_rel, direct_line)
        unknown_report, unknown_proc = _preview_json(mixed, "--task", direct_locator)
        unknown_rows = _mode_rows(unknown_report)
        if unknown_rows["direct"]["allowed"] is not False:
            raise AssertionError(f"unknown-store preview allowed: {unknown_rows}")
        expected_unknown = _in_process_refusals(mixed, direct_locator, mode="direct")
        if not expected_unknown:
            raise AssertionError("unknown store has no in-process refusal")
        unknown_refusal = unknown_rows["direct"]["refusal"] or {}
        if (
            unknown_refusal.get("code") != expected_unknown[0]["code"]
            or unknown_refusal.get("message") != expected_unknown[0]["message"]
        ):
            raise AssertionError(
                f"unknown-store refusal mismatch: {unknown_refusal!r} "
                f"vs {expected_unknown!r}"
            )
        refused["unknown_store"] = {
            "refusal": unknown_refusal,
            "expected": expected_unknown,
        }
        _check_preview_hygiene(
            unknown_proc, report=unknown_report, forbidden=["disabled plan errand"]
        )
        unknown_beads_before = _bead_store_state(mixed)
        unknown_requests_before = {
            (request.destination.key, request.request_id, request.bead_id)
            for request in mixed.requests()
        }
        unknown_notes_before = {path.resolve() for path in mixed.agent_notes()}
        unknown_submits_before = len(mixed.submit_attempts)
        mixed.tick()
        mixed.advance(61)
        mixed.tick()
        unknown_beads_after = _bead_store_state(mixed)
        unknown_requests_after = {
            (request.destination.key, request.request_id, request.bead_id)
            for request in mixed.requests()
        }
        unknown_notes_after = {path.resolve() for path in mixed.agent_notes()}
        if len(mixed.submit_attempts) != unknown_submits_before:
            raise AssertionError("unknown-store tick submitted a task")
        if (
            unknown_beads_after != unknown_beads_before
            or unknown_requests_after != unknown_requests_before
        ):
            raise AssertionError("unknown-store tick drafted new beads")
        if unknown_notes_after != unknown_notes_before:
            raise AssertionError("unknown-store tick wrote new agent notes")
        vault_after = _vault_snapshot(mixed.vault)
        if set(vault_after) != set(vault_before):
            changed = sorted(set(vault_after) ^ set(vault_before))
            raise AssertionError(
                f"vault file set changed while visibility was unknown: {changed!r}"
            )
        refused["unknown_store"]["no_dispatch"] = True
    finally:
        hidden.rename(gh_path)
        if cache_backup.is_file():
            cache_backup.rename(cache_path)

    if len(mixed.submit_attempts) != submits_before:
        raise AssertionError(
            f"refused previews delegated: {mixed.submit_attempts[submits_before:]}"
        )
    # Content may gain block IDs on first sight; new agent notes would be new
    # files (caught above). Submits absence below proves no delegation.
    mixed.assert_paths_isolated()
    return {"scenario": "preview_refusals", "refused": refused}


def _area_check_json(
    mixed: MixedSaseWorld, *areas: str
) -> tuple[dict[str, Any], subprocess.CompletedProcess[str]]:
    proc = _run_mounted(mixed, "area-check", *areas, "-f", "json")
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"area-check {' '.join(areas)} emitted invalid JSON: {exc}\n"
            f"stdout={proc.stdout[:2000]!r}\nstderr={proc.stderr[:2000]!r}"
        ) from exc
    combined = proc.stdout + proc.stderr
    if SENTINEL in combined:
        raise AssertionError("area-check output carried the synthetic sentinel")
    return report, proc


def _run_area_check_clean(mixed: MixedSaseWorld) -> dict[str, Any]:
    """Prove the untouched fixture passes body, fails sase, and hides keys."""
    report, proc = _area_check_json(mixed, mixed.body_name)
    if proc.returncode != 0 or report.get("ok") is not True:
        raise AssertionError(f"clean body area-check failed: {report!r}")
    areas = report.get("areas") or {}
    if set(areas) != {mixed.body_name}:
        raise AssertionError(f"clean area-check keyed {sorted(areas)}")
    body = areas[mixed.body_name]
    if body.get("sentinels_clean") is not True:
        raise AssertionError(f"body sentinels unclean: {body!r}")
    stores = body.get("stores") or {}
    if set(stores) != set(STORES):
        raise AssertionError(f"body stores {sorted(stores)}")
    for store in STORES:
        if stores[store].get("visibility") != "private":
            raise AssertionError(f"body {store} not private: {stores[store]!r}")
    if body.get("attachments") != {"present": False, "ok": True}:
        raise AssertionError(f"unexpected body attachments: {body!r}")

    sase_report, sase_proc = _area_check_json(mixed, mixed.sase_name)
    if sase_proc.returncode == 0 or sase_report.get("ok") is not False:
        raise AssertionError(f"public sase area-check passed: {sase_report!r}")
    (sase_area,) = sase_report["areas"].values()
    public_stores = [
        name
        for name, row in sase_area["stores"].items()
        if row.get("visibility") == "public"
    ]
    if not public_stores:
        raise AssertionError(f"sase failure names no public store: {sase_area!r}")

    unknown_report, unknown_proc = _area_check_json(mixed, "No Such Area")
    if unknown_proc.returncode == 0:
        raise AssertionError(f"unknown area-check passed: {unknown_report!r}")
    unknown_areas = unknown_report.get("areas") or {}
    if set(unknown_areas) != {"Area 1"}:
        raise AssertionError(f"unknown area-check keyed {sorted(unknown_areas)}")
    if "No Such Area" in (unknown_proc.stdout + unknown_proc.stderr):
        raise AssertionError("unknown area-check echoed the missing area")
    for marker in ("gh_", SENTINEL):
        if marker in unknown_proc.stdout + unknown_proc.stderr:
            raise AssertionError(f"unknown area-check leaked {marker!r}")
    mixed.assert_paths_isolated()
    return {
        "scenario": "area_check_clean",
        "body": {"stores": [s for s in STORES if s in stores], "sentinels_clean": True},
        "sase_public_stores": public_stores,
    }


def _install_mapped_gh_responder(
    mixed: MixedSaseWorld, slug_map: dict[str, str]
) -> Path:
    """Sandbox gh responder driven by a live slug->visibility map file."""
    tools_bin = mixed.root / "tools-bin"
    tools_bin.mkdir(exist_ok=True)
    gh_path = tools_bin / "gh"
    map_path = mixed.root / "routes-visibility-map.json"
    log_path = mixed.root / "gh-queries.jsonl"
    if log_path.exists():
        log_path.unlink()
    map_path.write_text(
        json.dumps(slug_map, indent=2, sort_keys=True), encoding="utf-8"
    )
    script = f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
log = Path({str(log_path)!r})
mapping = Path({str(map_path)!r})
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args}}, sort_keys=True) + "\\n")
wanted = ["repo", "view"]
try:
    table = json.loads(mapping.read_text(encoding="utf-8"))
except OSError:
    table = {{}}
if len(args) == 5 and args[0:2] == wanted and args[3:5] == ["--json", "visibility"]:
    slug = args[2]
    if slug in table and table[slug] in ("PRIVATE", "PUBLIC"):
        print(json.dumps({{"visibility": table[slug]}}))
        raise SystemExit(0)
print("sandbox gh refuses unexpected call", file=sys.stderr)
raise SystemExit(1)
"""
    gh_path.write_text(script, encoding="utf-8")
    gh_path.chmod(0o755)
    return map_path


def _gh_queries(mixed: MixedSaseWorld) -> list[dict[str, Any]]:
    log_path = mixed.root / "gh-queries.jsonl"
    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [json.loads(line) for line in lines if line.strip()]


def _prime_private_cache(mixed: MixedSaseWorld, slugs: list[str]) -> None:
    cache = mixed.sase_home / "bob_sase" / "store_visibility.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    payload = {
        "schema_version": 1,
        "repos": {slug: {"visibility": "private", "checked_at": now} for slug in slugs},
    }
    cache.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")


def _run_area_check_matrix(mixed: MixedSaseWorld) -> dict[str, Any]:
    """Vary every body store through public and unknown against a primed cache."""
    # Materialize real agents sidecars here (preview scenarios use the primary
    # fallback so dispatch matches the original sandbox behavior).
    _ensure_custom_sidecar(mixed, BODY_KEY, BODY_SLUG, "agents")
    _ensure_custom_sidecar(mixed, SASE_KEY, SASE_SLUG, "agents")
    body_slugs = {
        "primary": BODY_SLUG,
        "beads": f"{BODY_SLUG}--beads",
        "plans": f"{BODY_SLUG}--plans",
        "research": f"{BODY_SLUG}--research",
        "agents": f"{BODY_SLUG}--agents",
    }
    sase_slugs = {
        "primary": SASE_SLUG,
        "beads": f"{SASE_SLUG}--beads",
        "plans": f"{SASE_SLUG}--plans",
        "research": f"{SASE_SLUG}--research",
        "agents": f"{SASE_SLUG}--agents",
    }
    base_map = dict.fromkeys(body_slugs.values(), "PRIVATE")
    base_map.update(dict.fromkeys(sase_slugs.values(), "PUBLIC"))
    map_path = _install_mapped_gh_responder(mixed, base_map)
    _prime_private_cache(mixed, list(base_map))

    results: dict[str, Any] = {}
    for store in STORES:
        for value, gh_answer in (("public", "PUBLIC"), ("unknown", None)):
            table = dict(base_map)
            slug = body_slugs[store]
            if gh_answer is None:
                del table[slug]
            else:
                table[slug] = gh_answer
            map_path.write_text(
                json.dumps(table, indent=2, sort_keys=True), encoding="utf-8"
            )
            queries_before = len(_gh_queries(mixed))
            report, proc = _area_check_json(mixed, mixed.body_name)
            queries_after = _gh_queries(mixed)
            if proc.returncode == 0 or report.get("ok") is not False:
                raise AssertionError(
                    f"body area-check passed with {store}={value}: {report!r}"
                )
            (area,) = report["areas"].values()
            row = area["stores"][store]
            if row.get("visibility") != value:
                raise AssertionError(f"body {store}={value} reported {row!r}")
            if area.get("ok") is not False:
                raise AssertionError(f"body area ok with {store}={value}")
            fresh = list(queries_after[queries_before:])
            seen_slugs = {
                entry["argv"][2] for entry in fresh if len(entry.get("argv", [])) == 5
            }
            if slug not in seen_slugs:
                raise AssertionError(
                    f"no fresh query for {slug} with {store}={value}: {fresh!r}"
                )
            results[f"{store}={value}"] = {
                "visibility": row.get("visibility"),
                "fresh_queries": len(fresh),
            }

    map_path.write_text(
        json.dumps(base_map, indent=2, sort_keys=True), encoding="utf-8"
    )
    attachments: dict[str, Any] = {}
    report, proc = _area_check_json(mixed, mixed.body_name)
    (area,) = report["areas"].values()
    if area["attachments"] != {"present": False, "ok": True}:
        raise AssertionError(f"attachments should be absent: {area!r}")
    attachments["absent"] = area["attachments"]

    _ensure_custom_sidecar(mixed, BODY_KEY, BODY_SLUG, "attachments")
    try:
        table = dict(base_map)
        table[f"{BODY_SLUG}--attachments"] = "PRIVATE"
        map_path.write_text(
            json.dumps(table, indent=2, sort_keys=True), encoding="utf-8"
        )
        report, proc = _area_check_json(mixed, mixed.body_name)
        if proc.returncode != 0 or report.get("ok") is not True:
            raise AssertionError(f"private attachments failed: {report!r}")
        (area,) = report["areas"].values()
        attachments["private"] = area["attachments"]
        if attachments["private"] != {
            "present": True,
            "visibility": "private",
            "ok": True,
        }:
            raise AssertionError(f"private attachments mismatch: {area!r}")

        table[f"{BODY_SLUG}--attachments"] = "PUBLIC"
        map_path.write_text(
            json.dumps(table, indent=2, sort_keys=True), encoding="utf-8"
        )
        report, proc = _area_check_json(mixed, mixed.body_name)
        if proc.returncode == 0 or report.get("ok") is not False:
            raise AssertionError(f"public attachments passed: {report!r}")
        (area,) = report["areas"].values()
        attachments["public"] = area["attachments"]
        if attachments["public"].get("visibility") != "public":
            raise AssertionError(f"public attachments mismatch: {area!r}")
    finally:
        _remove_custom_sidecar(mixed, BODY_KEY, "attachments")
    mixed.assert_paths_isolated()
    return {
        "scenario": "area_check_matrix",
        "stores": results,
        "attachments": attachments,
    }


def run_routes_driver(world_root: Path, bob_bin: Path) -> tuple[dict[str, Any], Any]:
    """Run one routes scenario and hand back its report plus the owned world."""
    scenario = os.environ.get("E2E_ROUTES_SCENARIO", "").strip()
    if scenario not in {
        "preview_parity",
        "preview_refusals",
        "area_check_clean",
        "area_check_matrix",
    }:
        raise ValueError(f"unsupported routes scenario: {scenario!r}")
    mixed = _setup_routes_world(world_root, bob_bin)
    try:
        if scenario == "preview_parity":
            report = _run_preview_parity(mixed)
        elif scenario == "preview_refusals":
            report = _run_preview_refusals(mixed)
        elif scenario == "area_check_clean":
            report = _run_area_check_clean(mixed)
        else:
            report = _run_area_check_matrix(mixed)
    except BaseException:
        mixed.close()
        raise
    return report, mixed


__all__ = ["STORES", "run_routes_driver"]
