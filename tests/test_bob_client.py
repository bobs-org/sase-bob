"""BobClient against the fake ``bob``: argv, parsing, and teaching errors."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bob_sase.bob_client import (
    AGENTS_VERBS,
    BOB_AGENTS_RELEASE,
    CONTRACTS,
    BobClient,
    BobVersion,
    check_schema_version,
    parse_agents_verbs,
    parse_release,
)
from bob_sase.errors import (
    BobAgentsUnavailableError,
    BobCommandError,
    BobContractError,
    BobImageUnavailableError,
    BobMailUnavailableError,
    BobNotFoundError,
    BobSchemaVersionError,
)
from bob_sase.models import (
    AgentNote,
    SaseBlock,
    TaskChanges,
    VaultSync,
    sase_block_digest,
)
from fakes.fake_bob import (
    FakeBob,
    agents_help,
    attachment_export_envelope,
    fixture_json,
    v2_envelope,
    v3_envelope,
    v4_envelope,
)
from fakes.fake_vault import waits_on
from fakes.mail import mail_envelope, request_envelope


def _client() -> BobClient:
    return BobClient("bob")


# --------------------------------------------------------------------------- #
# Discovery and version
# --------------------------------------------------------------------------- #


def test_version_parses_a_dev_build() -> None:
    version = BobVersion.parse("bob 0.9.0+24.g2f5437d\n")
    assert version.release == (0, 9, 0)
    assert version.local == "24.g2f5437d"
    assert version.text == "0.9.0+24.g2f5437d"
    assert version.at_least(BOB_AGENTS_RELEASE) is False
    assert version.at_least("0.9.0") is True


def test_version_parses_a_release_and_garbage() -> None:
    assert BobVersion.parse("bob 0.10.0").text == "0.10.0"
    garbage = BobVersion.parse("bob, the builder")
    assert garbage.release is None
    assert garbage.text == "bob, the builder"
    assert garbage.at_least("0.10.0") is None
    assert BobVersion.parse("").raw == ""
    assert parse_release("nope") is None
    assert BobVersion.parse("bob 0.10.0").at_least("nope") is None


def test_version_runs_bob(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    assert _client().version().release == (0, 10, 0)
    assert fake_bob.argvs() == [["--version"]]


def test_version_failure_is_a_command_error(fake_bob: FakeBob) -> None:
    fake_bob.respond(["--version"], stderr="boom\n", exit=1)
    with pytest.raises(BobCommandError, match="boom"):
        _client().version()


def test_missing_bob_teaches(tmp_path: Path) -> None:
    client = BobClient("bob", env={"PATH": str(tmp_path)})
    with pytest.raises(BobNotFoundError) as excinfo:
        client.executable()
    assert "bob_sase.bob_bin" in (excinfo.value.hint or "")
    assert "hint:" in str(excinfo.value)


def test_explicit_bob_path(fake_bob: FakeBob, tmp_path: Path) -> None:
    fake_bob.modern()
    assert BobClient(str(fake_bob.path)).executable() == str(fake_bob.path)
    with pytest.raises(BobNotFoundError):
        BobClient(str(tmp_path / "nowhere" / "bob")).executable()


def test_agents_available(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    assert _client().agents_available() is True
    fake_bob.legacy()
    assert _client().agents_available() is False


def test_agents_help_lists_the_verbs(fake_bob: FakeBob) -> None:
    fake_bob.dev_build(missing=["show"])
    help_text = _client().agents_help()
    assert help_text is not None
    assert parse_agents_verbs(help_text) == {"bind", "list", "requests", "update"}
    fake_bob.legacy()
    assert _client().agents_help() is None


def test_parse_agents_verbs() -> None:
    assert AGENTS_VERBS == ("requests", "list", "show", "bind", "update")
    assert parse_agents_verbs(agents_help()) == set(AGENTS_VERBS)
    # Only the Commands section counts: examples and options never do.
    assert parse_agents_verbs("Usage: bob agents <COMMAND>\n") == frozenset()
    legacy_clap = "SUBCOMMANDS:\n    list    List\n    help    Print help\n"
    assert parse_agents_verbs(legacy_clap) == {"list", "help"}
    trailing = "Commands:\n  bind  Bind\nOptions:\n  show  not a verb\n"
    assert parse_agents_verbs(trailing) == {"bind"}


def test_agents_probe_other_failure_raises(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "--help"], stderr="segfault\n", exit=139)
    with pytest.raises(BobCommandError, match="segfault"):
        _client().agents_available()


# --------------------------------------------------------------------------- #
# Read verbs
# --------------------------------------------------------------------------- #


def test_requests(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    report = _client().requests()
    assert report.schema_version == 3
    assert report.machines.current_host == "athena"
    assert [r.locator for r in report.requests] == [
        "bob.md#^gkeep-images",
        "bob.md#^bridge",
        "bob.md@370b9c67",
        "bob.md#^apps",
    ]
    assert all(r.sase_block.is_absent for r in report.requests)
    # One of them is a Gmail Task, so the client also asks what this bob can do.
    assert fake_bob.argvs() == [
        ["agents", "requests", "-f", "json"],
        ["agents", "requests", "--help"],
    ]


def test_requests_v3_reads_every_sase_block_state(fake_bob: FakeBob) -> None:
    fake_bob.requests_v3()
    report = _client().requests()
    assert report.schema_version == 3
    present, absent_one, invalid, absent_two = (r.sase_block for r in report.requests)
    assert present.is_present
    # Recorded from a real bob: the structural dedent keeps the deeper indent
    # and the single framing newline before the closing fence is dropped.
    recipe = "%m:@xlarge\n#plan Render Keep images inline\n  keep the indented detail"
    assert present.text == recipe
    assert present.line == 15
    assert present.revision == sase_block_digest(recipe)
    assert absent_one.is_absent and absent_two.is_absent
    assert invalid.is_invalid
    assert invalid.line == 25
    assert [(d.code, d.line) for d in invalid.diagnostics] == [
        ("duplicate_sase_block", 28),
        ("unclosed_sase_block", 28),
    ]
    assert {r.schema_version for r in report.requests} == {3}
    assert all(r.machine.owned for r in report.requests)


def test_requests_v2_fails_closed(fake_bob: FakeBob) -> None:
    fake_bob.modern().requests_v2()
    with pytest.raises(BobSchemaVersionError) as excinfo:
        _client().requests()
    assert (excinfo.value.verb, excinfo.value.got, excinfo.value.supported) == (
        "agents requests",
        2,
        (3, 4),
    )
    assert "answers schema_version 3" in (excinfo.value.hint or "")


def test_requests_v1_fails_closed(fake_bob: FakeBob) -> None:
    fake_bob.modern().requests_v1()
    with pytest.raises(BobSchemaVersionError) as excinfo:
        _client().requests()
    assert (excinfo.value.verb, excinfo.value.got, excinfo.value.supported) == (
        "agents requests",
        1,
        (3, 4),
    )
    assert "answers schema_version 3" in (excinfo.value.hint or "")


def test_requests_v2_without_a_sase_block_fails_closed(fake_bob: FakeBob) -> None:
    data = v3_envelope(fixture_json("agents_requests_v2.json"))
    del data["requests"][1]["sase_block"]
    fake_bob.respond(["agents", "requests"], json_data=data)
    with pytest.raises(BobContractError, match=r"requests\[1\]\.sase_block"):
        _client().requests()


def test_requests_v2_with_a_null_sase_block_fails_closed(fake_bob: FakeBob) -> None:
    data = v3_envelope(fixture_json("agents_requests_v2.json"))
    data["requests"][0]["sase_block"] = None
    fake_bob.respond(["agents", "requests"], json_data=data)
    with pytest.raises(BobContractError, match="must report sase_block"):
        _client().requests()


def test_requests_v2_with_a_tampered_digest_fails_closed(fake_bob: FakeBob) -> None:
    data = v3_envelope(fixture_json("agents_requests_v2.json"))
    data["requests"][0]["sase_block"]["text"] += "\n#extra"
    fake_bob.respond(["agents", "requests"], json_data=data)
    with pytest.raises(BobContractError, match="does not match the SHA-256") as excinfo:
        _client().requests()
    assert "#extra" not in str(excinfo.value)


def _single_v3(**block: object) -> dict[str, object]:
    single = v3_envelope(fixture_json("agents_requests_task_v2.json"))
    single["request"]["sase_block"] = block
    return single


@pytest.mark.parametrize("verb", ["task", "note_line"])
def test_single_request_reads_follow_the_answer_version(
    fake_bob: FakeBob, verb: str
) -> None:
    text = "%m:@xlarge\n"
    single = _single_v3(
        state="present", text=text, line=11, revision=sase_block_digest(text)
    )
    fake_bob.respond(["agents", "requests"], json_data=single)
    if verb == "task":
        request = _client().request_for_task("x")
    else:
        request = _client().request_for_note_line("bob.md", 10)
    assert request.schema_version == 3
    assert request.sase_block == SaseBlock.for_text(text, line=11)


@pytest.mark.parametrize("verb", ["task", "note_line"])
def test_single_request_reads_fail_closed_on_a_v2_answer_without_a_block(
    fake_bob: FakeBob, verb: str
) -> None:
    single = v3_envelope(fixture_json("agents_requests_task_v2.json"))
    del single["request"]["sase_block"]
    fake_bob.respond(["agents", "requests"], json_data=single)
    with pytest.raises(BobContractError, match="must report sase_block"):
        if verb == "task":
            _client().request_for_task("x")
        else:
            _client().request_for_note_line("bob.md", 10)


def test_request_for_task(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    request = _client().request_for_task("bob:gkeep-images")
    assert request.block_id == "gkeep-images"
    assert fake_bob.argvs() == [
        ["agents", "requests", "--task", "bob:gkeep-images", "-f", "json"]
    ]


def test_request_for_task_reads_the_request_object(fake_bob: FakeBob) -> None:
    single = v3_envelope(fixture_json("agents_requests_task_v2.json"))
    assert set(single) >= {"request", "warnings", "machines"}
    fake_bob.respond(["agents", "requests"], stdout=json.dumps(single))
    request = _client().request_for_task("x")
    assert request.locator == "bob.md#^gkeep-images"
    assert request.digest == single["request"]["digest"]
    assert request.sase_block.is_present


def test_request_for_task_needs_a_request_object(fake_bob: FakeBob) -> None:
    fake_bob.respond(
        ["agents", "requests"],
        json_data=v3_envelope(fixture_json("agents_requests_v2.json")),
    )
    with pytest.raises(BobContractError, match="no `request` object"):
        _client().request_for_task("x")


def test_request_for_task_bad_locator(fake_bob: FakeBob) -> None:
    fake_bob.respond(
        ["agents", "requests"], fixture="error_invalid_locator.json", exit=2
    )
    with pytest.raises(BobCommandError) as excinfo:
        _client().request_for_task("[[bob#gkeep-images]]")
    assert excinfo.value.error_code == "invalid_locator"


def test_request_for_note_line_sends_note_and_line(fake_bob: FakeBob) -> None:
    single = v3_envelope(fixture_json("agents_requests_task_v2.json"))
    fake_bob.respond(["agents", "requests"], stdout=json.dumps(single))
    request = _client().request_for_note_line("bob.md", 10)
    assert request.locator == "bob.md#^gkeep-images"
    assert request.line == 10
    assert request.sase_block.is_present
    assert fake_bob.argvs() == [
        ["agents", "requests", "--note", "bob.md", "--line", "10", "-f", "json"]
    ]


def test_request_for_note_line_requires_request_object(fake_bob: FakeBob) -> None:
    fake_bob.respond(
        ["agents", "requests"],
        json_data=v3_envelope(fixture_json("agents_requests_v2.json")),
    )
    with pytest.raises(BobContractError, match="no `request` object"):
        _client().request_for_note_line("bob.md", 10)


def test_request_image_streams_one_payload(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    fake_bob.respond(
        [
            "agents",
            "requests",
            "--task",
            "bob.md#^gkeep-images",
            "--image-index",
        ],
        json_data=v3_envelope(fixture_json("agents_requests_image_v2.json")),
    )
    image = _client().request_image(
        "bob.md#^gkeep-images", expect="234ada6d5833", index=1
    )
    assert image.index == 1
    assert image.size == 70
    assert image.data.startswith(b"\x89PNG")
    assert "bob.md" not in repr(image)
    assert fake_bob.argvs() == [
        [
            "agents",
            "requests",
            "--task",
            "bob.md#^gkeep-images",
            "--image-index",
            "1",
            "--expect",
            "234ada6d5833",
            "-f",
            "json",
        ]
    ]


def test_request_image_redacts_bytes_from_errors(fake_bob: FakeBob) -> None:
    blob = "A" * 80
    fake_bob.respond(
        ["agents", "requests", "--task", "x", "--image-index"],
        json_data={
            "ok": False,
            "schema_version": 1,
            "error": {"code": "not_writer", "message": "not the writer"},
            "image": {"base64": blob},
        },
        exit=2,
    )
    with pytest.raises(BobCommandError) as excinfo:
        _client().request_image("x", expect="234ada6d5833", index=1)
    error = excinfo.value
    assert error.error_code == "not_writer"
    assert error.payload is not None
    assert error.payload["image"]["base64"] == "<redacted>"
    assert blob not in str(error)
    assert blob not in repr(error)


def test_request_image_missing_capability_is_actionable(fake_bob: FakeBob) -> None:
    fake_bob.without_image_export()
    fake_bob.respond(
        ["agents", "requests", "--task", "x", "--image-index"],
        stderr="error: unexpected argument '--image-index' found\n",
        exit=2,
    )
    with pytest.raises(BobImageUnavailableError, match="cannot export task images"):
        _client().request_image("x", expect="234ada6d5833", index=1)


def test_image_export_available(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    assert _client().image_export_available() is True
    fake_bob.without_image_export()
    assert _client().image_export_available() is False


def test_request_image_rejects_a_zero_index(fake_bob: FakeBob) -> None:
    with pytest.raises(ValueError, match="positive 1-based"):
        _client().request_image("x", expect="234ada6d5833", index=0)


def test_request_image_rejects_an_empty_expect(fake_bob: FakeBob) -> None:
    with pytest.raises(ValueError, match="current task block digest"):
        _client().request_image("x", expect="", index=1)


def _image_payload() -> dict[str, object]:
    payload: dict[str, object] = v3_envelope(
        copy.deepcopy(fixture_json("agents_requests_image_v2.json"))
    )
    return payload


def _attachment_payload() -> dict[str, object]:
    return attachment_export_envelope()


def test_request_attachment_streams_one_payload(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    fake_bob.respond(
        [
            "agents",
            "requests",
            "--task",
            "bob.md#^gkeep-images",
            "--attachment-index",
        ],
        json_data=_attachment_payload(),
    )
    attachment = _client().request_attachment(
        "bob.md#^gkeep-images", expect="234ada6d5833", index=1
    )
    assert attachment.index == 1
    assert attachment.kind == "image"
    assert attachment.data.startswith(b"\x89PNG")
    assert fake_bob.argvs() == [
        [
            "agents",
            "requests",
            "--task",
            "bob.md#^gkeep-images",
            "--attachment-index",
            "1",
            "--expect",
            "234ada6d5833",
            "-f",
            "json",
        ]
    ]


def test_request_attachment_error_envelope_stays_command_error(
    fake_bob: FakeBob,
) -> None:
    fake_bob.respond(
        ["agents", "requests", "--task", "x", "--attachment-index"],
        json_data={
            "ok": False,
            "schema_version": 1,
            "error": {"code": "digest_mismatch", "message": "stale digest"},
        },
        exit=3,
    )
    with pytest.raises(BobCommandError) as excinfo:
        _client().request_attachment("x", expect="234ada6d5833", index=1)
    assert excinfo.value.error_code == "digest_mismatch"


def test_request_image_rejects_a_stale_digest(fake_bob: FakeBob) -> None:
    payload = _image_payload()
    request = payload["request"]
    assert isinstance(request, dict)
    request["digest"] = "deadbeefdead"
    fake_bob.respond(
        ["agents", "requests", "--task", "bob.md#^gkeep-images", "--image-index"],
        json_data=payload,
    )
    with pytest.raises(BobContractError, match="does not match --expect"):
        _client().request_image("bob.md#^gkeep-images", expect="234ada6d5833", index=1)


def test_request_image_rejects_an_index_mismatch(fake_bob: FakeBob) -> None:
    payload = _image_payload()
    image = payload["image"]
    assert isinstance(image, dict)
    image["index"] = 2
    fake_bob.respond(
        ["agents", "requests", "--task", "bob.md#^gkeep-images", "--image-index"],
        json_data=payload,
    )
    with pytest.raises(BobContractError, match="does not match --image-index"):
        _client().request_image("bob.md#^gkeep-images", expect="234ada6d5833", index=1)


def test_request_image_rejects_an_out_of_range_index(fake_bob: FakeBob) -> None:
    payload = _image_payload()
    request = payload["request"]
    assert isinstance(request, dict)
    snapshot = request["snapshot"]
    assert isinstance(snapshot, dict)
    snapshot["images"] = []
    fake_bob.respond(
        ["agents", "requests", "--task", "bob.md#^gkeep-images", "--image-index"],
        json_data=payload,
    )
    with pytest.raises(BobContractError, match="outside this task's image range"):
        _client().request_image("bob.md#^gkeep-images", expect="234ada6d5833", index=1)


def test_request_image_rejects_a_residence_mismatch(fake_bob: FakeBob) -> None:
    payload = _image_payload()
    image = payload["image"]
    assert isinstance(image, dict)
    image["note"] = "other.md"
    fake_bob.respond(
        ["agents", "requests", "--task", "bob.md#^gkeep-images", "--image-index"],
        json_data=payload,
    )
    with pytest.raises(BobContractError, match="does not match the task residence"):
        _client().request_image("bob.md#^gkeep-images", expect="234ada6d5833", index=1)


def test_request_image_requires_an_image_object(fake_bob: FakeBob) -> None:
    payload = _image_payload()
    del payload["image"]
    fake_bob.respond(
        ["agents", "requests", "--task", "bob.md#^gkeep-images", "--image-index"],
        json_data=payload,
    )
    with pytest.raises(BobContractError, match="no `image` object"):
        _client().request_image("bob.md#^gkeep-images", expect="234ada6d5833", index=1)


def test_request_image_requires_a_request_object(fake_bob: FakeBob) -> None:
    payload = _image_payload()
    del payload["request"]
    fake_bob.respond(
        ["agents", "requests", "--task", "bob.md#^gkeep-images", "--image-index"],
        json_data=payload,
    )
    with pytest.raises(BobContractError, match="no `request` object"):
        _client().request_image("bob.md#^gkeep-images", expect="234ada6d5833", index=1)


def test_list_agents(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    agents = _client().list_agents()
    assert [a.stem for a in agents.active] == ["bob-cli-k3"]
    assert agents.count_by_state() == {"failed": 1, "review": 1, "running": 1}
    assert fake_bob.argvs() == [["agents", "list", "-f", "json"]]


def test_show_agent(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    note = _client().show_agent("bob-cli-k3")
    assert note.state == "running"
    assert note.task == "[[bob#^gkeep-images]]"
    assert fake_bob.argvs() == [
        ["agents", "show", "--agent", "bob-cli-k3", "-f", "json"]
    ]


# --------------------------------------------------------------------------- #
# Write verbs
# --------------------------------------------------------------------------- #


def test_bind_sends_every_given_flag(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    result = _client().bind(
        task="bob:gkeep-images",
        agent="bob-cli-k3",
        expect="234ada6d5833",
        run="20261214183300",
        host="athena",
        model="claude/opus",
        project="bob-cli",
        mode="manual",
    )
    assert result.changed is True
    assert result.lane_raised is True
    assert result.agent.stem == "bob-cli-k3"
    assert fake_bob.argvs() == [
        [
            "agents",
            "bind",
            "--task",
            "bob:gkeep-images",
            "--agent",
            "bob-cli-k3",
            "--expect",
            "234ada6d5833",
            "--run",
            "20261214183300",
            "--host",
            "athena",
            "--model",
            "claude/opus",
            "--project",
            "bob-cli",
            "--mode",
            "manual",
            "-f",
            "json",
        ]
    ]


def test_bind_omits_unset_flags(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    _client().bind(task="t", agent="a")
    assert fake_bob.argvs() == [
        ["agents", "bind", "--task", "t", "--agent", "a", "-f", "json"]
    ]


def test_bind_refusal_carries_bobs_error(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "bind"], fixture="error_task_closed.json", exit=2)
    with pytest.raises(BobCommandError) as excinfo:
        _client().bind(task="bob:done-thing", agent="a")
    error = excinfo.value
    assert error.returncode == 2
    assert error.error_code == "task_closed"
    assert "only a live task can be bound" in error.message


def test_bind_stale_digest_exits_3(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "bind"], fixture="error_digest_mismatch.json", exit=3)
    with pytest.raises(BobCommandError) as excinfo:
        _client().bind(task="t", agent="a", expect="0000")
    assert excinfo.value.returncode == 3
    assert excinfo.value.error_code == "digest_mismatch"


def test_update_without_evidence(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    result = _client().update(agent="bob-cli-k3", run="r1", state="review")
    assert result.changed is True
    assert result.agent.state == "review"
    assert fake_bob.argvs() == [
        [
            "agents",
            "update",
            "--agent",
            "bob-cli-k3",
            "--run",
            "r1",
            "--state",
            "review",
            "-f",
            "json",
        ]
    ]


def test_update_passes_evidence_through_a_temp_file(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    evidence = ["abc1234", "https://github.com/bobs-org/bob-cli/pull/1"]
    _client().update(
        agent="bob-cli-k3",
        run="r1",
        outcome="done",
        summary="s",
        verify="v",
        evidence=evidence,
        event="returned",
    )
    (call,) = fake_bob.calls()
    assert call["evidence"] == evidence
    argv = call["argv"]
    ref = argv[argv.index("--evidence-json") + 1]
    assert ref.startswith("@")
    assert not Path(ref[1:]).exists()
    for flag in ("--outcome", "--summary", "--verify", "--event"):
        assert flag in argv


# --------------------------------------------------------------------------- #
# Contract enforcement
# --------------------------------------------------------------------------- #


def test_newer_schema_version_teaches_to_update_bob_sase(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "requests"], fixture="agents_requests_v5.json")
    with pytest.raises(BobSchemaVersionError) as excinfo:
        _client().requests()
    error = excinfo.value
    assert (error.verb, error.got, error.supported) == ("agents requests", 5, (3, 4))
    assert "understands only 3, 4" in error.message
    assert "update sase-bob" in (error.hint or "")
    assert "still emits schema_version 4" in (error.hint or "")


@pytest.mark.parametrize("version", [0, 1, 2, 5])
def test_requests_refuse_unsupported_schema_versions(
    fake_bob: FakeBob, version: int
) -> None:
    data = v3_envelope(fixture_json("agents_requests_v2.json"))
    data["schema_version"] = version
    fake_bob.respond(["agents", "requests"], json_data=data)
    with pytest.raises(BobSchemaVersionError) as excinfo:
        _client().requests()
    assert excinfo.value.got == version


def test_the_requests_contract_accepts_v3_and_v4() -> None:
    assert CONTRACTS["agents requests"].supported == (3, 4)
    # Every other verb stays at v1 until bob-cli moves it.
    for verb, contract in CONTRACTS.items():
        if verb != "agents requests":
            assert contract.supported == (1,)


FINISHED = waits_on("finished", "landed", locator=None, through=["old.md#^was"])


@pytest.mark.parametrize("task", [False, True])
def test_a_bob_with_wait_labels_says_what_each_task_waits_for(
    fake_bob: FakeBob, task: bool
) -> None:
    waits = [FINISHED, waits_on("needs_you", "from_a_newer_bob")]
    fake_bob.requests_v4(waits, task=task)
    if task:
        requests = (_client().request_for_task("bob.md#^gkeep-images"),)
    else:
        report = _client().requests()
        requests = report.requests
        assert (report.schema_version, report.agent_wait_labels) == (
            4,
            ("starts after",),
        )
    for request in requests:
        # A reason that this release does not know is kept as it is.
        assert [wait.to_json() for wait in request.waits_for] == waits
        assert request.waits_for[0].through == ("old.md#^was",)


def test_the_waits_of_a_real_bob(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "requests"], fixture="waits_requests.json")
    fake_bob.respond(
        ["agents", "requests", "--task"], fixture="waits_request_task.json"
    )
    report = _client().requests()
    docs, announce, plants = report.requests
    assert [(wait.state, wait.locator) for wait in docs.waits_for] == [
        ("finished", "bob.md#^library"),
        ("not_started", "bob.md#^parser"),
    ]
    (missing,) = announce.waits_for
    assert (missing.state, missing.reason) == ("refused", "target_missing")
    # Nothing was found, so the title is the link as somebody wrote it.
    assert (missing.locator, missing.title) == (None, "#^release")
    assert plants.waits_for == ()
    assert _client().request_for_task("bob:docs").waits_for == docs.waits_for


def test_a_bob_without_wait_labels_holds_nothing(fake_bob: FakeBob) -> None:
    data = v3_envelope(fixture_json("agents_requests_v2.json"))
    fake_bob.respond(["agents", "requests"], json_data=data)
    report = _client().requests()
    assert report.agent_wait_labels == ()
    assert {request.waits_for for request in report.requests} == {()}
    # A bob from before the setting does not name it at all.
    del data["agent_wait_labels"]
    fake_bob.respond(["agents", "requests"], json_data=data)
    assert _client().requests().agent_wait_labels is None


@pytest.mark.parametrize(
    ("waits", "message"),
    [
        (None, "must report waits_for"),
        ("absent", "must report waits_for"),
        ("text", "waits_for"),
        ([FINISHED | {"state": "paused"}], r"waits_for\[0\]\.state: .*'paused'"),
        ([{k: v for k, v in FINISHED.items() if k != "state"}], "state"),
        ([{k: v for k, v in FINISHED.items() if k != "reason"}], "reason"),
    ],
)
def test_a_wait_that_cannot_be_read_never_counts_as_none(
    fake_bob: FakeBob, waits: Any, message: str
) -> None:
    data = v4_envelope(fixture_json("agents_requests_v2.json"))
    if waits == "absent":
        del data["requests"][0]["waits_for"]
    else:
        data["requests"][0]["waits_for"] = waits
    fake_bob.respond(["agents", "requests"], json_data=data)
    with pytest.raises(BobContractError, match=message):
        _client().requests()


def _requests_call(verb: str) -> object:
    client = _client()
    if verb == "collection":
        return client.requests()
    if verb == "task":
        return client.request_for_task("x")
    if verb == "note_line":
        return client.request_for_note_line("bob.md", 10)
    if verb == "image":
        return client.request_image("x", expect="234ada6d5833", index=1)
    return client.request_attachment("x", expect="234ada6d5833", index=1)


@pytest.mark.parametrize(
    "verb", ["collection", "task", "note_line", "image", "attachment"]
)
@pytest.mark.parametrize("version", [None, 0, 1, 2])
def test_every_requests_path_refuses_non_v3_envelopes(
    fake_bob: FakeBob, verb: str, version: int | None
) -> None:
    if verb == "collection":
        data: dict[str, object] = v3_envelope(fixture_json("agents_requests_v2.json"))
    elif verb in {"task", "note_line"}:
        data = v3_envelope(fixture_json("agents_requests_task_v2.json"))
    elif verb == "image":
        data = _image_payload()
    else:
        data = _attachment_payload()
    if version is None:
        data.pop("schema_version", None)
    else:
        data["schema_version"] = version
    fake_bob.respond(["agents", "requests"], json_data=data)
    expected = BobContractError if version is None else BobSchemaVersionError
    with pytest.raises(expected):
        _requests_call(verb)


def test_older_schema_version_teaches_to_update_bob() -> None:
    with pytest.raises(BobSchemaVersionError) as excinfo:
        check_schema_version(CONTRACTS["agents list"], {"schema_version": 0})
    assert BOB_AGENTS_RELEASE in (excinfo.value.hint or "")


@pytest.mark.parametrize("version", [None, "1", True])
def test_schema_version_must_be_an_integer(version: object) -> None:
    with pytest.raises(BobContractError, match="no integer schema_version"):
        check_schema_version(CONTRACTS["agents list"], {"schema_version": version})


def test_invalid_json(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "list"], stdout="{not json")
    with pytest.raises(BobContractError, match="invalid JSON"):
        _client().list_agents()


def test_empty_output(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "list"], stdout="  \n")
    with pytest.raises(BobContractError, match="printed no JSON object"):
        _client().list_agents()


def test_non_object_json(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "list"], stdout="[1, 2]")
    with pytest.raises(BobContractError, match="expected a JSON object"):
        _client().list_agents()


def test_ok_false_on_exit_zero_is_a_command_error(fake_bob: FakeBob) -> None:
    fake_bob.respond(
        ["agents", "list"], stdout='{"ok": false, "error": "vault is locked"}'
    )
    with pytest.raises(BobCommandError, match="vault is locked"):
        _client().list_agents()


def test_failure_with_text_stdout_uses_stderr(fake_bob: FakeBob) -> None:
    fake_bob.respond(
        ["agents", "list"], stdout="not json", stderr="error: no vault\n", exit=1
    )
    with pytest.raises(BobCommandError, match="no vault") as excinfo:
        _client().list_agents()
    assert excinfo.value.error_code is None
    assert excinfo.value.payload is None


def test_failure_without_output(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "list"], exit=1)
    with pytest.raises(BobCommandError, match="no error output"):
        _client().list_agents()


def test_legacy_bob_teaches_the_release_needed(fake_bob: FakeBob) -> None:
    fake_bob.legacy()
    with pytest.raises(BobAgentsUnavailableError) as excinfo:
        _client().list_agents()
    assert BOB_AGENTS_RELEASE in (excinfo.value.hint or "")


def test_timeout(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "list"], fixture="agents_list.json", sleep=5)
    client = BobClient("bob", timeout=0.2)
    with pytest.raises(BobCommandError, match="timed out") as excinfo:
        client.list_agents()
    assert excinfo.value.returncode is None


def test_bob_vanishing_between_lookup_and_run(
    fake_bob: FakeBob, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bob.modern()
    client = _client()
    monkeypatch.setattr(client, "executable", lambda: str(fake_bob.root / "gone"))
    with pytest.raises(BobNotFoundError, match="could not run"):
        client.version()


# --------------------------------------------------------------------------- #
# Dispatch writes: anchor and refuse (recorded from a real bob)
# --------------------------------------------------------------------------- #


def test_requests_carry_the_dispatch_identity_fields(fake_bob: FakeBob) -> None:
    fake_bob.respond(
        ["agents", "requests"],
        json_data=v3_envelope(fixture_json("agents_requests_twins_v2.json")),
    )
    requests = _client().requests().requests
    twins = [r for r in requests if r.residence == "garden.md"]
    assert [t.occurrence for t in twins] == [0, 1]
    assert all(t.dispatch_ready for t in requests)
    assert twins[0].intent_digest == twins[1].intent_digest
    assert twins[1].locator == "garden.md#^water-plants"
    assert twins[1].digest != twins[1].intent_digest  # the block ID is excluded
    assert twins[0].note_revision == twins[1].note_revision


def test_requests_from_an_older_bob_are_not_dispatch_ready() -> None:
    from bob_sase.models import AgentRequest

    data = v2_envelope(fixture_json("agents_requests.json"))["requests"][0]
    for key in ("occurrence", "note_revision", "intent_digest"):
        data.pop(key, None)
    request = AgentRequest.from_json(data)
    assert request.occurrence is None
    assert not request.dispatch_ready


def test_link_stems_name_the_linked_agent_notes() -> None:
    from bob_sase.models import AgentRequest

    data = v2_envelope(fixture_json("agents_requests.json"))["requests"][2]
    request = AgentRequest.from_json(data)
    assert request.link_stems == ("sase-x7",)


def test_anchor_sends_the_guards_and_the_dispatch_origin(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "anchor"], fixture="agents_anchor.json")
    result = _client().anchor(
        task="garden.md@4b1d0e2a~2",
        intent_digest="04939dd36c9b",
        note_revision="5e157353198f9422",
        occurrence=1,
    )
    assert result.changed is True
    assert result.block_id_minted is True
    assert result.locator == "garden.md#^water-plants"
    assert result.block_id == "water-plants"
    assert result.intent_digest == "04939dd36c9b"
    assert fake_bob.argvs() == [
        [
            "agents",
            "anchor",
            "--task",
            "garden.md@4b1d0e2a~2",
            "--expect",
            "04939dd36c9b",
            "--revision",
            "5e157353198f9422",
            "--occurrence",
            "1",
            "--origin",
            "dispatch",
            "-f",
            "json",
        ]
    ]


def test_anchor_replay_reports_unchanged(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "anchor"], fixture="agents_anchor_replay.json")
    result = _client().anchor(
        task="garden.md#^water-plants",
        intent_digest="04939dd36c9b",
        note_revision="0" * 16,
        occurrence=1,
    )
    assert (result.changed, result.block_id_minted) == (False, False)


def test_anchor_digest_mismatch_exits_3(fake_bob: FakeBob) -> None:
    fake_bob.respond(
        ["agents", "anchor"], fixture="error_anchor_digest_mismatch.json", exit=3
    )
    with pytest.raises(BobCommandError) as excinfo:
        _client().anchor(
            task="t", intent_digest="0" * 12, note_revision="0" * 16, occurrence=0
        )
    assert excinfo.value.returncode == 3
    assert excinfo.value.error_code == "digest_mismatch"


def test_a_host_that_is_not_the_writer_is_refused(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "anchor"], fixture="error_not_writer.json", exit=2)
    with pytest.raises(BobCommandError) as excinfo:
        _client().anchor(
            task="t", intent_digest="0" * 12, note_revision="0" * 16, occurrence=0
        )
    assert excinfo.value.error_code == "not_writer"
    assert "agents.writer" in excinfo.value.message


def test_place_asks_for_a_machine(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "requests"], fixture="agents_place_request.json")
    fake_bob.respond(["agents", "place"], fixture="agents_place.json")
    found = _client().request_for_task("bob:fix-gate")
    assert found.machine.auto and found.machine.owned
    assert found.intent_digest is not None
    result = _client().place(task=found.locator, intent_digest=found.intent_digest)
    assert (result.changed, result.queued) == (True, False)
    assert (result.locator, result.machine) == ("bob.md#^fix-gate", "athena")
    assert result.intent_digest != found.intent_digest
    assert fake_bob.argvs()[-1] == [
        "agents",
        "place",
        "--task",
        "bob.md#^fix-gate",
        "--expect",
        found.intent_digest,
        "--origin",
        "dispatch",
        "-f",
        "json",
    ]


def test_refuse_writes_one_row(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "refuse"], fixture="agents_refuse.json")
    result = _client().refuse(
        task="garden.md#^water-plants",
        reason="not open for dispatch",
        fix="add bob-cli to dispatch_ok",
    )
    assert (result.changed, result.action) == (True, "added")
    assert result.row == "⚠️ AGENT: not open for dispatch · add bob-cli to dispatch_ok"
    assert fake_bob.argvs() == [
        [
            "agents",
            "refuse",
            "--task",
            "garden.md#^water-plants",
            "--reason",
            "not open for dispatch",
            "--fix",
            "add bob-cli to dispatch_ok",
            "--origin",
            "dispatch",
            "-f",
            "json",
        ]
    ]


def test_refuse_replay_and_clear(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "refuse"], fixture="agents_refuse_replay.json")
    replay = _client().refuse(task="t", reason="r", fix="f")
    assert (replay.changed, replay.action) == (False, "unchanged")
    fake_bob.respond(["agents", "refuse"], fixture="agents_refuse_clear.json")
    cleared = _client().refuse(task="t", clear=True)
    assert (cleared.changed, cleared.action, cleared.row) == (True, "cleared", None)
    assert fake_bob.argvs()[-1] == [
        "agents",
        "refuse",
        "--task",
        "t",
        "--clear",
        "--origin",
        "dispatch",
        "-f",
        "json",
    ]


def test_refuse_needs_a_reason_and_a_fix_unless_clearing() -> None:
    with pytest.raises(ValueError, match="reason and a fix"):
        _client().refuse(task="t", reason="r")


def test_refuse_rejects_an_unknown_action() -> None:
    from bob_sase.errors import BobContractError
    from bob_sase.models import RefuseResult

    data = {**fixture_json("agents_refuse.json"), "action": "exploded"}
    with pytest.raises(BobContractError, match="action"):
        RefuseResult.from_json(data, 1)


def test_dispatch_verbs_stay_out_of_the_status_verb_list() -> None:
    from bob_sase.bob_client import DISPATCH_CONTRACTS

    verbs = {"agents anchor", "agents place", "agents refuse"}
    assert set(DISPATCH_CONTRACTS) == verbs
    assert all(contract.writes for contract in DISPATCH_CONTRACTS.values())
    assert verbs.isdisjoint(f"agents {verb}" for verb in AGENTS_VERBS)


# --------------------------------------------------------------------------- #
# Claim mode (bind --state claimed --origin dispatch)
# --------------------------------------------------------------------------- #

CLAIM_REQUEST = "00000000-0000-4000-8000-000000000001"


def test_claim_sends_the_claim_flags_with_the_request_as_run(
    fake_bob: FakeBob,
) -> None:
    fake_bob.respond(["agents", "bind"], fixture="agents_bind_claim.json")
    result = _client().claim(
        task="garden.md#^water-plants",
        bead="sase-q1",
        request=CLAIM_REQUEST,
        expect="0123456789ab",
        project="bob-cli",
        mode="direct",
    )
    assert result.changed is True and result.adopted is False
    assert result.consumed_tags == ("#agent",)
    assert result.link == "[[agents/2026/sase-q1|🤖 sase-q1]]"
    assert result.lane_raised is True
    note = result.agent
    assert (note.state, note.origin) == ("claimed", "dispatch")
    assert (note.request, note.bead, note.run) == (
        CLAIM_REQUEST,
        "sase-q1",
        CLAIM_REQUEST,
    )
    assert note.host is None and note.launched_at is None
    assert fake_bob.argvs() == [
        [
            "agents",
            "bind",
            "--task",
            "garden.md#^water-plants",
            "--agent",
            "sase-q1",
            "--run",
            CLAIM_REQUEST,
            "--state",
            "claimed",
            "--origin",
            "dispatch",
            "--request",
            CLAIM_REQUEST,
            "--bead",
            "sase-q1",
            "--project",
            "bob-cli",
            "--mode",
            "direct",
            "--expect",
            "0123456789ab",
            "-f",
            "json",
        ]
    ]


def test_claim_omits_unset_options(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "bind"], fixture="agents_bind_claim_replay.json")
    result = _client().claim(task="t", bead="sase-q1", request=CLAIM_REQUEST)
    assert result.changed is False and result.consumed_tags == ()
    (argv,) = fake_bob.argvs()
    assert "--expect" not in argv and "--project" not in argv
    assert "--mode" not in argv


def test_a_claim_for_another_request_is_a_request_conflict(
    fake_bob: FakeBob,
) -> None:
    fake_bob.respond(["agents", "bind"], fixture="error_request_conflict.json", exit=2)
    with pytest.raises(BobCommandError) as excinfo:
        _client().claim(task="t", bead="sase-q1", request="other")
    assert excinfo.value.returncode == 2
    assert excinfo.value.error_code == "request_conflict"


def test_dispatch_update_writes_the_state_reason_and_request(
    fake_bob: FakeBob,
) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    result = _client().dispatch_update(
        agent="sase-q1", request=CLAIM_REQUEST, state="needs_you", reason="launch"
    )
    assert result.changed is True and result.stale_run is False
    assert result.state == "needs_you" and result.state_before == "claimed"
    assert result.agent.request == CLAIM_REQUEST and result.agent.bead == "sase-q1"
    assert result.agent.raw["reason"] == "launch"
    assert fake_bob.argvs() == [
        [
            "agents",
            "update",
            "--agent",
            "sase-q1",
            "--run",
            CLAIM_REQUEST,
            "--state",
            "needs_you",
            "--reason",
            "launch",
            "--request",
            CLAIM_REQUEST,
            "--origin",
            "dispatch",
            "-f",
            "json",
        ]
    ]


def test_dispatch_update_without_a_reason_clears_it(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    _client().dispatch_update(agent="sase-q1", request=CLAIM_REQUEST, state="queued")
    (argv,) = fake_bob.argvs()
    assert argv[argv.index("--reason") + 1] == ""


def test_dispatch_update_passes_host_attested_facts(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    _client().dispatch_update(
        agent="sase-q1",
        request=CLAIM_REQUEST,
        state="running",
        observed_at="2026-12-15T17:00:00+00:00",
        host="athena",
        launched_at="2026-12-14T18:33:00+00:00",
        ended_at="2026-12-14 18:40 UTC",
        model="opus",
        host_outcome="completed",
        host_commits="3",
        host_artifacts="done.json,report.md",
    )
    (argv,) = fake_bob.argvs()
    assert argv[argv.index("--observed-at") + 1] == "2026-12-15T17:00:00+00:00"
    assert argv[argv.index("--host") + 1] == "athena"
    assert argv[argv.index("--launched-at") + 1] == "2026-12-14T18:33:00+00:00"
    assert argv[argv.index("--ended-at") + 1] == "2026-12-14 18:40 UTC"
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--host-outcome") + 1] == "completed"
    assert argv[argv.index("--host-commits") + 1] == "3"
    assert argv[argv.index("--host-artifacts") + 1] == "done.json,report.md"


def test_dispatch_update_passes_the_bead_return(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    _client().dispatch_update(
        agent="sase-q1",
        request=CLAIM_REQUEST,
        state="review",
        outcome="done",
        summary="Pictures copy into img/",
        verify="Run bob gkeep pull",
        evidence=["abc1234"],
    )
    (call,) = fake_bob.calls()
    assert call["evidence"] == ["abc1234"]
    argv = call["argv"]
    assert argv[argv.index("--outcome") + 1] == "done"
    assert argv[argv.index("--summary") + 1] == "Pictures copy into img/"
    assert argv[argv.index("--verify") + 1] == "Run bob gkeep pull"
    evidence_flag = argv[argv.index("--evidence-json") + 1]
    assert evidence_flag.startswith("@")


def test_contributions_travel_next_to_the_evidence(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    said = {"agent_count": 2, "contributions": [{"name": "cdx", "outcome": "done"}]}
    _client().dispatch_update(
        agent="sase-q1",
        request=CLAIM_REQUEST,
        state="review",
        evidence=["abc1234"],
        contributions=said,
    )
    _client().record_contributions(
        agent="sase-q1", request=CLAIM_REQUEST, contributions=said
    )
    both, alone = fake_bob.calls()
    assert both["evidence"] == ["abc1234"]
    assert both["contributions"] == alone["contributions"] == said
    # Alone, they leave the state of the card as it is.
    assert "--state" not in alone["argv"] and "--evidence-json" not in alone["argv"]
    assert alone["argv"][alone["argv"].index("--origin") + 1] == "dispatch"
    files = [
        call["argv"][call["argv"].index("--contributions-json") + 1]
        for call in (both, alone)
    ]
    assert not any(Path(file.removeprefix("@")).exists() for file in files)


def test_dispatch_update_for_an_older_request_changes_no_state(
    fake_bob: FakeBob,
) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch_older.json")
    result = _client().dispatch_update(
        agent="sase-q1", request="another", state="held", reason="changed"
    )
    assert result.stale_run is True
    assert result.state == result.state_before == "needs_you"


def test_dispatch_update_settles_a_logged_run(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    _client().dispatch_update(
        agent="sase-q1",
        request=CLAIM_REQUEST,
        state="dropped",
        reason="ended",
        log_settled=True,
    )
    (argv,) = fake_bob.argvs()
    assert "--log-settled" in argv
    assert argv[argv.index("--reason") + 1] == "ended"


def test_dispatch_update_names_the_agent_that_resumes_a_run(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    _client().dispatch_update(
        agent="sase-q1", request=CLAIM_REQUEST, state="running", resume="coder-2"
    )
    _client().dispatch_update(agent="sase-q1", request=CLAIM_REQUEST, state="running")
    resumed, plain = fake_bob.argvs()
    assert resumed[resumed.index("--resume") + 1] == "coder-2"
    assert "--resume" not in plain


def _note_for_owns(
    *,
    owned: object = ...,
    request: str | None = CLAIM_REQUEST,
) -> AgentNote:
    data: dict[str, Any] = {
        "stem": "sase-q1",
        "state": "needs_you",
        "origin": "dispatch",
        "request": request,
        "run": request,
    }
    if owned is not ...:
        data["owned"] = owned
    return AgentNote.from_json(data, "agent_note")


@pytest.mark.parametrize("owned", [True, False])
def test_owns_note_uses_boolean_verdict_without_calling_bob(
    fake_bob: FakeBob, owned: bool
) -> None:
    note = _note_for_owns(owned=owned)
    assert _client().owns_note(note) is owned
    assert fake_bob.argvs() == []


@pytest.mark.parametrize("verdict", ["missing", "null"])
@pytest.mark.parametrize(
    ("code", "owned"), [(None, True), ("wrong_machine", False), ("not_writer", False)]
)
def test_owns_note_asks_with_an_update_that_changes_nothing(
    fake_bob: FakeBob, verdict: str, code: str | None, owned: bool
) -> None:
    if code is None:
        fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    else:
        error = {"ok": False, "error": {"code": code, "message": "no"}}
        fake_bob.respond(["agents", "update"], json_data=error, exit=2)
    note = _note_for_owns(owned=... if verdict == "missing" else None)
    assert _client().owns_note(note) is owned
    (argv,) = fake_bob.argvs()
    assert argv == [
        *("agents", "update", "--agent", "sase-q1", "--run", CLAIM_REQUEST),
        *("--request", CLAIM_REQUEST, "--origin", "dispatch", "-f", "json"),
    ]


@pytest.mark.parametrize("verdict", ["missing", "null"])
@pytest.mark.parametrize(
    ("code", "exit_code"), [("vault_busy", 1), ("invalid_machines", 2)]
)
def test_owns_note_does_not_guess_when_bob_fails(
    fake_bob: FakeBob, verdict: str, code: str, exit_code: int
) -> None:
    error = {"ok": False, "error": {"code": code, "message": "no"}}
    fake_bob.respond(["agents", "update"], json_data=error, exit=exit_code)
    note = _note_for_owns(owned=... if verdict == "missing" else None)
    with pytest.raises(BobCommandError) as excinfo:
        _client().owns_note(note)
    assert excinfo.value.error_code == code


def test_owns_note_requires_request_id_to_probe(fake_bob: FakeBob) -> None:
    note = _note_for_owns(owned=None, request=None)
    with pytest.raises(ValueError, match="no request ID"):
        _client().owns_note(note)
    assert fake_bob.argvs() == []


def test_dispatch_update_on_another_host_is_not_writer(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="error_not_writer.json", exit=2)
    with pytest.raises(BobCommandError) as excinfo:
        _client().dispatch_update(agent="sase-q1", request=CLAIM_REQUEST, state="held")
    assert excinfo.value.error_code == "not_writer"


def test_dispatch_update_passes_progress_and_report_artifact(
    fake_bob: FakeBob,
) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    _client().dispatch_update(
        agent="sase-q1",
        request=CLAIM_REQUEST,
        state="review",
        progress="2/3",
        report_artifact="file:explicit:abc123",
    )
    (argv,) = fake_bob.argvs()
    assert argv[argv.index("--progress") + 1] == "2/3"
    assert argv[argv.index("--report-artifact") + 1] == "file:explicit:abc123"


def test_task_changes_are_written_without_touching_the_state(
    fake_bob: FakeBob,
) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    at = "2026-12-25T12:00:00+00:00"
    changes = TaskChanges(sent=2, at=at, state="blocked", reason="private_link")
    _client().record_task_changes(
        agent="sase-q1", request=CLAIM_REQUEST, changes=changes
    )
    _client().record_task_changes(
        agent="sase-q1", request=CLAIM_REQUEST, changes=TaskChanges(block_changed=True)
    )
    first, second = fake_bob.argvs()
    assert first == [
        *("agents", "update", "--agent", "sase-q1", "--run", CLAIM_REQUEST),
        *("--request", CLAIM_REQUEST, "--origin", "dispatch"),
        *("--task-changes-sent", "2", "--task-changes-at", at),
        *("--task-changes-read-at", "", "--task-changes-state", "blocked"),
        *("--task-changes-missed", "0", "--task-changes-reason", "private_link"),
        *("--task-block-changed", "false", "-f", "json"),
    ]
    # Every fact is named each time, so what no longer holds is cleared.
    assert len(second) == len(first)
    assert second[second.index("--task-changes-state") + 1] == ""
    assert second[second.index("--task-block-changed") + 1] == "true"


def test_dispatch_update_can_clear_progress_and_report_artifact(
    fake_bob: FakeBob,
) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    _client().dispatch_update(
        agent="sase-q1",
        request=CLAIM_REQUEST,
        state="running",
        progress="",
        report_artifact="",
    )
    (argv,) = fake_bob.argvs()
    assert argv[argv.index("--progress") + 1] == ""
    assert argv[argv.index("--report-artifact") + 1] == ""


def test_dispatch_update_writes_sparse_bead_outcome(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    client = _client()
    client.dispatch_update(agent="sase-q1", request=CLAIM_REQUEST, state="running")
    client.dispatch_update(
        agent="sase-q1",
        request=CLAIM_REQUEST,
        state="review",
        for_bead="sase-lk",
        for_bead_state="closed",
    )
    plain, linked = fake_bob.argvs()
    assert "--for-bead" not in plain and "--for-bead-state" not in plain
    assert linked[linked.index("--for-bead") + 1] == "sase-lk"
    assert linked[linked.index("--for-bead-state") + 1] == "closed"


def test_dispatch_update_passes_gate_id(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    _client().dispatch_update(
        agent="sase-q1",
        request=CLAIM_REQUEST,
        state="needs_you",
        gate_id="n-bob-launch-sase-q1",
    )
    (argv,) = fake_bob.argvs()
    assert argv[argv.index("--gate-id") + 1] == "n-bob-launch-sase-q1"


def test_dispatch_update_can_clear_gate_id(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    _client().dispatch_update(
        agent="sase-q1",
        request=CLAIM_REQUEST,
        state="running",
        gate_id="",
    )
    (argv,) = fake_bob.argvs()
    assert argv[argv.index("--gate-id") + 1] == ""


def test_dispatch_update_omits_gate_id_when_unset(fake_bob: FakeBob) -> None:
    fake_bob.respond(["agents", "update"], fixture="agents_update_dispatch.json")
    _client().dispatch_update(agent="sase-q1", request=CLAIM_REQUEST, state="running")
    (argv,) = fake_bob.argvs()
    assert "--gate-id" not in argv


def test_agents_update_help_reads_the_flag(fake_bob: FakeBob) -> None:
    fake_bob.respond(
        ["agents", "update", "--help"],
        stdout="Usage: bob agents update [OPTIONS]\n\n      --gate-id <GATE_ID>\n",
    )
    help_text = _client().agents_update_help()
    assert help_text is not None and "--gate-id" in help_text
    assert fake_bob.argvs() == [["agents", "update", "--help"]]


def test_mail_read_available(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    assert _client().mail_read_available() is True
    fake_bob.without_image_export()
    assert _client().mail_read_available() is False
    fake_bob.legacy()
    assert _client().mail_read_available() is False


@pytest.mark.parametrize("modern", [True, False])
def test_a_gmail_task_says_if_this_bob_can_read_its_email(
    fake_bob: FakeBob, modern: bool
) -> None:
    fake_bob.modern() if modern else fake_bob.without_image_export()
    task = request_envelope("line")
    fake_bob.respond(["agents", "requests", "--task"], json_data=task)
    fake_bob.respond(["agents", "requests", "--note"], json_data=task)
    client = _client()
    assert client.request_for_task("bob:k7m2").mail_readable is modern
    assert client.request_for_note_line("bob.md", 3).mail_readable is modern
    marked = {r.flags.gmail: r.mail_readable for r in client.requests().requests}
    assert marked == {True: modern, False: False}
    # Every read shares one look at bob's help.
    assert fake_bob.argvs().count(["agents", "requests", "--help"]) == 1


def test_an_ordinary_task_never_reads_bobs_help(fake_bob: FakeBob) -> None:
    fake_bob.modern()
    assert _client().request_for_task("bob:gkeep-images").mail_readable is False
    assert ["agents", "requests", "--help"] not in fake_bob.argvs()


def test_request_mail_reads_each_email_and_keeps_its_words_out_of_repr(
    fake_bob: FakeBob,
) -> None:
    fake_bob.respond(["agents", "requests"], json_data=mail_envelope("missing"))
    saved, gone = _client().request_mail("bob:pair")
    assert saved.path == "mail/2026/quote.md"
    assert (saved.sender, saved.thread_id) == ("Quillon Example", "18c0de0000000002")
    assert saved.title == "Quote from Quillon Example"
    assert saved.updated == "2026-12-21T10:30:00+00:00"
    assert saved.text is not None and saved.text.endswith("The visit costs 90 florins.")
    assert saved.error_code is None
    assert (gone.path, gone.text) == ("mail/2026/gone", None)
    assert gone.error_code == "mail_note_missing"
    assert gone.error_message == "mail/2026/gone matches no note"
    assert "Quillon" not in repr(saved) and "florins" not in repr(saved)
    assert fake_bob.argvs() == [
        ["agents", "requests", "--task", "bob:pair", "--mail", "-f", "json"]
    ]


@pytest.mark.parametrize(
    ("mail", "message"),
    [
        (None, "has no `mail` list"),
        ("text", "has no `mail` list"),
        ([{"title": "no path"}], r"mail\[0\]\.path"),
        ([{"path": "a.md", "error": {"message": "no code"}}], r"error\.code"),
    ],
)
def test_request_mail_checks_the_answer(
    fake_bob: FakeBob, mail: Any, message: str
) -> None:
    fake_bob.respond(
        ["agents", "requests"], json_data=mail_envelope("line") | {"mail": mail}
    )
    with pytest.raises(BobContractError, match=message):
        _client().request_mail("bob:k7m2")


def test_request_mail_on_an_older_bob_teaches_the_update(fake_bob: FakeBob) -> None:
    fake_bob.respond(
        ["agents", "requests"],
        stderr="error: unexpected argument '--mail' found\n",
        exit=2,
    )
    with pytest.raises(BobMailUnavailableError, match="lists --mail"):
        _client().request_mail("bob:k7m2")
    fake_bob.respond(
        ["agents", "requests"], fixture="error_task_not_found.json", exit=2
    )
    with pytest.raises(BobCommandError) as excinfo:
        _client().request_mail("bob:nope")
    assert excinfo.value.error_code == "task_not_found"


# --------------------------------------------------------------------------- #
# Vault sync
# --------------------------------------------------------------------------- #


def test_the_vault_sync_time_is_when_the_last_good_sync_began(
    fake_bob: FakeBob,
) -> None:
    fake_bob.respond(
        ["vault-sync", "status"],
        json_data={
            "last_attempt_at": "2026-12-24T12:05:00-05:00",
            "last_success_at": "2026-12-24T12:00:00-05:00",
        },
    )
    assert _client().vault_synced_at() == datetime(2026, 12, 24, 17, 0, tzinfo=UTC)
    assert fake_bob.argvs()[-1] == ["vault-sync", "status", "--json"]


@pytest.mark.parametrize(
    "answer",
    [
        {"json_data": {"last_success_at": None}},
        {"json_data": {}},
        {"json_data": []},
        {"json_data": {"last_success_at": "yesterday"}},
        {"json_data": {"last_success_at": "2026-12-24T12:00:00"}},
        {"json_data": {"last_success_at": 1766595600}},
        {"stdout": "never synced\n"},
        {"stderr": "error: unrecognized subcommand\n", "exit": 2},
    ],
)
def test_a_bob_that_cannot_tell_the_sync_time_gives_none(
    fake_bob: FakeBob, answer: dict[str, Any]
) -> None:
    fake_bob.respond(["vault-sync", "status"], **answer)
    assert _client().vault_synced_at() is None


def test_a_missing_bob_gives_no_sync_time() -> None:
    assert BobClient("/nonexistent/bob").vault_synced_at() is None


def test_a_sync_never_reads_as_later_than_it_began(fake_bob: FakeBob) -> None:
    """bob stamps a sync that found nothing to do at its end."""
    fake_bob.respond(
        ["vault-sync", "status"],
        json_data={
            "last_success_at": "2026-12-24T12:00:00-05:00",
            "duration_ms": 1500,
        },
    )
    began_at = datetime(2026, 12, 24, 16, 59, 58, 500_000, tzinfo=UTC)
    assert _client().vault_sync() == VaultSync(began_at, None)


@pytest.mark.parametrize(
    ("marker", "news_at"),
    [
        (
            {"touched_at": "2026-12-24T11:59:00-05:00", "enabled": True},
            datetime(2026, 12, 24, 16, 59, tzinfo=UTC),
        ),
        ({"touched_at": None, "enabled": True}, None),
        ({}, None),
        (None, None),
        ("agent-tasks-changed", None),
    ],
)
def test_the_marker_says_when_a_sync_last_changed_an_agents_task(
    fake_bob: FakeBob, marker: Any, news_at: datetime | None
) -> None:
    fake_bob.respond(["vault-sync", "status"], json_data={"agent_task_marker": marker})
    assert _client().vault_sync() == VaultSync(None, news_at)
