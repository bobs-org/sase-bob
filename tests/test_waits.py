"""Which waits hold a task, and how a task that can never start is refused."""

from __future__ import annotations

import pytest

from bob_sase.models import WAIT_STATES, TaskWait
from bob_sase.waits import URGENCY, early_start_note, refused_row, unfinished
from fakes.fake_vault import waits_on


def _wait(state: str, reason: str = "any", **changes: object) -> TaskWait:
    return TaskWait.from_json(waits_on(state, reason, **changes), "w")


def test_every_state_but_finished_holds_a_task() -> None:
    assert set(URGENCY) == WAIT_STATES - {"finished"}
    assert unfinished([_wait("finished", "landed")]) == ()
    assert unfinished([]) == ()


def test_the_most_urgent_wait_comes_first_and_equals_keep_their_order() -> None:
    waits = [
        _wait("waiting", title="one"),
        _wait("finished"),
        _wait("not_started"),
        _wait("waiting", title="two"),
        _wait("needs_you"),
        _wait("refused", "loop"),
    ]
    held = unfinished(waits)
    assert [wait.state for wait in held] == [*URGENCY, "waiting"]
    assert [wait.title for wait in held[-2:]] == ["one", "two"]


@pytest.mark.parametrize(
    ("reason", "row"),
    [
        (
            "target_canceled",
            "a task it starts after was canceled · remove that link, or link its "
            "replacement",
        ),
        (
            "target_missing",
            "a task it starts after can't be found · fix or remove that link",
        ),
        (
            "target_ambiguous",
            "a task it starts after matches more than one · fix or remove that link",
        ),
        (
            "not_a_task",
            "it starts after something that isn't a task · link a task, or remove "
            "that link",
        ),
        (
            "loop",
            "the tasks it starts after lead back to it · remove one of those links",
        ),
        (
            "from_a_newer_bob",
            "a task it starts after can never land · fix or remove that link",
        ),
    ],
)
def test_a_refusal_says_what_is_wrong_and_the_fix(reason: str, row: str) -> None:
    wait = _wait("refused", reason, title="SECRET errand", locator="x.md#^errand")
    assert refused_row(wait) == row
    renamed = _wait("refused", reason, label="blocked by {title}")
    assert refused_row(renamed) == row.replace("starts after", "blocked by {title}")


def test_a_claim_counts_the_tasks_it_does_not_wait_for() -> None:
    assert early_start_note(1) == "still waits for 1 other task"
    assert early_start_note(2) == "still waits for 2 other tasks"
