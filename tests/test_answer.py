"""``sase bob answer``: the answer goes to Bob, and only a pointer to the bead."""

from __future__ import annotations

import json
from typing import Any

import pytest

from bob_sase.answer import ANSWER_NO_EVIDENCE, ANSWER_SUMMARY, ANSWER_VERIFY
from bob_sase.cli import main
from bob_sase.returns import SUMMARY_MAX, VERIFY_MAX
from bob_sase.sase_client import SaseClient, SaseNotFoundError
from fakes.fake_bob import FakeBob, FakeCli, fixture_json

pytestmark = pytest.mark.usefixtures("use_config")

BEAD = "sase-q1"
ANSWER = "Run the pair command on athena."
DETAIL = "Pairing is per device."
LOCATOR = "[[bob#^pair]]"
RETURN = ["bead", "return", BEAD, "-o", "done"]
DIGEST = fixture_json("question_answer.json")["question"]["answer"]["digest"]
RECEIPT = f"--answer-digest={DIGEST}"


@pytest.fixture
def bob(fake_bob: FakeBob) -> FakeBob:
    """A bob whose question task ``sase-q1`` is working on."""
    fake_bob.modern()
    fake_bob.respond(["agents", "show"], fixture="question_agents_show.json")
    fake_bob.respond(["questions", "answer"], fixture="question_answer.json")
    return fake_bob


@pytest.fixture
def sase(fake_sase: FakeCli) -> FakeCli:
    fake_sase.respond(["bead", "return"])
    return fake_sase


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(["answer", *argv], prog="sase bob")
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any]:
    code, out, err = _run(capsys, "-f", "json", *argv)
    assert err == ""
    return code, json.loads(out)


def _refuse(bob: FakeBob, fixture: str, *, exit: int) -> dict[str, Any]:
    bob.respond(["questions", "answer"], fixture=fixture, exit=exit)
    error: dict[str, Any] = fixture_json(fixture)["error"]
    return error


def test_the_answer_goes_to_the_task_and_a_pointer_to_the_bead(
    bob: FakeBob, sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    evidence = ["-e", "abc1234", "-e", "file:explicit:rep001"]
    code, out, err = _run(capsys, BEAD, ANSWER, "-n", DETAIL, "-n", "- b", *evidence)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "✓ answered the Bob task",
        "✓ recorded the return on sase-q1; close it as usual",
    ]
    assert bob.argvs() == [
        ["agents", "show", "--agent", BEAD, "-f", "json"],
        [
            *("questions", "answer", LOCATOR),
            *(f"--note={DETAIL}", "--note=- b"),
            *("-f", "json", "--", ANSWER),
        ],
    ]
    assert sase.argvs() == [
        [
            *RETURN,
            f"--summary={ANSWER_SUMMARY}",
            f"--verify={ANSWER_VERIFY}",
            "--evidence=abc1234",
            "--evidence=file:explicit:rep001",
            RECEIPT,
        ]
    ]
    assert len(ANSWER_SUMMARY) <= SUMMARY_MAX and len(ANSWER_VERIFY) <= VERIFY_MAX


def test_without_evidence_the_return_says_where_the_answer_is(
    bob: FakeBob, sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _out, _err = _run(capsys, BEAD, "--", "-1 is the exit code.")
    assert code == 0
    assert bob.argvs()[-1][-4:] == ["-f", "json", "--", "-1 is the exit code."]
    (argv,) = sase.argvs()
    assert argv[-2:] == [f"--no-evidence={ANSWER_NO_EVIDENCE}", RECEIPT]
    assert not any(arg.startswith("--evidence") for arg in argv)


def test_json_reports_the_answer_facts_without_its_text(
    bob: FakeBob, sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = _json(capsys, BEAD, ANSWER, "-n", DETAIL)
    recorded = fixture_json("question_answer.json")["question"]
    assert code == 0
    assert payload == {
        "schema_version": 1,
        "command": "answer",
        "ok": True,
        "bead": BEAD,
        "changed": True,
        "action": "answered",
        "question": {
            "locator": recorded["locator"],
            "state": "answered",
            "signer": "athena.k3",
            "stamp": "2026-12-22 19:30",
            "digest": recorded["answer"]["digest"],
        },
    }


def test_the_answer_never_reaches_the_bead_or_the_output(
    bob: FakeBob, sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    for fmt in ("text", "json"):
        _code, out, err = _run(capsys, "-f", fmt, BEAD, ANSWER, "-n", DETAIL)
        for private in (ANSWER, DETAIL, "How do I pair"):
            assert private not in out + err
    title = fixture_json("question_answer.json")["question"]["title"]
    for argv in sase.argvs():
        flat = " ".join(argv)
        assert not any(text in flat for text in (ANSWER, DETAIL, title, "bob#^pair"))


def test_a_failed_return_is_finished_by_the_same_command(
    bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_sase.respond_sequence(
        ["bead", "return"],
        [{"stderr": "Error: the bead store is busy\n", "exit": 1}, {"exit": 0}],
    )
    bob.respond_sequence(
        ["questions", "answer"],
        [
            {"fixture": "question_answer.json"},
            {"fixture": "question_answer_unchanged.json"},
        ],
    )
    command = (BEAD, ANSWER, "-n", DETAIL)

    code, out, err = _run(capsys, *command)
    assert (code, out) == (1, "")
    assert "the answer is on the Bob task, but its return is not" in err
    assert "the bead store is busy" in err
    assert "run the same command again" in err
    assert ANSWER not in err

    code, out, err = _run(capsys, *command)
    assert (code, err) == (0, "")
    assert out.splitlines()[0] == "✓ the Bob task already has this answer"
    first, second = (argv for argv in bob.argvs() if argv[0] == "questions")
    assert first == second
    assert len(fake_sase.argvs()) == 2


def test_an_older_sase_gets_the_same_return_without_a_receipt(
    bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = (
        "usage: sase [-h] [-H] [-F <flag>] [-f <flag>] [-p] {bead} ...\n"
        f"sase: error: unrecognized arguments: {RECEIPT}\n"
    )
    fake_sase.respond_sequence(
        ["bead", "return"], [{"stderr": refusal, "exit": 2}, {"exit": 0}]
    )
    code, out, err = _run(capsys, BEAD, ANSWER)
    assert (code, err) == (0, "")
    assert out.splitlines()[-1] == "✓ recorded the return on sase-q1; close it as usual"
    first, second = fake_sase.argvs()
    assert first == [*second, RECEIPT]


def test_a_refused_receipt_is_never_dropped(
    bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_sase.respond(["bead", "return"], stderr="Error: bad answer_digest\n", exit=2)
    code, payload = _json(capsys, BEAD, ANSWER)
    assert (code, payload["error"]["code"]) == (1, "return_failed")
    assert "bad answer_digest" in payload["error"]["message"]
    assert len(fake_sase.argvs()) == 1


def test_a_failed_return_has_its_own_json_code(
    bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_sase.respond(["bead", "return"], stderr="Error: bead is closed\n", exit=1)
    code, payload = _json(capsys, BEAD, ANSWER)
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "return_failed"
    assert "bead is closed" in payload["error"]["message"]


@pytest.mark.parametrize(
    ("fixture", "exit"),
    [
        ("error_question_answer_exists.json", 2),
        ("error_question_not_a_question.json", 2),
        ("error_question_digest_mismatch.json", 3),
    ],
)
def test_bobs_refusals_pass_through_and_record_no_return(
    bob: FakeBob,
    sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    fixture: str,
    exit: int,
) -> None:
    error = _refuse(bob, fixture, exit=exit)
    code, out, err = _run(capsys, BEAD, ANSWER)
    assert (code, out, err) == (exit, "", f"error: {error['message']}\n")
    code, payload = _json(capsys, BEAD, ANSWER)
    assert code == exit
    assert payload["error"] == {**error, "hint": None}
    assert sase.argvs() == []


def test_a_busy_vault_passes_through_as_a_host_problem(
    bob: FakeBob, sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    bob.respond(
        ["questions", "answer"],
        json_data={
            "ok": False,
            "schema_version": 1,
            "error": {"code": "lock_busy", "message": "the vault lock stayed held"},
        },
        exit=1,
    )
    code, payload = _json(capsys, BEAD, ANSWER)
    assert (code, payload["error"]["code"]) == (1, "lock_busy")
    assert sase.argvs() == []


def test_a_replacement_passes_the_digest_it_read(
    bob: FakeBob, sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    bob.respond(["questions", "answer"], fixture="question_answer_replaced.json")
    code, out, _err = _run(capsys, BEAD, "Pair from the phone.", "-r", "9fe0cc7bc7c2")
    assert code == 0
    assert out.splitlines()[0] == "✓ replaced the answer on the Bob task"
    assert "--replace=9fe0cc7bc7c2" in bob.argvs()[-1]
    replaced = fixture_json("question_answer_replaced.json")["question"]["answer"]
    (argv,) = sase.argvs()
    assert argv[-1] == f"--answer-digest={replaced['digest']}" != RECEIPT


def test_a_bob_without_questions_says_to_update_it(
    fake_bob: FakeBob, sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern().respond(["agents", "show"], fixture="question_agents_show.json")
    code, out, err = _run(capsys, BEAD, ANSWER)
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        "error: this bob has no `bob questions` command",
        "hint: update bob-cli on this machine, then run the same command again",
    ]
    assert sase.argvs() == []


def test_an_unreadable_bob_failure_does_not_echo_the_answer(
    bob: FakeBob, sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    bob.respond(["questions", "answer"], stderr=f"panicked at {ANSWER}\n", exit=101)
    code, out, err = _run(capsys, BEAD, ANSWER)
    assert (code, out) == (1, "")
    assert "`bob questions answer` failed (exit 101)" in err
    assert ANSWER not in err
    assert sase.argvs() == []


def test_only_the_bead_of_a_bob_task_can_be_answered(
    fake_bob: FakeBob, sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()  # ``show`` answers with a note `#bob` bound without a bead.
    code, payload = _json(capsys, "bob-cli-k3", ANSWER)
    assert (code, payload["error"]["code"]) == (2, "not_a_task_bead")

    gone = fixture_json("question_agents_show.json")
    gone["agent_note"]["task"] = None
    fake_bob.respond(["agents", "show"], json_data=gone)
    code, payload = _json(capsys, BEAD, ANSWER)
    assert (code, payload["error"]["code"]) == (2, "no_task")

    missing = {
        "ok": False,
        "schema_version": 1,
        "error": {"code": "agent_note_missing", "message": "no agent note sase-q9"},
    }
    fake_bob.respond(["agents", "show"], json_data=missing, exit=2)
    code, payload = _json(capsys, "sase-q9", ANSWER)
    assert (code, payload["error"]["code"]) == (2, "agent_note_missing")

    assert all(argv[0] != "questions" for argv in fake_bob.argvs())
    assert sase.argvs() == []


def test_a_missing_sase_leaves_the_answer_and_says_so(
    bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(self: SaseClient) -> str:
        raise SaseNotFoundError("`sase` is not on PATH")

    monkeypatch.setattr(SaseClient, "executable", missing)
    code, payload = _json(capsys, BEAD, ANSWER)
    assert (code, payload["error"]["code"]) == (1, "return_failed")
    assert "is not on PATH" in payload["error"]["message"]
