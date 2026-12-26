"""Real return, redo, grant, journal, CLI, and log privacy proofs."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import struct
import subprocess
import zlib
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from e2e.privacy import (
    FEEDBACK_MARKER,
    PRIVACY_FEEDBACK,
    all_markers,
    scan_text,
)
from e2e.real_sase_authority import (
    approved_launch_cli,
    enable_approved_launch,
    handoff_cli,
)


def _tick(world: Any, label: str) -> dict[str, Any]:
    result = world.tick()
    if result.errors:
        raise AssertionError(f"{label} tick failed: {result.errors}")
    return cast(dict[str, Any], result.to_json())


def _redo(world: Any, prior_bead: str) -> dict[str, Any]:
    proc = subprocess.run(
        [
            str(world.bob_bin),
            "agents",
            "redo",
            "--agent",
            prior_bead,
            "--expect-state",
            "review",
            "--feedback-file",
            "-",
            "--format",
            "json",
        ],
        cwd=world.root,
        env=dict(world.env),
        input=PRIVACY_FEEDBACK,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    world.bob_calls.append(
        {
            "argv": [str(world.bob_bin), "agents", "redo", "--feedback-file", "-"],
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "payload": None,
        }
    )
    if proc.returncode != 0:
        raise AssertionError(
            "debug bob agents redo failed: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"redo did not return JSON: {proc.stdout!r}") from exc
    world.bob_calls[-1]["payload"] = payload
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise AssertionError(f"redo returned an invalid response: {payload!r}")
    return {"payload": payload, "stdout": proc.stdout, "stderr": proc.stderr}


def _write_area_note(
    mixed: Any,
    *,
    relative: str,
    project_name: str | None,
    body: str,
    parent: str | None = None,
) -> Path:
    path = mixed.vault / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ['type: "[[project]]"']
    if project_name is not None:
        fields.append(f"sase_project: {project_name}")
    if parent is not None:
        fields.append(f'parent: "[[{parent}]]"')
    path.write_text(
        "---\n" + "\n".join(fields) + "\n---\n\n" + body.rstrip() + "\n",
        encoding="utf-8",
    )
    return path


def _repo_blobs(label: str, root: Path) -> tuple[list[tuple[str, object]], int]:
    """Read every working-tree file and reachable Git object in a fixture repo."""
    import os
    import subprocess

    blobs: list[tuple[str, object]] = []
    file_count = 0
    root = root.resolve()
    for directory, child_dirs, filenames in os.walk(root, followlinks=False):
        child_dirs[:] = [name for name in child_dirs if name != ".git"]
        base = Path(directory)
        for child_dir in child_dirs:
            relative = (base / child_dir).relative_to(root).as_posix()
            blobs.append((f"{label}.working_dir[{file_count}]", relative))
            file_count += 1
        for filename in filenames:
            path = base / filename
            if path.is_symlink() or not path.is_file():
                continue
            if not path.resolve().is_relative_to(root):
                continue
            relative = path.relative_to(root).as_posix()
            blobs.append((f"{label}.working_path[{file_count}]", relative))
            blobs.append((f"{label}.working[{file_count}]", path.read_bytes()))
            file_count += 1

    objects = subprocess.run(
        ["git", "rev-list", "--objects", "--all"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if objects.returncode != 0:
        raise AssertionError(f"{label}: git commit inventory failed")
    object_paths: dict[str, str] = {}
    for line in objects.stdout.splitlines():
        if not line:
            continue
        object_id, separator, object_path = line.partition(" ")
        object_paths.setdefault(object_id, object_path if separator else "")
    object_ids = list(object_paths)
    committed = 0
    for object_id in object_ids:
        object_path = object_paths[object_id]
        if object_path:
            blobs.append((f"{label}.commit_path[{committed}]", object_path))
        kind = subprocess.run(
            ["git", "cat-file", "-t", object_id],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if kind.returncode != 0:
            raise AssertionError(f"{label}: git object inspection failed")
        content = subprocess.run(
            ["git", "cat-file", "-p", object_id],
            cwd=root,
            capture_output=True,
            check=False,
            timeout=30,
        )
        if content.returncode != 0:
            raise AssertionError(f"{label}: committed object inspection failed")
        blobs.append(
            (f"{label}.object[{kind.stdout.strip()}:{committed}]", content.stdout)
        )
        committed += 1
    return blobs, file_count + committed


def _public_repositories(
    mixed: Any, sidecars: dict[str, dict[str, Path]]
) -> dict[str, Path]:
    from e2e.real_sase_sandbox import SASE_KEY, SIDECAR_ROLES

    roots: dict[str, Path] = {}
    assert mixed.sase_root is not None
    roots["public.sase.primary"] = mixed.sase_root.resolve()
    roles = (*SIDECAR_ROLES, "attachments")
    for role in roles:
        if role not in sidecars[SASE_KEY]:
            continue
        roots[f"public.sase.{role}"] = sidecars[SASE_KEY][role].resolve()
        resolved = mixed.visibility_for(SASE_KEY, role, fresh=True)
        if resolved.visibility != "public":
            raise AssertionError(f"public.sase.{role}: visibility is not public")
        if role != "attachments":
            path_result = mixed.cli(
                "repo", "path", role, cwd=mixed.sase_root, check=True
            )
            if (
                Path(path_result.stdout.strip()).resolve()
                != roots[f"public.sase.{role}"]
            ):
                raise AssertionError(f"public.sase.{role}: resolved path mismatch")
    client_rows = mixed.cli(
        "repo", "list", "--all", "--json", cwd=mixed.sase_root, check=True
    )
    try:
        inventory = json.loads(client_rows.stdout)
        repo_names = {
            str(row.get("name"))
            for row in inventory.get("repos", [])
            if isinstance(row, dict)
        }
    except (json.JSONDecodeError, AttributeError) as exc:
        raise AssertionError("public repository inventory is unreadable") from exc
    if not set(roles) <= repo_names:
        raise AssertionError("public repository inventory omitted a privacy store")
    return roots


def _prepare_attachment_sidecars(
    mixed: Any, sidecars: dict[str, dict[str, Path]]
) -> None:
    """Add private and public attachment remotes to the mixed source sandbox."""
    from e2e.real_sase_routes import (
        _ensure_custom_sidecar,
        _install_mapped_gh_responder,
    )
    from e2e.real_sase_sandbox import (
        BODY_KEY,
        BODY_SLUG,
        SASE_KEY,
        SASE_SLUG,
        SIDECAR_ROLES,
    )

    sidecars[BODY_KEY]["attachments-private"] = _ensure_custom_sidecar(
        mixed, BODY_KEY, BODY_SLUG, "attachments-private"
    )
    sidecars[SASE_KEY]["attachments"] = _ensure_custom_sidecar(
        mixed, SASE_KEY, SASE_SLUG, "attachments"
    )
    visibility_map = {BODY_SLUG: "PRIVATE", SASE_SLUG: "PUBLIC"}
    visibility_map.update(
        {
            **{f"{BODY_SLUG}--{role}": "PRIVATE" for role in SIDECAR_ROLES},
            **{f"{SASE_SLUG}--{role}": "PUBLIC" for role in SIDECAR_ROLES},
            f"{BODY_SLUG}--attachments-private": "PRIVATE",
            f"{SASE_SLUG}--attachments": "PUBLIC",
        }
    )
    _install_mapped_gh_responder(mixed, visibility_map)

    # The source-runtime attachment adapter verifies public destinations with
    # an anonymous Git smart-HTTP probe. The sandbox's remotes are SSH URLs,
    # so inject the same explicit visibility fixture used by the sandbox gh
    # responder instead of reaching the network or treating the public remote
    # as unverifiable.
    from sase.bead.attachments.remote_visibility import (
        set_remote_visibility_prober,
    )

    def attachment_remote_visibility(remote: str) -> str:
        normalized = remote.strip().removesuffix(".git").rstrip("/")
        for prefix in (
            "git@github.com:",
            "ssh://git@github.com/",
            "https://github.com/",
        ):
            if normalized.startswith(prefix):
                return visibility_map.get(normalized[len(prefix) :], "unknown").lower()
        return "unknown"

    set_remote_visibility_prober(attachment_remote_visibility)

    from sase._linked_repo_paths import hidden_sidecar_clone_dir

    for key, slug, role in (
        (BODY_KEY, BODY_SLUG, "attachments-private"),
        (SASE_KEY, SASE_SLUG, "attachments"),
    ):
        hidden_clone = Path(hidden_sidecar_clone_dir(key, role))
        hidden_clone.parent.mkdir(parents=True, exist_ok=True)
        if not hidden_clone.exists():
            mixed._run(
                [
                    "git",
                    "clone",
                    "--bare",
                    "--filter=blob:none",
                    f"git@github.com:{slug}--{role}.git",
                    str(hidden_clone),
                ],
                cwd=mixed.root,
            )
        if key == BODY_KEY:
            sidecars[key]["attachments-private"] = hidden_clone
        else:
            sidecars[key]["attachments-hidden"] = hidden_clone


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    """Return one valid 1x1 PNG for a source-backed attachment import."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        payload = kind + data
        return (
            struct.pack(">I", len(data))
            + payload
            + struct.pack(">I", zlib.crc32(payload))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00" + bytes(color)))
        + chunk(b"IEND", b"")
    )


def _read_remote_attachment(sidecar: Path, digest: str) -> bytes | None:
    """Read one digest through a Git attachment remote, if present."""
    fetched = subprocess.run(
        ["git", "fetch", "--quiet", "origin", "main"],
        cwd=sidecar,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if fetched.returncode != 0:
        raise AssertionError("attachment remote could not be refreshed")
    inventory = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "FETCH_HEAD"],
        cwd=sidecar,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if inventory.returncode != 0:
        raise AssertionError("attachment remote inventory was unreadable")
    paths = [
        line.decode("utf-8")
        for line in inventory.stdout.splitlines()
        if digest in line.decode("utf-8")
    ]
    if not paths:
        return None
    if len(paths) != 1:
        raise AssertionError("attachment digest has multiple remote paths")
    blob = subprocess.run(
        ["git", "show", f"FETCH_HEAD:{paths[0]}"],
        cwd=sidecar,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if blob.returncode != 0:
        raise AssertionError("attachment remote object could not be read")
    return blob.stdout


def _public_blobs(
    roots: dict[str, Path],
) -> tuple[list[tuple[str, object]], dict[str, int]]:
    blobs: list[tuple[str, object]] = []
    counts: dict[str, int] = {}
    for label, root in roots.items():
        rows, count = _repo_blobs(label, root)
        blobs.extend(rows)
        counts[label] = count
    return blobs, counts


def _shared_blobs(
    mixed: Any,
    *,
    log_records: list[str],
    extra: object | None = None,
    expected_bob_requests: Mapping[tuple[str, str], Any] | None = None,
    bob_calls: list[dict[str, Any]] | None = None,
) -> tuple[list[tuple[str, object]], dict[str, tuple[str, ...]], dict[str, object]]:
    from sase.bead.approved_launch import approved_launch_journal_path
    from sase.file_hooks.audit import file_hooks_root
    from sase.notification_gates.paths import interaction_requests_dir
    from sase.notifications.store import notifications_file_path
    from sase.procs.paths import proc_logs_dir
    from sase.workflows.commit.hook_utils import hook_log_root

    from bob_sase.journal import journal_path
    from bob_sase.ledger.rows import ledger_path
    from bob_sase.models import AgentRequest, RequestsReport
    from e2e.privacy import collect_bob_request_blobs, dump_sqlite, parse_json

    blobs: list[tuple[str, object]] = []
    allowed: dict[str, tuple[str, ...]] = {}
    for i, call in enumerate(mixed._cli_calls):
        blobs.append((f"shared.sase_cli[{i}].argv", call.get("argv")))
        stdout = str(call.get("stdout") or "")
        parsed = parse_json(stdout)
        blobs.append(
            (f"shared.sase_cli[{i}].stdout", parsed if parsed is not None else stdout)
        )
        blobs.append((f"shared.sase_cli[{i}].stderr", call.get("stderr") or ""))
    for stream in mixed._cli_streams:
        index = len([name for name, _ in blobs if name.startswith("shared.work_cli")])
        blobs.extend(
            [
                (f"shared.work_cli[{index}].argv", stream.get("argv")),
                (f"shared.work_cli[{index}].stdout", stream.get("stdout") or ""),
                (f"shared.work_cli[{index}].stderr", stream.get("stderr") or ""),
            ]
        )
    calls = mixed.bob_calls if bob_calls is None else bob_calls

    def validate_request_response(kind: str, response: Mapping[str, object]) -> bool:
        version = response.get("schema_version")
        if type(version) is not int:
            return False
        if kind == "bulk":
            RequestsReport.from_json(response, version)
        else:
            AgentRequest.from_json(
                response.get("request"), "request", schema_version=version
            )
        return True

    bob_blobs, bob_allowed, bob_coverage = collect_bob_request_blobs(
        calls,
        expected_requests=expected_bob_requests or {},
        validate_response=validate_request_response,
    )
    blobs.extend(bob_blobs)
    allowed.update(bob_allowed)
    for i, call in enumerate(calls):
        payload = call.get("payload")
        if not isinstance(payload, dict):
            continue
        prefix = f"shared.bob_cli[{i}].response"
        if isinstance(payload.get("change_request"), dict):
            allowed[f"{prefix}.change_request.feedback"] = (FEEDBACK_MARKER,)
        agent_note = payload.get("agent_note")
        if isinstance(agent_note, dict) and isinstance(
            agent_note.get("change_request"), dict
        ):
            allowed[f"{prefix}.agent_note.change_request.feedback"] = (FEEDBACK_MARKER,)
        agents = payload.get("agents")
        if isinstance(agents, list):
            for agent_index, agent in enumerate(agents):
                if isinstance(agent, dict) and isinstance(
                    agent.get("change_request"), dict
                ):
                    allowed[
                        f"{prefix}.agents[{agent_index}].change_request.feedback"
                    ] = (FEEDBACK_MARKER,)

    blobs.append(("shared.submissions", mixed.submit_attempts))
    blobs.append(("shared.launch_captures", mixed._launch_captures))
    if mixed.log_lines:
        blobs.append(("shared.proc_log_capture", mixed.log_lines))
    if log_records:
        blobs.append(("shared.python_logging", log_records))
    if extra is not None:
        blobs.append(("shared.driver_report", extra))

    database_paths = (
        ("shared.dispatch.sqlite", ledger_path(mixed.env)),
        ("shared.approved_launch.sqlite", approved_launch_journal_path()),
    )
    for label, path in database_paths:
        if path.is_file():
            blobs.append((f"{label}.raw", path.read_bytes()))
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.is_file():
                blobs.append((f"{label}{suffix}.raw", sidecar.read_bytes()))
        if path.is_file():
            blobs.append((label, dump_sqlite(path)))

    for label, path in (
        ("shared.macro_journal", journal_path(mixed.env)),
        ("shared.notifications", notifications_file_path()),
    ):
        if path.is_file():
            blobs.append((label, path.read_bytes()))
    gate_root = interaction_requests_dir()
    if gate_root.is_dir():
        for index, path in enumerate(
            sorted(p for p in gate_root.rglob("*") if p.is_file())
        ):
            blobs.append(
                (f"shared.gate_path[{index}]", str(path.relative_to(gate_root)))
            )
            blobs.append((f"shared.gate_record[{index}]", path.read_bytes()))

    # Scan the resolved proc and hook logs, including their file names.
    log_roots = (
        ("shared.proc_log", proc_logs_dir()),
        ("shared.commit_hook_log", hook_log_root()),
        ("shared.file_hook_log", file_hooks_root() / "logs"),
    )
    for label, root in log_roots:
        blobs.append((f"{label}_path[root]", str(root.resolve())))
        if root.is_dir():
            for index, path in enumerate(
                sorted(p for p in root.rglob("*") if p.is_file())
            ):
                blobs.append((f"{label}_path[{index}]", str(path.relative_to(root))))
                blobs.append((f"{label}[{index}]", path.read_bytes()))
    return blobs, allowed, bob_coverage


def _surface_coverage(
    public_counts: dict[str, int], shared: list[tuple[str, object]]
) -> dict[str, int]:
    """Summarize scanned surface families without returning values or paths."""
    from collections import Counter

    coverage: Counter[str] = Counter(dict(public_counts.items()))
    for name, _value in shared:
        if name in {"shared.dispatch.sqlite", "shared.approved_launch.sqlite"}:
            coverage[name] += 1
        elif name.startswith("shared.dispatch.sqlite."):
            suffix = name.removeprefix("shared.dispatch.sqlite.")
            family = (
                "shared.dispatch.sqlite.raw"
                if suffix == "raw"
                else f"shared.dispatch.sqlite.{suffix}"
            )
            coverage[family] += 1
        elif name.startswith("shared.approved_launch.sqlite."):
            suffix = name.removeprefix("shared.approved_launch.sqlite.")
            family = (
                "shared.approved_launch.sqlite.raw"
                if suffix == "raw"
                else f"shared.approved_launch.sqlite.{suffix}"
            )
            coverage[family] += 1
        elif name.startswith("shared.gate_record["):
            coverage["shared.gate_record"] += 1
        elif name == "shared.notifications":
            coverage[name] += 1
        elif name.startswith("shared.sase_cli["):
            coverage["shared.sase_cli"] += 1
        elif name.startswith("shared.work_cli["):
            coverage["shared.work_cli"] += 1
        elif name.startswith("shared.bob_cli["):
            coverage["shared.bob_cli"] += 1
        elif name in {
            "shared.submissions",
            "shared.launch_captures",
            "shared.python_logging",
            "shared.driver_report",
        }:
            coverage[name] += 1
        elif name.startswith("shared.proc_log_path["):
            coverage["shared.proc_log.paths"] += 1
        elif name.startswith("shared.proc_log["):
            coverage["shared.proc_log"] += 1
        elif name.startswith("shared.commit_hook_log_path["):
            coverage["shared.commit_hook_log.paths"] += 1
        elif name.startswith("shared.commit_hook_log["):
            coverage["shared.commit_hook_log"] += 1
        elif name.startswith("shared.file_hook_log_path["):
            coverage["shared.file_hook_log.paths"] += 1
        elif name.startswith("shared.file_hook_log["):
            coverage["shared.file_hook_log"] += 1
    return dict(sorted(coverage.items()))


def _scan_stage(
    mixed: Any,
    public_roots: dict[str, Path],
    *,
    log_records: list[str],
    stage: str,
    allowed_fields: dict[str, tuple[str, ...]] | None = None,
    expected_bob_requests: Mapping[tuple[str, str], Any] | None = None,
    extra: object | None = None,
) -> dict[str, Any]:
    from e2e.privacy import scan_strict_blobs

    public, public_counts = _public_blobs(public_roots)
    shared, shared_allowances, bob_request_coverage = _shared_blobs(
        mixed,
        log_records=log_records,
        extra=extra,
        expected_bob_requests=expected_bob_requests,
    )
    allowances = {**shared_allowances, **(allowed_fields or {})}
    hits = scan_strict_blobs((*public, *shared), allowed_fields=allowances)
    if hits:
        surfaces = sorted({f"{hit.surface}:{hit.marker}" for hit in hits})
        raise AssertionError(
            f"{stage}: privacy scan found {len(hits)} hit(s) on {surfaces!r}"
        )
    return {
        "stage": stage,
        "public_store_count": len(public_counts),
        "public_file_and_commit_count": sum(public_counts.values()),
        "shared_surface_count": len(shared),
        "private_marker_hits": 0,
        "surface_coverage": _surface_coverage(public_counts, shared),
        "bob_request_coverage": bob_request_coverage,
    }


def _capture_private_task_launch(mixed: Any, bead_id: str) -> dict[str, Any]:
    """Run the real task work handler while replacing only the final spawn."""
    import io
    from contextlib import redirect_stderr, redirect_stdout
    from types import SimpleNamespace

    from sase.bead import cli_work_task
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    assert mixed.body_beads_dir is not None and mixed.body_op is not None
    captures: dict[str, Any] = {}
    original = cli_work_task.launch_bead_work_agents

    def intercept(query: str, **kwargs: Any) -> list[Any]:
        captures["query"] = query
        captures["segment_extra_env"] = kwargs.get("segment_extra_env")
        captures["expected_names"] = sorted(kwargs.get("expected_names", ()))
        captures["launch_context"] = kwargs.get("launch_context")
        names = captures["expected_names"]
        return [
            SimpleNamespace(
                agent_name=name,
                pid=7300 + index,
                workspace_num=7,
            )
            for index, name in enumerate(names)
        ]

    out, err = io.StringIO(), io.StringIO()
    cli_work_task.launch_bead_work_agents = intercept
    try:
        with (
            open_bead_project_for_beads_dir(mixed.body_beads_dir) as project,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            result = cli_work_task.launch_task_bead_work(
                project,
                bead_id,
                dry_run=False,
                yes=True,
                no_push=False,
                yes_to_all=True,
                bead_context=mixed.body_op,
            )
    finally:
        cli_work_task.launch_bead_work_agents = original

    if result.launch_state != "launched":
        raise AssertionError("private task work handler did not launch")
    if not captures.get("expected_names"):
        raise AssertionError("private task launch captured no worker names")
    mixed._cli_streams.append(
        {
            "argv": ["sase", "bead", "work", bead_id],
            "returncode": 0,
            "stdout": out.getvalue(),
            "stderr": err.getvalue(),
        }
    )
    mixed._launch_captures.append(
        {
            "bead_id": bead_id,
            "project": mixed.body_key,
            "worker_query": captures.get("query", ""),
            "segment_extra_env": captures.get("segment_extra_env"),
            "expected_names": captures.get("expected_names"),
            "ack_names": captures.get("expected_names"),
        }
    )
    return {
        "bead_id": bead_id,
        "launch_state": result.launch_state,
        "worker_names": captures["expected_names"],
        "project": mixed.body_key,
        "stdout": out.getvalue(),
        "stderr": err.getvalue(),
    }


def _write_private_life_area_fixtures(
    mixed: Any, sidecars: dict[str, dict[str, Path]]
) -> dict[str, Path]:
    from e2e.privacy import (
        PRIVATE_IMAGE_MARKERS,
        PRIVATE_NOTE_MARKERS,
        PRIVATE_PLAN_MARKER,
        PRIVATE_REPORT_MARKER,
        PRIVATE_REQUIREMENT_MARKERS,
        PRIVATE_TITLE_MARKERS,
        PUBLIC_CONTROL_MARKER,
    )
    from e2e.real_sase_sandbox import BODY_KEY, BODY_SLUG, SASE_KEY

    image_root = mixed.vault / "img"
    image_root.mkdir(parents=True, exist_ok=True)
    image_paths: dict[str, Path] = {}
    bodies = []
    for mode in ("direct", "plan", "research"):
        title = PRIVATE_TITLE_MARKERS[mode]
        requirement = PRIVATE_REQUIREMENT_MARKERS[mode]
        note_marker = PRIVATE_NOTE_MARKERS[mode]
        image = PRIVATE_IMAGE_MARKERS[mode]
        image_path = image_root / image
        image_path.write_bytes(_png_bytes((64, 120, 180)))
        image_paths[mode] = image_path
        bodies.append(f"- [ ] #task private {mode} {title} #agent\n")
        if mode == "plan":
            bodies.extend(("  ```sase\n", "  #plan\n", "  ```\n"))
        elif mode == "research":
            bodies.extend(("  ```sase\n", "  #research_swarm\n", "  ```\n"))
        bodies.extend(
            (
                f"  - [ ] preserve this open requirement {requirement}\n",
                f"  - context: preserve private note {note_marker}\n",
                f"  - ![[img/{image}]]\n",
            )
        )
    body_note = _write_area_note(
        mixed,
        relative="areas/body-lab.md",
        project_name="Body Lab",
        body="# Body Lab\n\n## Private tasks\n\n" + "".join(bodies),
    )
    public_note = _write_area_note(
        mixed,
        relative="areas/sase-lab.md",
        project_name="Sase Lab",
        body=(
            "# Sase Lab\n\n## Public control\n\n"
            f"- [ ] #task public control {PUBLIC_CONTROL_MARKER} #agent\n"
            "  - context: public image reader control\n"
            "  - ![[img/public-control.png]]\n"
        ),
    )
    image_paths["public"] = image_root / "public-control.png"
    image_paths["public"].write_bytes(_png_bytes((200, 80, 32)))

    plan = sidecars[BODY_KEY]["plans"] / "202612" / "private-life-plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"# Private life plan\n\n{PRIVATE_PLAN_MARKER}\n",
        encoding="utf-8",
    )
    report = (
        sidecars[BODY_KEY]["research"] / "202612" / "private-life" / "private-life.md"
    )
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        f"# Canonical private report\n\n{PRIVATE_REPORT_MARKER}\n",
        encoding="utf-8",
    )

    # A public agents store has explicit event, prompt, and archive paths so
    # the scanner covers each persisted output family, including empty cases.
    public_agents = sidecars[SASE_KEY]["agents"]
    for dirname in ("events", "prompts", "archives"):
        target = public_agents / dirname / "README.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"Synthetic {dirname} surface.\n", encoding="utf-8")
    private_agents = sidecars[BODY_KEY]["agents"]
    for dirname in ("events", "prompts", "archives"):
        target = private_agents / dirname / "README.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f"Private {dirname} fixture surface for {BODY_SLUG}.\n", encoding="utf-8"
        )

    for root, message in (
        (sidecars[BODY_KEY]["plans"], "test(privacy): seed private plan"),
        (sidecars[BODY_KEY]["research"], "test(privacy): seed private report"),
        (sidecars[BODY_KEY]["agents"], "test(privacy): seed private agent stores"),
    ):
        mixed._run(["git", "add", "-A"], cwd=root)
        mixed._run(["git", "commit", "-q", "-m", message], cwd=root)
        mixed._run(["git", "push", "-q", "origin", "main"], cwd=root)
    return {
        "body_note": body_note,
        "public_note": public_note,
        "plan": plan,
        "report": report,
        **{f"image_{mode}": path for mode, path in image_paths.items()},
    }


def _public_store_fingerprints(roots: dict[str, Path]) -> dict[str, str]:
    import hashlib

    blobs, _counts = _public_blobs(roots)
    return {
        surface: hashlib.sha256(
            value if isinstance(value, bytes) else str(value).encode("utf-8")
        ).hexdigest()
        for surface, value in blobs
    }


def _prove_private_source_refusal(
    mixed: Any,
    roots: dict[str, Path],
    *,
    expected_bob_requests: dict[tuple[str, str], Any],
    existing_request_id: str,
) -> dict[str, Any]:
    from bob_sase.intake import refusal_row, row_text
    from bob_sase.sase_client import SaseClient
    from e2e.privacy import PRIVATE_SOURCE_MARKER, BobRequestExpectation
    from e2e.real_sase_authority import journal_status
    from e2e.real_sase_sandbox import SASE_KEY

    config_path = mixed.home / ".config" / "sase" / "sase.yml"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["bob_sase"]["private_sources"] = ["private-sources"]
    config_path.write_text(json.dumps(config) + "\n", encoding="utf-8")
    from sase.config.core import clear_config_cache

    clear_config_cache()
    _write_area_note(
        mixed,
        relative="private-sources.md",
        project_name="Sase Lab",
        body="# Farther public route\n",
    )
    child = _write_area_note(
        mixed,
        relative="private-sources/child.md",
        project_name=None,
        parent="private-sources",
        body=(
            "# Private source subtree\n\n"
            f"- [ ] #task refused {PRIVATE_SOURCE_MARKER} #agent\n"
        ),
    )
    line = next(
        number
        for number, text in enumerate(
            child.read_text(encoding="utf-8").splitlines(), start=1
        )
        if PRIVATE_SOURCE_MARKER in text
    )
    locator = (
        mixed.bob()
        .request_for_note_line(str(child.relative_to(mixed.vault)), line)
        .locator
    )
    if not locator:
        raise AssertionError("private source task has no locator")
    request = mixed.bob().request_for_task(locator)
    child_residence = child.relative_to(mixed.vault).as_posix()
    if (
        request.residence != child_residence
        or request.mode != "agent"
        or not request.intent_digest
        or PRIVATE_SOURCE_MARKER not in request.snapshot.title
    ):
        raise AssertionError("private source request identity or title was incomplete")
    source_identity = (request.residence, request.intent_digest)
    if source_identity in expected_bob_requests:
        raise AssertionError("private source request identity was not unique")
    expected_bob_requests[source_identity] = BobRequestExpectation(
        label="private_source",
        mode="agent",
        title=PRIVATE_SOURCE_MARKER,
    )
    projects = list(
        SaseClient(sase_bin=mixed.env["SASE_BIN"], env=mixed.env).projects()
    )
    from bob_sase.config import load_config
    from bob_sase.scan import Refusal, qualify_exposure, route_request

    route = route_request(request, projects, load_config().routes)
    if isinstance(route, Refusal) or route.project.key != SASE_KEY:
        raise AssertionError("private source did not route through its public ancestor")
    store = mixed.visibility_for(SASE_KEY, "beads", fresh=False)
    refusals = qualify_exposure(request, route, store, load_config())
    if [refusal.code for refusal in refusals] != ["private_source"]:
        raise AssertionError("private source exposure did not refuse exactly")

    def authority_identities(
        snapshot: dict[str, Any], family: str
    ) -> set[tuple[str, str]]:
        rows = snapshot.get(family)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise AssertionError("approved-launch identity snapshot was unreadable")
        identities: set[tuple[str, str]] = set()
        for row in rows:
            project = row.get("project")
            request_id = row.get("request_id")
            if not isinstance(project, str) or not isinstance(request_id, str):
                raise AssertionError("approved-launch identity fields were incomplete")
            identities.add((project, request_id))
        return identities

    before_authority = journal_status()
    grant_ids_before = authority_identities(before_authority, "grants")
    reservation_ids_before = authority_identities(before_authority, "reservations")
    if not any(request_id == existing_request_id for _, request_id in grant_ids_before):
        raise AssertionError("generation-two grant was absent before private refusal")
    if not any(
        request_id == existing_request_id for _, request_id in reservation_ids_before
    ):
        raise AssertionError(
            "generation-two reservation was absent before private refusal"
        )
    before = _public_store_fingerprints(roots)
    submitted_before = len(mixed.submit_attempts)
    first = mixed.tick()
    after_first_authority = journal_status()
    grant_ids_after_first = authority_identities(after_first_authority, "grants")
    reservation_ids_after_first = authority_identities(
        after_first_authority, "reservations"
    )
    if (
        grant_ids_after_first != grant_ids_before
        or reservation_ids_after_first != reservation_ids_before
    ):
        raise AssertionError("first private refusal tick changed grant identities")
    mixed.advance(61)
    before_settled_authority = journal_status()
    if (
        authority_identities(before_settled_authority, "grants")
        != grant_ids_after_first
        or authority_identities(before_settled_authority, "reservations")
        != reservation_ids_after_first
    ):
        raise AssertionError("authority identities changed before refusal settled")
    settled = mixed.tick()
    after_settled_authority = journal_status()
    grant_ids_after_settled = authority_identities(after_settled_authority, "grants")
    reservation_ids_after_settled = authority_identities(
        after_settled_authority, "reservations"
    )
    if (
        grant_ids_after_settled != grant_ids_after_first
        or reservation_ids_after_settled != reservation_ids_after_first
    ):
        raise AssertionError("settled private refusal tick changed grant identities")
    after = _public_store_fingerprints(roots)
    if before != after:
        raise AssertionError("private source refusal changed a public store")
    if len(mixed.submit_attempts) != submitted_before:
        raise AssertionError("private source refusal reached the submit boundary")
    if first.errors or settled.errors:
        raise AssertionError("private source refusal tick failed")
    if first.counts.get("rows_written", 0) + settled.counts.get("rows_written", 0) < 1:
        raise AssertionError("private source refusal was not recorded")
    expected_reason = row_text(*refusal_row(refusals[0], request))
    ledger = mixed.peek()
    try:
        matching_observations = [
            observation
            for observation in ledger.observations()
            if (observation.residence, observation.intent_digest) == source_identity
        ]
        matching_requests = [
            stored
            for stored in ledger.requests()
            if (stored.residence, stored.intent_digest) == source_identity
        ]
        matching_live = ledger.live_requests_matching(*source_identity)
    finally:
        ledger.close()
    if len(matching_observations) != 1:
        raise AssertionError("private source refusal observation was not unique")
    observation = matching_observations[0]
    if observation.state.value != "refused" or observation.reason != expected_reason:
        raise AssertionError("private source observation did not persist its refusal")
    if observation.request_id is not None:
        raise AssertionError("private source refusal observation has a request id")
    if matching_requests or matching_live:
        raise AssertionError("private source identity created a request or fallback")
    if any(mixed.beads.issues(SASE_KEY)):
        # A public control bead already exists; ensure the refused marker was
        # not copied by reading every current public issue below.
        for issue in mixed.beads.issues(SASE_KEY):
            record = mixed.beads.bead(SASE_KEY, str(issue.get("id") or ""))
            if record is not None and PRIVATE_SOURCE_MARKER in (
                "\n".join([record.title, record.description, *record.fields.values()])
            ):
                raise AssertionError(
                    "private source marker reached the public bead store"
                )
    return {
        "route": route.project.name,
        "refusal": refusals[0].code,
        "refusal_count": settled.counts.get("refused", 0),
        "observation_refused": True,
        "observation_request_absent": True,
        "matching_request_count": len(matching_requests),
        "public_stores_unchanged": True,
        "no_submit": True,
        "no_new_grants": True,
        "no_new_reservations": True,
        "grant_identity_count": len(grant_ids_after_settled),
        "reservation_identity_count": len(reservation_ids_after_settled),
    }


def run_privacy_proofs(mixed: Any) -> dict[str, Any]:
    """Drive private direct/plan/research tasks through mixed-store output scans."""
    from e2e.privacy import (
        PRIVATE_IMAGE_MARKERS,
        PRIVATE_NOTE_MARKERS,
        PRIVATE_PLAN_MARKER,
        PRIVATE_REPORT_MARKER,
        PRIVATE_REQUIREMENT_MARKERS,
        PRIVATE_SOURCE_MARKER,
        PRIVATE_TITLE_MARKERS,
        PUBLIC_CONTROL_MARKER,
        SNAPSHOT_MARKER,
        BobRequestExpectation,
        LogCapture,
        blob,
        bob_request_kind,
        scan_strict_blobs,
    )
    from e2e.real_sase_research import (
        materialize_clan_member,
        setup_research_sidecars,
    )
    from e2e.real_sase_sandbox import BODY_KEY, SASE_KEY

    sidecars = setup_research_sidecars(mixed, include_agents=True)
    _prepare_attachment_sidecars(mixed, sidecars)
    # Exercise the real SASE host uploader and its configured public/private
    # attachment remotes, not the in-memory uploader used by fake tests.
    mixed.image_uploader = None
    public_roots = _public_repositories(mixed, sidecars)
    fixtures = _write_private_life_area_fixtures(mixed, sidecars)
    markers = {
        *PRIVATE_TITLE_MARKERS.values(),
        *PRIVATE_REQUIREMENT_MARKERS.values(),
        *PRIVATE_NOTE_MARKERS.values(),
        *PRIVATE_IMAGE_MARKERS.values(),
        PRIVATE_PLAN_MARKER,
        PRIVATE_REPORT_MARKER,
        PRIVATE_SOURCE_MARKER,
    }
    body_text = fixtures["body_note"].read_text(encoding="utf-8")
    body_markers = markers - {
        PRIVATE_PLAN_MARKER,
        PRIVATE_REPORT_MARKER,
        PRIVATE_SOURCE_MARKER,
    }
    if body_markers != {marker for marker in body_markers if marker in body_text}:
        raise AssertionError("private task source fields are incomplete")
    if PRIVATE_PLAN_MARKER not in fixtures["plan"].read_text(encoding="utf-8"):
        raise AssertionError("private plan marker is missing")
    if PRIVATE_REPORT_MARKER not in fixtures["report"].read_text(encoding="utf-8"):
        raise AssertionError("canonical private report marker is missing")

    import logging

    logs = LogCapture()
    logs.attach()
    logging.getLogger("e2e.privacy").warning("privacy coverage checkpoint")
    scans: list[dict[str, Any]] = []
    worker_allowances: dict[str, tuple[str, ...]] = {}
    expected_bob_requests: dict[tuple[str, str], BobRequestExpectation] = {}
    approved_launch_active = False

    def scan_stage(stage: str, *, extra: object | None = None) -> dict[str, Any]:
        nonlocal approved_launch_active
        public_attachments = sidecars[SASE_KEY].get("attachments")
        if public_attachments is not None:
            mixed._run(
                ["git", "pull", "--ff-only", "-q", "origin", "main"],
                cwd=public_attachments,
            )
        result = _scan_stage(
            mixed,
            public_roots,
            log_records=logs.records,
            stage=stage,
            allowed_fields=worker_allowances,
            expected_bob_requests=expected_bob_requests,
            extra=extra,
        )
        if approved_launch_active:
            coverage = result["surface_coverage"]
            for family in (
                "shared.approved_launch.sqlite",
                "shared.approved_launch.sqlite.raw",
            ):
                if coverage.get(family, 0) <= 0:
                    raise AssertionError(
                        f"{stage}: approved-launch surface {family} was not scanned"
                    )
        scans.append(result)
        return result

    try:
        scan_stage("private inputs seeded")
        observed = mixed.tick()
        mixed.advance(61)
        dispatched = mixed.tick()
        if observed.errors or dispatched.errors:
            raise AssertionError("mixed private dispatch tick failed")
        requests = list(mixed.requests())
        assert mixed.body_beads_dir is not None
        from sase.bead.sync import refresh_bead_store

        refresh_bead_store(mixed.body_beads_dir)
        private_requests = [
            request for request in requests if request.destination.key == BODY_KEY
        ]
        public_requests = [
            request for request in requests if request.destination.key == SASE_KEY
        ]
        if {request.mode for request in private_requests} != {
            "direct",
            "plan",
            "research",
        }:
            details = [(request.mode, request.destination.key) for request in requests]
            raise AssertionError(
                "private body did not dispatch all three modes: "
                f"requests={details!r}, observed={observed.to_json()!r}, "
                f"dispatched={dispatched.to_json()!r}"
            )
        if len(public_requests) != 1 or public_requests[0].mode != "direct":
            raise AssertionError("public control task did not dispatch")
        body_residence = fixtures["body_note"].relative_to(mixed.vault).as_posix()
        bob_modes = {"direct": "agent", "plan": "agent", "research": "agent"}
        for request in private_requests:
            mode = str(request.mode)
            identity = (str(request.residence), str(request.intent_digest))
            if identity[0] != body_residence or not identity[1]:
                raise AssertionError("private request identity missed its source")
            if identity in expected_bob_requests:
                raise AssertionError("private request identities were not unique")
            expected_bob_requests[identity] = BobRequestExpectation(
                label=mode,
                mode=bob_modes[mode],
                title=PRIVATE_TITLE_MARKERS[mode],
                requirement=PRIVATE_REQUIREMENT_MARKERS[mode],
                note=PRIVATE_NOTE_MARKERS[mode],
                image=PRIVATE_IMAGE_MARKERS[mode],
            )
        scan_stage("tasks drafted")

        bead_ids: dict[str, str] = {}
        attachment_read_proofs: dict[str, bool] = {}
        launch_reports: dict[str, dict[str, Any]] = {}
        generation_one_direct: tuple[object, ...] | None = None
        for request in sorted(private_requests, key=lambda item: item.mode):
            if not request.gate_request_id:
                raise AssertionError(f"private {request.mode} task has no Launch gate")
            bead_id = str(request.bead_id or "")
            if not bead_id:
                raise AssertionError(f"private {request.mode} task has no bead")
            bead_ids[request.mode] = bead_id
            record = mixed.beads.bead(BODY_KEY, bead_id)
            if record is None:
                raise AssertionError(f"private {request.mode} bead is not durable")
            if PRIVATE_TITLE_MARKERS[request.mode] not in record.title:
                raise AssertionError(f"private {request.mode} title missed its bead")
            task = record.fields.get("bob_task", "")
            if PRIVATE_REQUIREMENT_MARKERS[request.mode] not in task:
                raise AssertionError(
                    f"private {request.mode} open requirement missed its bead"
                )
            if PRIVATE_NOTE_MARKERS[request.mode] not in task:
                raise AssertionError(f"private {request.mode} note missed its bead")
            if any(marker in record.description for marker in all_markers()):
                raise AssertionError(
                    f"private {request.mode} task text entered the bead description"
                )
            if any(
                marker in record.title or marker in task
                for marker in PRIVATE_IMAGE_MARKERS.values()
            ):
                raise AssertionError(
                    f"private {request.mode} image path entered its snapshot"
                )
            if (
                len(record.attachments) != 1
                or record.attachments[0].visibility != "private"
                or "@attachment:image-1.png" not in record.initial_note
            ):
                raise AssertionError(
                    f"private {request.mode} attachment manifest is incomplete"
                )
            if request.mode == "direct":
                generation_one_direct = (
                    record.title,
                    record.description,
                    dict(record.fields),
                    record.initial_note,
                    record.attachments,
                )
            source_image = fixtures[f"image_{request.mode}"].read_bytes()
            digest = hashlib.sha256(source_image).hexdigest()
            private_remote_image = _read_remote_attachment(
                sidecars[BODY_KEY]["attachments-private"], digest
            )
            public_remote_copy = _read_remote_attachment(
                sidecars[SASE_KEY]["attachments-hidden"], digest
            )
            if private_remote_image != source_image or public_remote_copy is not None:
                raise AssertionError(
                    f"private {request.mode} image reader access crossed stores"
                )
            attachment_read_proofs[f"private_{request.mode}"] = True

            cli_read = mixed.cli(
                "bead",
                "read",
                bead_id,
                "-P",
                BODY_KEY,
                "-r",
                "Verify the private Bob worker snapshot",
                "--format",
                "json",
                cwd=mixed.body_root,
                check=True,
            )
            read_payload = json.loads(cli_read.stdout)
            read_issue = read_payload.get("issue", read_payload)
            if not isinstance(read_issue, dict):
                raise AssertionError("private worker read omitted issue fields")
            if PRIVATE_TITLE_MARKERS[request.mode] not in str(
                read_issue.get("title", "")
            ):
                raise AssertionError(
                    f"private {request.mode} worker read omitted title"
                )
            read_task = dict(read_issue.get("task_type_fields") or {}).get("bob_task")
            if read_task != task:
                raise AssertionError(
                    f"private {request.mode} worker read changed the task field"
                )
            read_issue_text = json.dumps(read_issue)
            if PRIVATE_NOTE_MARKERS[request.mode] not in read_issue_text:
                raise AssertionError(f"private {request.mode} worker read omitted note")
            if any(
                marker in read_issue_text for marker in PRIVATE_IMAGE_MARKERS.values()
            ):
                raise AssertionError(
                    f"private {request.mode} worker read included a source image path"
                )
            cli_index = len(mixed._cli_calls) - 1
            worker_allowances[f"shared.sase_cli[{cli_index}].stdout.issue.title"] = (
                PRIVATE_TITLE_MARKERS[request.mode],
            )
            leaves = worker_task_leaves(
                read_issue,
                "bob_task",
                0,
                {
                    None: (PRIVATE_TITLE_MARKERS[request.mode],),
                    "Requirements": (
                        PRIVATE_REQUIREMENT_MARKERS[request.mode],
                        SNAPSHOT_MARKER,
                    ),
                    "Notes": (PRIVATE_NOTE_MARKERS[request.mode],),
                },
            )
            for leaf, allowed in leaves.items():
                worker_allowances[f"shared.sase_cli[{cli_index}].stdout.{leaf}"] = (
                    allowed
                )

            outcome = mixed.answer_launch(str(request.gate_request_id))
            if getattr(outcome, "status", "") != "ok":
                raise AssertionError(f"private {request.mode} Launch answer failed")
            launch_reports[request.mode] = _capture_private_task_launch(mixed, bead_id)
            launch_capture_index = len(mixed._launch_captures) - 1
            worker_query = str(
                mixed._launch_captures[launch_capture_index].get("worker_query", "")
            )
            prompt_markers = (
                PRIVATE_TITLE_MARKERS[request.mode],
                PRIVATE_REQUIREMENT_MARKERS[request.mode],
            )
            if request.mode == "research" and any(
                marker not in worker_query
                for marker in (
                    *prompt_markers,
                    PRIVATE_NOTE_MARKERS[request.mode],
                )
            ):
                raise AssertionError(
                    f"private {request.mode} prompt omitted intended worker content"
                )
            if request.mode != "research" and any(
                marker in worker_query for marker in prompt_markers
            ):
                raise AssertionError(
                    f"private {request.mode} prompt included task content"
                )
            if any(marker in worker_query for marker in PRIVATE_IMAGE_MARKERS.values()):
                raise AssertionError(
                    f"private {request.mode} prompt included a source image path"
                )
            if request.mode == "research":
                worker_allowances[
                    f"shared.launch_captures[{launch_capture_index}].worker_query"
                ] = (*prompt_markers, PRIVATE_NOTE_MARKERS[request.mode])
            if PRIVATE_TITLE_MARKERS[request.mode] in (
                launch_reports[request.mode]["stdout"]
                + launch_reports[request.mode]["stderr"]
            ):
                raise AssertionError(
                    "private title appeared in captured task launch output"
                )
            if (
                PRIVATE_PLAN_MARKER in worker_query
                or PRIVATE_REPORT_MARKER in worker_query
            ):
                raise AssertionError("private sidecar content entered a worker prompt")
            scan_stage(f"private {request.mode} launch")

        # Public control traffic is a real SASE dispatch and stays visible only
        # in the Sase Lab project's public stores.
        public = public_requests[0]
        if not public.gate_request_id:
            raise AssertionError(
                "public control task has no Launch gate: "
                f"state={public.state!r}, reason={public.reason!r}, "
                f"bead_present={public.bead_id is not None}, "
                f"tick={dispatched.to_json()!r}"
            )
        public_answer = mixed.answer_launch(str(public.gate_request_id))
        if getattr(public_answer, "status", "") != "ok":
            raise AssertionError("public control Launch answer failed")
        public_bead = mixed.beads.bead(SASE_KEY, str(public.bead_id or ""))
        if public_bead is None or PUBLIC_CONTROL_MARKER not in public_bead.title:
            raise AssertionError("public control task did not reach its public bead")
        if (
            len(public_bead.attachments) != 1
            or public_bead.attachments[0].visibility != "public"
            or "@attachment:image-1.png" not in public_bead.initial_note
        ):
            raise AssertionError("public control attachment manifest is incomplete")
        public_image = fixtures["image_public"].read_bytes()
        public_digest = hashlib.sha256(public_image).hexdigest()
        public_remote_image = _read_remote_attachment(
            sidecars[SASE_KEY]["attachments-hidden"], public_digest
        )
        private_public_copy = _read_remote_attachment(
            sidecars[BODY_KEY]["attachments-private"], public_digest
        )
        if public_remote_image != public_image or private_public_copy is not None:
            raise AssertionError("public image reader access crossed stores")
        attachment_read_proofs["public"] = True
        scan_stage("public control launched")

        # Finish all private modes with real returns and harvest. Direct mode
        # is also the reviewed generation used by the redo proof below.
        from e2e.real_sase_close_helpers import (
            finish_worker_bead,
            read_return_record,
        )
        from e2e.real_sase_completion import materialize_enforced_completion

        direct_id = bead_ids["direct"]
        finish = finish_worker_bead(
            mixed,
            direct_id,
            summary="Finished private direct task",
            verify="Read the local fixture result",
            evidence="c0ffee1",
        )
        stored_return = read_return_record(mixed, direct_id)
        completion = materialize_enforced_completion(
            mixed,
            direct_id,
            timestamp="20261218174001",
            finalizer_status="success",
        )
        harvest_ticks = [_tick(mixed, "private direct harvest") for _ in range(2)]
        if any(tick.get("errors") for tick in harvest_ticks):
            raise AssertionError("private direct harvest failed")
        if mixed.bob().show_agent(direct_id).state != "review":
            raise AssertionError("private direct return was not harvested to Review")
        scan_stage("private direct return harvested")

        plan_id = bead_ids["plan"]
        private_plan_ref = "plan:202612/private-life-plan.md"
        plan_finish = finish_worker_bead(
            mixed,
            plan_id,
            summary="Finished private plan task",
            verify=f"Reviewed the private plan at {private_plan_ref}.",
            evidence=private_plan_ref,
        )
        plan_completion = materialize_enforced_completion(
            mixed,
            plan_id,
            timestamp="20261218174101",
            finalizer_status="success",
        )
        plan_harvest_ticks = [_tick(mixed, "private plan harvest") for _ in range(2)]
        if any(tick.get("errors") for tick in plan_harvest_ticks):
            raise AssertionError("private plan return harvest failed")
        plan_return = read_return_record(mixed, plan_id)
        if (
            mixed.bob().show_agent(plan_id).state != "review"
            or private_plan_ref not in plan_return["evidence"]
        ):
            raise AssertionError(
                "private plan return was not harvested with its reference"
            )
        scan_stage("private plan return harvested")

        research_id = bead_ids["research"]
        research_request = next(
            request for request in private_requests if request.mode == "research"
        )
        research_lead = str(research_request.lead_agent or "")
        research_names = launch_reports["research"]["worker_names"]
        final_names = [name for name in research_names if name.endswith(".final")]
        if len(final_names) != 1 or research_lead != final_names[0]:
            raise AssertionError(
                f"private research lead mismatch: request={research_lead!r}, "
                f"workers={research_names!r}"
            )
        clan_name = research_lead.removesuffix(".final")
        from sase.ace.patch.project_spec_path import preferred_project_spec_path
        from sase.core.paths import sase_projects_dir

        project_dir = sase_projects_dir() / BODY_KEY
        project_file = Path(
            preferred_project_spec_path(str(project_dir), BODY_KEY)
        ).resolve()
        workspace_dir = Path(
            mixed.body_op.primary_workspace or mixed.body_root
        ).resolve()
        settled_members: dict[str, dict[str, Any]] = {}
        for index, agent_name in enumerate(research_names):
            if not agent_name.startswith(f"{clan_name}."):
                raise AssertionError(
                    f"private research worker is outside clan {clan_name!r}"
                )
            member = agent_name.removeprefix(f"{clan_name}.")
            settled_members[member] = materialize_clan_member(
                mixed,
                project_key=BODY_KEY,
                project_file=project_file,
                workspace_dir=workspace_dir,
                clan_name=clan_name,
                member=member,
                timestamp=f"202612181742{index:02d}",
                state="settled",
                model="claude/opus@xhigh",
            )
        final_artifacts = Path(settled_members["final"]["artifacts_dir"])
        from sase.agent.host_completion import lookup_research_report

        private_research_root = sidecars[BODY_KEY]["research"]
        private_report_relpath = Path(
            "202612/private-life-canonical/private-life-canonical.md"
        )
        private_report_path = private_research_root / private_report_relpath
        private_report_path.parent.mkdir(parents=True, exist_ok=True)
        private_report_path.write_text(
            f"# Canonical private report\n\n{PRIVATE_REPORT_MARKER}\n",
            encoding="utf-8",
        )
        mixed._run(
            ["git", "add", str(private_report_relpath)], cwd=private_research_root
        )
        mixed._run(
            ["git", "commit", "-q", "-m", "Publish private canonical research report"],
            cwd=private_research_root,
        )
        mixed._run(["git", "push", "-q", "origin", "main"], cwd=private_research_root)
        label = f"research:{private_report_relpath.as_posix()}"
        context = {
            "SASE_AGENT": "1",
            "SASE_ARTIFACTS_DIR": str(final_artifacts),
            "SASE_AGENT_PROJECT_FILE": str(project_file),
            "SASE_PROJECT_DIR": str(workspace_dir),
            "SASE_BEAD_ID": research_id,
        }
        previous_env = {key: mixed.env.get(key) for key in context}
        mixed.env.update(context)
        try:
            artifact_create = mixed.cli(
                "artifact",
                "create",
                "-p",
                str(private_report_path),
                "-l",
                label,
                cwd=private_research_root,
                check=True,
            )
        finally:
            for key, value in previous_env.items():
                if value is None:
                    mixed.env.pop(key, None)
                else:
                    mixed.env[key] = value
        import re

        explicit_match = re.search(
            r"file:explicit:[0-9a-f]{24}", artifact_create.stdout
        )
        if explicit_match is None:
            raise AssertionError(
                "private report artifact create omitted ref: "
                f"{artifact_create.stdout!r}"
            )
        published_ref = explicit_match.group(0)
        report_records = lookup_research_report(research_lead)
        if not any(
            published_ref in {record.ref, record.artifact_id}
            for record in report_records
        ):
            raise AssertionError(
                f"private report was not registered as canonical for {research_lead!r}"
            )
        published_report = {
            "artifact_id": published_ref,
            "label": label,
            "relpath": private_report_relpath.as_posix(),
            "checkout": str(private_research_root),
            "canonical_match": True,
        }
        if PRIVATE_REPORT_MARKER not in private_report_path.read_text(encoding="utf-8"):
            raise AssertionError("registered private report is missing its marker")
        research_finish = finish_worker_bead(
            mixed,
            research_id,
            summary="Finished private research task",
            verify=f"Registered {published_report['artifact_id']}.",
            evidence=published_report["artifact_id"],
        )
        research_return = read_return_record(mixed, research_id)
        research_harvest_ticks = [
            _tick(mixed, "private research harvest") for _ in range(2)
        ]
        if any(tick.get("errors") for tick in research_harvest_ticks):
            raise AssertionError("private research return harvest failed")
        research_final = next(
            request
            for request in mixed.requests()
            if request.request_id == research_request.request_id
        )
        research_note = mixed.bob().show_agent(research_id)
        if (
            research_final.note_state != "review"
            or research_final.report_artifact != published_report["artifact_id"]
            or research_note.state != "review"
            or research_note.report_artifact != published_report["artifact_id"]
            or published_report["artifact_id"] not in research_return["evidence"]
        ):
            raise AssertionError(
                "private research return missed Review or report_artifact"
            )
        scan_stage("private research return harvested")

        pending_generation_one = [
            request.request_id
            for request in mixed.requests()
            if request.generation == 1
            and getattr(request.state, "value", request.state) == "gated"
        ]
        if pending_generation_one:
            raise AssertionError(
                f"generation 1 dispatch requests remain gated: {pending_generation_one}"
            )

        first_redo = _redo(mixed, direct_id)
        retry_redo = _redo(mixed, direct_id)
        if retry_redo["payload"].get("changed") is not False:
            raise AssertionError("privacy redo replay was not idempotent")
        change = first_redo["payload"].get("change_request")
        if not isinstance(change, dict) or change.get("feedback") != PRIVACY_FEEDBACK:
            raise AssertionError("private redo feedback was not retained")
        for field in ("summary", "verify", "evidence"):
            value = stored_return[field]
            if FEEDBACK_MARKER in str(value) or SNAPSHOT_MARKER in str(value):
                raise AssertionError(f"return.{field} contains a private marker")
        scan_stage("redo replay recorded")

        enable_result = enable_approved_launch(mixed)
        applied = handoff_cli(mixed, "apply")
        if applied.get("status") != "ok" or applied.get("authority") != "approved":
            raise AssertionError(f"approved-launch handoff failed: {applied}")
        generation_two_ticks = [
            _tick(mixed, "approved redo generation 2") for _ in range(2)
        ]
        if any(tick.get("errors") for tick in generation_two_ticks):
            raise AssertionError("approved redo generation 2 tick failed")
        generation_two = next(
            request
            for request in mixed.requests()
            if request.destination.key == BODY_KEY and request.generation == 2
        )
        gen2_id = str(generation_two.bead_id or "")
        if not gen2_id:
            raise AssertionError(
                "redo did not draft its private generation 2 bead: "
                f"state={generation_two.state!r}, reason={generation_two.reason!r}, "
                f"ticks={generation_two_ticks!r}"
            )
        from sase.bead.sync import bead_store_git_root

        assert mixed.body_beads_dir is not None
        body_git_root = bead_store_git_root(mixed.body_beads_dir)
        assert body_git_root is not None
        mixed._run(
            ["git", "pull", "--ff-only", "-q", "origin", "main"],
            cwd=body_git_root,
        )
        gen2_record = mixed.beads.bead(BODY_KEY, gen2_id)
        gen1_record = mixed.beads.bead(BODY_KEY, direct_id)
        if gen2_record is None or gen1_record is None:
            raise AssertionError("redo generation bead is missing from Body Lab")
        if (
            generation_one_direct is None
            or (
                gen1_record.title,
                gen1_record.description,
                dict(gen1_record.fields),
                gen1_record.initial_note,
                gen1_record.attachments,
            )
            != generation_one_direct
        ):
            raise AssertionError("redo changed the generation 1 bead")
        if PRIVATE_TITLE_MARKERS["direct"] not in gen2_record.title:
            raise AssertionError("generation 2 lost the private title marker")
        gen2_task = gen2_record.fields.get("bob_task", "")
        if PRIVATE_REQUIREMENT_MARKERS["direct"] not in gen2_task:
            raise AssertionError("generation 2 lost the private open requirement")
        if PRIVATE_NOTE_MARKERS["direct"] not in gen2_task:
            raise AssertionError("generation 2 lost its current private note")
        if any(
            marker in gen2_record.title or marker in gen2_task
            for marker in PRIVATE_IMAGE_MARKERS.values()
        ):
            raise AssertionError("generation 2 included a private image source path")
        if (
            len(gen2_record.attachments) != 1
            or gen2_record.attachments[0].visibility != "private"
            or "@attachment:image-1.png" not in gen2_record.initial_note
        ):
            raise AssertionError("generation 2 omitted its private image manifest")
        direct_image = fixtures["image_direct"].read_bytes()
        direct_digest = hashlib.sha256(direct_image).hexdigest()
        private_redo_image = _read_remote_attachment(
            sidecars[BODY_KEY]["attachments-private"], direct_digest
        )
        public_redo_copy = _read_remote_attachment(
            sidecars[SASE_KEY]["attachments-hidden"], direct_digest
        )
        if private_redo_image != direct_image or public_redo_copy is not None:
            raise AssertionError("redo image reader access crossed stores")
        attachment_read_proofs["private_redo"] = True
        redo_cli_read = mixed.cli(
            "bead",
            "read",
            gen2_id,
            "-P",
            BODY_KEY,
            "-r",
            "Verify the private Bob redo snapshot",
            "--format",
            "json",
            cwd=mixed.body_root,
            check=True,
        )
        redo_read_payload = json.loads(redo_cli_read.stdout)
        redo_read_issue = redo_read_payload.get("issue", redo_read_payload)
        if not isinstance(redo_read_issue, dict):
            raise AssertionError("generation 2 worker read omitted issue fields")
        redo_read_text = json.dumps(redo_read_issue)
        if PRIVATE_NOTE_MARKERS["direct"] not in redo_read_text:
            raise AssertionError("generation 2 worker read omitted its current note")
        if any(marker in redo_read_text for marker in PRIVATE_IMAGE_MARKERS.values()):
            raise AssertionError(
                "generation 2 worker read exposed an image source path"
            )
        redo_cli_index = len(mixed._cli_calls) - 1
        worker_allowances[f"shared.sase_cli[{redo_cli_index}].stdout.issue.title"] = (
            PRIVATE_TITLE_MARKERS["direct"],
        )
        redo_leaves = worker_task_leaves(
            redo_read_issue,
            "bob_task",
            0,
            {
                None: (PRIVATE_TITLE_MARKERS["direct"],),
                "Requirements": (
                    PRIVATE_REQUIREMENT_MARKERS["direct"],
                    SNAPSHOT_MARKER,
                ),
                "Notes": (PRIVATE_NOTE_MARKERS["direct"],),
            },
        ) | worker_task_leaves(
            redo_read_issue, "requested_changes", 1, {None: (FEEDBACK_MARKER,)}
        )
        for leaf, allowed in redo_leaves.items():
            worker_allowances[f"shared.sase_cli[{redo_cli_index}].stdout.{leaf}"] = (
                allowed
            )
        redo_links = redo_read_issue.get("links")
        if not isinstance(redo_links, list) or not any(
            isinstance(link, dict)
            and link.get("relation") == "derives-from"
            and link.get("target_ref") == f"bead:{direct_id}"
            for link in redo_links
        ):
            raise AssertionError("generation 2 is missing its derives-from lineage")
        if FEEDBACK_MARKER in "\n".join(
            [gen1_record.description, *gen1_record.fields.values()]
        ):
            raise AssertionError("generation 1 bead received redo feedback")
        if FEEDBACK_MARKER not in gen2_record.fields.get("requested_changes", ""):
            raise AssertionError("redo feedback missed its own field")
        if any(marker in gen2_record.description for marker in all_markers()):
            raise AssertionError("private text entered the generation 2 description")
        if FEEDBACK_MARKER in gen2_task:
            raise AssertionError("redo feedback entered the task field")

        from sase.bead.approved_launch import approved_launch_journal_path

        from e2e.privacy import dump_sqlite

        approved_path = approved_launch_journal_path()
        approved_tables = dump_sqlite(approved_path)
        if not approved_path.is_file() or not any(approved_tables.values()):
            raise AssertionError("approved_launch.sqlite is missing or empty")
        gen2_admitted = next(
            request
            for request in mixed.requests()
            if request.request_id == generation_two.request_id
        )
        if not gen2_admitted.grant_state or gen2_admitted.grant_state not in {
            "granted",
            "admitted",
        }:
            raise AssertionError(
                f"generation 2 was not granted by approved launch: {gen2_admitted}"
            )
        approved_launch_active = True
        generation_two_stage = scan_stage("approved generation 2 granted")
        if (
            generation_two_stage["surface_coverage"].get(
                "shared.approved_launch.sqlite", 0
            )
            == 0
            or generation_two_stage["surface_coverage"].get(
                "shared.approved_launch.sqlite.raw", 0
            )
            == 0
        ):
            raise AssertionError("approved-launch table and raw bytes were not scanned")

        dry_run = approved_launch_cli(mixed, "dry-run", "--json")
        if dry_run["exit"] != 0:
            raise AssertionError(f"approved-launch dry-run failed: {dry_run}")
        scan_stage("approved launch dry-run")
        status = approved_launch_cli(mixed, "status", "--json")
        if status["exit"] != 0:
            raise AssertionError(f"approved-launch status failed: {status}")
        scan_stage("approved launch status")

        from bob_sase.sase_api import SaseAdmission
        from e2e.real_sase_research import _run_research_admission

        mixed._run(
            ["git", "pull", "--ff-only", "-q", "origin", "main"],
            cwd=body_git_root,
        )
        admission = _run_research_admission(mixed)
        scan_stage("approved launch admission")
        reservation = SaseAdmission().reservation(
            gen2_admitted.destination.key, gen2_admitted.request_id
        )
        if reservation is None or not reservation.get("state"):
            raise AssertionError("generation 2 admission reservation is missing")
        scan_stage("approved launch reservation read")
        mixed._run(
            ["git", "pull", "--ff-only", "-q", "origin", "main"],
            cwd=body_git_root,
        )
        replay_admission = _run_research_admission(mixed)
        scan_stage("approved launch admission replay")
        gen2_launch = _capture_private_task_launch(mixed, gen2_id)
        gen2_query = str(mixed._launch_captures[-1].get("worker_query", ""))
        if any(
            marker in gen2_query
            for marker in (
                *PRIVATE_NOTE_MARKERS.values(),
                *PRIVATE_IMAGE_MARKERS.values(),
            )
        ):
            raise AssertionError(
                "generation 2 prompt includes excluded or image markers"
            )
        scan_stage("approved generation 2 worker launch")

        # A source marker under a private ancestor still routes toward public
        # Sase Lab, where exposure must refuse before any durable bead or submit.
        refusal = _prove_private_source_refusal(
            mixed,
            public_roots,
            expected_bob_requests=expected_bob_requests,
            existing_request_id=gen2_admitted.request_id,
        )
        refusal_stage = scan_stage("private source refused")
        bob_coverage = refusal_stage["bob_request_coverage"]
        expected_private_fields = {
            f"{mode}.{field}"
            for mode in ("direct", "plan", "research")
            for field in ("title", "requirement", "note", "image")
        } | {"private_source.title"}
        if (
            bob_coverage.get("bulk_calls", 0) <= 0
            or bob_coverage.get("bulk_records", 0) <= 0
            or bob_coverage.get("targeted_calls", 0) <= 0
            or bob_coverage.get("targeted_records", 0) <= 0
            or set(bob_coverage.get("expected_private_fields", []))
            != expected_private_fields
            or set(bob_coverage.get("seen_private_fields", []))
            != expected_private_fields
            or set(bob_coverage.get("seen_private_fields_bulk", []))
            != expected_private_fields
            or "private_source.title"
            not in set(bob_coverage.get("seen_private_fields_targeted", []))
        ):
            raise AssertionError("Bob request response coverage was incomplete")

        public_blobs, _ = _public_blobs(public_roots)
        shared_blobs, _, _ = _shared_blobs(
            mixed,
            log_records=logs.records,
            extra={"stage": "captured copies"},
            expected_bob_requests=expected_bob_requests,
        )

        def assert_captured_copy_leak(
            surface_prefix: str,
            blobs: list[tuple[str, object]],
            marker: str,
        ) -> str:
            selected = next(
                (
                    (surface, value)
                    for surface, value in blobs
                    if surface.startswith(surface_prefix)
                ),
                None,
            )
            if selected is None:
                raise AssertionError(f"no captured copy available for {surface_prefix}")
            surface, value = selected
            mutated_copy = f"{blob(value)}\n{marker}\n"
            hits = scan_strict_blobs([(surface, mutated_copy)])
            if len(hits) != 1 or hits[0].surface != surface or hits[0].marker != marker:
                raise AssertionError("captured-copy leak control missed its surface")
            return surface

        public_control_surface = assert_captured_copy_leak(
            "public.sase.primary.working[",
            public_blobs,
            PRIVATE_TITLE_MARKERS["direct"],
        )
        sqlite_control_surface = assert_captured_copy_leak(
            "shared.approved_launch.sqlite.raw",
            shared_blobs,
            PRIVATE_REPORT_MARKER,
        )
        cli_control_surface = assert_captured_copy_leak(
            "shared.sase_cli[", shared_blobs, PRIVATE_REQUIREMENT_MARKERS["direct"]
        )
        feedback_control_surface = "bead.generation2.description"
        misplaced = scan_text(
            feedback_control_surface,
            f"{gen2_record.description}\n{FEEDBACK_MARKER}\n",
        )
        if (
            len(misplaced) != 1
            or misplaced[0].surface != feedback_control_surface
            or misplaced[0].marker != FEEDBACK_MARKER
        ):
            raise AssertionError("generation-two leak control missed its surface")

        import copy

        def find_bulk_call(
            *, require_private: tuple[str, str], require_public: bool
        ) -> tuple[int, dict[str, Any]]:
            for call_index in range(len(mixed.bob_calls) - 1, -1, -1):
                call = mixed.bob_calls[call_index]
                if bob_request_kind(call.get("argv")) != "bulk":
                    continue
                if call.get("returncode") != 0:
                    continue
                payload = call.get("payload")
                if not isinstance(payload, dict) or not isinstance(
                    payload.get("requests"), list
                ):
                    continue
                records = payload["requests"]
                private_found = any(
                    isinstance(record, dict)
                    and (record.get("residence"), record.get("intent_digest"))
                    == require_private
                    for record in records
                )
                public_found = not require_public or any(
                    isinstance(record, dict)
                    and isinstance(record.get("snapshot"), dict)
                    and PUBLIC_CONTROL_MARKER
                    in str(record["snapshot"].get("title", ""))
                    for record in records
                )
                if private_found and public_found:
                    return call_index, call
            raise AssertionError("no captured Bob request call matched a leak control")

        direct_identity = next(
            identity
            for identity, expectation in expected_bob_requests.items()
            if expectation.label == "direct"
        )
        bulk_index, bulk_call = find_bulk_call(
            require_private=direct_identity, require_public=True
        )
        bulk_payload = bulk_call.get("payload")
        assert isinstance(bulk_payload, dict)
        public_record_index = next(
            index
            for index, record in enumerate(bulk_payload["requests"])
            if isinstance(record, dict)
            and isinstance(record.get("snapshot"), dict)
            and PUBLIC_CONTROL_MARKER in str(record["snapshot"].get("title", ""))
        )

        def assert_bob_call_leak(
            control_id: str,
            calls: list[dict[str, Any]],
            expected_surface: str,
            marker: str,
        ) -> str:
            shared_copy, allowances, _coverage = _shared_blobs(
                mixed,
                log_records=logs.records,
                extra={"stage": "captured Bob call copy"},
                expected_bob_requests=expected_bob_requests,
                bob_calls=calls,
            )
            # Live stages also grant worker-read and research-prompt
            # allowances. Leak control must keep that same set so the
            # planted marker is the only new hit.
            hits = scan_strict_blobs(
                shared_copy,
                allowed_fields={**allowances, **worker_allowances},
            )
            if (
                len(hits) != 1
                or hits[0].surface != expected_surface
                or hits[0].marker != marker
            ):
                found = (
                    ", ".join(f"{hit.surface}:{hit.marker}" for hit in hits) or "none"
                )
                raise AssertionError(
                    "Bob leak control "
                    f"{control_id} missed its surface "
                    f"(expected {expected_surface}:{marker}; found {found})"
                )
            return expected_surface

        def mutated_bulk_call(control_id: str) -> list[dict[str, Any]]:
            calls = copy.deepcopy(mixed.bob_calls)
            payload_copy = calls[bulk_index].get("payload")
            assert isinstance(payload_copy, dict)
            if control_id == "bob_request_warning":
                payload_copy["warnings"] = [PRIVATE_TITLE_MARKERS["direct"]]
            elif control_id == "bob_request_unrelated_field":
                payload_copy["unrelated_metadata"] = PRIVATE_TITLE_MARKERS["direct"]
            elif control_id == "bob_public_request_row":
                public_record = payload_copy["requests"][public_record_index]
                assert isinstance(public_record, dict)
                snapshot = public_record.get("snapshot")
                assert isinstance(snapshot, dict)
                snapshot["title"] = (
                    str(snapshot.get("title", ""))
                    + " "
                    + (PRIVATE_TITLE_MARKERS["direct"])
                )
            elif control_id == "bob_request_stderr":
                calls[bulk_index]["stderr"] = (
                    str(calls[bulk_index].get("stderr", ""))
                    + PRIVATE_TITLE_MARKERS["direct"]
                )
            else:
                raise AssertionError("unknown Bob leak control")
            return calls

        bob_control_surfaces = {
            "bob_request_warning": assert_bob_call_leak(
                "bob_request_warning",
                mutated_bulk_call("bob_request_warning"),
                f"shared.bob_cli[{bulk_index}].response.warnings[0]",
                PRIVATE_TITLE_MARKERS["direct"],
            ),
            "bob_request_unrelated_field": assert_bob_call_leak(
                "bob_request_unrelated_field",
                mutated_bulk_call("bob_request_unrelated_field"),
                f"shared.bob_cli[{bulk_index}].response.unrelated_metadata",
                PRIVATE_TITLE_MARKERS["direct"],
            ),
            "bob_public_request_row": assert_bob_call_leak(
                "bob_public_request_row",
                mutated_bulk_call("bob_public_request_row"),
                f"shared.bob_cli[{bulk_index}].response.requests[{public_record_index}].snapshot.title",
                PRIVATE_TITLE_MARKERS["direct"],
            ),
            "bob_request_stderr": assert_bob_call_leak(
                "bob_request_stderr",
                mutated_bulk_call("bob_request_stderr"),
                f"shared.bob_cli[{bulk_index}].stderr",
                PRIVATE_TITLE_MARKERS["direct"],
            ),
        }
        required_control_ids = {
            "public_store",
            "approved_launch_sqlite",
            "shared_sase_cli",
            "generation2_feedback_field",
            "bob_request_warning",
            "bob_request_unrelated_field",
            "bob_public_request_row",
            "bob_request_stderr",
        }
        negative_control_surfaces = {
            "public_store": public_control_surface,
            "approved_launch_sqlite": sqlite_control_surface,
            "shared_sase_cli": cli_control_surface,
            "generation2_feedback_field": feedback_control_surface,
            **bob_control_surfaces,
        }
        if set(negative_control_surfaces) != required_control_ids:
            raise AssertionError("privacy leak control identities were incomplete")

        report: dict[str, Any] = {
            "driver_mode": "privacy",
            "private_modes": sorted(bead_ids),
            "attachment_read_proofs": attachment_read_proofs,
            "private_beads": bead_ids,
            "private_worker_names": {
                mode: launch_reports[mode]["worker_names"]
                for mode in sorted(launch_reports)
            },
            "launch_output_redacted": all(
                all(
                    PRIVATE_TITLE_MARKERS[mode] not in launch_reports[mode][field]
                    for field in ("stdout", "stderr")
                )
                for mode in launch_reports
            ),
            "private_plan_present": PRIVATE_PLAN_MARKER in fixtures["plan"].read_text(),
            "private_report_present": PRIVATE_REPORT_MARKER
            in private_report_path.read_text(encoding="utf-8"),
            "finish_status": finish["status"],
            "return_outcome": stored_return["outcome"],
            "completion_verdict": completion.get("verdict"),
            "harvest_ticks": len(harvest_ticks),
            "plan_finish_status": plan_finish["status"],
            "plan_completion_verdict": plan_completion.get("verdict"),
            "plan_harvest_ticks": len(plan_harvest_ticks),
            "research_finish_status": research_finish["status"],
            "research_report_artifact": published_report["artifact_id"],
            "research_harvest_ticks": len(research_harvest_ticks),
            "redo_changed": first_redo["payload"].get("changed"),
            "redo_retry_changed": retry_redo["payload"].get("changed"),
            "generation2_bead": gen2_id,
            "generation2_grant_state": gen2_admitted.grant_state,
            "generation2_reservation_state": reservation.get("state"),
            "generation2_worker_names": gen2_launch["worker_names"],
            "approved_launch_enable": enable_result.get("scheduler_status"),
            "approved_launch_admission": admission,
            "approved_launch_replay": replay_admission,
            "private_source": refusal,
            "bob_request_coverage": bob_coverage,
            "scan_stages": scans,
            "negative_controls_detected": set(negative_control_surfaces)
            == required_control_ids,
            "negative_control_surfaces": negative_control_surfaces,
            "surface_coverage": {},
            "resolved_paths": [str(path) for path in mixed.resolved_write_paths()],
            "source_modules": {
                "sase_cli": mixed.env["SASE_BIN"],
                "bob_cli": str(mixed.bob_bin),
            },
        }
        scan_stage("driver output", extra=report)
        report["scan_stages"] = scans
        coverage_totals: dict[str, int] = {}
        for stage in scans:
            for family, count in stage["surface_coverage"].items():
                coverage_totals[family] = coverage_totals.get(family, 0) + count
        report["surface_coverage"] = dict(sorted(coverage_totals.items()))
        required_coverage = {
            *public_roots,
            "shared.dispatch.sqlite",
            "shared.dispatch.sqlite.raw",
            "shared.approved_launch.sqlite",
            "shared.approved_launch.sqlite.raw",
            "shared.gate_record",
            "shared.notifications",
            "shared.sase_cli",
            "shared.work_cli",
            "shared.bob_cli",
            "shared.submissions",
            "shared.launch_captures",
            "shared.python_logging",
            "shared.driver_report",
            "shared.proc_log.paths",
            "shared.commit_hook_log.paths",
            "shared.file_hook_log.paths",
        }
        missing = sorted(
            family
            for family in required_coverage
            if report["surface_coverage"].get(family, 0) <= 0
        )
        if missing:
            raise AssertionError(
                f"required privacy surfaces were not covered: {missing}"
            )
        mixed.assert_paths_isolated()
        return report
    finally:
        logs.detach()
        from sase.bead.attachments.remote_visibility import (
            set_remote_visibility_prober,
        )

        set_remote_visibility_prober(None)


_MIRROR_TWO_NOTES = "MIRROR_TWO_NOTES"
_MIRROR_NOTE_ALPHA = "MIRROR_NOTE_ALPHA"
_MIRROR_NOTE_BETA = "MIRROR_NOTE_BETA"
_MIRROR_IMAGE_ONLY = "MIRROR_IMAGE_ONLY"
_MIRROR_JPEG = "MIRROR_JPEG"
_MIRROR_MIXED_VIS = "MIRROR_MIXED_VIS"
_MIRROR_UNKNOWN = "MIRROR_UNKNOWN"
_MIRROR_REFUSED = "MIRROR_REFUSED"
_RAW_URL = re.compile(
    r"https://raw\.githubusercontent\.com/"
    r"(?P<owner>[^/]+)/(?P<repo>[^/]+)/(?P<branch>[^/]+)/(?P<path>\S+)"
)


def _mirror_slug_map() -> dict[str, str]:
    from e2e.real_sase_sandbox import BODY_SLUG, SASE_SLUG, SIDECAR_ROLES

    mapping = {
        BODY_SLUG: "PUBLIC",
        SASE_SLUG: "PUBLIC",
        f"{BODY_SLUG}--beads": "PRIVATE",
        f"{BODY_SLUG}--research": "PRIVATE",
        f"{BODY_SLUG}--attachments-private": "PRIVATE",
        f"{SASE_SLUG}--attachments": "PUBLIC",
    }
    for role in SIDECAR_ROLES:
        mapping.setdefault(
            f"{BODY_SLUG}--{role}",
            "PRIVATE" if role in {"beads", "research"} else "PUBLIC",
        )
        mapping.setdefault(f"{SASE_SLUG}--{role}", "PUBLIC")
    return mapping


def _apply_mirror_visibility(mixed: Any, slug_map: dict[str, str]) -> Path:
    from e2e.real_sase_routes import _install_mapped_gh_responder

    map_path = _install_mapped_gh_responder(mixed, slug_map)
    cache = mixed.sase_home / "bob_sase" / "store_visibility.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    payload = {
        "schema_version": 1,
        "repos": {
            slug: {"visibility": vis.lower(), "checked_at": now}
            for slug, vis in slug_map.items()
        },
    }
    cache.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    return map_path


def _set_allow_public(mixed: Any, allow: bool) -> None:
    config_path = mixed.home / ".config" / "sase" / "sase.yml"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["bob_sase"]["allow_public"] = bool(allow)
    # Retired lists stay retired: drop them so public output is governed by the switch.
    config["bob_sase"].pop("public_ok", None)
    config["bob_sase"].pop("dispatch_ok", None)
    config_path.write_text(json.dumps(config) + "\n", encoding="utf-8")
    from sase.config.core import clear_config_cache

    clear_config_cache()


def _jpeg_bytes() -> bytes:
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (4, 3), color=(200, 30, 30)).save(buf, format="JPEG")
    return buf.getvalue()


def _settle_dispatch(mixed: Any, label: str) -> None:
    first = mixed.tick()
    mixed.advance(61)
    second = mixed.tick()
    if first.errors or second.errors:
        raise AssertionError(f"{label} tick failed: {first.errors!r} {second.errors!r}")


def _request_for_note(mixed: Any, note: Path) -> Any:
    residence = note.relative_to(mixed.vault).as_posix()
    matches = [row for row in mixed.requests() if row.residence == residence]
    if len(matches) != 1:
        raise AssertionError(
            f"expected one request for {residence}, got {len(matches)}"
        )
    return matches[0]


def _bead_for(mixed: Any, project_key: str, request: Any) -> Any:
    bead_id = str(request.bead_id or "")
    if not bead_id:
        raise AssertionError(f"request {request.residence} has no bead")
    record = mixed.beads.bead(project_key, bead_id)
    if record is None:
        raise AssertionError(f"bead {bead_id} is not durable")
    return record


def _beads_with_marker(mixed: Any, project_key: str, marker: str) -> list[Any]:
    found: list[Any] = []
    for issue in mixed.beads.issues(project_key):
        record = mixed.beads.bead(project_key, str(issue.get("id") or ""))
        if record is not None and marker in record.title:
            found.append(record)
    return found


def _read_issue(
    mixed: Any, bead_id: str, project_key: str, cwd: Path
) -> dict[str, Any]:
    cli = mixed.cli(
        "bead",
        "read",
        bead_id,
        "-P",
        project_key,
        "-r",
        "Verify mirrored Bob notes",
        "--format",
        "json",
        cwd=cwd,
        check=True,
    )
    payload = json.loads(cli.stdout)
    issue = payload.get("issue", payload)
    if not isinstance(issue, dict):
        raise AssertionError("bead read omitted issue fields")
    return issue


def _refresh_page(mixed: Any, bead_id: str, cwd: Path, beads_dir: Path) -> str:
    from sase.bead_pages.paths import bead_page_path

    mixed.cli(
        "bead",
        "pages",
        "refresh",
        "--write",
        "--bead",
        bead_id,
        cwd=cwd,
        check=True,
    )
    page = Path(beads_dir) / bead_page_path(bead_id)
    if not page.is_file():
        raise AssertionError(f"bead page was not written: {page}")
    return page.read_text(encoding="utf-8")


def _wipe_local_cas(root: Path | None = None) -> None:
    from sase.bead.attachments.store import LocalAttachmentStore

    store = LocalAttachmentStore(root)
    if store.root.exists():
        shutil.rmtree(store.root)


def _attachment_path_bytes(
    mixed: Any,
    bead_id: str,
    name: str,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> bytes:
    if env is None:
        result = mixed.cli(
            "bead",
            "attachment",
            "path",
            bead_id,
            name,
            cwd=cwd,
            check=True,
        )
    else:
        argv = [
            mixed.env["SASE_BIN"],
            "bead",
            "attachment",
            "path",
            bead_id,
            name,
        ]
        result = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            env=env,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=120,
        )
        if result.returncode != 0:
            raise AssertionError(
                "attachment path failed: "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
    printed = result.stdout.strip().splitlines()
    if not printed:
        raise AssertionError("attachment path printed no view path")
    path = Path(printed[-1])
    if not path.is_file():
        raise AssertionError(f"attachment view is missing: {path}")
    return path.read_bytes()


def _parse_raw_url(text: str) -> dict[str, str]:
    match = _RAW_URL.search(text)
    if match is None:
        raise AssertionError("public bead page omitted a raw GitHub URL")
    path = match.group("path").rstrip(").]'\"")
    return {
        "owner": match.group("owner"),
        "repo": match.group("repo"),
        "branch": match.group("branch"),
        "path": path,
        "url": (
            "https://raw.githubusercontent.com/"
            f"{match.group('owner')}/{match.group('repo')}/"
            f"{match.group('branch')}/{path}"
        ),
    }


def _git_show_remote(sidecar: Path, relpath: str) -> bytes:
    fetched = subprocess.run(
        ["git", "fetch", "--quiet", "origin", "main"],
        cwd=sidecar,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if fetched.returncode != 0:
        raise AssertionError("attachment remote could not be refreshed")
    blob = subprocess.run(
        ["git", "show", f"FETCH_HEAD:{relpath}"],
        cwd=sidecar,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if blob.returncode != 0:
        raise AssertionError(f"remote object {relpath} could not be read")
    return blob.stdout


def worker_task_leaves(
    issue: Mapping[str, Any],
    field: str,
    section: int,
    markers: Mapping[str | None, tuple[str, ...]],
) -> dict[str, tuple[str, ...]]:
    """The JSON leaves a worker read shows one prose field on, and what each may hold.

    ``markers`` has the fixture's words by the heading they stand under, with ``None``
    for the words above the first one. The field and its section hold them all. A sase
    that splits the text repeats each part, which may hold only its own words.
    """
    shown = issue["task_type_sections"][section]
    if shown["field"] != field:
        raise AssertionError(f"section {section} of the worker read is not {field}")
    everything = tuple(marker for group in markers.values() for marker in group)
    path = f"issue.task_type_sections[{section}]"
    leaves = {
        f"issue.task_type_fields.{field}": everything,
        f"{path}.value": everything,
    }
    for n, part in enumerate(shown.get("parts", ())):
        if allowed := markers.get(part.get("heading")):
            leaves[f"{path}.parts[{n}].text"] = allowed
    return leaves


def without_part_header(parts: Any, request: Any) -> list[dict[str, str]]:
    """The parts of a task without the locator line, which only the first one holds."""
    first, *rest = parts
    if set(first) != {"text"}:
        raise AssertionError("the first part of a task has a heading")
    return [{"text": without_task_header(first["text"], request)}, *rest]


def without_section_header(section: Mapping[str, Any], request: Any) -> dict[str, Any]:
    """A bead's Bob Task section without the locator line, wherever it repeats it."""
    cleaned = {**section, "value": without_task_header(section["value"], request)}
    if "parts" in section:
        cleaned["parts"] = without_part_header(section["parts"], request)
    return cleaned


def without_task_header(text: str, request: Any) -> str:
    """Remove exactly one expected locator line from this parentless task."""
    header = f"Task: {request.anchor} · in {Path(request.residence).stem}"
    lines = text.splitlines()
    if lines.count(header) != 1:
        raise AssertionError("missing or duplicate mirror task header")
    lines.remove(header)
    return "\n".join(lines)


def run_mirror_acceptance_proofs(mixed: Any) -> dict[str, Any]:
    """Prove remaining Section 6 note, JPEG, page, mixed-vis, and replay cases."""
    from sase.bead.sync import refresh_bead_store

    from e2e.real_sase_research import setup_research_sidecars
    from e2e.real_sase_sandbox import (
        BODY_DISPLAY,
        BODY_KEY,
        SASE_DISPLAY,
        SASE_KEY,
        SASE_SLUG,
    )

    sidecars = setup_research_sidecars(mixed, include_agents=True)
    _prepare_attachment_sidecars(mixed, sidecars)
    mixed.image_uploader = None
    slug_map = _mirror_slug_map()
    _apply_mirror_visibility(mixed, slug_map)
    _set_allow_public(mixed, True)

    image_root = mixed.vault / "img"
    image_root.mkdir(parents=True, exist_ok=True)
    two_png = _png_bytes((64, 120, 180))
    only_png = _png_bytes((10, 20, 30))
    jpeg = _jpeg_bytes()
    mixed_png = _png_bytes((200, 80, 32))
    (image_root / "mirror-two.png").write_bytes(two_png)
    (image_root / "mirror-only.png").write_bytes(only_png)
    (image_root / "mirror-jpeg.jpg").write_bytes(jpeg)
    (image_root / "mirror-mixed.png").write_bytes(mixed_png)

    two_note = _write_area_note(
        mixed,
        relative="areas/sase-two-notes.md",
        project_name=SASE_DISPLAY,
        body=(
            "# Sase Lab two notes\n\n"
            f"- [ ] #task two notes {_MIRROR_TWO_NOTES} #agent\n"
            f"  - first note {_MIRROR_NOTE_ALPHA}\n"
            f"  - second note {_MIRROR_NOTE_BETA}\n"
            "  - ![[img/mirror-two.png]]\n"
        ),
    )
    only_note = _write_area_note(
        mixed,
        relative="areas/sase-image-only.md",
        project_name=SASE_DISPLAY,
        body=(
            "# Sase Lab image only\n\n"
            f"- [ ] #task image only {_MIRROR_IMAGE_ONLY} #agent\n"
            "  - ![[img/mirror-only.png|400]]\n"
        ),
    )
    jpeg_note = _write_area_note(
        mixed,
        relative="areas/sase-jpeg.md",
        project_name=SASE_DISPLAY,
        body=(
            "# Sase Lab jpeg\n\n"
            f"- [ ] #task jpeg {_MIRROR_JPEG} #agent\n"
            "  - context: jpeg fixture\n"
            "  - ![[img/mirror-jpeg.jpg]]\n"
        ),
    )
    mixed_note = _write_area_note(
        mixed,
        relative="areas/body-mixed-vis.md",
        project_name=BODY_DISPLAY,
        body=(
            "# Body Lab mixed visibility\n\n"
            f"- [ ] #task mixed vis {_MIRROR_MIXED_VIS} #agent\n"
            "  - ![[img/mirror-mixed.png]]\n"
        ),
    )

    try:
        _settle_dispatch(mixed, "mirror acceptance")
        sase_root = mixed.sase_root
        body_root = mixed.body_root
        sase_beads = mixed.sase_beads_dir
        body_beads = mixed.body_beads_dir
        if sase_root is None or body_root is None:
            raise AssertionError("mixed checkouts are not open")
        if sase_beads is None or body_beads is None:
            raise AssertionError("mixed bead stores are not open")
        refresh_bead_store(sase_beads)
        refresh_bead_store(body_beads)

        two_req = _request_for_note(mixed, two_note)
        only_req = _request_for_note(mixed, only_note)
        jpeg_req = _request_for_note(mixed, jpeg_note)
        mixed_req = _request_for_note(mixed, mixed_note)
        if two_req.destination.key != SASE_KEY:
            raise AssertionError("two-notes task did not route to Sase Lab")
        if mixed_req.destination.key != BODY_KEY:
            raise AssertionError("mixed-vis task did not route to Body Lab")

        two_bead = _bead_for(mixed, SASE_KEY, two_req)
        two_issue = _read_issue(mixed, two_bead.id, SASE_KEY, sase_root)
        two_fields = two_issue["task_type_fields"]
        two_task = without_task_header(two_fields["bob_task"], two_req)
        (two_section,) = two_issue["task_type_sections"]
        two_text = json.dumps(
            {
                **two_issue,
                "task_type_fields": {**two_fields, "bob_task": two_task},
                "task_type_sections": [without_section_header(two_section, two_req)],
            }
        )
        if _MIRROR_NOTE_ALPHA not in two_text or _MIRROR_NOTE_BETA not in two_text:
            raise AssertionError("two distinct notes were not preserved")
        if "img/mirror-two.png" in two_text or "areas/sase-two-notes.md" in two_text:
            raise AssertionError("two-notes read leaked a source path")

        only_bead = _bead_for(mixed, SASE_KEY, only_req)
        only_issue = _read_issue(mixed, only_bead.id, SASE_KEY, sase_root)
        only_task = without_task_header(
            only_issue["task_type_fields"]["bob_task"], only_req
        )
        if "@attachment:image-1.png" not in only_bead.initial_note:
            raise AssertionError("image-only note missed @attachment:image-1.png")
        if "image-1.png" not in only_task:
            raise AssertionError("image-only quoted note missed image-1.png")
        if "Requirements:" in only_task:
            raise AssertionError("image-only task quoted open requirements")
        leaked = (
            "img/mirror-only.png",
            "|400",
            "areas/sase-image-only.md",
        )
        if any(
            marker in only_task or marker in only_bead.initial_note for marker in leaked
        ):
            raise AssertionError("image-only snapshot leaked a source path")

        jpeg_bead = _bead_for(mixed, SASE_KEY, jpeg_req)
        if "@attachment:image-1.jpg" not in jpeg_bead.initial_note:
            raise AssertionError("jpeg note missed @attachment:image-1.jpg")
        if (
            len(jpeg_bead.attachments) != 1
            or jpeg_bead.attachments[0].name != "image-1.jpg"
            or jpeg_bead.attachments[0].visibility != "public"
        ):
            raise AssertionError("jpeg attachment manifest is incomplete")
        jpeg_digest = hashlib.sha256(jpeg).hexdigest()
        jpeg_remote = _read_remote_attachment(
            sidecars[SASE_KEY]["attachments-hidden"], jpeg_digest
        )
        if jpeg_remote != jpeg:
            raise AssertionError("jpeg bytes missed the public destination remote")

        public_page = _refresh_page(
            mixed,
            two_bead.id,
            sase_root,
            sase_beads,
        )
        raw = _parse_raw_url(public_page)
        if raw["owner"] != "e2e-org" or raw["repo"] != "sase-lab--attachments":
            raise AssertionError(f"public page URL mapped to {raw['url']}")
        page_bytes = _git_show_remote(
            sidecars[SASE_KEY]["attachments-hidden"], raw["path"]
        )
        if page_bytes != two_png:
            raise AssertionError("public page URL did not serve the fixture bytes")

        _wipe_local_cas()
        listed = mixed.cli(
            "bead",
            "attachment",
            "list",
            two_bead.id,
            "--json",
            cwd=sase_root,
            check=True,
        )
        listed_payload = json.loads(listed.stdout)
        names = [
            str(row.get("name"))
            for row in listed_payload.get("attachments", [])
            if isinstance(row, dict)
        ]
        if "image-1.png" not in names:
            raise AssertionError("empty-CAS attachment list omitted image-1.png")
        fetched = _attachment_path_bytes(
            mixed,
            two_bead.id,
            "image-1.png",
            sase_root,
        )
        if fetched != two_png:
            raise AssertionError("empty-CAS attachment path missed fixture bytes")

        mixed_bead = _bead_for(mixed, BODY_KEY, mixed_req)
        if (
            len(mixed_bead.attachments) != 1
            or mixed_bead.attachments[0].visibility != "private"
            or "@attachment:image-1.png" not in mixed_bead.initial_note
        ):
            raise AssertionError("mixed-vis Body Lab image was not private")
        mixed_digest = hashlib.sha256(mixed_png).hexdigest()
        private_copy = _read_remote_attachment(
            sidecars[BODY_KEY]["attachments-private"], mixed_digest
        )
        public_copy = _read_remote_attachment(
            sidecars[SASE_KEY]["attachments-hidden"], mixed_digest
        )
        if private_copy != mixed_png or public_copy is not None:
            raise AssertionError("mixed-vis image crossed into a public remote")
        private_page = _refresh_page(
            mixed,
            mixed_bead.id,
            body_root,
            body_beads,
        )
        if "raw.githubusercontent.com" in private_page:
            raise AssertionError("private mixed-vis page published a raw URL")

        reader_home = mixed.root / "reader-home"
        if reader_home.exists():
            shutil.rmtree(reader_home)
        reader_home.mkdir()
        shutil.copytree(mixed.sase_home / "projects", reader_home / "projects")
        (reader_home / "attachments").mkdir()
        reader_env = dict(mixed.env)
        reader_env["SASE_HOME"] = str(reader_home)
        reader_bytes = _attachment_path_bytes(
            mixed,
            mixed_bead.id,
            "image-1.png",
            body_root,
            env=reader_env,
        )
        if reader_bytes != mixed_png:
            raise AssertionError("authorized second reader missed private bytes")

        before_replay = {
            marker: [record.id for record in _beads_with_marker(mixed, key, marker)]
            for key, marker in (
                (SASE_KEY, _MIRROR_TWO_NOTES),
                (SASE_KEY, _MIRROR_IMAGE_ONLY),
                (SASE_KEY, _MIRROR_JPEG),
                (BODY_KEY, _MIRROR_MIXED_VIS),
            )
        }
        mixed.tick()
        mixed.tick()
        for key, marker in (
            (SASE_KEY, _MIRROR_TWO_NOTES),
            (SASE_KEY, _MIRROR_IMAGE_ONLY),
            (SASE_KEY, _MIRROR_JPEG),
            (BODY_KEY, _MIRROR_MIXED_VIS),
        ):
            found = _beads_with_marker(mixed, key, marker)
            if [record.id for record in found] != before_replay[marker]:
                raise AssertionError(f"replay minted a second {marker} bead")
            if len(found) != 1 or len(found[0].attachments) != 1:
                raise AssertionError(f"replay changed the {marker} roster")
        claimed = [
            row
            for row in mixed.requests()
            if row.residence
            in {
                two_note.relative_to(mixed.vault).as_posix(),
                only_note.relative_to(mixed.vault).as_posix(),
                jpeg_note.relative_to(mixed.vault).as_posix(),
                mixed_note.relative_to(mixed.vault).as_posix(),
            }
        ]
        live_states = {"claimed", "gated", "launching", "launched"}
        if len(claimed) != 4 or any(
            row.state.value not in live_states for row in claimed
        ):
            raise AssertionError("replay did not keep one claim per image task")
        if len({row.bead_id for row in claimed}) != 4:
            raise AssertionError("replay reused a bead across image tasks")

        public_roots = _public_repositories(mixed, sidecars)
        before = _public_store_fingerprints(public_roots)

        unknown_map = dict(slug_map)
        del unknown_map[f"{SASE_SLUG}--beads"]
        _apply_mirror_visibility(mixed, unknown_map)
        unknown_png = _png_bytes((1, 2, 3))
        (image_root / "mirror-unknown.png").write_bytes(unknown_png)
        _write_area_note(
            mixed,
            relative="areas/sase-unknown.md",
            project_name=SASE_DISPLAY,
            body=(
                "# Sase Lab unknown vis\n\n"
                f"- [ ] #task unknown vis {_MIRROR_UNKNOWN} #agent\n"
                "  - ![[img/mirror-unknown.png]]\n"
            ),
        )
        _settle_dispatch(mixed, "unknown visibility")
        if _beads_with_marker(mixed, SASE_KEY, _MIRROR_UNKNOWN):
            raise AssertionError("unknown visibility drafted a public image bead")
        if _public_store_fingerprints(public_roots) != before:
            raise AssertionError("unknown visibility wrote a public store")

        # Restored visibility also re-qualifies the unknown task above: with public
        # output off, neither task may reach a public store.
        _set_allow_public(mixed, False)
        _apply_mirror_visibility(mixed, slug_map)
        refused_png = _png_bytes((9, 8, 7))
        (image_root / "mirror-refused.png").write_bytes(refused_png)
        _write_area_note(
            mixed,
            relative="areas/sase-refused.md",
            project_name=SASE_DISPLAY,
            body=(
                "# Sase Lab refused dest\n\n"
                f"- [ ] #task refused dest {_MIRROR_REFUSED} #agent\n"
                "  - ![[img/mirror-refused.png]]\n"
            ),
        )
        _settle_dispatch(mixed, "refused public destination")
        if _beads_with_marker(mixed, SASE_KEY, _MIRROR_REFUSED):
            raise AssertionError("refused destination drafted a public image bead")
        if _public_store_fingerprints(public_roots) != before:
            raise AssertionError("refused destination wrote a public store")

        mixed.assert_paths_isolated()
        return {
            "driver_mode": "privacy_mirror",
            "two_notes": True,
            "image_only": True,
            "jpeg": True,
            "public_page_raw_url": True,
            "public_cli_empty_cas": True,
            "mixed_vis_private": True,
            "second_reader": True,
            "replay_idempotent": True,
            "unknown_zero_public_writes": True,
            "refused_zero_public_writes": True,
        }
    finally:
        from sase.bead.attachments.remote_visibility import (
            set_remote_visibility_prober,
        )

        set_remote_visibility_prober(None)


__all__ = ["run_mirror_acceptance_proofs", "run_privacy_proofs"]
