"""Fake ``bob``, ``sase``, and ``gh`` executables that replay recorded output.

:class:`FakeCli` writes a small Python script named after the tool into a temp
``bin/`` directory and prepends that directory to ``PATH``. The script reads
a scenario file of argv-prefix rules (the most specific rule wins), prints
the matching rule's stdout and stderr, exits with its code, and appends every
invocation to a JSONL log so tests can assert the exact argv bob-sase sent.
The scenario and log paths are baked into the script, so several fakes can
share one ``PATH``.

No rule matches -> the script behaves like a CLI without that subcommand: it
prints clap's ``unrecognized subcommand`` error and exits 2.

:class:`FakeBob` is the ``bob`` fake, with presets for a modern and a legacy
bob.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Self

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "bob"

MODERN_VERSION = "bob 0.10.0"
LEGACY_VERSION = "bob 0.9.0+24.g2f5437d"

_SCRIPT = r"""#!{python}
import json
import os
import sys
import time

argv = sys.argv[1:]
entry = {{"argv": argv, "bob_dir": os.environ.get("BOB_DIR")}}
if "--evidence-json" in argv:
    ref = argv[argv.index("--evidence-json") + 1]
    if ref.startswith("@"):
        with open(ref[1:], encoding="utf-8") as handle:
            entry["evidence"] = json.load(handle)
with open({log_path!r}, "a", encoding="utf-8") as log:
    log.write(json.dumps(entry) + "\n")

with open({scenario_path!r}, encoding="utf-8") as handle:
    rules = json.load(handle)["rules"]
for rule in sorted(rules, key=lambda r: len(r["argv"]), reverse=True):
    prefix = rule["argv"]
    if argv[: len(prefix)] == prefix:
        answers = rule.get("sequence")
        if answers:
            # Answer in order, repeating the last answer once they run out.
            counter = {scenario_path!r} + ".count." + str(rule["id"])
            try:
                with open(counter, encoding="utf-8") as handle:
                    seen = int(handle.read() or 0)
            except OSError:
                seen = 0
            with open(counter, "w", encoding="utf-8") as handle:
                handle.write(str(seen + 1))
            rule = dict(rule)
            rule.update(answers[min(seen, len(answers) - 1)])
        time.sleep(rule.get("sleep", 0))
        sys.stdout.write(rule.get("stdout", ""))
        sys.stderr.write(rule.get("stderr", ""))
        sys.exit(rule.get("exit", 0))

word = argv[0] if argv else ""
sys.stderr.write(
    "error: unrecognized subcommand '%s'\n\nUsage: {name} <COMMAND>\n\n"
    "For more information, try '--help'.\n" % word
)
sys.exit(2)
"""


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def fixture_json(name: str) -> Any:
    return json.loads(fixture_text(name))


class FakeCli:
    """A recorded-output CLI named ``name`` on a private ``PATH`` entry."""

    def __init__(self, root: Path, name: str = "bob") -> None:
        self.root = root
        self.name = name
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.bin_dir / name
        self.scenario_path = root / "scenario.json"
        self.log_path = root / "calls.jsonl"
        self._rules: list[dict[str, Any]] = []
        self.path.write_text(
            _SCRIPT.format(
                python=sys.executable,
                name=name,
                log_path=str(self.log_path),
                scenario_path=str(self.scenario_path),
            ),
            encoding="utf-8",
        )
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR)
        self._save()

    # ------------------------------------------------------------------ #
    # Environment
    # ------------------------------------------------------------------ #

    def env(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        """``base`` (default: ``os.environ``) with this fake first on PATH."""
        env = dict(os.environ if base is None else base)
        env["PATH"] = os.pathsep.join([str(self.bin_dir), env.get("PATH", "")])
        env["FAKE_BOB_SCENARIO"] = str(self.scenario_path)
        env["FAKE_BOB_LOG"] = str(self.log_path)
        return env

    # ------------------------------------------------------------------ #
    # Scenario
    # ------------------------------------------------------------------ #

    def respond(
        self,
        argv: Sequence[str],
        *,
        fixture: str | None = None,
        json_data: object = None,
        stdout: str = "",
        stderr: str = "",
        exit: int = 0,
        sleep: float = 0,
    ) -> Self:
        """Answer every call whose argv starts with ``argv``.

        ``fixture`` names a recorded file in ``tests/fixtures/bob/``;
        ``json_data`` is dumped as the answer instead.
        """
        if fixture is not None:
            stdout = fixture_text(fixture)
        elif json_data is not None:
            stdout = json.dumps(json_data)
        self._rules = [rule for rule in self._rules if rule["argv"] != list(argv)]
        self._rules.append(
            {
                "argv": list(argv),
                "stdout": stdout,
                "stderr": stderr,
                "exit": exit,
                "sleep": sleep,
            }
        )
        self._save()
        return self

    def respond_sequence(
        self, argv: Sequence[str], answers: Sequence[Mapping[str, Any]]
    ) -> Self:
        """Answer calls matching ``argv`` with ``answers`` in order.

        Each answer takes ``fixture``, ``stdout``, ``stderr``, and ``exit``;
        the last one repeats once the list runs out.
        """
        resolved = []
        for answer in answers:
            item = {key: value for key, value in answer.items() if key != "fixture"}
            if "fixture" in answer:
                item["stdout"] = fixture_text(str(answer["fixture"]))
            resolved.append(item)
        self._rules = [rule for rule in self._rules if rule["argv"] != list(argv)]
        self._rules.append(
            {"argv": list(argv), "id": len(self._rules), "sequence": resolved}
        )
        self._save()
        return self

    def _save(self) -> None:
        self.scenario_path.write_text(
            json.dumps({"rules": self._rules}, indent=2), encoding="utf-8"
        )

    # ------------------------------------------------------------------ #
    # Assertions
    # ------------------------------------------------------------------ #

    def calls(self) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def argvs(self) -> list[list[str]]:
        return [call["argv"] for call in self.calls()]


class FakeBob(FakeCli):
    """A recorded-JSON ``bob`` on a private ``PATH`` entry."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, "bob")

    def modern(self) -> FakeBob:
        """A bob that ships every ``bob agents`` verb at schema_version 1."""
        self.respond(["--version"], stdout=f"{MODERN_VERSION}\n")
        self.respond(["agents", "--help"], stdout="Usage: bob agents <COMMAND>\n")
        self.respond(["agents", "requests"], fixture="agents_requests.json")
        self.respond(
            ["agents", "requests", "--task"], fixture="agents_requests_task.json"
        )
        self.respond(["agents", "list"], fixture="agents_list.json")
        self.respond(["agents", "show"], fixture="agents_show.json")
        self.respond(["agents", "bind"], fixture="agents_bind.json")
        self.respond(["agents", "update"], fixture="agents_update.json")
        return self

    def legacy(self) -> FakeBob:
        """Today's bob: no ``bob agents`` noun at all."""
        self._rules = []
        self.respond(["--version"], stdout=f"{LEGACY_VERSION}\n")
        return self
