"""Real installed research-highlights hook proofs in the mixed SASE fixture."""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any
from unittest.mock import Mock


class ResearchCaptureProof:
    """Run the installed hook filter and the real chezmoi capture script."""

    def __init__(
        self,
        mixed: Any,
        *,
        script: Path,
        url_result: str,
    ) -> None:
        if (
            not script.is_absolute()
            or not script.is_file()
            or not os.access(script, os.X_OK)
        ):
            raise AssertionError(
                f"missing executable research capture script: {script}"
            )
        if url_result not in {"success", "failure"}:
            raise AssertionError(
                f"unsupported controlled agent URL result: {url_result!r}"
            )
        self.mixed = mixed
        self.script = script.resolve()
        self.url_result = url_result
        # An empty library gives Bob's real unknown_reference response. A missing
        # ref directory is a configuration error, even on the first capture.
        (mixed.vault / "ref").mkdir(exist_ok=True)
        self.capture_bin = mixed.root / "capture-bin"
        self.capture_bin.mkdir(parents=True, exist_ok=True)
        self.bob_log = mixed.root / "capture-bob-calls.jsonl"
        self.sase_log = mixed.root / "capture-sase-calls.jsonl"
        self._write_wrappers()
        self.results: list[dict[str, Any]] = []

    def _write_wrappers(self) -> None:
        python_link = self.capture_bin / "python3"
        if not python_link.exists():
            python_link.symlink_to(Path(sys.executable).resolve())

        # Use debug Bob for lookup and flag discovery. Record the actual create
        # request at the renderer boundary so this never launches PDF tooling.
        bob_wrapper = self.capture_bin / "bob"
        bob_wrapper.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"real = {os.environ['BOB_E2E_BIN']!r}\n"
            f"log = Path({str(self.bob_log)!r})\n"
            "args = sys.argv[1:]\n"
            "with log.open('a', encoding='utf-8') as stream:\n"
            "    stream.write(json.dumps({'argv': args}) + '\\n')\n"
            "if args == ['ref', 'create', '--help'] or args[:2] == ['ref', 'show']:\n"
            "    os.execv(real, [real, *args])\n"
            "if args[:2] != ['ref', 'create']:\n"
            "    raise SystemExit('unexpected Bob hook invocation')\n",
            encoding="utf-8",
        )
        bob_wrapper.chmod(0o755)

        url = "https://agents.example.invalid/research/final"
        sase_wrapper = self.capture_bin / "sase"
        sase_wrapper.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"log = Path({str(self.sase_log)!r})\n"
            f"expected_result = {self.url_result!r}\n"
            f"url = {url!r}\n"
            "args = sys.argv[1:]\n"
            "with log.open('a', encoding='utf-8') as stream:\n"
            "    stream.write(json.dumps({'argv': args}) + '\\n')\n"
            "if len(args) != 5 or args[:2] != ['agent', 'url'] or args[3] != '--cwd':\n"
            "    print('unexpected SASE hook invocation', file=sys.stderr)\n"
            "    raise SystemExit(90)\n"
            "if expected_result == 'success':\n"
            "    print(url)\n"
            "    raise SystemExit(0)\n"
            "raise SystemExit(1)\n",
            encoding="utf-8",
        )
        sase_wrapper.chmod(0o755)

    @property
    def command(self) -> str:
        return shlex.quote(str(self.script))

    def add_researcher_draft(
        self,
        *,
        checkout: Path,
        project_file: Path,
        workspace_dir: Path,
        topic: str,
        clan: str,
    ) -> dict[str, Any]:
        rel_path = Path("202612") / f"{topic}__cdx.md"
        target = checkout / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# Synthetic researcher draft\n", encoding="utf-8")
        self.mixed._run(["git", "add", str(rel_path)], cwd=checkout)
        self.mixed._run(
            ["git", "commit", "-q", "-m", f"Publish {clan}.cdx draft"],
            cwd=checkout,
        )
        self.mixed._run(["git", "push", "-q", "origin", "main"], cwd=checkout)
        sha = self.mixed._run(["git", "rev-parse", "HEAD"], cwd=checkout).stdout.strip()
        return self.capture_commit(
            checkout=checkout,
            project_file=project_file,
            workspace_dir=workspace_dir,
            commit_sha=sha,
            agent_name=f"{clan}.cdx",
            expected_match=False,
            expected_path=rel_path.as_posix(),
        )

    def capture_published_report(
        self,
        *,
        published: dict[str, Any],
        project_file: Path,
        workspace_dir: Path,
        expected_match: bool,
    ) -> dict[str, Any]:
        return self.capture_commit(
            checkout=Path(published["checkout"]),
            project_file=project_file,
            workspace_dir=workspace_dir,
            commit_sha=str(published["commit_sha"]),
            agent_name=str(published["publisher"]),
            expected_match=expected_match,
            expected_path=str(published["relpath"]),
        )

    def capture_commit(
        self,
        *,
        checkout: Path,
        project_file: Path,
        workspace_dir: Path,
        commit_sha: str,
        agent_name: str,
        expected_match: bool,
        expected_path: str,
    ) -> dict[str, Any]:
        from sase.file_hooks.producer import (
            produce_commit_file_hooks,
            reconcile_commit_file_hooks,
        )

        previous_cwd = Path.cwd()
        try:
            assert self.mixed.sase_root is not None
            os.chdir(self.mixed.sase_root)
            spawn = Mock()
            result = produce_commit_file_hooks(
                repo_root=checkout,
                commit_sha=commit_sha,
                project_file=str(project_file),
                sidecar_role="research",
                agent_name=agent_name,
                workspace_dir=workspace_dir,
                producer="commit",
                # Persist the batch, then run it deterministically below.
                popen=spawn,
            )
            from e2e.real_sase_sandbox import SASE_DISPLAY

            if result.project != SASE_DISPLAY or result.sidecar_role != "research":
                raise AssertionError(f"wrong capture context: {result}")
            if len(result.events) != 1:
                raise AssertionError(f"expected one commit ADD: {result}")
            event = result.events[0]
            if event.get("op") != "ADD" or event.get("rel_path") != expected_path:
                raise AssertionError(f"wrong commit ADD event: {event}")
            if expected_match:
                if result.outcome != "batch_dispatched":
                    raise AssertionError(f"canonical report did not dispatch: {result}")
                if result.matched_hook_names != ("research-highlights",):
                    raise AssertionError(f"unexpected hook matches: {result}")
                spawn.assert_called_once()
            else:
                spawn.assert_not_called()
                if result.outcome != "no_match" or result.matched_hook_names:
                    raise AssertionError(f"excluded commit matched a hook: {result}")
                if result.batch_path is not None:
                    raise AssertionError(f"excluded commit created a batch: {result}")
                entry = {
                    "commit_sha": commit_sha,
                    "agent_name": agent_name,
                    "rel_path": expected_path,
                    "outcome": result.outcome,
                    "matched_adds": 0,
                    "captures": 0,
                }
                self.results.append(entry)
                return entry

            assert result.batch_path is not None
            batch_path = Path(result.batch_path)
            batch = json.loads(batch_path.read_text(encoding="utf-8"))
            runs = batch.get("runs")
            if not isinstance(runs, list) or len(runs) != 1:
                raise AssertionError(f"expected one persisted hook run: {batch}")
            run = runs[0]
            if (
                run.get("agent_name") != agent_name
                or run.get("rel_path") != expected_path
                or run.get("op") != "ADD"
                or run.get("hook_name") != "research-highlights"
                or run.get("source_layer") != "user"
                or run.get("command") != self.command
            ):
                raise AssertionError(f"unexpected capture batch: {run}")

            replay = reconcile_commit_file_hooks(
                repo_root=checkout,
                commit_sha=commit_sha,
                project_file=str(project_file),
                sidecar_role="research",
                agent_name=agent_name,
                workspace_dir=workspace_dir,
                popen=spawn,
            )
            spawn.assert_called_once()
            if (
                replay.outcome != "batch_already_present"
                or replay.batch_path != result.batch_path
            ):
                raise AssertionError(
                    f"finalizer replay did not reuse the batch: {replay}"
                )

            old_path = os.environ.get("PATH")
            os.environ["PATH"] = str(self.capture_bin)
            try:
                from sase.file_hooks.runner import execute_batch

                if execute_batch(batch_path) != 0:
                    raise AssertionError(f"capture batch failed: {batch_path}")
                calls_after_first = self._bob_calls()
                if execute_batch(batch_path) != 0:
                    raise AssertionError(f"capture batch replay failed: {batch_path}")
                calls_after_replay = self._bob_calls()
            finally:
                if old_path is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = old_path

            if calls_after_replay != calls_after_first:
                raise AssertionError("finished capture batch invoked Bob on replay")
            finished = json.loads(batch_path.read_text(encoding="utf-8"))
            final_run = finished["runs"][0]
            if final_run.get("status") != "finished" or final_run.get("exit_code") != 0:
                raise AssertionError(f"capture script failed: {final_run}")
            creates = [
                call["argv"]
                for call in calls_after_first
                if call.get("argv", [])[:2] == ["ref", "create"]
                and "--help" not in call.get("argv", [])
            ]
            if len(creates) != 1:
                raise AssertionError(f"expected one Bob ref create call, got {creates}")
            if not any(
                call.get("argv") == ["ref", "create", "--help"]
                for call in calls_after_first
            ):
                raise AssertionError("capture script did not probe debug Bob help")
            entry = {
                "commit_sha": commit_sha,
                "agent_name": run["agent_name"],
                "agent_url": run["agent_url"],
                "rel_path": run["rel_path"],
                "outcome": result.outcome,
                "matched_adds": len(runs),
                "captures": len(creates),
                "batch_id": result.batch_id,
                "replay_outcome": replay.outcome,
                "execute_exit": final_run.get("exit_code"),
                "bob_calls": calls_after_first,
                "ref_create_args": creates,
                "agent_url_calls": self._sase_calls(),
                "bob_ref_count_after_replay": len(calls_after_replay),
            }
            self.results.append(entry)
            return entry
        finally:
            os.chdir(previous_cwd)

    def _bob_calls(self) -> list[dict[str, Any]]:
        return self._read_jsonl(self.bob_log)

    def _sase_calls(self) -> list[dict[str, Any]]:
        return self._read_jsonl(self.sase_log)

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        return [
            json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
        ]

    def report(
        self,
        *,
        mixed: Any,
        linker: bool,
        lead_name: str,
        bead_id: str,
        canonical_report_artifact: str,
    ) -> dict[str, Any]:
        from sase.file_hooks.audit import list_file_hook_audits

        from e2e.real_sase_sandbox import SASE_DISPLAY

        audits = [
            audit for audit in list_file_hook_audits() if audit.project == SASE_DISPLAY
        ]
        artifact_audits = [audit for audit in audits if audit.producer == "artifact"]
        if any(audit.outcome != "no_match" for audit in artifact_audits):
            raise AssertionError(
                f"artifact creation matched a commit hook: {artifact_audits}"
            )
        expected_artifacts = 2 if linker else 1
        if len(artifact_audits) != expected_artifacts:
            raise AssertionError(
                f"expected {expected_artifacts} artifact no-match audits, "
                f"got {artifact_audits}"
            )

        successful = [row for row in self.results if row["captures"] == 1]
        if len(successful) != 1:
            raise AssertionError(f"expected one canonical capture, got {self.results}")
        create_args = successful[0]["ref_create_args"][0]
        expected_credit = (
            lead_name
            if (not linker or self.url_result == "success")
            else (f"{lead_name.rsplit('.', 1)[0]}.linker")
        )
        try:
            credit_index = create_args.index("-g") + 1
        except ValueError as exc:
            raise AssertionError(
                f"capture omitted producer credit: {create_args}"
            ) from exc
        if create_args[credit_index] != expected_credit:
            raise AssertionError(
                f"capture credit {create_args[credit_index]!r} != {expected_credit!r}"
            )
        url_calls = self._sase_calls()
        if linker:
            if len(url_calls) != 1:
                raise AssertionError(f"expected one lead URL lookup: {url_calls}")
            args = url_calls[0].get("argv")
            if (
                not isinstance(args, list)
                or len(args) != 5
                or args[:3] != ["agent", "url", lead_name]
                or args[3] != "--cwd"
            ):
                raise AssertionError(f"unexpected agent URL lookup command: {args}")
            if self.url_result == "success" and (
                "-u" not in create_args
                or create_args[create_args.index("-u") + 1]
                != "https://agents.example.invalid/research/final"
            ):
                raise AssertionError(
                    f"successful lookup URL was not credited: {create_args}"
                )
        elif url_calls:
            raise AssertionError(
                f"default lead capture should not look up a URL: {url_calls}"
            )

        note = mixed.bob().show_agent(bead_id)
        if note.report_artifact != canonical_report_artifact:
            raise AssertionError(
                "file-hook capture changed the Agent Note report identity: "
                f"{note.report_artifact!r} != {canonical_report_artifact!r}"
            )

        return {
            "script": str(self.script),
            "hook_only_path": str(self.capture_bin),
            "hook_results": self.results,
            "artifact_audits": [
                {"outcome": audit.outcome, "events": list(audit.events)}
                for audit in artifact_audits
            ],
            "url_result": self.url_result,
            "bob_calls": self._bob_calls(),
            "sase_calls": url_calls,
            "canonical_publisher": successful[0]["agent_name"],
            "agent_note_report_identity": note.report_artifact,
        }


def run_capture_driver(world_root: Path, bob_bin: Path) -> tuple[dict[str, Any], Any]:
    """Run a complete research flow with the installed capture hook enabled."""
    raw_script = os.environ.get("BOB_E2E_RESEARCH_CAPTURE", "").strip()
    if not raw_script:
        raise AssertionError(
            "BOB_E2E_RESEARCH_CAPTURE is required for the explicit capture e2e lane"
        )
    script = Path(raw_script)
    if (
        not script.is_absolute()
        or not script.is_file()
        or not os.access(script, os.X_OK)
    ):
        raise AssertionError(
            "BOB_E2E_RESEARCH_CAPTURE must name the executable chezmoi "
            f"capture script, got {raw_script!r}"
        )

    scenario = os.environ.get("E2E_RESEARCH_SCENARIO", "capture_default").strip()
    scenarios = {
        "capture_default": (False, "failure"),
        "capture_linker_url_success": (True, "success"),
        "capture_linker_url_failure": (True, "failure"),
    }
    try:
        linker, url_result = scenarios[scenario]
    except KeyError as exc:
        raise ValueError(f"unknown capture scenario: {scenario!r}") from exc

    from e2e.real_sase_research import run_delivery_scenario

    return run_delivery_scenario(
        world_root,
        bob_bin,
        authority="approved",
        linker=linker,
        capture_script=script,
        capture_url_result=url_result,
    )


__all__ = ["ResearchCaptureProof", "run_capture_driver"]
