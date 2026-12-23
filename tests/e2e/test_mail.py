"""``sase bob mail`` against a real debug ``bob``: a worker reads the right email."""

from __future__ import annotations

from pathlib import Path

import pytest

from bob_sase.bob_client import BobClient
from bob_sase.mail import mail_text, read_mail
from bob_sase.prompt import snapshot_text
from e2e.harness import NOTE, Suite

pytestmark = pytest.mark.e2e

#: Block ID, the email's file, and the task that links it.
FORMS = {
    "k7m2": ("mail/2026/boiler.md", "- [ ] #task [[mail/2026/boiler|BOILER-SUBJECT]]"),
    "plumber": (
        "mail/2026/quote.md",
        "- [ ] #task Pick a plumber ^plumber\n  - [[mail/2026/quote|QUOTE-SUBJECT]]",
    ),
    "rental": ("letters/rental.md", "- [ ] #task Answer [[rental|RENTAL-SUBJECT]]"),
}


def _words(block_id: str) -> tuple[str, str, str]:
    """The made-up subject, sender, and body of ``block_id``'s email."""
    stem = Path(FORMS[block_id][0]).stem.upper()
    return f"{stem}-SUBJECT", f"{stem}-SENDER", f"{stem}-BODY"


@pytest.fixture
def world(e2e: Suite) -> Suite:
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
    e2e.write_tasks(
        *(
            task if f"^{block_id}" in task else f"{task} ^{block_id}"
            for block_id, (_, task) in FORMS.items()
        )
    )
    return e2e


@pytest.mark.parametrize("block_id", FORMS)
def test_a_claimed_bead_reads_its_own_email_and_the_prompt_hides_it(
    world: Suite, block_id: str
) -> None:
    bob = BobClient(str(world.bob_bin), env=world.env)
    line = bob.request_for_task(f"{NOTE}#^{block_id}")
    assert line.flags.gmail
    prompt = snapshot_text(line, world.vault)
    for word in _words(block_id):
        assert word not in prompt
    assert ("[private link]" in prompt) is (block_id != "plumber")

    # Dispatch still refuses this task, so bind its bead the way a claim does.
    request = f"00000000-0000-4000-8000-{len(block_id):012d}"
    bead = f"garden-{block_id}"
    bob.claim(
        task=line.locator, bead=bead, request=request, expect=line.digest, mode="direct"
    )
    before = {path: path.read_bytes() for path in world.vault.rglob("*.md")}

    report = read_mail(bead, bob=bob)
    (entry,) = report.mail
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
