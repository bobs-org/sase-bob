"""Typed models: strict on what sase-bob acts on, lenient on extras."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from bob_sase.errors import BobContractError
from bob_sase.models import (
    SASE_BLOCK_DIAGNOSTIC_CODES,
    SASE_BLOCK_STATES,
    AgentList,
    AgentNote,
    AgentRequest,
    AnswerResult,
    BindResult,
    InstructionProblem,
    NoteInstructions,
    QuestionFacts,
    RequestImage,
    RequestsReport,
    SaseBlock,
    SaseBlockDiagnostic,
    TaskChanges,
    TaskNote,
    TaskReq,
    UpdateResult,
    sase_block_digest,
)
from fakes.fake_bob import fixture_json, v2_envelope
from fakes.fake_vault import CUT_SHORT, told, untellable


def _request(index: int = 0) -> dict[str, Any]:
    data: dict[str, Any] = v2_envelope(fixture_json("agents_requests.json"))[
        "requests"
    ][index]
    return copy.deepcopy(data)


def test_requests_report_parses_the_fixture() -> None:
    report = RequestsReport.from_json(fixture_json("agents_requests_v2.json"), 2)
    gkeep, blocked, gmail, research = report.requests
    assert report.warnings == ()

    assert gkeep.mode == "agent"
    assert gkeep.eligible is True
    assert gkeep.line == 10
    assert gkeep.snapshot.title == "Fix images from Google Keep!"
    assert gkeep.snapshot.reqs == (
        TaskReq(1, "render the image inline", path="1", depth=1, state="pending"),
        TaskReq(2, "make `Z` work on that line", path="2", depth=1, state="pending"),
    )
    assert gkeep.snapshot.notes == (
        TaskNote(
            "The image should be rendered (like `%c` does)! "
            "![[img/gkeep-20261214-1.png]]"
        ),
        TaskNote("Seen on the Mac too", stamp="2026-12-14 18:20"),
    )
    assert gkeep.snapshot.images == ("img/gkeep-20261214-1.png",)
    assert [entry.stem for entry in gkeep.parent_chain] == ["bob", "dev"]
    assert gkeep.parent_chain[0].sase_project == "bob-cli"
    assert gkeep.parent_chain[0].project_name_aliases == ("bob-cli",)
    assert gkeep.parent_chain[1].path == "dev.md"

    assert blocked.lane == "blocked"
    assert blocked.eligible is False
    assert blocked.blocked_reason == "unknown"
    assert blocked.mode == "agent_plan"

    assert gmail.block_id is None
    assert gmail.flags.gmail is True
    assert gmail.agent_links == ("agents/2026/sase-x7",)
    assert gmail.snapshot.reqs == (
        TaskReq(1, "Attach the lease", path="1", depth=1, state="pending"),
    )
    assert gmail.snapshot.notes == (TaskNote("Due Friday"),)

    assert research.mode == "agent_research"


def test_snapshot_relations_parse_flattened_targets() -> None:
    data = copy.deepcopy(fixture_json("mirror_task.json"))
    data["snapshot"]["relations"] = [
        {
            "kind": "depends-on",
            "origin": "authored",
            "targets": [
                {
                    "display": "Prepare",
                    "kind": "task",
                    "locator": "projects/other.md#^prep",
                    "lane": "next",
                    "chain_stems": ["other"],
                    "agent_stems": ["k3"],
                    "mail": False,
                }
            ],
        }
    ]
    request = AgentRequest.from_json(data, schema_version=2)
    assert request.mirror_capable
    relation = request.snapshot.relations
    assert relation is not None
    assert relation[0].kind == "depends-on"
    assert relation[0].targets[0].display == "Prepare"
    assert relation[0].targets[0].target.locator == "projects/other.md#^prep"
    assert relation[0].targets[0].target.agent_stems == ("k3",)


def test_request_image_parses_the_fixture() -> None:
    payload = fixture_json("agents_requests_image.json")
    image = RequestImage.from_json(payload["image"])
    assert image.index == 1
    assert image.size == 70
    assert (
        image.sha256
        == "94d24ce16470e85b9fcb41de06b3009cc835ad1138f8012845e6ab99d007dd6c"
    )
    assert image.data.startswith(b"\x89PNG")
    assert image.positions[0].owner_kind == "note"
    assert image.positions[0].embed_position == 1
    text = repr(image)
    assert "base64" not in text
    assert image.data not in text.encode()
    assert "bob.md" not in text
    assert payload["image"]["base64"] not in text


def test_request_image_rejects_a_digest_mismatch() -> None:
    payload = fixture_json("agents_requests_image.json")["image"]
    payload = dict(payload)
    payload["sha256"] = "0" * 64
    with pytest.raises(BobContractError, match="do not match sha256"):
        RequestImage.from_json(payload)


def test_request_image_rejects_a_size_mismatch() -> None:
    payload = fixture_json("agents_requests_image.json")["image"]
    payload = dict(payload)
    payload["size"] = 12
    with pytest.raises(BobContractError, match="decoded length"):
        RequestImage.from_json(payload)


def test_request_image_rejects_invalid_base64() -> None:
    payload = fixture_json("agents_requests_image.json")["image"]
    payload = dict(payload)
    payload["base64"] = "!!!!"
    with pytest.raises(BobContractError, match="base64"):
        RequestImage.from_json(payload)


def test_request_image_rejects_empty_positions() -> None:
    payload = fixture_json("agents_requests_image.json")["image"]
    payload = dict(payload)
    payload["positions"] = []
    with pytest.raises(BobContractError, match="positions"):
        RequestImage.from_json(payload)


def test_request_image_rejects_an_unknown_owner_kind() -> None:
    payload = fixture_json("agents_requests_image.json")["image"]
    payload = dict(payload)
    payload["positions"] = [
        {
            "owner_kind": "mail",
            "owner_position": 1,
            "embed_position": 1,
        }
    ]
    with pytest.raises(BobContractError, match="owner_kind"):
        RequestImage.from_json(payload)


def test_request_image_rejects_a_malformed_digest() -> None:
    payload = fixture_json("agents_requests_image.json")["image"]
    payload = dict(payload)
    payload["sha256"] = "not-a-digest"
    with pytest.raises(BobContractError, match="64-hex SHA-256"):
        RequestImage.from_json(payload)


def test_snapshot_items_may_be_bare_strings() -> None:
    data = _request()
    data["snapshot"]["reqs"] = ["first", "second"]
    data["snapshot"]["notes"] = ["a note"]
    snapshot = AgentRequest.from_json(data).snapshot
    assert snapshot.reqs == (TaskReq(1, "first"), TaskReq(2, "second"))
    assert snapshot.notes == (TaskNote("a note"),)


def test_extra_fields_are_kept_raw() -> None:
    data = _request()
    data["future_field"] = {"x": 1}
    request = AgentRequest.from_json(data)
    assert request.raw["future_field"] == {"x": 1}


def test_eligible_defaults_from_blocked_reason() -> None:
    data = _request(1)
    del data["eligible"]
    assert AgentRequest.from_json(data).eligible is False
    data = _request(0)
    del data["eligible"]
    assert AgentRequest.from_json(data).eligible is True


def test_optional_collections_may_be_absent() -> None:
    data = _request()
    for key in ("parent_chain", "agent_links", "flags", "block_id", "mode"):
        del data[key]
    request = AgentRequest.from_json(data)
    assert request.parent_chain == ()
    assert request.agent_links == ()
    assert request.flags.gmail is False
    assert request.mode is None


@pytest.mark.parametrize("count", [0, 1, 12])
def test_todo_count_reads_a_nonnegative_integer(count: int) -> None:
    data = _request()
    data["todo_count"] = count
    assert AgentRequest.from_json(data).todo_count == count


@pytest.mark.parametrize("value", [-1, True, False, 2.0, "2", "two", [2], {"n": 2}])
def test_a_malformed_todo_count_reads_as_zero_and_changes_nothing(value: Any) -> None:
    plain = AgentRequest.from_json(_request())
    assert plain.todo_count == 0
    data = _request()
    data["todo_count"] = value
    assert AgentRequest.from_json(data) == plain
    data["todo_count"] = None
    assert AgentRequest.from_json(data) == plain


def test_question_reads_the_facts_of_a_recorded_answer() -> None:
    before = AgentRequest.from_json(fixture_json("question_request.json")["request"])
    assert before.question == QuestionFacts("unanswered")
    assert not before.question.has_answer
    data = fixture_json("question_request_answered.json")["request"]
    after = AgentRequest.from_json(data)
    assert after.question is not None and after.question.has_answer
    assert after.question.state == "answered"
    assert after.question.signer == "athena.k3"
    assert after.question.stamp == "2026-12-22 19:30"
    assert after.question.digest == data["question"]["digest"]


@pytest.mark.parametrize("state", ["answered", "filed", "duplicate_answer", "newer"])
def test_every_state_but_unanswered_has_an_answer(state: str) -> None:
    data = {**_request(), "question": {"state": state}}
    question = AgentRequest.from_json(data).question
    assert question == QuestionFacts(state) and question.has_answer


def test_an_older_bob_and_an_ordinary_task_have_no_question() -> None:
    assert "question" not in _request()
    plain = AgentRequest.from_json(_request())
    assert plain.question is None
    assert AgentRequest.from_json({**_request(), "question": None}) == plain


@pytest.mark.parametrize("value", [True, "answered", [], {}, {"state": ""}])
def test_a_malformed_question_is_a_contract_error(value: Any) -> None:
    with pytest.raises(BobContractError, match="question"):
        AgentRequest.from_json({**_request(), "question": value})


@pytest.mark.parametrize("action", ["answered", "replaced", "unchanged"])
def test_answer_result_keeps_the_text_out_of_its_facts(action: str) -> None:
    name = "question_answer" + ("" if action == "answered" else f"_{action}")
    data = fixture_json(f"{name}.json")
    result = AnswerResult.from_json(data, 1)
    assert (result.action, result.changed) == (action, action != "unchanged")
    assert result.locator == "bob.md#^pair"
    assert result.question.signer == "athena.k3"
    assert data["question"]["answer"]["text"] not in repr(result)
    with pytest.raises(BobContractError, match="action"):
        AnswerResult.from_json({**data, "action": "filed"}, 1)


def test_agent_links_accept_objects() -> None:
    data = _request()
    data["agent_links"] = [{"target": "agents/2026/bob-cli-k3", "alias": "x"}]
    assert AgentRequest.from_json(data).agent_links == ("agents/2026/bob-cli-k3",)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.pop("locator"), r"requests\[0\]\.locator"),
        (lambda d: d.update(digest=""), "digest: expected a non-empty string"),
        (lambda d: d.update(mode="agent_party"), "mode: expected one of"),
        (lambda d: d.update(block_id=7), "block_id: expected a string or null"),
        (lambda d: d.update(eligible="yes"), "eligible: expected true or false"),
        (lambda d: d.update(parent_chain="bob"), "parent_chain: expected a list"),
        (lambda d: d["snapshot"].update(images=[1]), "images: expected a list of"),
        (lambda d: d["snapshot"].update(reqs=[3]), r"reqs\[0\]: expected a string"),
        (lambda d: d.update(snapshot=None), "snapshot: expected a JSON object"),
        (lambda d: d.update(flags=[]), "flags: expected a JSON object"),
    ],
)
def test_contract_violations_name_the_field(mutate: Any, message: str) -> None:
    data = _request()
    mutate(data)
    with pytest.raises(BobContractError, match=message):
        RequestsReport.from_json({"requests": [data]}, 2)


def test_requests_must_be_a_list() -> None:
    with pytest.raises(BobContractError, match="requests: expected a list"):
        RequestsReport.from_json({"requests": {}}, 2)


def test_agent_list_and_states() -> None:
    agents = AgentList.from_json(fixture_json("agents_list.json"), 1)
    running, review, failed = agents.agents
    assert running.is_active and running.is_known_state
    assert running.terminal is False
    assert not review.is_active
    assert review.terminal is True
    assert review.evidence == 3
    assert failed.state == "failed"
    assert agents.warnings == ()
    unknown = AgentList.from_json(fixture_json("agents_list_unknown_state.json"), 1)
    assert not unknown.agents[0].is_known_state
    assert not unknown.agents[0].is_active


def test_agent_note_evidence_must_be_a_count() -> None:
    data = fixture_json("agents_show.json")["agent_note"]
    data["evidence"] = True
    with pytest.raises(BobContractError, match="evidence: expected a whole number"):
        AgentNote.from_json(data)
    data["evidence"] = None
    assert AgentNote.from_json(data).evidence is None


def test_agent_note_empty_strings_read_as_null() -> None:
    data = fixture_json("agents_show.json")["agent_note"]
    data["summary"] = ""
    data["progress"] = ""
    data["report_artifact"] = ""
    data["gate_id"] = ""
    note = AgentNote.from_json(data)
    assert note.summary is None
    assert note.progress is None
    assert note.report_artifact is None
    assert note.gate_id is None


def test_agent_note_parses_progress_and_report_artifact() -> None:
    data = fixture_json("agents_show.json")["agent_note"]
    base = AgentNote.from_json(data)
    assert base.progress is None
    assert base.report_artifact is None
    assert base.gate_id is None
    enriched = dict(
        data,
        progress="2/4",
        report_artifact="file:explicit:99ab",
        gate_id="n-bob-launch-sase-1",
    )
    note = AgentNote.from_json(enriched)
    assert note.progress == "2/4"
    assert note.report_artifact == "file:explicit:99ab"
    assert note.gate_id == "n-bob-launch-sase-1"


def test_agent_note_parses_owner_and_owned() -> None:
    data = fixture_json("agents_show.json")["agent_note"]
    recorded = AgentNote.from_json(data)
    assert (recorded.owner, recorded.owned) == ("athena", True)

    older = {key: value for key, value in data.items() if key not in {"owner", "owned"}}
    missing = AgentNote.from_json(older)
    assert (missing.owner, missing.owned) == (None, None)

    nulls = AgentNote.from_json(older | {"owner": None, "owned": None})
    assert (nulls.owner, nulls.owned) == (None, None)

    mine = AgentNote.from_json(older | {"owner": "athena", "owned": True})
    assert (mine.owner, mine.owned) == ("athena", True)

    theirs = AgentNote.from_json(older | {"owner": "apollo", "owned": False})
    assert (theirs.owner, theirs.owned) == ("apollo", False)

    unset_writer = AgentNote.from_json(older | {"owner": None, "owned": False})
    assert (unset_writer.owner, unset_writer.owned) == (None, False)

    empty_owner = AgentNote.from_json(older | {"owner": "", "owned": True})
    assert (empty_owner.owner, empty_owner.owned) == (None, True)

    with pytest.raises(BobContractError, match="owner: expected a string or null"):
        AgentNote.from_json(older | {"owner": 123})
    with pytest.raises(BobContractError, match="owned: expected true or false"):
        AgentNote.from_json(older | {"owned": "yes"})
    with pytest.raises(BobContractError, match="owned: expected true or false"):
        AgentNote.from_json(older | {"owned": 1})


def test_an_agent_note_tells_what_became_of_the_changes_to_its_task() -> None:
    data = fixture_json("agents_show.json")["agent_note"]
    keys = ("sent", "at", "read_at", "state", "missed", "reason")
    unset = {f"task_changes_{key}": None for key in keys} | {"task_block_changed": None}
    older = {key: value for key, value in data.items() if key not in unset}
    # A bob that does not know the keys says nothing, and not that there are none.
    assert AgentNote.from_json(older).task_changes is None
    assert AgentNote.from_json(data).task_changes == TaskChanges()
    assert AgentNote.from_json(older | unset).task_changes == TaskChanges()
    at = "2026-12-25T12:00:00+00:00"
    facts = {
        "task_changes_sent": 2,
        "task_changes_at": at,
        "task_changes_state": "missed",
        "task_changes_missed": 1,
        "task_changes_reason": "private_link",
        "task_block_changed": True,
    }
    changes = AgentNote.from_json(data | unset | facts).task_changes
    assert changes == TaskChanges(
        sent=2,
        at=at,
        state="missed",
        missed=1,
        reason="private_link",
        block_changed=True,
    )


def test_bind_and_update_results() -> None:
    bind = BindResult.from_json(fixture_json("agents_bind.json"), 1)
    assert (bind.task, bind.block_id, bind.lane) == (
        "bob.md#^gkeep-images",
        "gkeep-images",
        "in_progress",
    )
    assert (bind.changed, bind.lane_before, bind.lane_raised) == (True, "ready", True)
    assert bind.replaced is None
    assert bind.note_created is True
    assert bind.link == "[[agents/2026/bob-cli-k3|🤖 bob-cli-k3]]"
    assert bind.agent.stem == "bob-cli-k3"
    assert bind.agent.state == "running"
    replay = BindResult.from_json(fixture_json("agents_bind_replay.json"), 1)
    assert replay.changed is False

    update = UpdateResult.from_json(fixture_json("agents_update.json"), 1)
    assert (update.state_before, update.state) == ("running", "review")
    assert update.agent.outcome == "done"
    assert update.agent.evidence_items == (
        "abc1234",
        "https://github.com/bobs-org/bob-cli/pull/7",
    )
    assert update.stale_run is False
    with pytest.raises(BobContractError, match="task"):
        BindResult.from_json(
            {"agent_note": fixture_json("agents_show.json")["agent_note"]}, 1
        )
    with pytest.raises(BobContractError, match="agent_note: expected a JSON object"):
        UpdateResult.from_json({"changed": True}, 1)


# --------------------------------------------------------------------------- #
# sase_block (bob agents requests schema_version 2)
# --------------------------------------------------------------------------- #

_TEXT = "%m:@xlarge\n#plan\n"


def _present(body: str = _TEXT, **overrides: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "state": "present",
        "text": body,
        "line": 11,
        "revision": sase_block_digest(body),
        "diagnostics": [],
    }
    block.update(overrides)
    return block


def _invalid(**overrides: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "state": "invalid",
        "text": None,
        "line": 14,
        "revision": None,
        "diagnostics": [
            {"code": "unclosed_sase_block", "line": 14, "message": "Close it."}
        ],
    }
    block.update(overrides)
    return block


_ABSENT: dict[str, Any] = {
    "state": "absent",
    "text": None,
    "line": None,
    "revision": None,
    "diagnostics": [],
}


def test_sase_block_constants() -> None:
    assert sorted(SASE_BLOCK_STATES) == ["absent", "invalid", "present"]
    assert sorted(SASE_BLOCK_DIAGNOSTIC_CODES) == [
        "ambiguous_sase_block_indent",
        "duplicate_sase_block",
        "unclosed_sase_block",
    ]


def test_sase_block_digest_is_sha256_over_the_exact_utf8_text() -> None:
    import hashlib

    digest = sase_block_digest("héllo\n")
    assert digest == "sha256:" + hashlib.sha256("héllo\n".encode()).hexdigest()
    assert sase_block_digest("a") != sase_block_digest("a\n")  # no normalization
    assert sase_block_digest("") == (
        "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )


def test_absent_block_parses_and_is_the_default() -> None:
    block = SaseBlock.from_json(_ABSENT)
    assert block == SaseBlock.absent()
    assert (block.is_absent, block.is_present, block.is_invalid) == (True, False, False)
    assert AgentRequest.from_json(_request()).sase_block == SaseBlock.absent()


def test_present_block_keeps_exact_text_and_verifies_the_digest() -> None:
    block = SaseBlock.from_json(_present("  indented\n\ntrail  \n"))
    assert block.is_present
    assert block.text == "  indented\n\ntrail  \n"
    assert block.line == 11
    assert block.revision == sase_block_digest("  indented\n\ntrail  \n")
    assert block == SaseBlock.for_text("  indented\n\ntrail  \n", line=11)
    assert block.diagnostics == ()


def test_invalid_block_keeps_every_diagnostic() -> None:
    block = SaseBlock.from_json(
        _invalid(
            diagnostics=[
                {"code": "duplicate_sase_block", "line": 16, "message": "Keep one."},
                {"code": "a_future_code", "line": None, "message": "New."},
            ]
        )
    )
    assert block.is_invalid
    assert block.text is None and block.revision is None
    assert block.line == 14
    assert block.diagnostics == (
        SaseBlockDiagnostic("duplicate_sase_block", 16, "Keep one."),
        SaseBlockDiagnostic("a_future_code", None, "New."),
    )


def test_a_sase_block_never_leaks_its_text_into_repr_or_errors() -> None:
    secret = "#plan PRIVATE-MARKER-4242\n"
    block = SaseBlock.from_json(_present(secret))
    assert "PRIVATE-MARKER" not in repr(block)
    request = AgentRequest.from_json(
        {**_request(), "sase_block": _present(secret)}, schema_version=2
    )
    assert "PRIVATE-MARKER" not in repr(request)
    for bad in (
        _present(secret, revision=sase_block_digest("other\n")),
        _present(secret, revision="sha256:" + "0" * 63),
        _present(secret, diagnostics=[{"code": "x", "line": 1, "message": "m"}]),
        {**_present(secret), "state": "absent"},
    ):
        with pytest.raises(BobContractError) as excinfo:
            SaseBlock.from_json(bad)
        assert "PRIVATE-MARKER" not in str(excinfo.value)


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ("present", "sase_block: expected a JSON object"),
        ({"state": "bogus"}, r"sase_block\.state: expected one of"),
        ({"state": 3}, r"sase_block\.state: expected one of"),
        ({}, r"sase_block\.state: expected one of"),
        (_present(line=0), "positive 1-based line"),
        (_present(line="11"), "expected a whole number"),
        (_present(text=None), "a present block needs text"),
        (_present(text=7), "a present block needs text"),
        (_present("", revision=None), "expected sha256:<64 lowercase hex>"),
        (_present("", revision=sase_block_digest("x")), "does not match the SHA-256"),
        (_present(revision=None), "expected sha256:<64 lowercase hex>"),
        (_present(revision="sha256:" + "A" * 64), "expected sha256:<64 lowercase hex>"),
        (_present(revision=sase_block_digest("zzz")), "does not match the SHA-256"),
        (
            _present(diagnostics=[{"code": "x", "line": 1, "message": "m"}]),
            "a present block has none",
        ),
        (_invalid(text="leaked"), "an invalid block carries no text or revision"),
        (_invalid(revision=sase_block_digest("x")), "carries no text or revision"),
        (_invalid(diagnostics=[]), "needs at least one diagnostic"),
        (_invalid(diagnostics=None), "needs at least one diagnostic"),
        (
            _invalid(diagnostics=[{"code": "", "line": 1, "message": "m"}]),
            r"diagnostics\[0\]\.code: expected a non-empty string",
        ),
        (
            _invalid(diagnostics=[{"code": "x", "line": 1}]),
            r"diagnostics\[0\]\.message: expected a non-empty string",
        ),
        (
            _invalid(diagnostics=[{"code": "x", "line": True, "message": "m"}]),
            r"diagnostics\[0\]\.line: expected a whole number",
        ),
        (_invalid(diagnostics="x"), "diagnostics: expected a list"),
        ({**_ABSENT, "text": "x"}, "an absent block carries no text or revision"),
        ({**_ABSENT, "revision": sase_block_digest("x")}, "carries no text"),
        ({**_ABSENT, "line": 3}, "carries no line or diagnostics"),
        (
            {**_ABSENT, "diagnostics": [{"code": "x", "line": 1, "message": "m"}]},
            "carries no line or diagnostics",
        ),
    ],
)
def test_sase_block_contract_violations_fail_closed(block: Any, message: str) -> None:
    with pytest.raises(BobContractError, match=message):
        SaseBlock.from_json(block)


def _machine(source: str) -> dict[str, Any]:
    return {
        "name": "apollo",
        "source": source,
        "known": True,
        "owner": "apollo",
        "owned": False,
    }


def test_a_fence_that_only_names_a_machine_is_a_request_without_a_recipe() -> None:
    data = {**_request(), "sase_block": _present(""), "machine": _machine("block")}
    request = AgentRequest.from_json(data, schema_version=3)
    assert request.sase_block == SaseBlock.absent()
    assert request.machine.name == "apollo"
    assert request.machine.source == "block"
    # A recipe beside the machine is still the recipe, byte for byte.
    data["sase_block"] = _present("\n")
    kept = AgentRequest.from_json(data, schema_version=3)
    assert kept.sase_block.is_present
    assert kept.sase_block.text == "\n"


def test_an_empty_fence_that_names_no_machine_fails_closed() -> None:
    data = {**_request(), "sase_block": _present(""), "machine": _machine("default")}
    message = r"request\.sase_block\.text: .* names no machine needs non-empty text"
    with pytest.raises(BobContractError, match=message):
        AgentRequest.from_json(data, schema_version=3)
    # Schema 2 has no machine to name, so its empty text stays a violation.
    with pytest.raises(BobContractError, match=message):
        AgentRequest.from_json(data, schema_version=2)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("source", "guess", r"machine\.source: expected one of .* got 'guess'"),
        ("known", "yes", r"machine\.known: expected true or false, got 'yes'"),
        ("owned", None, r"machine\.owned: expected true or false, got None"),
        ("auto", "yes", r"machine\.auto: expected true or false, got 'yes'"),
    ],
)
def test_a_malformed_machine_never_falls_back_to_owned(
    key: str, value: object, message: str
) -> None:
    data = {**_request(), "machine": {**_machine("block"), key: value}}
    with pytest.raises(BobContractError, match=message):
        AgentRequest.from_json(data, schema_version=3)


def test_a_machine_that_bob_has_yet_to_pick_is_auto() -> None:
    wire = _machine("block") | {"name": "auto", "known": False, "auto": True}
    data = {**_request(), "machine": wire, "sase_block": _present("")}
    request = AgentRequest.from_json(data, schema_version=3)
    assert request.machine.auto and not request.machine.known
    assert request.machine.to_json() == wire
    # A fence that holds nothing but the word is no recipe.
    assert request.sase_block.is_absent
    named = AgentRequest.from_json(
        {**data, "machine": _machine("block")}, schema_version=3
    )
    assert named.machine.auto is False and "auto" not in named.machine.to_json()


def test_a_v2_request_requires_its_sase_block() -> None:
    data = _request()
    del data["sase_block"]
    with pytest.raises(
        BobContractError, match=r"request\.sase_block: schema_version 2"
    ):
        AgentRequest.from_json(data, schema_version=2)
    data["sase_block"] = None
    with pytest.raises(BobContractError, match="must report sase_block"):
        AgentRequest.from_json(data, schema_version=2)
    data["sase_block"] = dict(_ABSENT)
    request = AgentRequest.from_json(data, schema_version=2)
    assert request.schema_version == 2
    assert request.sase_block.is_absent


def test_a_request_may_not_omit_sase_block_even_at_schema_1() -> None:
    data = fixture_json("agents_requests.json")["requests"][0]
    with pytest.raises(BobContractError, match="must report sase_block"):
        AgentRequest.from_json(data)
    with pytest.raises(BobContractError, match="must report sase_block"):
        AgentRequest.from_json(data, schema_version=1)
    data["sase_block"] = None
    with pytest.raises(BobContractError, match="must report sase_block"):
        AgentRequest.from_json(data, schema_version=1)
    data["sase_block"] = _present()
    request = AgentRequest.from_json(data, schema_version=2)
    assert request.sase_block.is_present
    data["sase_block"] = _present(revision="sha256:" + "0" * 64)
    with pytest.raises(BobContractError, match="does not match"):
        AgentRequest.from_json(data)


def test_the_v2_fixture_matches_bobs_wire_format() -> None:
    report = RequestsReport.from_json(fixture_json("agents_requests_v2.json"), 2)
    assert report.schema_version == 2
    assert [r.sase_block.state for r in report.requests] == [
        "present",
        "absent",
        "invalid",
        "absent",
    ]
    assert {r.sase_block.state for r in report.requests} == SASE_BLOCK_STATES
    invalid = report.requests[2].sase_block
    assert {d.code for d in invalid.diagnostics} <= SASE_BLOCK_DIAGNOSTIC_CODES
    # The v1 fields parse exactly as before (compared on the recorded v1 wire,
    # which this sase-bob no longer accepts as a successful envelope).
    v1 = fixture_json("agents_requests.json")["requests"]
    assert [r.locator for r in report.requests] == [r["locator"] for r in v1]
    # Bob frames the block bytes into both digests: tasks that own a present or
    # invalid block hash differently from their block-free v1 twins, while the
    # block-free tasks keep their v1 digests exactly.
    for v2_request, v1_raw in zip(report.requests, v1, strict=True):
        same = v2_request.sase_block.is_absent
        assert (v2_request.digest == v1_raw["digest"]) is same
        assert (v2_request.intent_digest == v1_raw["intent_digest"]) is same
    present = report.requests[0].sase_block
    assert present.text is not None
    assert present.revision == sase_block_digest(present.text)


def test_a_v2_report_without_blocks_fails_closed() -> None:
    with pytest.raises(BobContractError, match=r"requests\[0\]\.sase_block"):
        RequestsReport.from_json(fixture_json("agents_requests.json"), 2)


# --------------------------------------------------------------------------- #
# agent_instructions
# --------------------------------------------------------------------------- #


def _instructed(value: Any) -> AgentRequest:
    data = _request()
    data["parent_chain"][1]["agent_instructions"] = value
    return AgentRequest.from_json(data)


def test_a_note_without_instructions_reads_as_none() -> None:
    """Also what every bob older than the property sends."""
    older = AgentRequest.from_json(_request())
    assert [entry.instructions for entry in older.parent_chain] == [None, None]
    assert _instructed(None).parent_chain == older.parent_chain


def test_instructions_parse_and_stay_out_of_every_repr() -> None:
    request = _instructed(told("SENTINEL one", "SENTINEL two"))
    found = request.parent_chain[1].instructions
    assert found is not None and found.known and found.problems == ()
    assert [[part.text for part in item] for item in found.items] == [
        ["SENTINEL one"],
        ["SENTINEL two"],
    ]
    for value in (request, request.parent_chain, found):
        assert "SENTINEL" not in repr(value)

    unreadable = _instructed(untellable()).parent_chain[1].instructions
    assert unreadable == NoteInstructions(
        problems=(InstructionProblem("comment_dropped", 3, CUT_SHORT),)
    )


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("Check the tests", "agent_instructions: expected a JSON object"),
        ({**told("x"), "state": "odd"}, "expected items when present"),
        ({**told("x"), "state": None}, "state: expected a non-empty string"),
        (told(), "expected items when present"),
        ({**untellable(), "diagnostics": []}, "diagnostics when invalid"),
        ({**untellable(), "items": told("x")["items"]}, "diagnostics when invalid"),
        ({**told("x"), "items": ["x"]}, r"items\[0\]: expected a JSON object"),
        ({**told("x"), "items": [{"text": "x"}]}, "expected an inline part list"),
        (
            {**untellable(), "diagnostics": [{"code": "not_text", "line": 2}]},
            r"diagnostics\[0\]\.message",
        ),
    ],
)
def test_an_unexpected_instructions_shape_is_a_contract_violation(
    value: Any, message: str
) -> None:
    with pytest.raises(BobContractError, match=message):
        _instructed(value)


@pytest.mark.parametrize("part", [{"t": "embed", "attachment": 1}, {"t": "hologram"}])
def test_an_instruction_part_this_bridge_cannot_render_is_not_known(
    part: dict[str, Any],
) -> None:
    found = _instructed(told([part])).parent_chain[1].instructions
    assert found is not None and not found.known
