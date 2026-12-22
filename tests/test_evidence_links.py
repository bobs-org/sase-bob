"""Host-resolved evidence links: enrich at harvest and record time.

Covers ``bob_sase.evidence_links`` (the enrichment helper), the
``SaseClient.resolve_evidence`` read-only client, and the four enriched call
sites: harvest's dispatch writes, the ``#bob`` macro post-step, and
``sase bob bind`` / ``refresh`` through the shared record-end helper.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from bob_sase import evidence_links
from bob_sase.errors import BobCommandError, BobSaseError
from bob_sase.evidence_links import (
    EnrichmentBudget,
    downgraded,
    is_evidence_invalid,
    mark_downgraded,
    prepare_evidence,
    reset_downgraded,
)


@pytest.fixture(autouse=True)
def _no_downgrade() -> Any:
    """One test's bob refusal never leaks into the next."""
    reset_downgraded()
    yield
    reset_downgraded()


class StubResolver:
    """A ``resolve_evidence`` double that replays one canned answer."""

    def __init__(
        self,
        answer: Mapping[str, Any] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.answer = answer
        self.error = error
        self.calls: list[tuple[str, list[str], float]] = []

    def resolve_evidence(
        self,
        project_key: str,
        items: Sequence[str],
        *,
        timeout: float,
    ) -> Mapping[str, Any] | None:
        self.calls.append((project_key, list(items), timeout))
        if self.error is not None:
            raise self.error
        return self.answer


def _answer(
    key: str,
    *entries: tuple[str | None, str | None, str | None],
    label: str = "demo",
) -> dict[str, Any]:
    """A resolver answer: ``(status, url, target)`` per item, by index."""
    items = [
        {
            "index": index,
            "input": f"item-{index}",
            "ref": f"research:202612/item-{index}.md",
            "kind": "research",
            "target": target,
            "project": key if status in ("linked", "linked_other") else None,
            "project_label": label,
            "url": url,
            "pinned": url is not None,
            "revision": "abc123" if url else None,
            "status": status,
            "reason": None,
        }
        for index, (status, url, target) in enumerate(entries)
    ]
    return {
        "schema_version": 1,
        "project": key,
        "project_label": label,
        "items": items,
    }


LINK_URL = "https://github.com/example/demo--research/blob/abc123/202612/a.md"

# --------------------------------------------------------------------------- #
# prepare_evidence: mapping resolver statuses onto item strings
# --------------------------------------------------------------------------- #


def test_resolvable_statuses_become_objects_with_host_labels() -> None:
    resolver = StubResolver(
        _answer(
            "gh_example__demo",
            ("linked", LINK_URL, "document"),
            ("linked_other", LINK_URL, "document"),
            ("unverified", LINK_URL, "document"),
            ("unverified", LINK_URL, "commit"),
            ("missing", None, "document"),
        )
    )
    prepared = prepare_evidence(
        ["a", "b", "c", "d", "e"],
        project_key="gh_example__demo",
        resolver=resolver,
    )
    assert prepared.was_enriched is True
    assert prepared.enriched == [
        {
            "text": "a",
            "link": {
                "url": LINK_URL,
                "status": "linked",
                "target": "document",
                "project": "demo",
            },
        },
        {
            "text": "b",
            "link": {
                "url": LINK_URL,
                "status": "linked_other",
                "target": "document",
                "project": "demo",
            },
        },
        {
            "text": "c",
            "link": {
                "url": LINK_URL,
                "status": "unverified",
                "target": "document",
                "project": "demo",
            },
        },
        {
            "text": "d",
            "link": {
                "url": LINK_URL,
                "status": "unverified",
                "target": "commit",
                "project": "demo",
            },
        },
        {
            "text": "e",
            "link": {
                "url": None,
                "status": "missing",
                "target": "document",
                "project": "demo",
            },
        },
    ]
    # The plain form keeps today's exact strings for the retry path.
    assert prepared.plain == ["a", "b", "c", "d", "e"]
    # The resolver saw the project key, never a display name.
    assert resolver.calls == [("gh_example__demo", ["a", "b", "c", "d", "e"], 10.0)]


def test_unresolvable_statuses_stay_plain_strings() -> None:
    resolver = StubResolver(
        _answer(
            "gh_example__demo",
            ("local_only", None, None),
            ("text", None, "none"),
            ("bogus", LINK_URL, "document"),
        )
    )
    prepared = prepare_evidence(
        ["file:x", "prose", "odd"],
        project_key="gh_example__demo",
        resolver=resolver,
    )
    assert prepared.was_enriched is False
    assert prepared.enriched == ["file:x", "prose", "odd"]
    assert prepared.plain == ["file:x", "prose", "odd"]


def test_missing_with_a_url_and_unknown_targets_stay_plain() -> None:
    resolver = StubResolver(
        _answer(
            "gh_example__demo",
            ("missing", LINK_URL, "document"),
            ("linked", None, "document"),
            ("linked", LINK_URL, "none"),
        )
    )
    prepared = prepare_evidence(
        ["a", "b", "c"], project_key="gh_example__demo", resolver=resolver
    )
    enriched = prepared.enriched
    assert isinstance(enriched, list)
    # A missing item with a URL would break bob's grammar; the resolver
    # lied, so the item stays plain. A linked item without a URL likewise.
    assert enriched[0] == "a"
    assert enriched[1] == "b"
    # An unknown target degrades to no target, and the link still counts.
    assert enriched[2] == {
        "text": "c",
        "link": {
            "url": LINK_URL,
            "status": "linked",
            "target": None,
            "project": "demo",
        },
    }
    assert prepared.was_enriched is True


def test_no_evidence_and_missing_payloads_pass_through() -> None:
    resolver = StubResolver(_answer("k", ("linked", LINK_URL, "document")))
    payload = {"no_evidence": "no commit this time"}
    prepared = prepare_evidence(payload, project_key="k", resolver=resolver)
    assert prepared.enriched == payload
    assert prepared.plain == payload
    assert prepared.was_enriched is False
    assert resolver.calls == []
    empty = prepare_evidence(None, project_key="k", resolver=resolver)
    assert (empty.enriched, empty.plain, empty.was_enriched) == (None, None, False)


def test_no_key_no_resolver_or_disabled_means_plain_without_a_call() -> None:
    answer = _answer("k", ("linked", LINK_URL, "document"))
    for kwargs in (
        {"project_key": None, "resolver": StubResolver(answer)},
        {"project_key": "  ", "resolver": StubResolver(answer)},
        {"project_key": "k", "resolver": None},
        {"project_key": "k", "resolver": StubResolver(answer), "enabled": False},
    ):
        resolver = kwargs.get("resolver")
        prepared = prepare_evidence(["a"], **kwargs)  # type: ignore[arg-type]
        assert prepared.was_enriched is False
        assert prepared.enriched == ["a"]
        if isinstance(resolver, StubResolver):
            assert resolver.calls == []


def test_resolver_failures_fail_open_to_plain_strings() -> None:
    for answer, error in (
        (None, None),
        ({"schema_version": 1}, None),  # no items list
        (_answer("other", ("linked", LINK_URL, "document")), None),
        (_answer("k", ("linked", LINK_URL, "document")), RuntimeError("boom")),
    ):
        resolver = StubResolver(answer, error)
        prepared = prepare_evidence(["a"], project_key="k", resolver=resolver)
        assert prepared.was_enriched is False
        assert prepared.enriched == ["a"]
    # An answer for another project never leaks its index onto our items.
    resolver = StubResolver({"schema_version": 1, "items": "nope"})
    prepared = prepare_evidence(["a"], project_key="k", resolver=resolver)
    assert prepared.enriched == ["a"]


def test_malformed_payloads_and_answer_entries_stay_plain() -> None:
    resolver = StubResolver(_answer("k", ("linked", LINK_URL, "document")))
    for payload in ("just a string", 42, {"evidence": ["a"], "extra": 1}):
        prepared = prepare_evidence(payload, project_key="k", resolver=resolver)
        assert prepared.was_enriched is False
        assert prepared.enriched == payload
    assert resolver.calls == []
    answer = _answer("k", ("linked", LINK_URL, "document"))
    answer["items"] = ["nope", {"index": True}, {"index": "0"}, *answer["items"]]
    resolver = StubResolver(answer)
    prepared = prepare_evidence(["a"], project_key="k", resolver=resolver)
    assert prepared.was_enriched is True
    assert prepared.enriched == [
        {
            "text": "a",
            "link": {
                "url": LINK_URL,
                "status": "linked",
                "target": "document",
                "project": "demo",
            },
        }
    ]


def test_missing_indices_stay_plain() -> None:
    answer = _answer("k", ("linked", LINK_URL, "document"))
    answer["items"] = [dict(answer["items"][0], index=7)]
    resolver = StubResolver(answer)
    prepared = prepare_evidence(["a"], project_key="k", resolver=resolver)
    assert prepared.was_enriched is False
    assert prepared.enriched == ["a"]


def test_spent_budget_writes_plain_and_caps_call_timeouts() -> None:
    resolver = StubResolver(_answer("k", ("linked", LINK_URL, "document")))
    budget = EnrichmentBudget(total_seconds=30.0)
    prepared = prepare_evidence(
        ["a"], project_key="k", resolver=resolver, budget=budget
    )
    assert prepared.was_enriched is True
    assert budget.remaining < 30.0
    (key, items, timeout) = resolver.calls[0]
    assert (key, items) == ("k", ["a"])
    assert timeout == pytest.approx(10.0)

    spent = EnrichmentBudget(total_seconds=0.0)
    assert spent.exhausted is True
    plain = prepare_evidence(["a"], project_key="k", resolver=resolver, budget=spent)
    assert plain.was_enriched is False
    assert len(resolver.calls) == 1

    tiny = EnrichmentBudget(total_seconds=0.05)
    prepare_evidence(["a"], project_key="k", resolver=resolver, budget=tiny)
    assert resolver.calls[-1][2] == pytest.approx(0.05)


def test_evidence_invalid_is_the_only_retry_signal() -> None:
    refused = BobCommandError(
        "`bob agents update` failed (exit 2): bad evidence",
        argv=("agents", "update"),
        returncode=2,
        payload={"error": {"code": "evidence_invalid", "message": "bad evidence"}},
    )
    assert is_evidence_invalid(refused) is True
    other = BobCommandError(
        "`bob agents update` failed (exit 2): no note",
        argv=("agents", "update"),
        returncode=2,
        payload={"error": {"code": "agent_note_missing", "message": "no note"}},
    )
    assert is_evidence_invalid(other) is False
    assert is_evidence_invalid(BobSaseError("plain")) is False


def test_downgrade_flag_is_process_wide_and_resettable() -> None:
    assert downgraded() is False
    mark_downgraded()
    assert downgraded() is True
    resolver = StubResolver(_answer("k", ("linked", LINK_URL, "document")))
    prepared = prepare_evidence(["a"], project_key="k", resolver=resolver)
    assert prepared.was_enriched is False
    assert resolver.calls == []
    reset_downgraded()
    assert downgraded() is False


# --------------------------------------------------------------------------- #
# SaseClient.resolve_evidence: read-only, fail-open
# --------------------------------------------------------------------------- #


def test_resolve_evidence_returns_the_batch_answer(
    fake_sase: Any,
) -> None:
    from bob_sase.sase_client import SaseClient
    from fakes.fake_bob import FakeCli

    assert isinstance(fake_sase, FakeCli)
    answer = _answer("gh_bobs-org__bob-cli", ("linked", LINK_URL, "document"))
    fake_sase.respond(["artifact", "resolve"], json_data=answer)
    client = SaseClient(env=fake_sase.env())
    result = client.resolve_evidence("gh_bobs-org__bob-cli", ["research:202612/a.md"])
    assert result is not None
    assert result["schema_version"] == 1
    assert result["items"][0]["status"] == "linked"
    (argv,) = fake_sase.argvs()
    assert argv[:8] == [
        "artifact",
        "resolve",
        "-p",
        "gh_bobs-org__bob-cli",
        "-t",
        "7",
        "-j",
        "--",
    ]
    assert argv[8:] == ["research:202612/a.md"]


def test_resolve_evidence_passes_shortened_deadline(fake_sase: Any) -> None:
    from bob_sase.sase_client import SaseClient

    answer = _answer("k", ("linked", LINK_URL, "document"))
    fake_sase.respond(["artifact", "resolve"], json_data=answer)
    client = SaseClient(env=fake_sase.env())
    assert client.resolve_evidence("k", ["a"], timeout=4.0) is not None
    (argv,) = fake_sase.argvs()
    assert argv[4:6] == ["-t", "1"]


def test_resolve_evidence_keeps_empty_strings_in_position(fake_sase: Any) -> None:
    from bob_sase.sase_client import SaseClient

    answer = _answer(
        "k",
        ("linked", LINK_URL, "document"),
        ("text", None, None),
        ("linked", LINK_URL, "document"),
    )
    fake_sase.respond(["artifact", "resolve"], json_data=answer)
    client = SaseClient(env=fake_sase.env())
    result = client.resolve_evidence("k", ["a", "", "b"])
    assert result is not None
    assert [item["index"] for item in result["items"]] == [0, 1, 2]
    (argv,) = fake_sase.argvs()
    assert argv[8:] == ["a", "", "b"]


def test_resolve_evidence_fails_open(fake_sase: Any) -> None:
    from bob_sase.sase_client import SaseClient

    client = SaseClient(env=fake_sase.env())
    # A usage error or an unknown subcommand (old sase) exits non-zero.
    fake_sase.respond(
        ["artifact", "resolve"], stdout="usage error", stderr="bad", exit=2
    )
    assert client.resolve_evidence("k", ["a"]) is None
    # Garbage on stdout is not JSON.
    fake_sase.respond(["artifact", "resolve"], stdout="not json\n")
    assert client.resolve_evidence("k", ["a"]) is None
    # Any schema_version but 1 is unreadable.
    fake_sase.respond(
        ["artifact", "resolve"],
        json_data={"schema_version": 2, "project": "k", "items": []},
    )
    assert client.resolve_evidence("k", ["a"]) is None
    # A `true` schema_version is not the integer 1.
    fake_sase.respond(
        ["artifact", "resolve"],
        json_data={"schema_version": True, "project": "k", "items": []},
    )
    assert client.resolve_evidence("k", ["a"]) is None
    # No items list, no contract.
    fake_sase.respond(
        ["artifact", "resolve"], json_data={"schema_version": 1, "project": "k"}
    )
    assert client.resolve_evidence("k", ["a"]) is None


def test_resolve_evidence_never_shells_out_without_work() -> None:
    from bob_sase.sase_client import SaseClient

    client = SaseClient(sase_bin="definitely-not-a-sase-binary")
    assert client.resolve_evidence("", ["a"]) is None
    assert client.resolve_evidence("k", []) is None
    # A missing binary fails open instead of raising.
    assert client.resolve_evidence("k", ["a"], timeout=1.0) is None


def test_resolve_evidence_times_out(fake_sase: Any) -> None:
    from bob_sase.sase_client import SaseClient

    fake_sase.respond(["artifact", "resolve"], json_data={}, sleep=5.0)
    client = SaseClient(env=fake_sase.env())
    assert client.resolve_evidence("k", ["a"], timeout=0.2) is None


# --------------------------------------------------------------------------- #
# The #bob macro post-step: the run's project key, never the display name
# --------------------------------------------------------------------------- #

MACRO_RUN = "20261214183300"
MACRO_RETURN = (
    "Fixed.\n\n```bob-return\noutcome: done\nsummary: Pictures copy into img/\n"
    "verify: Run bob gkeep pull\nevidence:\n  - research:202612/a.md\n```\n"
)


@pytest.fixture
def macro_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_config: Any) -> Path:
    """A SASE launch env whose project key differs from its display name."""
    artifacts = tmp_path / "artifacts" / MACRO_RUN
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "agent_meta.json").write_text(
        json.dumps({"name": "bob-cli-k3", "model": "opus"})
    )
    monkeypatch.setenv("SASE_ARTIFACTS_DIR", str(artifacts))
    monkeypatch.setenv("SASE_AGENT_NAME", "bob-cli-k3")
    monkeypatch.setenv(
        "SASE_AGENT_PROJECT_FILE",
        "/p/gh_bobs-org__bob-cli/gh_bobs-org__bob-cli.sase",
    )
    return artifacts


def _update_calls(fake_bob: Any) -> list[dict[str, Any]]:
    return [
        call for call in fake_bob.calls() if call["argv"][:2] == ["agents", "update"]
    ]


def test_macro_record_sends_objects_with_the_project_key(
    fake_bob: Any, fake_sase: Any, macro_env: Path
) -> None:
    from bob_sase.macro_steps import record_step
    from bob_sase.sase_client import SaseClient
    from fakes.fake_bob import FakeBob

    assert isinstance(fake_bob, FakeBob)
    fake_bob.modern()
    answer = _answer("gh_bobs-org__bob-cli", ("linked", LINK_URL, "document"))
    fake_sase.respond(["artifact", "resolve"], json_data=answer)
    payload = record_step(
        stem="bob-cli-k3",
        run=MACRO_RUN,
        locator="bob:gkeep-images",
        response=MACRO_RETURN,
        sase=SaseClient(),
    )
    assert payload["recorded"] is True
    (resolve_argv,) = fake_sase.argvs()
    assert "-p" in resolve_argv
    # The key is the project_file stem, never the display name.
    assert resolve_argv[resolve_argv.index("-p") + 1] == "gh_bobs-org__bob-cli"
    assert "bob-cli" not in resolve_argv[resolve_argv.index("-p") + 1 :]
    (update,) = _update_calls(fake_bob)
    assert update["evidence"] == [
        {
            "text": "research:202612/a.md",
            "link": {
                "url": LINK_URL,
                "status": "linked",
                "target": "document",
                "project": "demo",
            },
        }
    ]


def test_macro_record_stays_plain_without_a_key_or_resolver(
    fake_bob: Any, fake_sase: Any, macro_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bob_sase.macro_steps import record_step
    from bob_sase.sase_client import SaseClient

    fake_bob.modern()
    answer = _answer("gh_bobs-org__bob-cli", ("linked", LINK_URL, "document"))
    fake_sase.respond(["artifact", "resolve"], json_data=answer)
    monkeypatch.delenv("SASE_AGENT_PROJECT_FILE")
    payload = record_step(
        stem="bob-cli-k3",
        run=MACRO_RUN,
        locator="bob:gkeep-images",
        response=MACRO_RETURN,
        sase=SaseClient(),
    )
    assert payload["recorded"] is True
    assert fake_sase.argvs() == []
    (update,) = _update_calls(fake_bob)
    assert update["evidence"] == ["research:202612/a.md"]


def test_macro_record_without_a_resolver_never_shells_out(
    fake_bob: Any, fake_sase: Any, macro_env: Path
) -> None:
    from bob_sase.macro_steps import record_step

    fake_bob.modern()
    payload = record_step(
        stem="bob-cli-k3",
        run=MACRO_RUN,
        locator="bob:gkeep-images",
        response=MACRO_RETURN,
    )
    assert payload["recorded"] is True
    assert fake_sase.argvs() == []
    (update,) = _update_calls(fake_bob)
    assert update["evidence"] == ["research:202612/a.md"]


def test_macro_record_kill_switch_keeps_plain_strings(
    fake_bob: Any, fake_sase: Any, macro_env: Path, use_config: Any
) -> None:
    from bob_sase.macro_steps import record_step
    from bob_sase.sase_client import SaseClient

    use_config({"evidence_links": {"enabled": False}})
    fake_bob.modern()
    fake_sase.respond(
        ["artifact", "resolve"],
        json_data=_answer("gh_bobs-org__bob-cli", ("linked", LINK_URL, "document")),
    )
    payload = record_step(
        stem="bob-cli-k3",
        run=MACRO_RUN,
        locator="bob:gkeep-images",
        response=MACRO_RETURN,
        sase=SaseClient(),
    )
    assert payload["recorded"] is True
    assert fake_sase.argvs() == []
    (update,) = _update_calls(fake_bob)
    assert update["evidence"] == ["research:202612/a.md"]


def test_macro_record_retries_plain_after_evidence_invalid(
    fake_bob: Any, fake_sase: Any, macro_env: Path
) -> None:
    from bob_sase.macro_steps import record_step
    from bob_sase.sase_client import SaseClient

    fake_bob.modern()
    fake_sase.respond(
        ["artifact", "resolve"],
        json_data=_answer("gh_bobs-org__bob-cli", ("linked", LINK_URL, "document")),
    )
    refused = {
        "ok": False,
        "schema_version": 1,
        "error": {"code": "evidence_invalid", "message": "old bob"},
    }
    fake_bob.respond_sequence(
        ["agents", "update"],
        [{"stdout": json.dumps(refused), "exit": 2}, {"fixture": "agents_update.json"}],
    )
    payload = record_step(
        stem="bob-cli-k3",
        run=MACRO_RUN,
        locator="bob:gkeep-images",
        response=MACRO_RETURN,
        sase=SaseClient(),
    )
    assert payload["recorded"] is True
    first, second = _update_calls(fake_bob)
    assert isinstance(first["evidence"], list) and isinstance(
        first["evidence"][0], dict
    )
    assert second["evidence"] == ["research:202612/a.md"]
    assert evidence_links.downgraded() is True
    # The rest of the process stays plain without another resolver call.
    before = len(fake_sase.argvs())
    payload = record_step(
        stem="bob-cli-k3",
        run=MACRO_RUN,
        locator="bob:gkeep-images",
        response=MACRO_RETURN,
        sase=SaseClient(),
    )
    assert payload["recorded"] is True
    assert len(fake_sase.argvs()) == before
    assert _update_calls(fake_bob)[-1]["evidence"] == ["research:202612/a.md"]


# --------------------------------------------------------------------------- #
# sase bob bind / refresh: agent key for bind, agent_meta key for refresh
# --------------------------------------------------------------------------- #

BIND_RUN = "20261214183300"
BIND_RETURN = (
    "Fixed it.\n\n```bob-return\noutcome: done\nsummary: Pictures copy into img/\n"
    "verify: Run bob gkeep pull\nevidence:\n  - abc1234\n```\n"
)


@pytest.fixture(autouse=True)
def _athena_host(monkeypatch: pytest.MonkeyPatch) -> Any:
    import time

    monkeypatch.setenv("HOSTNAME", "athena")
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _run_cli(capsys: Any, *argv: str) -> tuple[int, Any]:
    from bob_sase.cli import main

    code = main(list(argv), prog="sase bob")
    captured = capsys.readouterr()
    return code, json.loads(captured.out) if captured.out.strip() else None


def test_bind_finished_agent_enriches_with_the_agent_project_key(
    fake_bob: Any, fake_sase: Any, tmp_path: Path, capsys: Any
) -> None:
    from fakes.fake_bob import FakeBob
    from fakes.sase_data import agent_row, write_done

    assert isinstance(fake_bob, FakeBob)
    fake_bob.modern()
    write_done(tmp_path / BIND_RUN, response=BIND_RETURN, commits=3)
    fake_sase.respond(
        ["agent", "list"],
        json_data=[agent_row("bob-cli-k3", tmp_path / BIND_RUN, status="DONE")],
    )
    fake_sase.respond(
        ["artifact", "resolve"],
        json_data=_answer("gh_bobs-org__bob-cli", ("linked", LINK_URL, "document")),
    )
    code, data = _run_cli(
        capsys, "bind", "bob:gkeep-images", "bob-cli-k3", "-f", "json"
    )
    assert code == 0
    assert data["record"]["state"] == "review"
    resolve_argvs = [
        argv for argv in fake_sase.argvs() if argv[:2] == ["artifact", "resolve"]
    ]
    assert len(resolve_argvs) == 1
    assert resolve_argvs[0][resolve_argvs[0].index("-p") + 1] == "gh_bobs-org__bob-cli"
    bind_update = [
        call for call in fake_bob.calls() if call["argv"][:2] == ["agents", "update"]
    ]
    assert len(bind_update) == 1
    assert bind_update[0]["evidence"] == [
        {
            "text": "abc1234",
            "link": {
                "url": LINK_URL,
                "status": "linked",
                "target": "document",
                "project": "demo",
            },
        }
    ]


class RecordingBob:
    """A ``RefreshBob`` double that keeps the evidence payloads it is sent."""

    def __init__(self, notes: list[dict[str, Any]]) -> None:
        from bob_sase.models import AgentList

        self.notes = notes
        self.updates: list[object | None] = []
        self._list = AgentList.from_json({"agents": notes}, 1)

    def list_agents(self) -> Any:
        return self._list

    def update(
        self,
        *,
        agent: str,
        run: str,
        state: str | None = None,
        outcome: str | None = None,
        summary: str | None = None,
        verify: str | None = None,
        evidence: object | None = None,
        event: str | None = None,
    ) -> Any:
        from bob_sase.models import UpdateResult

        self.updates.append(evidence)
        return UpdateResult.from_json(
            {
                "changed": True,
                "state": state or "running",
                "state_before": "running",
                "agent_note": {"stem": agent, "state": state or "running"},
            },
            1,
        )


def _write_meta(artifacts: Path, project_file: str | None) -> None:
    meta: dict[str, Any] = {"name": "bob-cli-k3", "model": "opus"}
    if project_file is not None:
        meta["project_file"] = project_file
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "agent_meta.json").write_text(json.dumps(meta))


def test_refresh_uses_the_agent_meta_project_key(
    fake_sase: Any, tmp_path: Path
) -> None:
    from bob_sase.bridge import refresh
    from bob_sase.sase_client import SaseClient
    from fakes.fake_agents import FakeAgents
    from fakes.sase_data import write_done

    artifacts = tmp_path / BIND_RUN
    write_done(artifacts, response=BIND_RETURN, commits=1)
    _write_meta(artifacts, "/p/gh_bobs-org__bob-cli/gh_bobs-org__bob-cli.sase")
    bob = RecordingBob(
        [
            {
                "stem": "bob-cli-k3",
                "state": "running",
                "origin": "bind",
                "agent": "bob-cli-k3",
                "run": BIND_RUN,
                "host": "athena",
            }
        ]
    )
    agents = FakeAgents()
    agents.seed("bob-cli-k3", artifacts_dir=artifacts, is_done=True)
    fake_sase.respond(
        ["artifact", "resolve"],
        json_data=_answer("gh_bobs-org__bob-cli", ("linked", LINK_URL, "document")),
    )
    report = refresh(
        ["bob-cli-k3"],
        bob=bob,
        sase=SaseClient(env=fake_sase.env()),
        agents=agents,
    )
    assert report.ok is True
    resolve_argvs = [
        argv for argv in fake_sase.argvs() if argv[:2] == ["artifact", "resolve"]
    ]
    assert len(resolve_argvs) == 1
    # The note's display project is never a key: the run's agent_meta is.
    assert resolve_argvs[0][resolve_argvs[0].index("-p") + 1] == "gh_bobs-org__bob-cli"
    assert bob.updates == [
        [
            {
                "text": "abc1234",
                "link": {
                    "url": LINK_URL,
                    "status": "linked",
                    "target": "document",
                    "project": "demo",
                },
            }
        ]
    ]


def test_refresh_without_project_meta_writes_plain_strings(
    fake_sase: Any, tmp_path: Path
) -> None:
    from bob_sase.bridge import refresh
    from bob_sase.sase_client import SaseClient
    from fakes.fake_agents import FakeAgents
    from fakes.sase_data import write_done

    artifacts = tmp_path / BIND_RUN
    write_done(artifacts, response=BIND_RETURN, commits=1)
    _write_meta(artifacts, None)
    bob = RecordingBob(
        [
            {
                "stem": "bob-cli-k3",
                "state": "running",
                "origin": "bind",
                "agent": "bob-cli-k3",
                "run": BIND_RUN,
                "host": "athena",
            }
        ]
    )
    agents = FakeAgents()
    agents.seed("bob-cli-k3", artifacts_dir=artifacts, is_done=True)
    report = refresh(
        ["bob-cli-k3"],
        bob=bob,
        sase=SaseClient(env=fake_sase.env()),
        agents=agents,
    )
    assert report.ok is True
    assert fake_sase.argvs() == []
    assert bob.updates == [["abc1234"]]


def test_refresh_list_path_uses_the_sase_agent_project(
    fake_sase: Any, tmp_path: Path
) -> None:
    from bob_sase.bridge import refresh
    from bob_sase.sase_client import SaseClient
    from fakes.sase_data import agent_row, write_done

    artifacts = tmp_path / BIND_RUN
    write_done(artifacts, response=BIND_RETURN, commits=1)
    bob = RecordingBob(
        [
            {
                "stem": "bob-cli-k3",
                "state": "running",
                "origin": "bind",
                "agent": "bob-cli-k3",
                "run": BIND_RUN,
                "host": "athena",
            }
        ]
    )
    fake_sase.respond(
        ["agent", "list"],
        json_data=[agent_row("bob-cli-k3", artifacts, status="DONE")],
    )
    fake_sase.respond(
        ["artifact", "resolve"],
        json_data=_answer("gh_bobs-org__bob-cli", ("missing", None, "document")),
    )
    report = refresh(["bob-cli-k3"], bob=bob, sase=SaseClient(env=fake_sase.env()))
    assert report.ok is True
    resolve_argvs = [
        argv for argv in fake_sase.argvs() if argv[:2] == ["artifact", "resolve"]
    ]
    assert len(resolve_argvs) == 1
    assert resolve_argvs[0][resolve_argvs[0].index("-p") + 1] == "gh_bobs-org__bob-cli"
    # A missing item keeps the run in Review with an honest marker object.
    assert bob.updates == [
        [
            {
                "text": "abc1234",
                "link": {
                    "url": None,
                    "status": "missing",
                    "target": "document",
                    "project": "demo",
                },
            }
        ]
    ]


def test_record_end_retries_plain_after_evidence_invalid(tmp_path: Path) -> None:
    from bob_sase.bridge import _record_end_from_dir
    from bob_sase.errors import BobCommandError
    from fakes.sase_data import write_done

    artifacts = tmp_path / BIND_RUN
    write_done(artifacts, response=BIND_RETURN, commits=1)
    _write_meta(artifacts, "/p/gh_bobs-org__bob-cli/gh_bobs-org__bob-cli.sase")

    refused = BobCommandError(
        "`bob agents update` failed (exit 2): old bob",
        argv=("agents", "update"),
        returncode=2,
        payload={"error": {"code": "evidence_invalid", "message": "old bob"}},
    )
    seen: list[object | None] = []

    class FlakyBob(RecordingBob):
        def update(self, **kwargs: Any) -> Any:
            seen.append(kwargs.get("evidence"))
            if len(seen) == 1:
                raise refused
            return super().update(**kwargs)

    bob = FlakyBob([])
    resolver = StubResolver(
        _answer("gh_bobs-org__bob-cli", ("linked", LINK_URL, "document"))
    )
    recorded = _record_end_from_dir(
        bob,
        "bob-cli-k3",
        BIND_RUN,
        artifacts,
        status="DONE",
        project_key="gh_bobs-org__bob-cli",
        sase=resolver,  # type: ignore[arg-type]
    )
    assert recorded.state == "review"
    assert isinstance(seen[0], list) and isinstance(seen[0][0], dict)
    assert seen[1] == ["abc1234"]
    assert evidence_links.downgraded() is True


# --------------------------------------------------------------------------- #
# Harvest: destination key, pass budget, and Review honesty
# --------------------------------------------------------------------------- #


@pytest.fixture
def h() -> Any:
    from bob_sase.ledger import ledger_path
    from test_harvest import Clock, Harness

    harness = Harness(ledger_path(), Clock())
    yield harness
    harness.ledger.close()


def _harvest_with_resolver(harness: Any, sase: Any) -> Any:
    from collections import Counter

    from bob_sase.harvest import run_harvest

    return Counter(
        run_harvest(
            ledger=harness.ledger,
            bob=harness.vault,
            config=harness.config,
            beads=harness.beads,
            gates=harness.gates,
            agents=harness.agents,
            notifier=harness.notifier,
            host_completion=harness.host_completion,
            research_clan=harness.research_clan,
            support=harness.support,
            research_support=harness.research_support,
            plan_support=harness.plan_support,
            gateway_support=harness.gateway_support,
            admission=harness.admission,
            directory=harness.directory,
            launcher=harness.launcher,
            sase=sase,
        )
    )


def test_harvest_enriches_with_the_destination_key(h: Any, fake_sase: Any) -> None:
    from bob_sase.sase_client import SaseClient
    from test_harvest import DONE_RETURN, _enforced

    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id,
        "settled",
        outcome="completed",
        ended_at=1_766_000_000.0,
        commits=("abc1234",),
        artifacts=("done.json",),
    )
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    fake_sase.respond(
        ["artifact", "resolve"],
        json_data=_answer(req.destination.key, ("linked", LINK_URL, "document")),
    )
    counts = _harvest_with_resolver(h, SaseClient(env=fake_sase.env()))
    assert counts["harvested"] == 1
    assert h.vault.note(req.bead_id) == ("review", "")
    resolve_argvs = [
        argv for argv in fake_sase.argvs() if argv[:2] == ["artifact", "resolve"]
    ]
    assert len(resolve_argvs) == 1
    assert resolve_argvs[0][resolve_argvs[0].index("-p") + 1] == req.destination.key
    assert h.vault.recorded(req.bead_id)["evidence"] == [
        {
            "text": "abc1234",
            "link": {
                "url": LINK_URL,
                "status": "linked",
                "target": "document",
                "project": "demo",
            },
        }
    ]


def test_harvest_budget_exhaustion_leaves_later_notes_plain(
    h: Any, fake_sase: Any
) -> None:
    from bob_sase.sase_client import SaseClient
    from test_harvest import DONE_RETURN, _enforced

    h.block["evidence_links"] = {"enabled": True, "budget_seconds": 0}
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id,
        "settled",
        outcome="completed",
        ended_at=1_766_000_000.0,
        commits=("abc1234",),
        artifacts=("done.json",),
    )
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    fake_sase.respond(
        ["artifact", "resolve"],
        json_data=_answer(req.destination.key, ("linked", LINK_URL, "document")),
    )
    counts = _harvest_with_resolver(h, SaseClient(env=fake_sase.env()))
    assert counts["harvested"] == 1
    assert h.vault.note(req.bead_id) == ("review", "")
    assert fake_sase.argvs() == []
    assert h.vault.recorded(req.bead_id)["evidence"] == ["abc1234"]


def test_harvest_missing_evidence_keeps_review(h: Any, fake_sase: Any) -> None:
    from bob_sase.sase_client import SaseClient
    from test_harvest import DONE_RETURN, _enforced

    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id,
        "settled",
        outcome="completed",
        ended_at=1_766_000_000.0,
        commits=("abc1234",),
        artifacts=("done.json",),
    )
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    fake_sase.respond(
        ["artifact", "resolve"],
        json_data=_answer(req.destination.key, ("missing", None, "document")),
    )
    counts = _harvest_with_resolver(h, SaseClient(env=fake_sase.env()))
    # R6: a link status annotates and never changes run state.
    assert counts["harvested"] == 1
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.vault.recorded(req.bead_id)["evidence"] == [
        {
            "text": "abc1234",
            "link": {
                "url": None,
                "status": "missing",
                "target": "document",
                "project": "demo",
            },
        }
    ]


def test_research_exact_string_check_runs_on_raw_strings() -> None:
    from bob_sase.enforcement import map_research_note
    from bob_sase.sase_api import (
        BeadReturnFacts,
        HostCompletionRecord,
        ResearchClanRecord,
        ResearchReportFacts,
    )
    from test_enforcement import _bead

    ref = "research:202612/topic/topic.md"
    report = ResearchReportFacts(
        artifact_id="rep1",
        ref="file:explicit:rep1",
        label=ref,
        agent_name="research.bob_cli_1.final",
    )
    clan = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=report,
    )
    recorded = BeadReturnFacts(
        outcome="done",
        summary="Consolidated report published",
        verify="Checked sources",
        evidence=("file:explicit:rep1", ref),
    )
    mapped = map_research_note(clan, _bead(recorded=recorded))
    assert mapped.state == "review"
    # The resolver calls it missing, but the check already ran on raw strings,
    # so the note still maps Review with an honest marker object.
    prepared = prepare_evidence(
        [ref],
        project_key="gh_bobs-org__bob-cli",
        resolver=StubResolver(
            _answer("gh_bobs-org__bob-cli", ("missing", None, "document"))
        ),
    )
    assert prepared.enriched == [
        {
            "text": ref,
            "link": {
                "url": None,
                "status": "missing",
                "target": "document",
                "project": "demo",
            },
        }
    ]
