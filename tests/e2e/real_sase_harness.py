"""Fresh-process fixture using source SASE, the real Bob CLI, and durable stores."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sase.bead.operation_context import local_operation_context
from sase.config import load_merged_config

from bob_sase.config import load_config
from bob_sase.journal import journal_path
from bob_sase.ledger.rows import ledger_path, lock_path
from bob_sase.sase_api import (
    SaseAgents,
    SaseBeads,
    SaseGates,
    SaseLauncher,
    SaseNotifier,
)
from bob_sase.sase_client import SaseClient
from e2e.harness import PROJECT_NAME, SETTLE, Suite
from e2e.privacy import dump_sqlite, parse_json


class _ProcessEnvironment:
    """The small ``monkeypatch`` surface ``Suite`` uses for process env setup."""

    @staticmethod
    def setenv(key: str, value: str) -> None:
        os.environ[key] = value

    @staticmethod
    def delenv(key: str, *, raising: bool = True) -> None:
        if raising and key not in os.environ:
            raise KeyError(key)
        os.environ.pop(key, None)

    @staticmethod
    def setattr(target: object, name: str, value: object) -> None:
        setattr(target, name, value)


class RealSaseWorld(Suite):
    """One disposable project, vault, source SASE process, and recorded submitter."""

    def __init__(self, world_root: Path, bob_bin: Path) -> None:
        super().__init__(world_root.parent, _ProcessEnvironment(), bob_bin)  # type: ignore[arg-type]
        if self.root.resolve() != world_root.resolve():
            raise ValueError("the test world root must end in `world`")
        self.sandbox = self.root
        self.seed_root = self.root / "seed"
        self.bare_repo = self.root / "gh_e2e-org__garden-lab.git"
        self.project_root = self.home / "projects" / "git" / "gh_e2e-org__garden-lab"
        self._beads_dir: Path | None = None
        self._operation_context: Any | None = None
        self._cli_calls: list[dict[str, Any]] = []
        self._submit_path = self.sase_home / "bob_sase" / "submit_attempts.json"
        self._submit_original: Any | None = None
        self.directory = None
        self.log_lines: list[str] = []

    @property
    def beads_dir(self) -> Path:
        if self._beads_dir is None:
            raise RuntimeError("the real bead store is not open")
        return self._beads_dir

    @property
    def submit_attempts(self) -> list[dict[str, str]]:
        try:
            data = json.loads(self._submit_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return []
        if not isinstance(data, list):
            return []
        return [dict(row) for row in data if isinstance(row, Mapping)]

    def setup(self, *, run_baseline: bool = True, enforcement: bool = False) -> None:
        """Initialize through source SASE, then optionally run its real baseline."""
        super().setup(run_baseline=False)
        self._seed_machine_identity()
        self._write_effective_config(enforcement=enforcement)
        self._create_project_checkout()
        self._register_project()
        self._initialize_bead_store()
        self._seed_private_visibility()
        self._open_adapters()
        if run_baseline:
            result = self.tick()
            if result.errors:
                raise AssertionError(
                    f"source SASE baseline tick failed: {result.errors}"
                )

    def _seed_machine_identity(self) -> None:
        """Persist the fixture host name under the sandbox SASE home."""
        self.sase_home.mkdir(parents=True, exist_ok=True)
        (self.sase_home / "machine_name").write_text("athena\n", encoding="utf-8")

    def reopen(self) -> None:
        """Reopen the existing world and its stores after a driver restart."""
        for path in (self.root, self.vault, self.home, self.sase_home):
            if not path.is_dir():
                raise FileNotFoundError(path)
        self._apply_env()
        self._set_source_environment()
        self._load_registered_project()
        self._open_store_context()
        self._seed_machine_identity()
        # The driver drops every leftover sandbox responder before its
        # ambient-PATH check, so a reopened world reinstalls its own.
        self._install_private_gh_responder()
        self._open_adapters()

    def _apply_env(self) -> None:
        super()._apply_env()
        self._set_source_environment()
        for key, value in {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "sase-bob e2e",
            "GIT_AUTHOR_EMAIL": "e2e@example.invalid",
            "GIT_COMMITTER_NAME": "sase-bob e2e",
            "GIT_COMMITTER_EMAIL": "e2e@example.invalid",
            "PYTEST_CURRENT_TEST": "e2e/real_sase_driver.py::isolated_driver",
        }.items():
            self.env[key] = value
            os.environ[key] = value

    def _set_source_environment(self) -> None:
        python_path = Path(os.path.abspath(sys.executable))
        path = os.pathsep.join((str(python_path.parent), str(self.root / "tools-bin")))
        self.env["PATH"] = path
        self.env["SASE_BIN"] = str(
            Path(os.path.abspath(sys.executable)).parent / "sase"
        )
        self.env["TMPDIR"] = str(self.root / "tmp")
        self.env["TMP"] = self.env["TMPDIR"]
        self.env["TEMP"] = self.env["TMPDIR"]
        os.environ["PATH"] = path
        os.environ["TMPDIR"] = self.env["TMPDIR"]
        os.environ["TMP"] = self.env["TMP"]
        os.environ["TEMP"] = self.env["TEMP"]

    def _write_effective_config(self, *, enforcement: bool = False) -> None:
        config_dir = self.home / ".config" / "sase"
        config_dir.mkdir(parents=True, exist_ok=True)
        raw = {
            "bob_sase": {
                "bob_bin": str(self.bob_bin),
                "allow_public": True,
                "dispatch": {"enabled": True, "settle_seconds": SETTLE},
                "enforcement": {"enabled": bool(enforcement)},
            }
        }
        (config_dir / "sase.yml").write_text(json.dumps(raw) + "\n", encoding="utf-8")

    def _create_project_checkout(self) -> None:
        self.seed_root.mkdir()
        (self.seed_root / "README.md").write_text(
            "Synthetic project for sase-bob e2e.\n", encoding="utf-8"
        )
        self._run(
            [
                "git",
                "init",
                "--quiet",
                "--bare",
                "--initial-branch=main",
                str(self.bare_repo),
            ],
            cwd=self.root,
        )
        self._run(
            ["git", "init", "--quiet", "--initial-branch=main"], cwd=self.seed_root
        )
        self._run(
            ["git", "remote", "add", "origin", str(self.bare_repo)],
            cwd=self.seed_root,
        )
        self._run(["git", "add", "README.md"], cwd=self.seed_root)
        self._run(["git", "commit", "--quiet", "-m", "fixture"], cwd=self.seed_root)
        self._run(
            ["git", "push", "--quiet", "--set-upstream", "origin", "main"],
            cwd=self.seed_root,
        )

    def _register_project(self) -> None:
        self.cli(
            "project",
            "add",
            f"git:{self.bare_repo}",
            "--no-setup",
            "--yes",
            "--name",
            PROJECT_NAME,
            cwd=self.root,
            check=True,
        )
        self._load_registered_project()
        if self.project.key == PROJECT_NAME:
            raise AssertionError(
                "the fixture project key must differ from its display name"
            )
        self._run(
            [
                "git",
                "remote",
                "set-url",
                "origin",
                "https://github.com/e2e-org/garden-lab.git",
            ],
            cwd=self.project_root,
        )

    def _load_registered_project(self) -> None:
        client = SaseClient(sase_bin=self.env["SASE_BIN"], env=self.env)
        matches = [
            project for project in client.projects() if project.answers_to(PROJECT_NAME)
        ]
        if len(matches) != 1:
            raise AssertionError(
                f"expected one registered fixture project, got {matches}"
            )
        self.project = matches[0]

    def _initialize_bead_store(self) -> None:
        self.cli("bead", "init", cwd=self.project_root, check=True)
        self._open_store_context()

    def _open_store_context(self) -> None:
        context = local_operation_context(cwd=self.project_root, require_existing=True)
        if context is None:
            raise AssertionError("source SASE did not resolve the fixture bead store")
        self._beads_dir = context.beads_dir.resolve()
        self._operation_context = context.ownership_context
        self._require_inside_sandbox(self._beads_dir)

    def _seed_private_visibility(self) -> None:
        cache = self.sase_home / "bob_sase" / "store_visibility.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "repos": {
                "e2e-org/garden-lab": {
                    "visibility": "private",
                    "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
                }
            },
        }
        cache.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        self._install_private_gh_responder()

    def _install_private_gh_responder(self) -> None:
        """Sandbox-only ``gh`` that answers the fixture's visibility probe.

        Live ``beads_store(..., fresh=True)`` skips the cache and probes
        ``gh``. Without a responder the in-tree beads store is unknown and
        image drafts hold ``image_refused``.
        """
        tools_bin = self.root / "tools-bin"
        tools_bin.mkdir(exist_ok=True)
        gh_path = tools_bin / "gh"
        gh_path.write_text(
            "\n".join(
                [
                    "#!/usr/bin/env python3",
                    "import json, sys",
                    "args = sys.argv[1:]",
                    "if (",
                    "    len(args) >= 5",
                    '    and args[0:2] == ["repo", "view"]',
                    '    and args[-2:] == ["--json", "visibility"]',
                    '    and args[2] == "e2e-org/garden-lab"',
                    "):",
                    '    print(json.dumps({"visibility": "PRIVATE"}))',
                    "    raise SystemExit(0)",
                    'print("sandbox gh refuses unexpected call", file=sys.stderr)',
                    "raise SystemExit(1)",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        gh_path.chmod(0o755)

    def _open_adapters(self) -> None:
        self.beads = SaseBeads(open_store=self._open_store)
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
            raise AssertionError("the real merged Bob dispatch config is not active")
        if block.get("bob_bin") != str(self.bob_bin):
            raise AssertionError("the real merged Bob dispatch config is not active")
        dispatch = block.get("dispatch", {})
        if not isinstance(dispatch, Mapping) or dispatch.get("enabled") is not True:
            raise AssertionError("the real merged Bob dispatch config is not active")

    def config(self) -> Any:
        return load_config()

    def answer_launch(self, gate_id: str | None = None) -> Any:
        """Answer Launch through ``answer_gate``; never run an unguarded script."""
        from bob_sase.launch_gate import LAUNCH, GateOutcome, answer_gate

        if gate_id is None:
            pending = [
                request
                for request in self.requests()
                if request.gate_request_id
                and self.gates.state(request.gate_request_id) == "pending"
            ]
            if not pending:
                raise AssertionError("no pending launch gate")
            gate_id = pending[0].gate_request_id
        if not gate_id:
            raise AssertionError("the pending request has no launch gate id")
        outcome: GateOutcome = answer_gate(
            LAUNCH,
            gate_id,
            env=self.env,
            config=self.config(),
            bob=self.bob(),
            beads=self.beads,
            gates=self.gates,
            launcher=self.launcher,
            clock=self.clock,
            wait_seconds=0.0,
        )
        self.gate_results.append(outcome)
        return outcome

    @contextmanager
    def _open_store(self, project: str) -> Iterator[tuple[Path, Path, Any]]:
        if project not in {self.project.key, self.project.name}:
            raise AssertionError(f"unexpected project store request: {project}")
        yield self.project_root, self.beads_dir, self._operation_context

    def _record_submit(
        self,
        project: str,
        bead_id: str,
        *,
        feedback: str | None = None,
        origin: str | None = None,
        before_submit: Callable[[str], None] | None = None,
    ) -> Any:
        """Record every host submit attempt and return a unique fake proc ack.

        Like the host, announce the planned proc ID before submitting it.
        """
        from sase.procs.models import COMMAND_PROC_KIND, Proc

        attempts = self.submit_attempts
        number = len(attempts) + 1
        attempt = {
            "project": project,
            "bead_id": bead_id,
            "origin": origin or "api",
            "feedback": feedback or "",
            "proc_id": f"e2e-proc-{number}",
        }
        if before_submit is not None:
            before_submit(attempt["proc_id"])
        attempts.append(attempt)
        self._submit_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._submit_path.with_suffix(".tmp")
        temp.write_text(json.dumps(attempts, sort_keys=True) + "\n", encoding="utf-8")
        temp.replace(self._submit_path)
        return Proc(
            proc_id=attempt["proc_id"],
            label=f"e2e submit {number}",
            kind=COMMAND_PROC_KIND,
            status="queued",
            command=["sase", "bead", "work", bead_id, "--yes-to-all"],
            cwd=str(self.project_root),
            origin=attempt["origin"],
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
            log_path=str(self.root / "logs" / f"{attempt['proc_id']}.log"),
            project=project,
            tags=["task", "launch"],
        )

    def _run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            env=self.env,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"{argv[0]} exited {result.returncode}: "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        return result

    def cli(
        self,
        *args: str,
        cwd: Path | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        argv = [self.env["SASE_BIN"], *args]
        result = subprocess.run(
            argv,
            cwd=cwd or self.project_root,
            capture_output=True,
            text=True,
            env=self.env,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=120,
        )
        self._cli_calls.append(
            {
                "argv": argv,
                "returncode": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f"sase {' '.join(args)} exited {result.returncode}: "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        return result

    def _require_inside_sandbox(self, path: Path) -> None:
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root.resolve()):
            raise AssertionError(f"fixture write path escaped the sandbox: {resolved}")

    def output_blobs(self, *extra: object) -> list[tuple[str, object]]:
        """Real-store surfaces: beads, returns, CLI, sqlite, gates, logs."""
        blobs = super().output_blobs(*extra)
        for issue in self.beads.issues(self.project.key):
            bead_id = str(issue.get("id") or "")
            if not bead_id:
                continue
            record = self.beads.bead(self.project.key, bead_id)
            if record is not None:
                blobs.extend(self._bead_blobs(record))
            blobs.append((f"bead.{bead_id}.issue", issue))
        for i, call in enumerate(self._cli_calls):
            blobs.append((f"cli[{i}].argv", call.get("argv")))
            stdout = str(call.get("stdout") or "")
            parsed = parse_json(stdout)
            blobs.append((f"cli[{i}].stdout", parsed if parsed is not None else stdout))
            blobs.append((f"cli[{i}].stderr", call.get("stderr") or ""))
        blobs.append(("submit", self.submit_attempts))
        from sase.bead.approved_launch import approved_launch_journal_path
        from sase.notification_gates.paths import interaction_requests_dir
        from sase.notifications.store import notifications_file_path

        journal = approved_launch_journal_path()
        if journal.is_file():
            blobs.append(("approved_launch.sqlite", dump_sqlite(journal)))
        blobs.append(("ledger.sqlite", dump_sqlite(ledger_path(self.env))))
        notify_path = notifications_file_path()
        if notify_path.is_file():
            blobs.append(("notifications", notify_path.read_text(encoding="utf-8")))
        gates_root = interaction_requests_dir()
        if gates_root.is_dir():
            for path in sorted(gates_root.rglob("*")):
                if path.is_file():
                    text = path.read_text(errors="replace")
                    parsed = parse_json(text)
                    blobs.append(
                        (
                            f"gate.file:{path.name}",
                            parsed if parsed is not None else text,
                        )
                    )
        if self.log_lines:
            blobs.append(("logging", "\n".join(self.log_lines)))
        return blobs

    def fixture_report(self) -> dict[str, Any]:
        """Run baseline, observe, settle, draft, and claim against real SASE."""
        baseline = self.ticks[-1] if self.ticks else self.tick()
        if baseline.errors:
            raise AssertionError(f"real baseline failed: {baseline.errors}")
        result = self.observe_and_settle()
        request = self.request()
        if result.errors or request.bead_id is None:
            raise AssertionError(
                f"real tagged dispatch did not settle: {result.errors}"
            )
        self.assert_joined(request)
        bead = self.beads.bead(self.project.key, request.bead_id)
        if bead is None:
            raise AssertionError("the real bridge store cannot reopen its drafted bead")
        cli_read = self.cli(
            "bead",
            "read",
            request.bead_id,
            "-r",
            "Verify the source CLI sees the bridge draft",
            "--format",
            "json",
            cwd=self.project_root,
            check=True,
        )
        cli_payload = json.loads(cli_read.stdout)
        gate_id = request.gate_request_id
        if not gate_id or self.gates.state(gate_id) != "pending":
            raise AssertionError("the real SASE launch gate is not pending")
        presentation = self.gates.presentation(gate_id)
        if not any(self.project.name in line for line in presentation):
            raise AssertionError("the real gate omitted the project display name")
        from sase.notification_gates.paths import interaction_requests_dir

        custom_requests = (interaction_requests_dir() / "custom").glob("*/request.json")
        pending_gate_ids = [
            path.parent.name
            for path in custom_requests
            if self.gates.state(path.parent.name) == "pending"
        ]
        if pending_gate_ids != [gate_id]:
            raise AssertionError(
                f"expected one pending launch gate, got {pending_gate_ids}"
            )
        if self.submit_attempts:
            raise AssertionError("a pending launch gate reached the submit boundary")
        self.assert_paths_isolated()
        return {
            "project_key": self.project.key,
            "project_name": self.project.name,
            "bead_id": bead.id,
            "task_type": bead.task_type,
            "external_ref": bead.external_ref,
            "fields": dict(bead.fields),
            "request_id": request.request_id,
            "request_digest": request.digest12,
            "cli_read_id": _find_id(cli_payload),
            "gate_id": gate_id,
            "gate_state": self.gates.state(gate_id),
            "pending_gate_count": len(pending_gate_ids),
            "gate_presentation": list(presentation),
            "submit_attempts": self.submit_attempts,
            "bob_note_count": len(self.agent_notes()),
            "tick_outcomes": [tick.outcome for tick in self.ticks],
            "resolved_paths": [
                str(path.resolve()) for path in self.resolved_write_paths()
            ],
            "cli_path": self.env["SASE_BIN"],
            "cli_call_count": len(self._cli_calls),
        }

    def resolved_write_paths(self) -> tuple[Path, ...]:
        """All fixture roots and state files used by Bob or source SASE."""
        from sase.notification_gates.paths import interaction_requests_dir

        paths = (
            self.root,
            self.home,
            self.sase_home,
            self.sandbox,
            self.vault,
            self.project_root,
            self.seed_root,
            self.bare_repo,
            self.beads_dir,
            *(
                Path(self.env[key])
                for key in (
                    "XDG_CONFIG_HOME",
                    "XDG_STATE_HOME",
                    "XDG_CACHE_HOME",
                    "TMPDIR",
                    "BOB_CONFIG_FILE",
                    "BOB_VAULT_SYNC_LOCK_FILE",
                    "BOB_VAULT_SYNC_STATE_FILE",
                    "GIT_CONFIG_GLOBAL",
                )
            ),
            self.home / ".config" / "sase" / "sase.yml",
            self.root / "tools-bin",
            self._submit_path,
            self.sase_home / "bob_sase" / "store_visibility.json",
            ledger_path(self.env),
            lock_path(self.env),
            journal_path(self.env),
            interaction_requests_dir(),
        )
        return tuple(path.resolve() for path in paths)

    def assert_paths_isolated(self) -> None:
        for path in self.resolved_write_paths():
            self._require_inside_sandbox(path)

    def close(self) -> None:
        if self._submit_original is None:
            return
        from sase.bead import task_launch

        task_launch.submit_task_launch_for_project = self._submit_original
        self._submit_original = None


def _find_id(payload: object) -> str | None:
    if isinstance(payload, Mapping):
        for key in ("id", "issue_id", "bead_id"):
            value = payload.get(key)
            if isinstance(value, str):
                return value
        issue = payload.get("issue")
        if isinstance(issue, Mapping):
            return _find_id(issue)
    return None


__all__ = ["RealSaseWorld"]
