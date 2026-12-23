"""Recorded Gmail Tasks, and the made-up words that must stay out of a bead.

``tools/record_bob_fixtures.py`` recorded one task per way of linking a saved
email, plus one that also links an email nobody saved.
"""

from __future__ import annotations

from typing import Any

from bob_sase.sase_api import (
    FakeSaseBlockAnalyzer,
    SaseBlockAnalysisFacts,
    SaseBlockMacroFacts,
    SaseBlockProjectRefFacts,
    SaseBlockTaskDispatchFacts,
)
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

#: The ``sase`` recipes an email task is tried with, by what each one changes.
RECIPES: dict[str, str] = {
    "plan": "#plan\n",
    "research": "#research_swarm Dig\n",
    "override": "+sase\n",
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


def recipe_analyzer() -> FakeSaseBlockAnalyzer:
    """An analyzer that knows every recipe in :data:`RECIPES`."""
    research = ("beads", "research", "agents")
    swarm = SaseBlockMacroFacts(
        name="#research_swarm",
        is_dispatch=True,
        resolved_name="#research_swarm",
        task_dispatch=SaseBlockTaskDispatchFacts(
            delivery_kind="research", output_stores=research
        ),
    )
    sase = SaseBlockProjectRefFacts(
        form="plus_tag",
        name="sase",
        target="sase",
        workflow=None,
        leading=True,
        nested=False,
        identity=None,
        resolved=True,
        disabled=False,
        ambiguous=False,
    )
    override = SaseBlockAnalysisFacts(project_refs=(sase,))
    return FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts() for text in RECIPES.values()}
        | {RECIPES["override"]: override},
        results={
            RECIPES["plan"]: SaseBlockAnalysisFacts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=("beads", "plans", "agents", "primary"),
            ),
            RECIPES["research"]: SaseBlockAnalysisFacts(
                macros=(swarm,), output_stores=research
            ),
            RECIPES["override"]: SaseBlockAnalysisFacts(
                output_stores=("beads", "agents", "primary")
            ),
        },
    )
