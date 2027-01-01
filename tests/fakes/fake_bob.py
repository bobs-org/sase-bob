"""Fake ``bob``, ``sase``, and ``gh`` executables that replay recorded output.

:class:`FakeCli` writes a small Python script named after the tool into a temp
``bin/`` directory and prepends that directory to ``PATH``. The script reads
a scenario file of argv-prefix rules (the most specific rule wins), prints
the matching rule's stdout and stderr, exits with its code, and appends every
invocation to a JSONL log so tests can assert the exact argv sase-bob sent.
The scenario and log paths are baked into the script, so several fakes can
share one ``PATH``.

No rule matches -> the script behaves like a CLI without that subcommand: it
prints clap's ``unrecognized subcommand`` error and exits 2.

:class:`FakeBob` is the ``bob`` fake, with presets for a modern and a legacy
bob.
"""

from __future__ import annotations

import copy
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
#: A post-release dev build: older than 0.10.0 by version, but it may already
#: ship every ``bob agents`` verb.
DEV_BUILD_VERSION = "bob 0.9.1+17.g2a10fd6"

#: ``bob agents requests --help`` including the file and email read flags.
REQUESTS_HELP = """\
List live #agent requests and retired-tag refusal candidates

Usage: bob agents requests [OPTIONS]

Options:
  -e, --expect <DIGEST>      Require this current task block digest for an image read
  -f, --format <FORMAT>      Output format: text or json
  -h, --help                 Show help
  -i, --image-index <N>      Read one 1-based image from this targeted task (JSON only)
  --attachment-index <N>     Read one 1-based attachment from this task (JSON only)
  -m, --mail                 Also read the saved emails this --task links
  -t, --task <LOCATOR>       Report this one task, tagged or not
"""

#: An older requests help that cannot export images.
REQUESTS_HELP_NO_IMAGE = """\
List live #agent requests and retired-tag refusal candidates

Usage: bob agents requests [OPTIONS]

Options:
  -f, --format <FORMAT>      Output format: text or json
  -h, --help                 Show help
  -t, --task <LOCATOR>       Report this one task, tagged or not
"""

#: ``bob agents --help`` as bob-cli's clap prints it, one line per verb.
_AGENTS_HELP_VERBS = {
    "bind": "Bind an agent run to its task: one guarded task-line write",
    "list": "List agent notes with state, task, project, and run (default)",
    "requests": "List live #agent requests and retired-tag refusal candidates",
    "show": "Show one agent note's facts, evidence, and timeline",
    "update": "Record an agent run's state, return, and events",
}


def agents_help(missing: Sequence[str] = ()) -> str:
    """``bob agents --help`` listing every verb except ``missing``."""
    commands = "".join(
        f"  {verb:<9} {summary}\n"
        for verb, summary in _AGENTS_HELP_VERBS.items()
        if verb not in missing
    )
    return (
        "Bind agents; list requests; list, show, and update agent notes\n\n"
        "Usage: bob agents [COMMAND]\n\n"
        f"Commands:\n{commands}\n"
        "Options:\n  -h, --help  Print help\n\n"
        "Examples:\n"
        "  bob agents bind -t work:x -a k3  Link an agent on its task's line, once\n"
        "  bob agents update -a bob-cli-k3 -r RUN -s review -o done -S 'Fixed it'\n"
    )


_SCRIPT = r"""#!{python}
import json
import os
import sys
import time

argv = sys.argv[1:]
entry = {{"argv": argv, "bob_dir": os.environ.get("BOB_DIR")}}
if argv and argv[0] in ("capture-parse", "capture"):
    entry["draft"] = sys.stdin.read()
if "--contributions-json" in argv:
    ref = argv[argv.index("--contributions-json") + 1]
    with open(ref[1:], encoding="utf-8") as handle:
        entry["contributions"] = json.load(handle)
if "--evidence-json" in argv:
    ref = argv[argv.index("--evidence-json") + 1]
    if ref.startswith("@"):
        with open(ref[1:], encoding="utf-8") as handle:
            entry["evidence"] = json.load(handle)
if "-L" in argv and argv[argv.index("-L") + 1 : argv.index("-L") + 2] == ["-"]:
    raw = sys.stdin.read()
    try:
        entry["links_stdin"] = json.loads(raw)
    except (ValueError, TypeError):
        entry["links_stdin"] = raw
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


#: The v2 wire for a task with no direct ``sase`` fence (matches bob's recording).
ABSENT_SASE_BLOCK: dict[str, Any] = {
    "diagnostics": [],
    "line": None,
    "revision": None,
    "state": "absent",
    "text": None,
}


def ensure_sase_block(request: dict[str, Any]) -> dict[str, Any]:
    """A request dict that carries ``sase_block`` (absent if the field was omitted)."""
    if request.get("sase_block") is None:
        request = dict(request)
        request["sase_block"] = dict(ABSENT_SASE_BLOCK)
    return request


def v2_envelope(data: Mapping[str, Any]) -> dict[str, Any]:
    """A successful ``agents requests`` envelope at ``schema_version: 2``."""
    payload = copy.deepcopy(dict(data))
    payload["schema_version"] = 2
    raw_request = payload.get("request")
    if isinstance(raw_request, dict):
        payload["request"] = ensure_sase_block(raw_request)
    requests = payload.get("requests")
    if isinstance(requests, list):
        payload["requests"] = [
            ensure_sase_block(item) if isinstance(item, dict) else item
            for item in requests
        ]
    return payload


#: One-machine world: empty ``configured`` keeps every request owned.
DEFAULT_MACHINES: dict[str, Any] = {
    "current_host": "athena",
    "default": "athena",
    "configured": [],
}


def default_machine_field(
    machines: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The implicit ``machine`` object for an unaddressed schema 3 request."""
    record = dict(machines or DEFAULT_MACHINES)
    owner = record.get("default") or record.get("current_host")
    current = record.get("current_host")
    return {
        "name": owner,
        "source": "default",
        "known": True,
        "owner": owner,
        "owned": owner == current if owner and current else True,
    }


def v3_envelope(
    data: Mapping[str, Any],
    machines: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A successful ``agents requests`` envelope at ``schema_version: 3``."""
    payload = v2_envelope(data)
    payload["schema_version"] = 3
    payload.setdefault("agent_wait_labels", [])
    payload["machines"] = dict(machines or payload.get("machines") or DEFAULT_MACHINES)
    machine = default_machine_field(payload["machines"])

    def stamp(request: object) -> object:
        if not isinstance(request, dict) or "machine" in request:
            return request
        stamped = dict(request)
        stamped["machine"] = dict(machine)
        return stamped

    raw_request = payload.get("request")
    if isinstance(raw_request, dict):
        payload["request"] = stamp(raw_request)
    requests = payload.get("requests")
    if isinstance(requests, list):
        payload["requests"] = [stamp(item) for item in requests]
    return payload


def v4_envelope(
    data: Mapping[str, Any],
    waits_for: Sequence[Mapping[str, Any]] = (),
    labels: Sequence[str] = ("starts after",),
) -> dict[str, Any]:
    """The answer of a bob with wait labels, where every request has ``waits_for``."""
    payload = v3_envelope(data)
    payload["schema_version"] = 4
    payload["agent_wait_labels"] = list(labels)
    requests = list(payload.get("requests") or ())
    if isinstance(payload.get("request"), dict):
        requests.append(payload["request"])
    for request in requests:
        request["waits_for"] = [dict(wait) for wait in waits_for]
    return payload


def attachment_export_envelope(
    image_fixture: str = "agents_requests_image_v2.json",
) -> dict[str, Any]:
    """A v2 ``--attachment-index`` envelope derived from the image recording."""
    payload = v3_envelope(fixture_json(image_fixture))
    image = payload.pop("image")
    payload["attachment"] = {
        "index": image["index"],
        "kind": "image",
        "ext": "png",
        "size": image["size"],
        "sha256": image["sha256"],
        "base64": image["base64"],
        "positions": image["positions"],
        "note": image["note"],
    }
    return payload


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

        Each answer takes ``fixture``, ``json_data``, ``stdout``, ``stderr``,
        and ``exit``; the last one repeats once the list runs out.
        """
        resolved = []
        for answer in answers:
            item = {
                key: value
                for key, value in answer.items()
                if key not in {"fixture", "json_data"}
            }
            if "fixture" in answer:
                item["stdout"] = fixture_text(str(answer["fixture"]))
            elif "json_data" in answer:
                item["stdout"] = json.dumps(answer["json_data"])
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
        """A bob that ships every ``bob agents`` verb; requests at schema 3."""
        self.respond(["--version"], stdout=f"{MODERN_VERSION}\n")
        self.respond(["agents", "--help"], stdout="Usage: bob agents <COMMAND>\n")
        self.respond(
            ["agents", "requests"],
            json_data=v3_envelope(fixture_json("agents_requests_migrated.json")),
        )
        self.respond(["agents", "requests", "--help"], stdout=REQUESTS_HELP)
        self.respond(
            ["agents", "requests", "--task"],
            json_data=v3_envelope(fixture_json("agents_requests_task_migrated.json")),
        )
        self.respond(["agents", "list"], fixture="agents_list.json")
        self.respond(["agents", "show"], fixture="agents_show.json")
        self.respond(["agents", "bind"], fixture="agents_bind.json")
        self.respond(["agents", "update"], fixture="agents_update.json")
        self.respond(
            ["agents", "update", "--help"],
            stdout=(
                "--for-bead <ID>\n--for-bead-state <STATE>\n"
                "[possible values: closed, closed_elsewhere, open, working]\n"
            ),
        )
        return self

    def with_relink(self) -> FakeBob:
        """A bob new enough to ship ``bob agents relink`` (post note-links)."""
        return self.respond(
            ["agents", "relink", "--help"],
            stdout="Rewrite only the evidence links in one agent note\n",
        )

    def requests_v1(self) -> FakeBob:
        """Answer ``agents requests`` at the retired ``schema_version: 1`` wire."""
        return self.respond(["agents", "requests"], fixture="agents_requests.json")

    def requests_v2(self) -> FakeBob:
        """Answer ``agents requests`` at the retired ``schema_version: 2`` wire."""
        return self.respond(["agents", "requests"], fixture="agents_requests_v2.json")

    def requests_v3(self) -> FakeBob:
        """Answer ``agents requests`` at ``schema_version: 3`` (with ``machine``)."""
        return self.respond(
            ["agents", "requests"],
            json_data=v3_envelope(fixture_json("agents_requests_v2.json")),
        )

    def requests_v4(
        self, waits_for: Sequence[Mapping[str, Any]] = (), *, task: bool = False
    ) -> FakeBob:
        """Answer at ``schema_version: 4``, with ``waits_for`` on every request.

        ``task`` answers ``--task`` instead, for one tagged task.
        """
        name = "agents_requests_task_v2.json" if task else "agents_requests_v2.json"
        argv = ["agents", "requests", *(["--task"] if task else [])]
        return self.respond(argv, json_data=v4_envelope(fixture_json(name), waits_for))

    def dev_build(self, *, missing: Sequence[str] = ()) -> FakeBob:
        """A pre-0.10.0 dev build whose ``bob agents --help`` lacks ``missing``."""
        self.modern()
        self.respond(["--version"], stdout=f"{DEV_BUILD_VERSION}\n")
        self.respond(["agents", "--help"], stdout=agents_help(missing))
        return self

    def without_image_export(self) -> FakeBob:
        """A modern bob whose requests help has no ``--image-index``."""
        self.modern()
        self.respond(["agents", "requests", "--help"], stdout=REQUESTS_HELP_NO_IMAGE)
        return self

    def legacy(self) -> FakeBob:
        """Today's bob: no ``bob agents`` noun at all."""
        self._rules = []
        self.respond(["--version"], stdout=f"{LEGACY_VERSION}\n")
        return self
