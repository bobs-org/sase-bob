"""The review hook behind ``runs.review: each`` on a standing SASE task.

sase asks for one run on a standing bead. The answer is a Bob task with
``#for(<bead>, keep=true)``: the one that ``sase bob add`` would find, or a new one.
Dispatch then works on it like on any other task, and Bryan reviews it in Obsidian.
A task that still waits for that review is found again, so no second one appears.

sase discovers it through the ``sase_standing_review`` entry point. Nothing else loads
this module, so importing ``pluggy`` here is fine.
"""

from __future__ import annotations

import pluggy

from bob_sase.add import add_task
from bob_sase.mirror import backtick_fence

#: ``sase.standing_review.hookimpl`` is this same marker. An older sase has neither.
hookimpl = pluggy.HookimplMarker("sase_standing_review")


class StandingReview:
    """Makes or finds the Bob task for one run of a standing task."""

    @hookimpl
    def standing_review_run(
        self, standing_id: str, title: str, evidence: str, recipe: str
    ) -> dict[str, object]:
        from bob_sase.config import load_config

        config = load_config()
        result = add_task(
            standing_id,
            title,
            agent=config.standing_tasks.agent,
            dry_run=False,
            keep=True,
            note=None,
            recipe=_with_evidence(recipe, evidence),
            config=config,
        )
        return {"task": result.locator, "created": result.action == "created"}


def _with_evidence(recipe: str, evidence: str) -> str:
    """Add what the check found, fenced, because it is data and not a recipe."""
    if not evidence.strip():
        return recipe
    fence = backtick_fence(evidence)
    return f"{recipe}\n\nWhat the check found:\n\n{fence}text\n{evidence}\n{fence}"


__all__ = ["StandingReview"]
