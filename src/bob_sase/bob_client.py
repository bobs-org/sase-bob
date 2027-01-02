"""``BobClient``: the only way sase-bob talks to the Bob vault.

bob owns every vault byte. This client runs ``bob … -f json`` as a
subprocess, checks each versioned answer against the
versions this sase-bob understands, and parses it into the typed models in
:mod:`bob_sase.models`. An unsupported version raises a teaching
:class:`~bob_sase.errors.BobSchemaVersionError` that names the bob release
needed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from bob_sase import __version__
from bob_sase.config import DEFAULT_BOB_BIN
from bob_sase.errors import (
    BobAgentsUnavailableError,
    BobCommandError,
    BobContractError,
    BobImageUnavailableError,
    BobMailUnavailableError,
    BobNotFoundError,
    BobQuestionsUnavailableError,
    BobSaseError,
    BobSchemaVersionError,
)
from bob_sase.models import (
    AgentList,
    AgentNote,
    AgentRequest,
    AnchorResult,
    AnswerResult,
    BindResult,
    MachinesRecord,
    MailEntry,
    PlaceResult,
    RefuseResult,
    RelinkResult,
    RequestAttachment,
    RequestImage,
    RequestsReport,
    TaskChanges,
    UpdateResult,
    VaultSync,
    require_mapping,
)

#: The first bob-cli release expected to ship the ``bob agents`` noun at
#: ``schema_version: 1`` (bob-cli releases ride a daily train; ``feat``
#: commits bump the minor version).
BOB_AGENTS_RELEASE: Final = "0.10.0"

DEFAULT_TIMEOUT_SECONDS: Final = 60.0

#: bob's refusal of every ``agents requests`` while ``relations.agent_wait_labels`` has
#: an entry it cannot use. Without that entry, a task could start before its time.
WAIT_LABELS_INVALID: Final = "agent_wait_labels_invalid"

_UNRECOGNIZED_AGENTS = re.compile(r"unrecognized subcommand '?agents'?")
_UNRECOGNIZED_QUESTIONS = re.compile(r"unrecognized subcommand '?questions'?")
_UNRECOGNIZED_IMAGE_INDEX = re.compile(
    r"unexpected argument '--image-index'|unrecognized arguments?:.*--image-index",
    re.IGNORECASE,
)
_UNRECOGNIZED_ATTACHMENT_INDEX = re.compile(
    r"unexpected argument '--attachment-index'|"
    r"unrecognized arguments?:.*--attachment-index",
    re.IGNORECASE,
)
_UNRECOGNIZED_MAIL = re.compile(
    r"unexpected argument '--mail'|unrecognized arguments?:.*--mail",
    re.IGNORECASE,
)
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:[-+]([0-9A-Za-z.+-]+))?")


@dataclass(frozen=True)
class Contract:
    """One ``bob agents`` JSON contract this sase-bob reads."""

    verb: str
    supported: tuple[int, ...]
    writes: bool

    @property
    def args(self) -> tuple[str, ...]:
        return tuple(self.verb.split())


#: Every ``bob`` JSON contract sase-bob consumes, by verb.
CONTRACTS: Final[Mapping[str, Contract]] = {
    contract.verb: contract
    for contract in (
        Contract("agents requests", (3, 4), writes=False),
        Contract("agents list", (1,), writes=False),
        Contract("agents show", (1,), writes=False),
        Contract("agents bind", (1,), writes=True),
        Contract("agents update", (1,), writes=True),
    )
}

#: The ``bob agents`` verbs those contracts need, in contract order.
AGENTS_VERBS: Final[tuple[str, ...]] = tuple(
    contract.args[1] for contract in CONTRACTS.values()
)

#: The dispatch loop's write contracts, which bob accepts only from the machine
#: that owns the task. Kept apart from :data:`CONTRACTS` so ``status`` and
#: ``doctor`` keep judging a bob by the verbs every host needs; only a machine
#: that runs the dispatch routine calls these.
DISPATCH_CONTRACTS: Final[Mapping[str, Contract]] = {
    contract.verb: contract
    for contract in (
        Contract("agents anchor", (1,), writes=True),
        Contract("agents place", (1,), writes=True),
        Contract("agents refuse", (1,), writes=True),
    )
}

#: The links-only rewrite contract. Kept apart from :data:`CONTRACTS` for the
#: same reason: ``status`` and ``doctor`` must stay green on a bob from before
#: the daily train that ships ``agents relink``; only
#: ``sase bob evidence relink`` probes for it.
RELINK_CONTRACTS: Final[Mapping[str, Contract]] = {
    contract.verb: contract
    for contract in (Contract("agents relink", (1,), writes=True),)
}

#: The answer write for question tasks. Kept apart from :data:`CONTRACTS` too:
#: only ``sase bob answer`` calls it, and only for a question task, which an
#: older bob never reports.
QUESTION_CONTRACTS: Final[Mapping[str, Contract]] = {
    contract.verb: contract
    for contract in (Contract("questions answer", (1,), writes=True),)
}

#: The ``--origin`` every dispatch write passes (bob checks its writer pin).
DISPATCH_ORIGIN: Final = "dispatch"
#: The agent-note state a dispatch claim writes (``bind --state``).
CLAIMED_STATE: Final = "claimed"

_ALL_CONTRACTS: Final[Mapping[str, Contract]] = {
    **CONTRACTS,
    **DISPATCH_CONTRACTS,
    **RELINK_CONTRACTS,
    **QUESTION_CONTRACTS,
}

_HELP_COMMANDS_HEADER = re.compile(r"^(?:sub)?commands:\s*$", re.IGNORECASE)
_HELP_COMMAND = re.compile(r"^\s+([A-Za-z][\w-]*)")


def parse_agents_verbs(help_text: str) -> frozenset[str]:
    """The verbs listed under ``Commands:`` in ``bob agents --help``.

    clap lists each subcommand on its own indented line, and the section ends
    at the first blank line. Help without that section lists no verbs.
    """
    verbs: set[str] = set()
    in_commands = False
    for line in help_text.splitlines():
        if not in_commands:
            in_commands = bool(_HELP_COMMANDS_HEADER.match(line.strip()))
            continue
        match = _HELP_COMMAND.match(line)
        if match is None:
            break
        verbs.add(match.group(1))
    return frozenset(verbs)


@dataclass(frozen=True)
class BobVersion:
    """``bob --version``, parsed."""

    raw: str
    release: tuple[int, int, int] | None
    local: str | None

    @property
    def text(self) -> str:
        if self.release is None:
            return self.raw
        base = ".".join(str(part) for part in self.release)
        return f"{base}+{self.local}" if self.local else base

    def at_least(self, release: str) -> bool | None:
        """Compare against ``X.Y.Z``; ``None`` when this version is unparsable."""
        wanted = parse_release(release)
        if self.release is None or wanted is None:
            return None
        return self.release >= wanted

    @classmethod
    def parse(cls, output: str) -> BobVersion:
        raw = output.strip().splitlines()[0].strip() if output.strip() else ""
        match = _VERSION_RE.search(raw)
        if match is None:
            return cls(raw=raw, release=None, local=None)
        major, minor, patch, local = match.groups()
        return cls(raw=raw, release=(int(major), int(minor), int(patch)), local=local)


def parse_release(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.search(text)
    if match is None:
        return None
    major, minor, patch, _ = match.groups()
    return (int(major), int(minor), int(patch))


class BobClient:
    """A typed wrapper around the Bob CLI."""

    def __init__(
        self,
        bob_bin: str = DEFAULT_BOB_BIN,
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.bob_bin = bob_bin
        self.env = dict(os.environ if env is None else env)
        self.timeout = timeout
        self._mail_readable: bool | None = None

    # ------------------------------------------------------------------ #
    # Discovery
    # ------------------------------------------------------------------ #

    def executable(self) -> str:
        """Resolve the configured ``bob`` to an absolute path."""
        if os.sep in self.bob_bin:
            path = Path(self.bob_bin).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
        else:
            found = shutil.which(self.bob_bin, path=self.env.get("PATH"))
            if found:
                return found
        raise BobNotFoundError(
            f"`{self.bob_bin}` is not installed or not on PATH",
            hint=(
                "install bob-cli (github.com/bobs-org/bob-cli), or point "
                "bob_sase.bob_bin at the bob executable in your sase.yml"
            ),
        )

    def version(self) -> BobVersion:
        """Run ``bob --version``."""
        proc = self._run(("--version",))
        if proc.returncode != 0:
            raise self._command_error(("--version",), proc)
        return BobVersion.parse(proc.stdout)

    def agents_help(self) -> str | None:
        """``bob agents --help``; ``None`` when this bob has no ``agents`` noun."""
        proc = self._run(("agents", "--help"))
        if proc.returncode == 0:
            return proc.stdout
        if _UNRECOGNIZED_AGENTS.search(proc.stderr):
            return None
        raise self._command_error(("agents", "--help"), proc)

    def agents_available(self) -> bool:
        """True when this bob has the ``bob agents`` noun."""
        return self.agents_help() is not None

    def agents_update_help(self) -> str | None:
        """``bob agents update --help``; ``None`` when the verb is missing."""
        try:
            proc = self._run(("agents", "update", "--help"))
        except BobSaseError:
            return None
        if proc.returncode == 0:
            return proc.stdout
        return None

    def agents_requests_help(self) -> str | None:
        """``bob agents requests --help``; ``None`` when the verb is missing."""
        try:
            proc = self._run(("agents", "requests", "--help"))
        except BobSaseError:
            return None
        if proc.returncode == 0:
            return proc.stdout
        return None

    def agents_relink_help(self) -> str | None:
        """``bob agents relink --help``; ``None`` when the verb is missing."""
        try:
            proc = self._run(("agents", "relink", "--help"))
        except BobSaseError:
            return None
        if proc.returncode == 0:
            return proc.stdout
        return None

    def image_export_available(self) -> bool:
        """True when this bob's requests help lists ``--image-index``."""
        help_text = self.agents_requests_help()
        return bool(help_text and "--image-index" in help_text)

    def attachment_export_available(self) -> bool:
        """True when this bob's requests help lists ``--attachment-index``."""
        help_text = self.agents_requests_help()
        return bool(help_text and "--attachment-index" in help_text)

    def mail_read_available(self) -> bool:
        """True when this bob's requests help lists ``--mail``.

        A bob with that flag also marks every task that links a saved email, and
        can accept a run on one.
        """
        help_text = self.agents_requests_help()
        return bool(help_text and "--mail" in help_text)

    def _with_mail_capability(self, request: AgentRequest) -> AgentRequest:
        """``request``, marked when it is a Gmail Task this bob can serve.

        Reads bob's help at most once per client, and only for a Gmail Task.
        """
        if not request.flags.gmail:
            return request
        if self._mail_readable is None:
            self._mail_readable = self.mail_read_available()
        return replace(request, mail_readable=self._mail_readable)

    # ------------------------------------------------------------------ #
    # Read verbs
    # ------------------------------------------------------------------ #

    def requests(self) -> RequestsReport:
        """``bob agents requests``: every live task carrying a family tag."""
        data, version = self._run_json("agents requests", ())
        report = RequestsReport.from_json(data, version)
        return replace(
            report,
            requests=tuple(map(self._with_mail_capability, report.requests)),
        )

    def requests_with_blocks(self) -> RequestsReport:
        """Open requests and untagged drafts, including tasks awaiting review."""
        data, version = self._run_json("agents requests", ("--sase-blocks",))
        rows = data.get("requests")
        if not isinstance(rows, list) or data.get("count", len(rows)) != len(rows):
            raise BobContractError("bob did not list all open tasks")
        return RequestsReport.from_json(data, version)

    def capture_targets(self) -> list[Mapping[str, Any]]:
        """Routable notes. Like capture itself, this answer has no schema version."""
        data = self._json_object("capture-targets")
        rows = data.get("targets")
        if not isinstance(rows, list) or data.get("count", len(rows)) != len(rows):
            raise BobContractError("bob did not list all capture targets")
        return [require_mapping(row, "capture target") for row in rows]

    def capture_parse(self, title: str) -> Mapping[str, Any]:
        """Ask Bob which bytes it would take as capture syntax."""
        data = self._json_object("capture-parse", payload=title)
        check_schema_version(Contract("capture-parse", (1,), writes=False), data)
        return data

    def capture(self, draft: str, *, dry_run: bool) -> Mapping[str, Any]:
        """Plan or commit one draft. Keep task text off the command line."""
        flags = ["--no-clip"]
        if dry_run:
            flags.append("--dry-run")
        return self._json_object("capture", flags, payload=draft)

    def request_for_task(self, locator: str) -> AgentRequest:
        """``bob agents requests --task <locator>``: one task, tagged or not."""
        data, version = self._run_json("agents requests", ("--task", locator))
        if "request" not in data:
            raise BobContractError(
                "`bob agents requests --task -f json` has no `request` object",
                hint=f"update bob-cli to {BOB_AGENTS_RELEASE} or newer",
            )
        return self._with_mail_capability(_request_from_envelope(data, version))

    def request_for_note_line(self, note: str, line: int) -> AgentRequest:
        """``bob agents requests --note <note> --line <line>``: one task by line."""
        if isinstance(line, bool) or line < 1:
            raise ValueError("line must be a positive 1-based line number")
        data, version = self._run_json(
            "agents requests", ("--note", note, "--line", str(line))
        )
        if "request" not in data:
            raise BobContractError(
                "`bob agents requests --note --line -f json` has no `request` object",
                hint=f"update bob-cli to {BOB_AGENTS_RELEASE} or newer",
            )
        return self._with_mail_capability(_request_from_envelope(data, version))

    def request_image(self, locator: str, *, expect: str, index: int) -> RequestImage:
        """``bob agents requests --task --image-index --expect``: one image.

        Streams a single bounded payload. The decoded bytes stay on the
        returned object and out of logs, repr, and error payloads. A bob
        that does not list ``--image-index`` raises
        :class:`~bob_sase.errors.BobImageUnavailableError`.
        """
        if isinstance(index, bool) or index < 1:
            raise ValueError("index must be a positive 1-based image index")
        if not expect or not isinstance(expect, str):
            raise ValueError("expect must be the current task block digest")
        extra = (
            "--task",
            locator,
            "--image-index",
            str(index),
            "--expect",
            expect,
        )
        try:
            data, version = self._run_json("agents requests", extra)
        except BobCommandError as exc:
            if _image_capability_missing(exc):
                raise BobImageUnavailableError(
                    "this bob cannot export task images",
                    hint=(
                        "update bob-cli so `bob agents requests --help` "
                        "lists --image-index"
                    ),
                ) from None
            raise
        if "image" not in data:
            raise BobContractError(
                "`bob agents requests --image-index -f json` has no `image` object",
                hint="update bob-cli to a release that exports task images",
            )
        if "request" not in data:
            raise BobContractError(
                "`bob agents requests --image-index -f json` has no `request` object",
                hint=f"update bob-cli to {BOB_AGENTS_RELEASE} or newer",
            )
        request = _request_from_envelope(data, version)
        image = RequestImage.from_json(data["image"], "image")
        _verify_exported_image(request, image, expect=expect, index=index)
        return image

    def request_attachment(
        self, locator: str, *, expect: str, index: int
    ) -> RequestAttachment:
        """Read one bounded task-owned attachment through ``--attachment-index``."""
        if isinstance(index, bool) or index < 1:
            raise ValueError("index must be a positive 1-based attachment index")
        if not expect or not isinstance(expect, str):
            raise ValueError("expect must be the current task block digest")
        extra = (
            "--task",
            locator,
            "--attachment-index",
            str(index),
            "--expect",
            expect,
        )
        try:
            data, version = self._run_json("agents requests", extra)
        except BobCommandError as exc:
            if _attachment_capability_missing(exc):
                raise BobImageUnavailableError(
                    "this bob cannot export task attachments",
                    hint=(
                        "update bob-cli so `bob agents requests --help` "
                        "lists --attachment-index"
                    ),
                ) from None
            raise
        if "attachment" not in data:
            raise BobContractError(
                "`bob agents requests --attachment-index -f json` has no "
                "`attachment` object",
                hint="update bob-cli to a release that exports task attachments",
            )
        if "request" not in data:
            raise BobContractError(
                "`bob agents requests --attachment-index -f json` has no "
                "`request` object",
                hint=f"update bob-cli to {BOB_AGENTS_RELEASE} or newer",
            )
        request = _request_from_envelope(data, version)
        attachment = RequestAttachment.from_json(data["attachment"], "attachment")
        _verify_exported_attachment(request, attachment, expect=expect, index=index)
        return attachment

    def request_mail(self, locator: str) -> tuple[MailEntry, ...]:
        """``bob agents requests --task <locator> --mail``: the emails it links.

        In the task's own order, and empty for a task that links none. An email
        bob could not read is an entry with an ``error_code``.
        """
        try:
            data, _ = self._run_json("agents requests", ("--task", locator, "--mail"))
        except BobCommandError as exc:
            if _UNRECOGNIZED_MAIL.search(f"{exc.stderr}\n{exc.message}"):
                raise BobMailUnavailableError(
                    "this bob cannot read a task's saved emails",
                    hint=(
                        "update bob-cli so `bob agents requests --help` lists --mail"
                    ),
                ) from None
            raise
        mail = data.get("mail")
        if not isinstance(mail, list):
            raise BobContractError(
                "`bob agents requests --mail -f json` has no `mail` list",
                hint="update bob-cli to a release that reads saved emails",
            )
        return tuple(
            MailEntry.from_json(item, f"mail[{index}]")
            for index, item in enumerate(mail)
        )

    def list_agents(self) -> AgentList:
        """``bob agents list``: every agent note in the vault."""
        data, version = self._run_json("agents list", ())
        return AgentList.from_json(data, version)

    def show_agent(self, stem: str) -> AgentNote:
        """``bob agents show --agent <stem>``."""
        data, _ = self._run_json("agents show", ("--agent", stem))
        return AgentNote.from_json(data.get("agent_note"), "agent_note")

    # ------------------------------------------------------------------ #
    # Write verbs (bob performs every vault write)
    # ------------------------------------------------------------------ #

    def bind(
        self,
        *,
        task: str,
        agent: str,
        expect: str | None = None,
        run: str | None = None,
        host: str | None = None,
        model: str | None = None,
        project: str | None = None,
        mode: str | None = None,
    ) -> BindResult:
        """``bob agents bind``: link an agent on its task's line, idempotently."""
        args = ["--task", task, "--agent", agent]
        args += _flags(
            ("--expect", expect),
            ("--run", run),
            ("--host", host),
            ("--model", model),
            ("--project", project),
            ("--mode", mode),
        )
        data, version = self._run_json("agents bind", args)
        return BindResult.from_json(data, version)

    def claim(
        self,
        *,
        task: str,
        bead: str,
        request: str,
        expect: str | None = None,
        project: str | None = None,
        mode: str | None = None,
        size: str | None = None,
        visibility: str | None = None,
        supersedes: str | None = None,
    ) -> BindResult:
        """``bob agents bind`` in claim mode: the dispatch bridge's bind.

        Writes the agent note as ``claimed`` with ``origin: dispatch``, the
        request, and the bead (whose ID is the agent name), and its run is the
        request ID. bob accepts it only from the machine that owns the task,
        and stamps the note with that ``dispatch_host``. A retry with the same
        agent and request returns the prior result with ``changed: false``;
        another request for the same task and agent exits 2
        (``request_conflict``). A stale ``expect`` digest exits 3.
        """
        args = ["--task", task, "--agent", bead, "--run", request]
        args += ["--state", CLAIMED_STATE, "--origin", DISPATCH_ORIGIN]
        args += ["--request", request, "--bead", bead]
        args += _flags(
            ("--project", project),
            ("--mode", mode),
            ("--expect", expect),
            ("--size", size),
            ("--visibility", visibility),
            ("--supersedes", supersedes),
        )
        data, version = self._run_json("agents bind", args)
        return BindResult.from_json(data, version)

    def update(
        self,
        *,
        agent: str,
        run: str,
        state: str | None = None,
        outcome: str | None = None,
        summary: str | None = None,
        verify: str | None = None,
        evidence: object | None = None,
        event: str | None = None,
    ) -> UpdateResult:
        """``bob agents update``: rewrite one agent note (never the task line)."""
        args = ["--agent", agent, "--run", run]
        args += _flags(
            ("--state", state),
            ("--outcome", outcome),
            ("--summary", summary),
            ("--verify", verify),
            ("--event", event),
        )
        if evidence is None:
            data, version = self._run_json("agents update", args)
            return UpdateResult.from_json(data, version)
        with tempfile.TemporaryDirectory(prefix="sase-bob-") as tmp:
            evidence_path = Path(tmp) / "evidence.json"
            evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
            args += ["--evidence-json", f"@{evidence_path}"]
            data, version = self._run_json("agents update", args)
        return UpdateResult.from_json(data, version)

    def relink(
        self, *, agent: str, entries: Sequence[Mapping[str, Any]]
    ) -> RelinkResult:
        """``bob agents relink``: rewrite only one note's evidence links.

        Each entry carries ``index``, the exact stored ``expect`` text, and
        the wanted ``link`` (or ``null`` to clear the suffix). bob skips
        stale or out-of-range entries and reports them in ``skipped``; a
        replay is a byte-identical no-op. Entries travel over stdin (``-L -``)
        so no links file lands in the vault or tmp.
        """
        payload = json.dumps(
            [
                {
                    "index": entry["index"],
                    "expect": entry["expect"],
                    "link": entry.get("link"),
                }
                for entry in entries
            ]
        )
        args = ["--agent", agent, "-L", "-"]
        data, version = self._run_json("agents relink", args, payload=payload)
        return RelinkResult.from_json(data, version)

    def answer_question(
        self,
        *,
        task: str,
        text: str,
        notes: Sequence[str] = (),
        replace: str | None = None,
    ) -> AnswerResult:
        """``bob questions answer``: write one question task's answer.

        bob signs it with the calling agent's name, so ``self.env`` must be the
        agent's own. The same text and notes again change nothing. A different
        answer needs ``replace``, the digest of the one it replaces. Errors
        carry bob's own message and never quote the answer.
        """
        args = [task, *(f"--note={note}" for note in notes)]
        if replace is not None:
            args.append(f"--replace={replace}")
        try:
            data, version = self._run_json(
                "questions answer", args, operands=("--", text)
            )
        except BobCommandError as exc:
            raise _answer_error(exc) from None
        return AnswerResult.from_json(data, version)

    # ------------------------------------------------------------------ #
    # Dispatch writes (``--origin dispatch``; bob checks the owning machine)
    # ------------------------------------------------------------------ #

    def anchor(
        self,
        *,
        task: str,
        intent_digest: str,
        note_revision: str,
        occurrence: int,
    ) -> AnchorResult:
        """``bob agents anchor``: give one requested task a block ID, twin-safe.

        Pass the task's ``requests`` record facts. A changed intent exits 3
        (``digest_mismatch``) and writes nothing.
        """
        args = ["--task", task, "--expect", intent_digest]
        args += ["--revision", note_revision, "--occurrence", str(occurrence)]
        args += ["--origin", DISPATCH_ORIGIN]
        data, version = self._run_json("agents anchor", args)
        return AnchorResult.from_json(data, version)

    def place(self, *, task: str, intent_digest: str) -> PlaceResult:
        """``bob agents place``: pick the machine of a task that says ``sase @auto``.

        bob checks under its lock that nothing holds the task, and writes or queues the
        name. That changes the task's ``intent_digest``. Only the default machine may
        ask.
        """
        args = ["--task", task, "--expect", intent_digest]
        args += ["--origin", DISPATCH_ORIGIN]
        data, version = self._run_json("agents place", args)
        return PlaceResult.from_json(data, version)

    def dispatch_update(
        self,
        *,
        agent: str,
        request: str,
        state: str,
        reason: str | None = None,
        observed_at: str | None = None,
        host: str | None = None,
        launched_at: str | None = None,
        ended_at: str | None = None,
        model: str | None = None,
        host_outcome: str | None = None,
        host_commits: str | None = None,
        host_artifacts: str | None = None,
        outcome: str | None = None,
        summary: str | None = None,
        verify: str | None = None,
        evidence: object | None = None,
        contributions: Mapping[str, object] | None = None,
        size: str | None = None,
        visibility: str | None = None,
        progress: str | None = None,
        report_artifact: str | None = None,
        gate_id: str | None = None,
        for_bead: str | None = None,
        for_bead_state: str | None = None,
        log_settled: bool = False,
        resume: str | None = None,
    ) -> UpdateResult:
        """``bob agents update --origin dispatch``: one dispatch-state write.

        Writes the claimed note's reserved state and its reason, for the
        request the note was claimed for (whose ID is also the note's run).
        ``reason=None`` clears the reason. Harvest also supplies host-attested
        run facts when it has them, and the bead return (outcome, summary,
        verify, evidence) when one was recorded, with what the other agents of a
        swarm contributed (only for a bob that knows the option). bob accepts it only
        from the note's ``dispatch_host``, wherever the task points now; an update for
        another request is an older generation and never regresses the note.
        ``log_settled`` confirms that nothing is left of a logged run. ``resume`` names
        the agent that took over a failed run, and is the only way to move its card back
        to an active state.
        """
        args = ["--agent", agent, "--run", request, "--state", state]
        args += ["--reason", reason or "", "--request", request]
        args += ["--origin", DISPATCH_ORIGIN]
        args += _flags(
            ("--observed-at", observed_at),
            ("--host", host),
            ("--launched-at", launched_at),
            ("--ended-at", ended_at),
            ("--model", model),
            ("--host-outcome", host_outcome),
            ("--host-commits", host_commits),
            ("--host-artifacts", host_artifacts),
            ("--outcome", outcome),
            ("--summary", summary),
            ("--verify", verify),
            ("--size", size),
            ("--visibility", visibility),
            ("--progress", progress),
            ("--report-artifact", report_artifact),
            ("--gate-id", gate_id),
            ("--for-bead", for_bead),
            ("--for-bead-state", for_bead_state),
            ("--resume", resume),
        )
        if log_settled:
            args.append("--log-settled")
        return self._update_from_files(
            args,
            {"--evidence-json": evidence, "--contributions-json": contributions},
        )

    def record_contributions(
        self, *, agent: str, request: str, contributions: Mapping[str, object]
    ) -> UpdateResult:
        """``bob agents update --origin dispatch``: only what the other agents did.

        Like :meth:`record_task_changes`, it names no state, so a card that Bryan has
        answered in the meantime stays answered.
        """
        args = ["--agent", agent, "--run", request, "--request", request]
        args += ["--origin", DISPATCH_ORIGIN]
        return self._update_from_files(args, {"--contributions-json": contributions})

    def _update_from_files(
        self, args: Sequence[str], files: Mapping[str, object | None]
    ) -> UpdateResult:
        """One ``agents update``. Each value travels in a file that is then deleted."""
        given = {option: value for option, value in files.items() if value is not None}
        if not given:
            data, version = self._run_json("agents update", args)
            return UpdateResult.from_json(data, version)
        with tempfile.TemporaryDirectory(prefix="sase-bob-") as tmp:
            args = list(args)
            for option, value in given.items():
                path = Path(tmp) / f"{option.strip('-')}.json"
                path.write_text(json.dumps(value), encoding="utf-8")
                args += [option, f"@{path}"]
            data, version = self._run_json("agents update", args)
        return UpdateResult.from_json(data, version)

    def owns_note(self, note: AgentNote) -> bool:
        """Whether this machine is the one that dispatched ``note``'s run.

        When bob reported a boolean ``note.owned`` verdict, return it without
        starting a process. When ``owned`` is missing (an older bob) or ``None``
        (invalid machine routing), fall back to a dispatch update without any
        facts: bob checks the owner first and changes nothing.
        """
        if note.owned is not None:
            return note.owned
        if not note.request:
            raise ValueError(f"agent note {note.stem!r} has no request ID")
        args = ["--agent", note.stem, "--run", note.request, "--request", note.request]
        try:
            self._run_json("agents update", [*args, "--origin", DISPATCH_ORIGIN])
        except BobCommandError as exc:
            if exc.error_code in ("wrong_machine", "not_writer"):
                return False
            raise
        return True

    def record_task_changes(
        self, *, agent: str, request: str, changes: TaskChanges
    ) -> UpdateResult:
        """``bob agents update --origin dispatch``: only what became of task changes.

        It names no state, so a card that Bryan has answered in the meantime stays
        answered. A bob that does not know these options refuses them; its notes have no
        ``task_changes``.
        """
        args = ["--agent", agent, "--run", request, "--request", request]
        args += ["--origin", DISPATCH_ORIGIN, *changes.flags()]
        data, version = self._run_json("agents update", args)
        return UpdateResult.from_json(data, version)

    def refuse(
        self,
        *,
        task: str,
        reason: str | None = None,
        fix: str | None = None,
        clear: bool = False,
    ) -> RefuseResult:
        """``bob agents refuse``: write (or ``clear``) one ``⚠️ AGENT:`` row."""
        args = ["--task", task]
        if clear:
            args.append("--clear")
        else:
            if not (reason and fix):
                raise ValueError("a refusal row needs both a reason and a fix")
            args += ["--reason", reason, "--fix", fix]
        args += ["--origin", DISPATCH_ORIGIN]
        data, version = self._run_json("agents refuse", args)
        return RefuseResult.from_json(data, version)

    # ------------------------------------------------------------------ #
    # Vault sync
    # ------------------------------------------------------------------ #

    def vault_sync(self) -> VaultSync:
        """The last vault sync on this machine, and its last news about agents' tasks.

        A time is ``None`` when bob cannot say: an older bob, a machine that never
        synced, or an answer without a usable time.
        """
        try:
            proc = self._run(("vault-sync", "status", "--json"))
        except BobSaseError:
            return VaultSync()
        record = _try_json(proc.stdout)
        if not isinstance(record, Mapping):
            return VaultSync()
        began_at = _instant(record.get("last_success_at"))
        took = record.get("duration_ms")
        if began_at is not None and isinstance(took, int) and took > 0:
            # A sync that finds nothing to do is stamped at its end, not at its start.
            began_at -= timedelta(milliseconds=took)
        marker = record.get("agent_task_marker")
        touched = marker.get("touched_at") if isinstance(marker, Mapping) else None
        return VaultSync(began_at, _instant(touched))

    def vault_synced_at(self) -> datetime | None:
        """When the last successful vault sync on this machine began, at the latest."""
        return self.vault_sync().began_at

    # ------------------------------------------------------------------ #
    # Plumbing
    # ------------------------------------------------------------------ #

    def _run(
        self, args: Sequence[str], *, payload: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        argv = [self.executable(), *args]
        try:
            return subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env=self.env,
                stdin=subprocess.DEVNULL if payload is None else None,
                input=payload,
                check=False,
            )
        except FileNotFoundError as exc:
            raise BobNotFoundError(
                f"could not run `{argv[0]}`: {exc}",
                hint="check bob_sase.bob_bin in your sase.yml",
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise BobCommandError(
                f"`bob {' '.join(args)}` timed out after {self.timeout:g}s",
                argv=argv,
                returncode=None,
                hint="rerun it by hand to see where bob stalls",
            ) from exc

    def _json_object(
        self,
        verb: str,
        extra: Sequence[str] = (),
        *,
        operands: Sequence[str] = (),
        payload: str | None = None,
    ) -> Mapping[str, Any]:
        args = (*verb.split(), *extra, "-f", "json", *operands)
        proc = self._run(args, payload=payload)
        if proc.returncode != 0:
            raise self._command_error(args, proc, _try_json(proc.stdout))
        if not proc.stdout.strip():
            raise BobContractError(
                f"`bob {verb} -f json` printed no JSON object",
                hint="run it by hand; bob may be too old for this contract",
            )
        data = require_mapping(_parse_json(proc.stdout), f"`bob {verb} -f json`")
        if data.get("ok") is False:
            raise self._command_error(args, proc, data)
        return data

    def _run_json(
        self,
        verb: str,
        extra: Sequence[str],
        *,
        operands: Sequence[str] = (),
        payload: str | None = None,
    ) -> tuple[Mapping[str, Any], int]:
        contract = _ALL_CONTRACTS[verb]
        data = self._json_object(verb, extra, operands=operands, payload=payload)
        return data, check_schema_version(contract, data)

    def _command_error(
        self,
        args: Sequence[str],
        proc: subprocess.CompletedProcess[str],
        payload: object | None = None,
    ) -> BobCommandError:
        mapping = payload if isinstance(payload, Mapping) else None
        if mapping is not None:
            mapping = _redact_image_payload(mapping)
        stderr = proc.stderr.strip()
        if _UNRECOGNIZED_AGENTS.search(stderr):
            return BobAgentsUnavailableError(
                "this bob has no `bob agents` noun",
                argv=args,
                returncode=proc.returncode,
                stderr=stderr,
                hint=f"update bob-cli to {BOB_AGENTS_RELEASE} or newer",
            )
        message = _error_message(mapping) or _last_line(stderr) or "no error output"
        return BobCommandError(
            f"`bob {' '.join(args)}` failed (exit {proc.returncode}): {message}",
            argv=args,
            returncode=proc.returncode,
            stderr=stderr,
            payload=_redact_attachment_payload(mapping) if mapping else None,
        )


def _answer_error(exc: BobCommandError) -> BobCommandError:
    """``exc`` in bob's own words, without the argv that holds the answer."""
    if _UNRECOGNIZED_QUESTIONS.search(exc.stderr):
        return BobQuestionsUnavailableError(
            "this bob has no `bob questions` command",
            argv=("questions", "answer"),
            returncode=exc.returncode,
            hint="update bob-cli on this machine, then run the same command again",
        )
    message = _error_message(exc.payload)
    if message is None:
        outcome = (
            "timed out" if exc.returncode is None else f"failed (exit {exc.returncode})"
        )
        message = f"`bob questions answer` {outcome}"
    return BobCommandError(
        message,
        argv=("questions", "answer"),
        returncode=exc.returncode,
        payload=exc.payload,
        hint=exc.hint
        or (None if exc.payload else "run it by hand to see what bob prints"),
    )


def _request_from_envelope(data: Mapping[str, Any], version: int) -> AgentRequest:
    """Parse one ``request`` object, attaching envelope ``machines`` at v3."""
    machines = None
    if version >= 3:
        machines = MachinesRecord.from_json(data.get("machines"), "machines")
    return AgentRequest.from_json(
        data["request"], "request", schema_version=version, machines=machines
    )


def check_schema_version(contract: Contract, data: Mapping[str, Any]) -> int:
    """Return the answer's ``schema_version`` or raise a teaching error."""
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise BobContractError(
            f"`bob {contract.verb} -f json` has no integer schema_version "
            f"(got {version!r})",
            hint=f"update bob-cli to {BOB_AGENTS_RELEASE} or newer",
        )
    if version in contract.supported:
        return version
    supported = ", ".join(str(v) for v in contract.supported)
    if version > max(contract.supported):
        hint = (
            f"update sase-bob (this is {__version__}), or install a bob release "
            f"that still emits schema_version {max(contract.supported)} for "
            f"`bob {contract.verb}`"
        )
    else:
        needed = min(contract.supported)
        hint = (
            f"update bob-cli to {BOB_AGENTS_RELEASE} or newer so "
            f"`bob {contract.verb}` answers schema_version {needed}"
        )
    raise BobSchemaVersionError(
        f"`bob {contract.verb}` answered schema_version {version}, but this "
        f"sase-bob understands only {supported}",
        verb=contract.verb,
        got=version,
        supported=contract.supported,
        hint=hint,
    )


def _verify_exported_image(
    request: AgentRequest,
    image: RequestImage,
    *,
    expect: str,
    index: int,
) -> None:
    """Check identity, digest, index, bounds, and note positions."""
    if request.digest != expect:
        raise BobContractError("exported image request digest does not match --expect")
    if image.index != index:
        raise BobContractError(
            f"exported image index {image.index} does not match --image-index {index}"
        )
    bound = len(request.snapshot.images)
    if image.index > bound:
        raise BobContractError(
            f"exported image index {image.index} is outside this task's image range"
        )
    if image.note != request.residence:
        raise BobContractError("exported image note does not match the task residence")
    if not image.positions:
        raise BobContractError("exported image has no source positions")


def _verify_exported_attachment(
    request: AgentRequest,
    attachment: RequestAttachment,
    *,
    expect: str,
    index: int,
) -> None:
    """Check identity, digest, kind, index, and source positions."""
    if request.digest != expect:
        raise BobContractError(
            "exported attachment request digest does not match --expect"
        )
    if attachment.index != index:
        raise BobContractError(
            f"exported attachment index {attachment.index} does not match "
            f"--attachment-index {index}"
        )
    snapshot_attachments = request.snapshot.attachments or ()
    if not 1 <= index <= len(snapshot_attachments):
        raise BobContractError(
            f"exported attachment index {index} is outside this task's attachment range"
        )
    source = snapshot_attachments[index - 1]
    if attachment.kind != source.kind or attachment.ext != source.ext:
        raise BobContractError("exported attachment kind does not match the task")
    if attachment.note != request.residence:
        raise BobContractError(
            "exported attachment note does not match the task residence"
        )
    if not attachment.positions:
        raise BobContractError("exported attachment has no source positions")


def _image_capability_missing(exc: BobCommandError) -> bool:
    stderr = exc.stderr or ""
    message = exc.message or ""
    return bool(
        _UNRECOGNIZED_IMAGE_INDEX.search(stderr)
        or _UNRECOGNIZED_IMAGE_INDEX.search(message)
    )


def _attachment_capability_missing(exc: BobCommandError) -> bool:
    stderr = exc.stderr or ""
    message = exc.message or ""
    return bool(
        _UNRECOGNIZED_ATTACHMENT_INDEX.search(stderr)
        or _UNRECOGNIZED_ATTACHMENT_INDEX.search(message)
    )


def _redact_image_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Compatibility wrapper for redacting exported media from an error."""
    return _redact_attachment_payload(payload)


def _redact_attachment_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Drop exported image and attachment bytes before storing an error."""
    data = dict(payload)
    for key in ("image", "attachment"):
        media = data.get(key)
        if isinstance(media, Mapping) and "base64" in media:
            redacted = dict(media)
            redacted["base64"] = "<redacted>"
            data[key] = redacted
    return data


def _flags(*pairs: tuple[str, str | None]) -> list[str]:
    args: list[str] = []
    for flag, value in pairs:
        if value is not None:
            args += [flag, value]
    return args


def _parse_json(text: str) -> object:
    try:
        value: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BobContractError(f"bob printed invalid JSON: {exc}") from exc
    return value


def _try_json(text: str) -> object | None:
    if not text.strip():
        return None
    try:
        value: object = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value


def _instant(value: object) -> datetime | None:
    """A time that names its zone, or ``None`` for anything else."""
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return None if at is None or at.utcoffset() is None else at


def _error_message(payload: Mapping[str, Any] | None) -> str | None:
    if not payload:
        return None
    error = payload.get("error")
    if isinstance(error, str):
        return error
    if isinstance(error, Mapping):
        message = error.get("message")
        if isinstance(message, str):
            return message
    return None


def _last_line(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    return lines[-1].strip() if lines else ""


__all__ = [
    "AGENTS_VERBS",
    "BOB_AGENTS_RELEASE",
    "CLAIMED_STATE",
    "CONTRACTS",
    "DISPATCH_CONTRACTS",
    "DISPATCH_ORIGIN",
    "QUESTION_CONTRACTS",
    "RELINK_CONTRACTS",
    "BobClient",
    "BobVersion",
    "Contract",
    "check_schema_version",
    "parse_agents_verbs",
    "parse_release",
]
