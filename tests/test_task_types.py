"""The ``bob`` task type: the bead the dispatch bridge drafts per request."""

from __future__ import annotations

from importlib.metadata import entry_points

import pytest

from bob_sase.ledger import request_digest
from bob_sase.models import SASE_BLOCK_REVISION_PATTERN, sase_block_digest
from bob_sase.task_types import (
    BOB_DEFAULT_SIZE,
    BOB_MODES,
    BOB_PLAN_SIZE,
    BOB_TASK_TYPE,
    BOB_TASK_TYPES,
    PROSE_FIELDS,
    QUESTION_VALUES,
    RESEARCH_LINKER_VALUES,
    SASE_BLOCK_DIGEST_PATTERN,
    bob_task_fields,
    is_question_bead,
    mode_size,
    request_tag_mode,
    task_type_spec,
)
from bob_sase.visibility import dispatch_mode


def test_the_spec_is_bridge_only_and_medium() -> None:
    spec = task_type_spec(enforcement=False)
    assert spec["task_type"] == BOB_TASK_TYPE == "bob"
    assert spec["agent_creatable"] is False
    assert spec["default_size"] == BOB_DEFAULT_SIZE == "medium"
    assert spec["triage"] == {"min_plus_ones": 0}
    for key in ("label", "summary", "when_to_use", "create_refusal"):
        assert isinstance(spec[key], str) and spec[key]


def test_fields_hold_only_bridge_set_data() -> None:
    fields = {
        field["name"]: field
        for field in task_type_spec(enforcement=False, sections=False)["fields"]
    }
    assert set(fields) == {
        "request_digest",
        "mode",
        "generation",
        "research_linker",
        "sase_block",
        "sase_block_digest",
        "swarm_fingerprint",
        "question",
    }
    for name in ("request_digest", "mode", "generation"):
        assert fields[name]["required"] is True
    for name in (
        "research_linker",
        "sase_block",
        "sase_block_digest",
        "swarm_fingerprint",
        "question",
    ):
        assert fields[name]["required"] is False
    assert fields["sase_block"]["type"] == "string"
    assert fields["sase_block_digest"]["type"] == "string"
    assert fields["sase_block_digest"]["pattern"] == SASE_BLOCK_DIGEST_PATTERN
    assert fields["sase_block"]["label"] == "SASE block"
    assert fields["sase_block_digest"]["label"] == "SASE block digest"
    assert fields["research_linker"]["values"] == list(RESEARCH_LINKER_VALUES)
    assert fields["question"]["type"] == "enum"
    assert fields["question"]["values"] == list(QUESTION_VALUES)
    assert all(field["role"] == ["data"] for field in fields.values())
    assert fields["mode"]["values"] == list(BOB_MODES) == ["direct", "plan", "research"]
    assert fields["generation"]["type"] == "integer"
    # Nothing that could carry a note path, a block ID, or vault text.
    assert not {"path", "locator", "block_id", "title", "snapshot"} & set(fields)


def test_section_support_adds_exactly_the_prose_fields() -> None:
    legacy = task_type_spec(enforcement=False, sections=False)
    spec = task_type_spec(enforcement=False, sections=True)
    added = spec["fields"][len(legacy["fields"]) :]
    assert {**spec, "fields": spec["fields"][: len(legacy["fields"])]} == legacy
    assert [field["name"] for field in added] == list(PROSE_FIELDS)
    assert [(field["name"], field["label"]) for field in added] == [
        ("bob_task", "Bob Task"),
        ("requested_changes", "Feedback"),
        ("agent_instructions", "Instructions"),
        ("linked_tasks", "Linked Tasks"),
        ("previous_run", "Previous Run"),
    ]
    for field in added:
        assert field["type"] == "string" and field["required"] is False
        assert field["role"] == ["data", "section"]
        assert "pattern" not in field
    # Agents must follow the instructions, so those are not marked as quoted data.
    assert [field.get("quoted_data") for field in added] == [
        True,
        True,
        None,
        True,
        True,
    ]
    # Only the task itself is kept current after the draft.
    assert [field.get("mutable") for field in added] == [True, None, None, None, None]
    # And only the task has headings of its own, which sase reads as sections.
    assert [field.get("headed") for field in added] == [True, None, None, None, None]


def test_the_spec_follows_the_probe(no_section_fields: None) -> None:
    assert task_type_spec(enforcement=False) == task_type_spec(
        enforcement=False, sections=False
    )


def test_each_call_returns_a_fresh_copy() -> None:
    spec = task_type_spec(enforcement=False)
    spec["fields"].clear()
    assert len(task_type_spec(enforcement=False)["fields"]) == 13


def test_the_hook_returns_the_spec() -> None:
    assert BOB_TASK_TYPES.task_type_specs() == (task_type_spec(),)


def test_enforcement_off_is_byte_identical_to_epic_2() -> None:
    spec = task_type_spec(enforcement=False)
    assert "close" not in spec
    assert spec == task_type_spec(enforcement=False)


def test_enforcement_on_requires_evidence_and_otherwise_matches_epic_2() -> None:
    off = task_type_spec(enforcement=False)
    on = task_type_spec(enforcement=True, delegated_parent_close=False)
    assert on["close"] == {"require_evidence": True}
    without_close = {key: value for key, value in on.items() if key != "close"}
    assert without_close == off

    delegated = task_type_spec(enforcement=True, delegated_parent_close=True)
    assert delegated["close"] == {
        "require_evidence": True,
        "delegated_parent_close": True,
    }
    # Enforcement off omits close even if delegated_parent_close is requested.
    assert "close" not in task_type_spec(enforcement=False, delegated_parent_close=True)


def test_the_digest_patterns_agree() -> None:
    assert SASE_BLOCK_REVISION_PATTERN.pattern == SASE_BLOCK_DIGEST_PATTERN


def test_bob_task_fields_stamp_a_paired_sase_block() -> None:
    digest = request_digest("00000000-0000-4000-8000-000000000000")
    text = "%m:@xlarge\n#plan\n"
    fields = bob_task_fields(
        request_digest=digest,
        generation=1,
        mode="plan",
        sase_block=text,
        sase_block_digest=sase_block_digest(text),
    )
    assert fields == {
        "request_digest": digest,
        "mode": "plan",
        "generation": "1",
        "sase_block": text,
        "sase_block_digest": sase_block_digest(text),
    }
    # Without a block the legacy field set is unchanged.
    plain = bob_task_fields(request_digest=digest, generation=1)
    assert "sase_block" not in plain
    assert "sase_block_digest" not in plain


def test_a_swarm_block_keeps_its_fingerprint_with_the_block() -> None:
    text = "Research.\n---\n%wait\nBuild.\n"
    base = {"request_digest": "0123456789ab", "generation": 1}
    fields = bob_task_fields(
        **base,  # type: ignore[arg-type]
        sase_block=text,
        sase_block_digest=sase_block_digest(text),
        swarm_fingerprint="a" * 64,
    )
    assert fields["swarm_fingerprint"] == "a" * 64
    assert "swarm_fingerprint" not in bob_task_fields(**base)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="needs its sase_block"):
        bob_task_fields(**base, swarm_fingerprint="a" * 64)  # type: ignore[arg-type]


@pytest.mark.parametrize("which", ["block", "digest"])
def test_bob_task_fields_refuse_an_unpaired_sase_block(which: str) -> None:
    text = "#plan\n"
    kwargs = (
        {"sase_block": text}
        if which == "block"
        else {"sase_block_digest": sase_block_digest(text)}
    )
    with pytest.raises(ValueError, match="must be given together"):
        bob_task_fields(request_digest="0123456789ab", generation=1, **kwargs)


def test_bob_task_fields_refuse_an_empty_or_mismatched_sase_block() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        bob_task_fields(
            request_digest="0123456789ab",
            generation=1,
            sase_block="",
            sase_block_digest=sase_block_digest(""),
        )
    secret = "#plan PRIVATE-MARKER\n"
    with pytest.raises(ValueError, match="does not match") as excinfo:
        bob_task_fields(
            request_digest="0123456789ab",
            generation=1,
            sase_block=secret,
            sase_block_digest=sase_block_digest("#plan\n"),
        )
    assert "PRIVATE-MARKER" not in str(excinfo.value)


def test_bob_task_fields_store_prose_exactly_and_uncapped() -> None:
    task = "Water ```the``` plants\n\n  1. [ ] weekly \n" + "x" * 100_000 + "\n"
    fields = bob_task_fields(
        request_digest="0123456789ab",
        generation=2,
        bob_task=task,
        requested_changes="use less water",
        agent_instructions="From dev:\n- Run #plan first",
        linked_tasks="this task — links to → “Water”\n  ready",
    )
    assert fields["bob_task"] == task
    assert fields["requested_changes"] == "use less water"
    assert fields["agent_instructions"] == "From dev:\n- Run #plan first"
    assert fields["linked_tasks"] == "this task — links to → “Water”\n  ready"


@pytest.mark.parametrize("blank", ["", " \n\t"])
@pytest.mark.parametrize("name", PROSE_FIELDS)
def test_bob_task_fields_refuse_blank_prose(name: str, blank: str) -> None:
    prose = dict.fromkeys(PROSE_FIELDS, "PRIVATE-MARKER")
    with pytest.raises(ValueError, match=f"^{name} must not be blank$"):
        bob_task_fields(
            request_digest="0123456789ab", generation=1, **{**prose, name: blank}
        )


def test_bob_task_fields() -> None:
    digest = request_digest("00000000-0000-4000-8000-000000000000")
    assert bob_task_fields(request_digest=digest, generation=2) == {
        "request_digest": digest,
        "mode": "direct",
        "generation": "2",
    }
    assert bob_task_fields(request_digest=digest, generation=1, mode="research") == {
        "request_digest": digest,
        "mode": "research",
        "generation": "1",
    }
    assert bob_task_fields(
        request_digest=digest, generation=1, mode="research", research_linker=True
    ) == {
        "request_digest": digest,
        "mode": "research",
        "generation": "1",
        "research_linker": "true",
    }
    # Non-research modes omit research_linker even if True is passed.
    assert bob_task_fields(
        request_digest=digest, generation=1, mode="direct", research_linker=True
    ) == {
        "request_digest": digest,
        "mode": "direct",
        "generation": "1",
    }
    assert bob_task_fields(request_digest=digest, generation=1, mode="plan") == {
        "request_digest": digest,
        "mode": "plan",
        "generation": "1",
    }
    for mode in BOB_MODES:
        plain = bob_task_fields(request_digest=digest, generation=1, mode=mode)
        marked = bob_task_fields(
            request_digest=digest, generation=1, mode=mode, question=True
        )
        assert marked == {**plain, "question": "true"}
        assert is_question_bead(marked) and not is_question_bead(plain)
    with pytest.raises(ValueError, match="unknown bob dispatch mode"):
        bob_task_fields(request_digest=digest, generation=1, mode="bogus")
    assert mode_size("direct") == BOB_DEFAULT_SIZE == "medium"
    assert mode_size("research") == BOB_DEFAULT_SIZE == "medium"
    assert mode_size("plan") == BOB_PLAN_SIZE == "large"
    assert request_tag_mode("direct") == "agent"
    assert request_tag_mode("plan") == "agent"
    assert request_tag_mode("research") == "agent"
    assert dispatch_mode("agent") == "direct"
    assert dispatch_mode("agent_plan") == "agent_plan"
    assert dispatch_mode("agent_research") == "agent_research"


# --------------------------------------------------------------------------- #
# Contracts with the installed sase
# --------------------------------------------------------------------------- #


@pytest.mark.contract
def test_installed_sase_accepts_the_spec() -> None:
    from sase.task_types import validate_task_type_spec

    digest = validate_task_type_spec(task_type_spec(enforcement=False))
    enforced = validate_task_type_spec(
        task_type_spec(enforcement=True, delegated_parent_close=False)
    )
    delegated = validate_task_type_spec(
        task_type_spec(enforcement=True, delegated_parent_close=True)
    )
    assert isinstance(enforced, str) and len(enforced) == 64
    assert isinstance(delegated, str) and len(delegated) == 64
    assert enforced != digest
    assert delegated != enforced
    assert isinstance(digest, str) and len(digest) == 64


@pytest.mark.contract
def test_installed_sase_validates_the_bridge_fields() -> None:
    from sase.task_types.fields import task_type_field_problems

    spec = task_type_spec(enforcement=False)
    good = bob_task_fields(request_digest="0123456789ab", generation=1)
    assert task_type_field_problems(spec, good) == []
    question = bob_task_fields(
        request_digest="0123456789ab", generation=1, question=True
    )
    assert task_type_field_problems(spec, question) == []
    good_research = bob_task_fields(
        request_digest="0123456789ab",
        generation=1,
        mode="research",
        research_linker=True,
    )
    assert task_type_field_problems(spec, good_research) == []
    good_plan = bob_task_fields(
        request_digest="0123456789ab", generation=1, mode="plan"
    )
    assert task_type_field_problems(spec, good_plan) == []
    bad = {"request_digest": "XYZ", "mode": "bogus", "generation": "two"}
    assert [name for name, _ in task_type_field_problems(spec, bad)] == [
        "request_digest",
        "mode",
        "generation",
    ]
    bad_linker = {**good_research, "research_linker": "maybe"}
    assert [name for name, _ in task_type_field_problems(spec, bad_linker)] == [
        "research_linker"
    ]
    assert [name for name, _ in task_type_field_problems(spec, {})] == [
        "request_digest",
        "mode",
        "generation",
    ]
    extra = {**good, "path": "notes/x.md"}
    assert [name for name, _ in task_type_field_problems(spec, extra)] == ["path"]

    text = "%m:@xlarge\n#plan\n"
    good_block = bob_task_fields(
        request_digest="0123456789ab",
        generation=1,
        mode="plan",
        sase_block=text,
        sase_block_digest=sase_block_digest(text),
    )
    assert task_type_field_problems(spec, good_block) == []
    multiline = {**good_block, "sase_block": "a\n\n  b\n"}
    assert task_type_field_problems(spec, multiline) == []
    bad_digest = {**good_block, "sase_block_digest": "sha256:XYZ"}
    assert [name for name, _ in task_type_field_problems(spec, bad_digest)] == [
        "sase_block_digest"
    ]
    upper = {**good_block, "sase_block_digest": "sha256:" + "A" * 64}
    assert [name for name, _ in task_type_field_problems(spec, upper)] == [
        "sase_block_digest"
    ]


@pytest.mark.contract
def test_installed_sase_validates_the_prose_fields_it_declares() -> None:
    from sase.task_types.fields import task_type_field_problems

    from bob_sase.sase_api import task_type_sections_available

    values = bob_task_fields(
        request_digest="0123456789ab",
        generation=2,
        bob_task="Water\n\n1. [ ] weekly\n",
        requested_changes="use less water",
        agent_instructions="From dev:\n- Check the tests",
        linked_tasks="1 linked task is private and is not shown.",
    )
    problems = task_type_field_problems(task_type_spec(enforcement=False), values)
    undeclared = [] if task_type_sections_available() else list(PROSE_FIELDS)
    assert [name for name, _ in problems] == undeclared


@pytest.mark.contract
def test_installed_sase_discovers_the_bob_type() -> None:
    from sase.task_types import assemble_task_type_registry

    registry = assemble_task_type_registry(entry_points_fn=entry_points)
    record = registry.by_slug.get("bob")
    assert record is not None, [d.message for d in registry.diagnostics]
    assert record.provenance.package == "sase-bob"
    assert record.agent_creatable is False
    assert record not in registry.agent_creatable
    problems = [d for d in registry.diagnostics if d.task_type == "bob"]
    assert [d.message for d in problems if d.severity == "error"] == []


@pytest.mark.contract
def test_installed_sase_refuses_an_agent_create() -> None:
    from sase.task_types import TaskTypeCreateError, resolve_created_task_type
    from sase.task_types.registry import assemble_task_type_registry

    registry = assemble_task_type_registry(entry_points_fn=entry_points)
    good = bob_task_fields(request_digest="0123456789ab", generation=1)
    with pytest.raises(TaskTypeCreateError, match="cannot be created by agents"):
        resolve_created_task_type("bob", good, registry=registry)
