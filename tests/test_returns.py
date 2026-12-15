"""The bob-return block: parsing, validation, and the state mapping."""

from __future__ import annotations

import pytest

from bob_sase.returns import (
    RESPONSE_TAIL,
    SUMMARY_MAX,
    VERIFY_MAX,
    find_blocks,
    read_return,
    response_tail,
    settle,
)

DONE = """\
I fixed it.

```bob-return
outcome: done
summary: Pictures copy into img/
verify: Run bob gkeep pull on a note with a picture
evidence:
  - abc1234
  - https://github.com/bobs-org/bob-cli/pull/7
```
"""


def _response(body: str, fence: str = "```") -> str:
    return f"All done.\n\n{fence}bob-return\n{body}\n{fence}\n"


def test_done_with_evidence_is_review() -> None:
    reading = read_return(DONE)
    assert reading.problem is None
    block = reading.block
    assert block is not None
    assert block.outcome == "done"
    assert block.summary == "Pictures copy into img/"
    assert block.verify == "Run bob gkeep pull on a note with a picture"
    assert block.evidence == ("abc1234", "https://github.com/bobs-org/bob-cli/pull/7")
    assert block.evidence_payload() == list(block.evidence)
    settlement = settle(reading)
    assert (settlement.state, settlement.event) == ("review", None)


def test_partial_with_evidence_is_review() -> None:
    reading = read_return(_response("outcome: partial\nevidence: [abc1234]"))
    assert settle(reading).state == "review"


@pytest.mark.parametrize(
    "body",
    [
        "outcome: done\nsummary: did it",
        "outcome: done\nevidence: []",
        "outcome: partial\nno_evidence: a design note, nothing to point at",
    ],
)
def test_done_or_partial_without_evidence_is_review_thin(body: str) -> None:
    assert settle(read_return(_response(body))).state == "review_thin"


def test_no_evidence_is_passed_on_as_the_reason() -> None:
    reading = read_return(_response("outcome: done\nno_evidence: research only"))
    assert reading.block is not None
    assert reading.block.evidence_payload() == {"no_evidence": "research only"}


def test_declined() -> None:
    reading = read_return(_response("outcome: declined\nsummary: Needs Bryan's call"))
    settlement = settle(reading)
    assert settlement.state == "declined"
    assert settlement.block is not None
    assert settlement.block.summary == "Needs Bryan's call"


def test_outcome_is_case_insensitive() -> None:
    block = read_return(_response("outcome: DONE\nevidence: [x]")).block
    assert block is not None and block.outcome == "done"


@pytest.mark.parametrize("response", [None, "", "Done, no block here."])
def test_missing_block_is_review_thin(response: str | None) -> None:
    reading = read_return(response)
    assert reading.block is None
    settlement = settle(reading)
    assert (settlement.state, settlement.event) == ("review_thin", "no return block")


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("outcome: [done", "invalid return block:"),
        ("- outcome: done", "expected a YAML mapping"),
        ("just words", "expected a YAML mapping"),
        ("summary: no outcome", "outcome must be one of done, partial, declined"),
        ("outcome: finished", "outcome must be one of"),
        ("outcome: {a: 1}", "outcome must be one of"),
    ],
)
def test_malformed_block_is_review_thin_with_the_reason(
    body: str, problem: str
) -> None:
    reading = read_return(_response(body))
    assert reading.block is None
    assert reading.problem is not None and problem in reading.problem
    settlement = settle(reading)
    assert settlement.state == "review_thin"
    assert settlement.event is not None and problem in settlement.event


def test_multiple_blocks_read_the_last() -> None:
    response = _response("outcome: declined") + DONE
    reading = read_return(response)
    assert reading.block is not None and reading.block.outcome == "done"
    assert reading.notes == ("2 return blocks; read the last",)
    assert settle(reading).event == "2 return blocks; read the last"


def test_a_malformed_last_block_wins_over_an_earlier_good_one() -> None:
    reading = read_return(DONE + _response("outcome: nope"))
    assert reading.block is None
    event = settle(reading).event
    assert event is not None
    assert event.startswith("invalid return block")
    assert event.endswith("2 return blocks; read the last")


def test_longer_and_tilde_fences() -> None:
    body = "outcome: done\nevidence:\n  - |\n    ```inner```"
    assert read_return(_response(body, fence="````")).block is not None
    assert read_return(_response("outcome: done", fence="~~~")).block is not None
    # A shorter fence inside does not close a longer one.
    assert find_blocks("````bob-return\nouter: 1\n```\nstill: in\n````\n") == [
        "outer: 1\n```\nstill: in"
    ]


def test_unclosed_block_runs_to_the_end() -> None:
    reading = read_return("ok\n```bob-return\noutcome: done\nevidence: [abc]\n")
    assert reading.block is not None and reading.block.evidence == ("abc",)


def test_other_code_blocks_are_ignored_even_when_unbalanced() -> None:
    # A tail that starts inside some other code block still finds the return.
    response = "print('x')\n```\n\n" + DONE
    assert settle(read_return(response)).state == "review"


def test_long_text_is_cut_and_noted() -> None:
    body = f"outcome: done\nsummary: {'s' * 400}\nverify: {'v' * 400}\nevidence: [x]"
    reading = read_return(_response(body))
    assert reading.block is not None
    assert reading.block.summary is not None
    assert len(reading.block.summary) == SUMMARY_MAX
    assert reading.block.summary.endswith("…")
    assert reading.block.verify is not None
    assert len(reading.block.verify) == VERIFY_MAX
    assert reading.notes == (
        f"summary cut to {SUMMARY_MAX} characters",
        f"verify cut to {VERIFY_MAX} characters",
    )
    assert settle(reading).state == "review"


def test_multiline_text_collapses_to_one_line() -> None:
    body = "outcome: done\nsummary: |\n  line one\n  line two\nevidence: [x]"
    block = read_return(_response(body)).block
    assert block is not None and block.summary == "line one line two"


def test_evidence_shapes() -> None:
    scalar = read_return(_response("outcome: done\nevidence: abc1234")).block
    assert scalar is not None and scalar.evidence == ("abc1234",)

    body = "outcome: done\nevidence:\n  - abc\n  - {sha: 1}\n  - abc\n  - 42"
    reading = read_return(_response(body))
    assert reading.block is not None
    assert reading.block.evidence == ("abc", "42")
    assert "1 evidence item(s) ignored: expected text" in reading.notes

    many = "outcome: done\nevidence: [" + ", ".join(f"e{i}" for i in range(30)) + "]"
    capped = read_return(_response(many))
    assert capped.block is not None and len(capped.block.evidence) == 20
    assert "evidence cut to 20 items" in capped.notes


def test_evidence_beats_no_evidence() -> None:
    reading = read_return(_response("outcome: done\nevidence: [a]\nno_evidence: b"))
    assert reading.block is not None
    assert reading.block.no_evidence is None
    assert reading.block.evidence_payload() == ["a"]
    assert "evidence given; ignored no_evidence" in reading.notes


def test_non_text_summary_is_ignored_and_noted() -> None:
    reading = read_return(_response("outcome: done\nsummary: [a, b]\nevidence: [x]"))
    assert reading.block is not None and reading.block.summary is None
    assert "summary ignored: expected one line of text" in reading.notes


def test_response_tail_keeps_the_end() -> None:
    long = "x" * (RESPONSE_TAIL * 2) + DONE
    tail = response_tail(long)
    assert len(tail) == RESPONSE_TAIL
    assert settle(read_return(tail)).state == "review"
