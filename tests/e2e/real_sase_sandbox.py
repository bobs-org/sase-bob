"""Isolated mixed-mode driver: private body and public sase projects.

This module extends the source-backed e2e fixture with an opt-in two-project
family. It reuses the tick, clock, gate, handoff and journal helpers from
``RealSaseWorld`` and leaves reusable scenario helpers for the research, plan
and privacy phases. Parent pytest processes must not import it: it loads SASE.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from e2e.real_sase_harness import RealSaseWorld

BODY_DISPLAY = "Body Lab"
BODY_KEY = "gh_e2e-org__body-lab"
BODY_SLUG = "e2e-org/body-lab"
SASE_DISPLAY = "Sase Lab"
SASE_KEY = "gh_e2e-org__sase-lab"
SASE_SLUG = "e2e-org/sase-lab"

STORES = ("beads", "plans", "research", "agents", "primary")
SIDECAR_ROLES = ("plans", "beads", "research", "agents")

# Default per-store visibility for the mixed fixture: every body store is
# private, every sase store is public. Tests may override single entries
# through E2E_SANDBOX_VISIBILITY_JSON without touching the responder.
DEFAULT_VISIBILITY: dict[tuple[str, str], str] = {
    (BODY_KEY, store): "private" for store in STORES
}
DEFAULT_VISIBILITY.update({(SASE_KEY, store): "public" for store in STORES})

EXPECTED_GH_CALLS = (
    f"repo view {BODY_SLUG} --json visibility",
    f"repo view {SASE_SLUG} --json visibility",
)


def _visibility_overrides() -> dict[tuple[str, str], str]:
    raw = os.environ.get("E2E_SANDBOX_VISIBILITY_JSON", "").strip()
    if not raw:
        return dict(DEFAULT_VISIBILITY)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"E2E_SANDBOX_VISIBILITY_JSON is not JSON: {exc}") from exc
    if not isinstance(data, Mapping):
        raise AssertionError("E2E_SANDBOX_VISIBILITY_JSON must be an object")
    overrides = dict(DEFAULT_VISIBILITY)
    for key, value in data.items():
        if not isinstance(key, str) or "/" not in key:
            raise AssertionError(f"bad visibility override key: {key!r}")
        project, _, store = key.partition("/")
        if value not in ("private", "public", "unknown"):
            raise AssertionError(f"bad visibility override value: {value!r}")
        overrides[(project, store)] = value
    return overrides


class MixedSaseWorld(RealSaseWorld):
    """Two-project variant of the source-backed world.

    The original single-project garden fixture stays untouched for the
    default driver modes. This subclass builds distinct synthetic ``body``
    (private) and ``sase`` (public) projects, each with a real local primary,
    bead store and separate operation contexts, and resolves by project,
    including on reopen.
    """

    def __init__(self, world_root: Path, bob_bin: Path) -> None:
        super().__init__(world_root, bob_bin)
        self.body_key = BODY_KEY
        self.body_name = BODY_DISPLAY
        self.sase_key = SASE_KEY
        self.sase_name = SASE_DISPLAY
        self.body_root: Path | None = None
        self.sase_root: Path | None = None
        self.body_bare: Path | None = None
        self.sase_bare: Path | None = None
        self.body_beads_dir: Path | None = None
        self.sase_beads_dir: Path | None = None
        self.body_context: Any | None = None
        self.sase_context: Any | None = None
        self.body_op: Any | None = None
        self.sase_op: Any | None = None
        self._launch_captures: list[dict[str, Any]] = []
        self._cli_streams: list[dict[str, Any]] = []
        self.visibility_overrides = _visibility_overrides()

    def setup_mixed(self, *, enforcement: bool = True) -> None:
        """Build the dual-project fixture. Baseline runs before any tag."""
        from e2e.harness import Suite

        Suite.setup(self, run_baseline=False)
        self._seed_machine_identity()
        self._write_mixed_config(enforcement=enforcement)
        self._create_mixed_checkouts()
        self._register_mixed_projects()
        self._initialize_mixed_bead_stores()
        self._seed_mixed_visibility()
        self._install_gh_responder()
        self._open_mixed_adapters()
        # Baseline before tagging: one clean tick with no tags.
        baseline = self.tick()
        if baseline.errors:
            raise AssertionError(
                f"mixed sandbox baseline tick failed: {baseline.errors}"
            )
        if self.submit_attempts:
            raise AssertionError("baseline tick reached the submit boundary")

    def reopen_mixed(self) -> None:
        """Reopen both stores after a driver restart."""
        for path in (self.root, self.vault, self.home, self.sase_home):
            if not path.is_dir():
                raise FileNotFoundError(path)
        self._apply_env()
        self._set_source_environment()
        self._load_mixed_projects()
        self._open_mixed_store_contexts()
        self._seed_machine_identity()
        self._install_gh_responder()
        self._open_mixed_adapters()

    def _write_mixed_config(
        self,
        *,
        enforcement: bool = True,
        research_linker: bool = False,
        capture_command: str | None = None,
    ) -> None:
        config_dir = self.home / ".config" / "sase"
        config_dir.mkdir(parents=True, exist_ok=True)
        raw: dict[str, Any] = {
            "bob_sase": {
                "bob_bin": str(self.bob_bin),
                "allow_public": True,
                "routes": {},
                "private_sources": ["body"],
                "dispatch": {"enabled": True, "settle_seconds": 60},
                "enforcement": {"enabled": bool(enforcement)},
                "modes": {"plan": True, "research": True},
                "research": {"linker": bool(research_linker)},
                "writer": "athena",
                "approved_launch": {"enabled": True},
            }
        }
        if capture_command is not None:
            # Chezmoi installs this in the user's config. A checkout-local command
            # would require a separate interactive trust acknowledgment.
            raw["file_hooks"] = [
                {
                    "use": "sase-research-artifacts@research-highlights",
                    "command": capture_command,
                }
            ]
        (config_dir / "sase.yml").write_text(json.dumps(raw) + "\n", encoding="utf-8")

    def configure_research(
        self, *, linker: bool, capture_command: str | None = None
    ) -> None:
        """Configure research delivery and optional capture in this sandbox."""
        self._write_mixed_config(
            research_linker=linker,
            capture_command=capture_command,
        )

    def _create_mixed_checkouts(self) -> None:
        self.seed_root.mkdir(exist_ok=True)
        for stem, slug in ((BODY_KEY, "body-lab"), (SASE_KEY, "sase-lab")):
            bare = self.root / f"{stem}.git"
            seed = self.seed_root / slug
            seed.mkdir(parents=True, exist_ok=True)
            (seed / "README.md").write_text(
                f"Synthetic project for {slug}.\n", encoding="utf-8"
            )
            self._run(
                [
                    "git",
                    "init",
                    "--quiet",
                    "--bare",
                    "--initial-branch=main",
                    str(bare),
                ],
                cwd=self.root,
            )
            self._run(["git", "init", "--quiet", "--initial-branch=main"], cwd=seed)
            self._run(["git", "remote", "add", "origin", str(bare)], cwd=seed)
            self._run(["git", "add", "README.md"], cwd=seed)
            self._run(["git", "commit", "--quiet", "-m", "fixture"], cwd=seed)
            self._run(
                ["git", "push", "--quiet", "--set-upstream", "origin", "main"],
                cwd=seed,
            )
            if stem == BODY_KEY:
                self.body_bare = bare
            else:
                self.sase_bare = bare

    def _register_mixed_projects(self) -> None:
        from bob_sase.sase_client import SaseClient

        for bare, display, _slug in (
            (self.body_bare, self.body_name, "body-lab"),
            (self.sase_bare, self.sase_name, "sase-lab"),
        ):
            assert bare is not None
            self.cli(
                "project",
                "add",
                f"git:{bare}",
                "--no-setup",
                "--yes",
                "--name",
                display,
                cwd=self.root,
                check=True,
            )
        client = SaseClient(sase_bin=self.env["SASE_BIN"], env=self.env)
        found = {project.name: project for project in client.projects()}
        for display in (self.body_name, self.sase_name):
            if display not in found:
                raise AssertionError(f"missing registered fixture project {display}")
        body = found[self.body_name]
        sase = found[self.sase_name]
        if body.key == body.name or sase.key == sase.name:
            raise AssertionError("fixture project key must differ from display name")
        if body.key != BODY_KEY or sase.key != SASE_KEY:
            raise AssertionError(
                f"unexpected mixed project keys: {body.key!r} {sase.key!r}"
            )
        self.project = body
        # Keep Git local: origins stay pointed at the fixture bare repos.
        # Inventory still carries synthetic GitHub slugs through the
        # gh_-prefixed project keys (owner/repo derived from the key).
        body_root = self._project_root_for(body.key)
        sase_root = self._project_root_for(sase.key)
        if body_root == sase_root:
            raise AssertionError("mixed project checkouts are not disjoint")
        self.body_root = body_root
        self.sase_root = sase_root
        self.project_root = self.body_root

    def _project_root_for(self, key: str) -> Path:
        from sase.running_field import get_workspace_directory
        from sase.workspace_provider.store import PRIMARY_WORKSPACE_NUM

        primary = Path(get_workspace_directory(key, PRIMARY_WORKSPACE_NUM)).expanduser()
        if not primary.is_dir():
            raise AssertionError(f"primary workspace is missing for {key}")
        self._require_inside_sandbox(primary)
        return primary.resolve()

    def _load_mixed_projects(self) -> None:
        from bob_sase.sase_client import SaseClient

        client = SaseClient(sase_bin=self.env["SASE_BIN"], env=self.env)
        found = {project.name: project for project in client.projects()}
        body = found.get(self.body_name)
        sase = found.get(self.sase_name)
        if body is None or sase is None:
            raise AssertionError("mixed fixture projects did not survive reopen")
        self.project = body
        self.body_root = self._project_root_for(body.key)
        self.sase_root = self._project_root_for(sase.key)
        self.project_root = self.body_root

    def _initialize_mixed_bead_stores(self) -> None:
        assert self.body_root is not None and self.sase_root is not None
        for root in (self.body_root, self.sase_root):
            self.cli("bead", "init", cwd=root, check=True)
        self._open_mixed_store_contexts()

    def _open_mixed_store_contexts(self) -> None:
        from sase.bead.operation_context import resolve_operation_context_for_project

        assert self.body_root is not None and self.sase_root is not None
        body_ctx = resolve_operation_context_for_project(BODY_KEY)
        sase_ctx = resolve_operation_context_for_project(SASE_KEY)
        self.body_beads_dir = body_ctx.beads_dir.resolve()
        self.sase_beads_dir = sase_ctx.beads_dir.resolve()
        self.body_op = body_ctx
        self.sase_op = sase_ctx
        self.body_context = body_ctx.ownership_context
        self.sase_context = sase_ctx.ownership_context
        self._beads_dir = self.body_beads_dir
        self._operation_context = self.body_context
        for path in (self.body_beads_dir, self.sase_beads_dir):
            self._require_inside_sandbox(path)
        if self.body_beads_dir == self.sase_beads_dir:
            raise AssertionError("mixed bead stores are not disjoint")
        if body_ctx.project_key == sase_ctx.project_key:
            raise AssertionError("mixed operation contexts are not separate")

    def _seed_mixed_visibility(self) -> None:
        cache = self.sase_home / "bob_sase" / "store_visibility.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC).isoformat(timespec="seconds")
        payload = {
            "schema_version": 1,
            "repos": {
                BODY_SLUG: {"visibility": "private", "checked_at": now},
                SASE_SLUG: {"visibility": "public", "checked_at": now},
            },
        }
        cache.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")

    def _install_gh_responder(self) -> None:
        """Sandbox-only gh: answers expected visibility calls, logs, no forward."""
        tools_bin = self.root / "tools-bin"
        tools_bin.mkdir(exist_ok=True)
        gh_path = tools_bin / "gh"
        log_path = self.root / "gh_queries.jsonl"
        body_slug = BODY_SLUG
        sase_slug = SASE_SLUG
        script = f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
log = Path({str(log_path)!r})
args = sys.argv[1:]
entry = {{"argv": args}}
log.parent.mkdir(parents=True, exist_ok=True)
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry, sort_keys=True) + "\\n")
wanted = ["repo", "view"]
if len(args) == 5 and args[0:2] == wanted and args[3:5] == ["--json", "visibility"]:
    slug = args[2]
    if slug == {body_slug!r}:
        print(json.dumps({{"visibility": "PRIVATE"}}))
        raise SystemExit(0)
    if slug == {sase_slug!r}:
        print(json.dumps({{"visibility": "PUBLIC"}}))
        raise SystemExit(0)
print("sandbox gh refuses unexpected call", file=sys.stderr)
raise SystemExit(1)
"""
        gh_path.write_text(script, encoding="utf-8")
        gh_path.chmod(0o755)

    def gh_query_log(self) -> list[dict[str, Any]]:
        log_path = self.root / "gh_queries.jsonl"
        try:
            lines = log_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            if line.strip():
                out.append(json.loads(line))
        return out

    def _open_mixed_adapters(self) -> None:
        from sase.config import load_merged_config

        from bob_sase.sase_api import (
            SaseAgents,
            SaseBeads,
            SaseGates,
            SaseLauncher,
            SaseNotifier,
        )

        self.beads = SaseBeads(open_store=self._open_mixed_store)
        self.gates = SaseGates()
        self.launcher = SaseLauncher()
        self.agents = SaseAgents()
        self.notifier = SaseNotifier()
        from sase.bead import task_launch

        if self._submit_original is None:
            self._submit_original = task_launch.submit_task_launch_for_project
        task_launch.submit_task_launch_for_project = self._record_submit
        merged = load_merged_config()
        block = merged.get("bob_sase")
        if not isinstance(block, Mapping):
            raise AssertionError("mixed Bob dispatch config is not active")
        if block.get("bob_bin") != str(self.bob_bin):
            raise AssertionError("mixed Bob dispatch config is not active")
        dispatch = block.get("dispatch", {})
        from collections.abc import Mapping as _Mapping

        if not isinstance(dispatch, _Mapping) or dispatch.get("enabled") is not True:
            raise AssertionError("mixed Bob dispatch config is not active")

    @contextmanager
    def _open_mixed_store(self, project: str) -> Iterator[tuple[Path, Path, Any]]:
        if self.body_root is None or self.sase_root is None:
            raise AssertionError("mixed stores are not open")
        mapping = {
            BODY_KEY: (self.body_root, self.body_beads_dir, self.body_context),
            BODY_DISPLAY: (self.body_root, self.body_beads_dir, self.body_context),
            SASE_KEY: (self.sase_root, self.sase_beads_dir, self.sase_context),
            SASE_DISPLAY: (self.sase_root, self.sase_beads_dir, self.sase_context),
        }
        if project not in mapping:
            raise AssertionError(f"unexpected mixed project store request: {project}")
        root, beads_dir, context = mapping[project]
        if beads_dir is None or context is None:
            raise AssertionError(
                f"mixed store not initialized for {project}: "
                f"beads_dir={beads_dir!r} context={context!r} "
                f"keys={sorted(mapping)!r}"
            )
        yield root, beads_dir, context

    @contextmanager
    def _open_store(self, project: str) -> Iterator[tuple[Path, Path, Any]]:
        with self._open_mixed_store(project) as value:
            yield value

    def visibility_for(
        self, project_key: str, store: str, *, fresh: bool = False
    ) -> Any:
        """Resolve one store through the sandbox responder plus overrides."""
        from bob_sase.sase_client import SaseClient
        from bob_sase.visibility import VisibilityResolver

        override = self.visibility_overrides.get((project_key, store))
        client = SaseClient(sase_bin=self.env["SASE_BIN"], env=self.env)
        projects = {project.key: project for project in client.projects()}
        project = projects.get(project_key)
        if project is None:
            raise AssertionError(f"unknown mixed project {project_key}")
        resolver = VisibilityResolver(client.repos(), env=self.env)
        resolved = resolver.for_store(project, store, fresh=fresh)
        if override is not None and resolved.visibility != override:
            from bob_sase.visibility import StoreVisibility

            return StoreVisibility(
                resolved.repo, override, resolved.source, resolved.detail
            )
        return resolved

    def cli_capture(self, *args: str, cwd: Path | None = None) -> Any:
        """Run a source CLI command and keep raw streams separate."""
        result = self.cli(*args, cwd=cwd or self.project_root)
        self._cli_streams.append(
            {
                "argv": list(args),
                "returncode": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }
        )
        return result

    def exercise_launch_boundary(
        self, project_key: str, bead_id: str
    ) -> dict[str, Any]:
        """Replay one recorded submit through the real task handler.

        The real ``submit_task_launch_for_project`` runs (blockers, lease,
        argv) while ``submit_via_lease`` is intercepted so no agent spawns.
        The intercepted ack reuses the recorded proc id, proving matching
        acknowledgements without a second durable submission.
        """
        from sase.bead import task_launch
        from sase.workspace_provider import lease as lease_module

        recorded = [row for row in self.submit_attempts if row["bead_id"] == bead_id]
        if not recorded:
            raise AssertionError(f"no recorded submit for {bead_id}")
        expected_proc = recorded[0]["proc_id"]
        original_submit = self._submit_original
        if original_submit is None:
            raise AssertionError("original task-launch submit is missing")
        real_via_lease = lease_module.submit_via_lease
        captured: dict[str, Any] = {}

        def _intercept(request: Any, lease: Any) -> Any:
            from sase.procs.models import COMMAND_PROC_KIND, Proc

            captured["argv"] = list(request.argv)
            captured["cwd"] = str(request.cwd)
            captured["project"] = request.project
            captured["label"] = request.label
            captured["tags"] = list(request.tags or [])
            captured["lease_checkout"] = str(lease.checkout_dir)
            captured["env_keys"] = (
                sorted((request.env or {}).keys())
                if getattr(request, "env", None)
                else []
            )
            return Proc(
                proc_id=expected_proc,
                label=request.label,
                kind=COMMAND_PROC_KIND,
                status="queued",
                command=list(request.argv),
                cwd=str(request.cwd),
                origin=request.origin,
                created_at=datetime.now(UTC).isoformat(timespec="seconds"),
                log_path=str(self.root / "logs" / f"{expected_proc}.log"),
                project=request.project,
                tags=list(request.tags or []),
            )

        task_launch.submit_task_launch_for_project = original_submit
        lease_module.submit_via_lease = _intercept  # type: ignore[assignment]
        try:
            proc = original_submit(project_key, bead_id, origin="api")
        finally:
            lease_module.submit_via_lease = real_via_lease
            task_launch.submit_task_launch_for_project = self._record_submit
        if proc.proc_id != expected_proc:
            raise AssertionError("launch boundary ack does not match recorded submit")
        if captured.get("project") != project_key:
            raise AssertionError("launch boundary ran for the wrong project")
        if not any(str(part) == bead_id for part in captured.get("argv", [])):
            raise AssertionError("launch boundary argv omits the bead id")
        self._launch_captures.append(
            {"bead_id": bead_id, "proc_id": proc.proc_id, "request": captured}
        )
        after = [row for row in self.submit_attempts if row["bead_id"] == bead_id]
        if len(after) != 1:
            raise AssertionError(
                "replay through the real handler must not duplicate submits"
            )
        return {"proc_id": proc.proc_id, "request": captured}

    def resolved_write_paths(self) -> tuple[Path, ...]:
        base = super().resolved_write_paths()
        extra: list[Path] = []
        for attr in ("body_root", "sase_root", "body_bare", "sase_bare"):
            value = getattr(self, attr, None)
            if isinstance(value, Path):
                extra.append(value.resolve())
        for attr in ("body_beads_dir", "sase_beads_dir"):
            value = getattr(self, attr, None)
            if isinstance(value, Path):
                extra.append(value.resolve())
        extra.append((self.root / "gh_queries.jsonl").resolve())
        extra.append((self.root / "tools-bin" / "gh").resolve())
        return tuple(dict.fromkeys((*base, *extra)))

    def mixed_report(self) -> dict[str, Any]:
        """Baseline, inventory, visibility, isolation and direct dispatch."""
        from bob_sase.sase_api import BeadDraft
        from bob_sase.sase_client import SaseClient

        client = SaseClient(sase_bin=self.env["SASE_BIN"], env=self.env)
        projects = {project.key: project for project in client.projects()}
        body = projects.get(BODY_KEY)
        sase = projects.get(SASE_KEY)
        if body is None or sase is None:
            raise AssertionError("mixed CLI inventory is missing a project")
        repos = client.repos()
        repo_names = sorted(
            {repo.name for repo in repos if repo.project_key in (BODY_KEY, SASE_KEY)}
        )
        # Direct control: one drafted bead per project, private prompt stays private.
        from bob_sase.task_types import bob_task_fields

        body_draft = self.beads.draft(
            BODY_KEY,
            "bob:e2e:sandbox-body-1",
            BeadDraft(
                title="Sandbox body task",
                description="Private body prompt for sandbox.",
                external_ref="bob:e2e:sandbox-body-1",
                fields=bob_task_fields(
                    request_digest="a1b2c3d4e5f6", generation=1, mode="direct"
                ),
            ),
        )
        sase_draft = self.beads.draft(
            SASE_KEY,
            "bob:e2e:sandbox-sase-1",
            BeadDraft(
                title="Sandbox sase task",
                description="Public sase prompt for sandbox.",
                external_ref="bob:e2e:sandbox-sase-1",
                fields=bob_task_fields(
                    request_digest="f6e5d4c3b2a1", generation=1, mode="direct"
                ),
            ),
        )
        if body_draft.created is None or sase_draft.created is None:
            raise AssertionError("mixed direct drafts did not create beads")
        body_bead_id = str(body_draft.created.id)
        sase_bead_id = str(sase_draft.created.id)
        if self.beads.bead(BODY_KEY, body_bead_id) is None:
            raise AssertionError("body store cannot reopen its drafted bead")
        if self.beads.bead(SASE_KEY, sase_bead_id) is None:
            raise AssertionError("sase store cannot reopen its drafted bead")
        # Raw CLI streams stay separate from submit records.
        body_read = self.cli_capture(
            "bead", "read", body_bead_id, "-r", "Sandbox body readback"
        )
        sase_read = self.cli_capture(
            "bead", "read", sase_bead_id, "-r", "Sandbox sase readback"
        )
        if body_read.returncode != 0 or sase_read.returncode != 0:
            raise AssertionError("mixed CLI readback failed")
        if "Sandbox body task" not in body_read.stdout:
            raise AssertionError("body CLI readback omitted its private prompt")
        if "Sandbox sase task" not in sase_read.stdout:
            raise AssertionError("sase CLI readback omitted its prompt")
        # Visibility: both routes with a direct control, including durable readback.
        visibility: dict[str, dict[str, Any]] = {}
        for key, store in (
            (BODY_KEY, "primary"),
            (BODY_KEY, "beads"),
            (SASE_KEY, "primary"),
            (SASE_KEY, "beads"),
        ):
            resolved = self.visibility_for(key, store, fresh=True)
            visibility[f"{key}/{store}"] = {
                "visibility": resolved.visibility,
                "source": resolved.source,
                "repo": resolved.repo,
            }
        if visibility[f"{BODY_KEY}/primary"]["visibility"] != "private":
            raise AssertionError("body route is not private")
        if visibility[f"{SASE_KEY}/primary"]["visibility"] != "public":
            raise AssertionError("sase route is not public")
        queries_before = len(self.gh_query_log())
        reread = self.visibility_for(BODY_KEY, "beads", fresh=False)
        if reread.visibility != "private":
            raise AssertionError("durable visibility readback failed")
        # Direct dispatch seam: one recorded submit, one isolated real replay.
        ack = self.launcher.submit(BODY_KEY, body_bead_id)
        if not ack.proc_id:
            raise AssertionError("direct dispatch recorded no acknowledgement")
        boundary = self.exercise_launch_boundary(BODY_KEY, body_bead_id)
        self.assert_paths_isolated()
        assert self.body_beads_dir is not None and self.sase_beads_dir is not None
        assert self.body_root is not None and self.sase_root is not None
        return {
            "body_key": BODY_KEY,
            "body_name": self.body_name,
            "sase_key": SASE_KEY,
            "sase_name": self.sase_name,
            "body_bead": body_bead_id,
            "sase_bead": sase_bead_id,
            "repo_names": repo_names,
            "visibility": visibility,
            "gh_queries": self.gh_query_log(),
            "gh_query_count_before_reread": queries_before,
            "submit_attempts": self.submit_attempts,
            "launch_ack": ack.proc_id,
            "launch_boundary": boundary,
            "cli_stream_count": len(self._cli_streams),
            "body_beads_dir": str(self.body_beads_dir.resolve()),
            "sase_beads_dir": str(self.sase_beads_dir.resolve()),
            "body_root": str(self.body_root.resolve()),
            "sase_root": str(self.sase_root.resolve()),
            "roots_disjoint": self.body_root.resolve() != self.sase_root.resolve(),
            "stores_disjoint": self.body_beads_dir.resolve()
            != self.sase_beads_dir.resolve(),
            "resolved_paths": [str(path) for path in self.resolved_write_paths()],
        }


def run_sandbox_proofs(world: MixedSaseWorld) -> dict[str, Any]:
    """Build the mixed fixture and prove isolation plus direct dispatch."""
    world.setup_mixed(enforcement=True)
    report = world.mixed_report()
    world.assert_paths_isolated()
    return report


def run_sandbox_reopen_check(world: MixedSaseWorld) -> dict[str, Any]:
    """Prove durable mixed state across a driver restart."""
    world.reopen_mixed()
    from bob_sase.sase_client import SaseClient

    client = SaseClient(sase_bin=world.env["SASE_BIN"], env=world.env)
    keys = sorted(project.key for project in client.projects())
    if BODY_KEY not in keys or SASE_KEY not in keys:
        raise AssertionError("mixed projects did not survive reopen")
    world.assert_paths_isolated()
    return {
        "project_keys": keys,
        "submit_attempts": world.submit_attempts,
        "resolved_paths": [str(path) for path in world.resolved_write_paths()],
    }


__all__ = [
    "BODY_DISPLAY",
    "BODY_KEY",
    "BODY_SLUG",
    "DEFAULT_VISIBILITY",
    "EXPECTED_GH_CALLS",
    "SASE_DISPLAY",
    "SASE_KEY",
    "SASE_SLUG",
    "STORES",
    "MixedSaseWorld",
    "run_sandbox_proofs",
    "run_sandbox_reopen_check",
]
