"""Recorded Gmail Tasks, and the made-up words that must stay out of a bead.

``tools/record_bob_fixtures.py`` recorded one task per way of linking a saved
email, plus one that also links an email nobody saved.
"""

from __future__ import annotations

from typing import Any

from fakes.fake_bob import fixture_json
from fakes.fake_vault import Task, tagged

#: The bead whose agent note ``mail_agents_show.json`` is.
MAIL_BEAD = "sase-q1"

#: Words of each task's emails: subject, sender, body, and folder.
MAIL_WORDS: dict[str, tuple[str, ...]] = {
    "line": ("Zephyrine", "Ottoline", "Thursday at noon", "mail/2026"),
    "child": ("Quillon", "90 florins", "mail/2026"),
    "bare": ("Marrowby", "Brumaire", "letters/"),
    "missing": ("Quillon", "90 florins", "Threnody", "mail/2026"),
}


def mail_envelope(form: str) -> dict[str, Any]:
    """What ``bob agents requests -t … --mail -f json`` printed for ``form``."""
    data: dict[str, Any] = fixture_json(f"mail_request_{form}.json")
    return data


def request_envelope(form: str) -> dict[str, Any]:
    """The same task read without ``--mail``."""
    data = mail_envelope(form)
    del data["mail"]
    return data


def gmail_task(form: str, **changes: Any) -> Task:
    """The recorded task, for the in-memory vault."""
    request = mail_envelope(form)["request"]
    fields = {"block_id": request["block_id"], "flags": {"gmail": True}} | changes
    return tagged(form, mirror=request["snapshot"], **fields)


def leaked(form: str, text: str) -> list[str]:
    """The words of ``form``'s emails that ``text`` holds."""
    return [word for word in MAIL_WORDS[form] if word.casefold() in text.casefold()]
