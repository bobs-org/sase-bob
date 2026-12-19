"""Typed models: strict on what sase-bob acts on, lenient on extras."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from bob_sase.errors import BobContractError
from bob_sase.models import (
    AgentList,
    AgentNote,
    AgentRequest,
    BindResult,
    RequestImage,
    RequestsReport,
    TaskNote,
    TaskReq,
    UpdateResult,
)
from fakes.fake_bob import fixture_json


def _request(index: int = 0) -> dict[str, Any]:
    data: dict[str, Any] = fixture_json("agents_requests.json")["requests"][index]
    return copy.deepcopy(data)


def test_requests_report_parses_the_fixture() -> None:
    report = RequestsReport.from_json(fixture_json("agents_requests.json"), 1)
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
        RequestsReport.from_json({"requests": [data]}, 1)


def test_requests_must_be_a_list() -> None:
    with pytest.raises(BobContractError, match="requests: expected a list"):
        RequestsReport.from_json({"requests": {}}, 1)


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
