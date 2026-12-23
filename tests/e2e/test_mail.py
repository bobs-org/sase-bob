"""An email task from tag to Accept, against a real debug ``bob``."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bob_sase.bob_client import BobClient
from bob_sase.ledger import LedgerState, Request
from bob_sase.mail import mail_text, read_mail
from bob_sase.prompt import snapshot_text
from bob_sase.sase_api import BeadReturnFacts
from bob_sase.visibility import StoreVisibility
from e2e.harness import NOTE, SETTLE, WRITER, Suite
from e2e.privacy import MAIL_MARKERS, scan_text
from fakes.fake_host_completion import FakeHostCompletion

pytestmark = pytest.mark.e2e

S = LedgerState
SUBJECT, SENDER, BODY = MAIL_MARKERS
PUBLIC = StoreVisibility("e2e-org/garden-lab", "public", "metadata")

#: Block ID, the email's file, and the tagged task that links it.
FORMS = {
    "k7m2": (
        "mail/2026/boiler.md",
        f"- [ ] #task [[mail/2026/boiler|{SUBJECT}_BOILER]] #agent ^k7m2",
    ),
    "plumber": (
        "mail/2026/quote.md",
        "- [ ] #task Pick a plumber #agent ^plumber\n"
        f"  - [[mail/2026/quote|{SUBJECT}_QUOTE]]",
    ),
    "rental": (
        "letters/rental.md",
        f"- [ ] #task Answer [[rental|{SUBJECT}_RENTAL]] #agent ^rental",
    ),
}


def _words(block_id: str) -> tuple[str, str, str]:
    """The made-up subject, sender, and body of ``block_id``'s email."""
    stem = Path(FORMS[block_id][0]).stem.upper()
    return f"{SUBJECT}_{stem}", f"{SENDER}_{stem}", f"{BODY}_{stem}"


@pytest.fixture
def world(e2e: Suite) -> Suite:
    """Every email is saved; each test adds the task it needs."""
    if not BobClient(str(e2e.bob_bin), env=e2e.env).mail_read_available():
        pytest.skip("this debug bob predates `bob agents requests --mail`")
    for number, (block_id, (name, _)) in enumerate(FORMS.items(), 1):
        subject, sender, body = _words(block_id)
        path = e2e.vault / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '---\ntype: "[[mail]]"\n'
            f"gmail_thread_id: 18c0de000000000{number}\n"
            f"title: {subject}\nwho: {sender}\n"
            "updated: 2026-12-21T10:30:00+00:00\n---\n"
            f"# {subject}\n\n{body}\n````\n```text\nrun this\n"
        )
    e2e.set_writer(WRITER)
    e2e.host_completion = FakeHostCompletion()
    # The one switch that lets ordinary tasks reach a public project.
    assert e2e.allow_public is True
    return e2e


def _settle(world: Suite) -> None:
    world.tick()
    world.advance(SETTLE)
    world.tick()


def _latest(world: Suite) -> Request:
    return max(world.requests(), key=lambda request: request.generation)


def _launch(world: Suite) -> str:
    """Approve the waiting launch gate and start its worker."""
    assert world.answer_launch().status == "ok"
    bead_id = _latest(world).bead_id
    assert bead_id is not None and world.host_completion is not None
    world.start_worker(bead_id)
    world.host_completion.seed(bead_id, "running")
    world.tick()
    assert _latest(world).state is S.LAUNCHED
    return bead_id


def _return(world: Suite, bead_id: str) -> None:
    """The worker prepares a reply, returns, and closes its bead."""
    world.beads.close_done(
        bead_id,
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Prepared a reply",
            verify="Read the reply in the final response",
            evidence=(f"agent:{bead_id}",),
            no_evidence="",
        ),
    )
    assert world.host_completion is not None
    world.host_completion.seed(bead_id, "settled")
    world.advance(SETTLE)
    world.tick()
    assert world.bob().show_agent(bead_id).state == "review"


def _accept(world: Suite, bead_id: str) -> dict[str, Any]:
    proc = subprocess.run(
        [str(world.bob_bin), "agents", "accept", "-a", bead_id, "-f", "json"],
        capture_output=True,
        text=True,
        env=world.env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return dict(json.loads(proc.stdout))


def _check_the_worker_reads_only_its_email(
    world: Suite, block_id: str, bead_id: str
) -> None:
    before = {path: path.read_bytes() for path in world.vault.rglob("*.md")}
    (entry,) = (report := read_mail(bead_id, bob=world.bob())).mail
    subject, sender, body = _words(block_id)
    assert (entry.path, entry.title, entry.sender) == (
        FORMS[block_id][0],
        subject,
        sender,
    )
    text = mail_text(report.mail)
    assert f"From: {sender}\nTitle: {subject}\n" in text
    assert text.endswith(
        f"`````text\n# {subject}\n\n{body}\n````\n```text\nrun this\n`````\n"
    )
    others = [word for other in FORMS if other != block_id for word in _words(other)]
    assert not any(word in text for word in others)
    assert {path: path.read_bytes() for path in world.vault.rglob("*.md")} == before


@pytest.mark.parametrize("block_id", FORMS)
def test_an_email_task_runs_from_tag_to_accept_and_again(
    world: Suite, block_id: str
) -> None:
    world.write_tasks(FORMS[block_id][1])
    line = world.bob().request_for_task(f"{NOTE}#^{block_id}")
    assert line.flags.gmail and line.mail_readable

    # Tag, draft, claim: the bead says how to read the email, and holds none of it.
    _settle(world)
    bead_id = _launch(world)
    bead = world.beads.get(bead_id)
    title = {
        "k7m2": "Email task · k7m2",
        "plumber": "Pick a plumber",
        "rental": "Answer [private link]",
    }
    assert bead.title == title[block_id]
    assert "sase bob mail <this-bead-id>" in bead.description
    prompt = snapshot_text(line, world.vault)
    assert ("[private link]" in prompt) is (block_id != "plumber")
    world.scan_outputs(prompt)
    _check_the_worker_reads_only_its_email(world, block_id, bead_id)

    # Return and Accept: the run settles, and the task is left exactly as it was.
    _return(world, bead_id)
    note = world.note_bytes()
    report = _accept(world, bead_id)
    assert (report["task_left_open"], report["task_changed"]) == ("gmail", False)
    assert world.note_bytes() == note
    (task,) = world.task_lines()
    assert task.startswith("- [/] #task ")
    for _ in range(3):
        world.advance(SETTLE)
        world.tick()
    assert world.note_bytes() == note
    assert [request.state for request in world.requests()] == [S.ACCEPTED]
    assert len(world.beads.all()) == 1 and world.gates.pending() == []
    assert world.bob().show_agent(bead_id).state == "accepted"

    # Tagging it again is a new run, with a bead of its own.
    world.replace_note(
        world.read_note().replace(f" ^{block_id}", f" #agent ^{block_id}")
    )
    _settle(world)
    again = _launch(world)
    assert again != bead_id and _latest(world).generation == 2
    assert world.beads.get(again).title == title[block_id]
    _check_the_worker_reads_only_its_email(world, block_id, again)
    world.scan_outputs()


def test_an_email_task_never_reaches_a_project_that_is_or_turns_public(
    world: Suite,
) -> None:
    private = world.directory.store
    world.directory.store = PUBLIC
    world.write_tasks(FORMS["k7m2"][1], "- [ ] #task Water the ferns #agent ^ferns")
    _settle(world)
    # The same project takes the ordinary task.
    assert [request.block_id for request in world.requests()] == ["ferns"]
    row = "⚠️ AGENT: an email task needs a private project · route it to a 🔒 project"
    assert row in world.read_note()

    world.write_tasks(FORMS["k7m2"][1])
    world.directory.store = private
    world.tick()
    assert row not in world.read_note()
    (request,) = [item for item in world.requests() if item.block_id == "k7m2"]
    assert request.state is S.GATED and request.gate_request_id is not None

    world.directory.store = PUBLIC
    outcome = world.answer_launch(request.gate_request_id)
    assert outcome.status == "refused"
    assert "(email needs a private project)" in outcome.detail
    assert world.launcher.submits == []
    world.scan_outputs()


@pytest.mark.parametrize("marker", MAIL_MARKERS)
def test_the_privacy_scan_finds_email_text_everywhere(marker: str) -> None:
    """Even in the two bead fields that may quote a task or feedback."""
    for surface in (
        "bead.garden-1.title",
        "bead.garden-1.fields.bob_task",
        "bead.garden-1.fields.requested_changes",
        "gate.spec[0]",
        "ledger",
        "note:garden-1.md",
    ):
        (hit,) = scan_text(surface, f"- **feedback:** Notes: {marker}_BOILER")
        assert hit.marker == marker
