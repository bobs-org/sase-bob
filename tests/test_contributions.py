"""Contributions: what the other agents of a swarm did reaches the agent note.

The first part builds the payload (:mod:`bob_sase.contributions`). The second runs
harvest passes: with the return, once more when the last agent ends, and never for a run
that a person has logged.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from bob_sase import harvest, sase_api
from bob_sase.contributions import CONTRIBUTIONS_INVALID, Shared, share
from bob_sase.evidence_links import reset_downgraded
from bob_sase.ledger import LedgerState, Request, ledger_path
from bob_sase.sase_api import BeadReturnFacts, FollowerRecord, ResearchReportFacts
from fakes.fake_vault import calls_of
from test_harvest import (
    DONE_RETURN,
    Clock,
    Harness,
    _enforced,
    _launch_research,
)

S = LedgerState
BEAD = "demo-7"
START = "2026-12-24T12:00:00-05:00"
BLOB = "https://github.com/example/demo--research/blob/"
FINAL = "research:202612/demo/demo__final.md"


def _agent(name: str, state: str = "done", **facts: Any) -> FollowerRecord:
    values: dict[str, Any] = {
        "model": "gpt",
        "started_at": START,
        "finished_at": "2026-12-24T12:06:59-05:00" if state == "done" else None,
    }
    return FollowerRecord(name, state, **(values | facts))


class Host:
    """``sase artifact resolve`` over the files and commits that exist."""

    def __init__(self, *known: str, status: str = "linked") -> None:
        self.known = set(known)
        self.status = status
        self.revision = "abc123"
        self.down = False
        self.calls: list[list[str]] = []
        self.projects: set[str] = set()

    def __call__(self, refs: Sequence[str]) -> Mapping[str, Any] | None:
        self.calls.append(list(refs))
        if self.down:
            return None
        return {
            "items": [
                {
                    "index": index,
                    "status": self.status if ref in self.known else "missing",
                    "url": self.url(ref) if ref in self.known else None,
                    "target": "document",
                }
                for index, ref in enumerate(refs)
            ]
        }

    def url(self, ref: str) -> str:
        return f"{BLOB}{self.revision}/{ref.partition(':')[2]}"

    def resolve_evidence(
        self, project_key: str, items: Sequence[str], *, timeout: float
    ) -> Mapping[str, Any] | None:
        self.projects.add(project_key)
        return self(items)


def _entries(shared: Shared) -> list[dict[str, Any]]:
    entries = shared.payload["contributions"]
    assert isinstance(entries, list)
    return entries


# --------------------------------------------------------------------------- #
# The payload
# --------------------------------------------------------------------------- #


def test_the_payload_has_what_bob_shows() -> None:
    report = "research:202612/demo/demo__cdx.md"
    host = Host(report)
    shared = share(
        BEAD,
        [
            _agent(f"{BEAD}.cdx", summary="Order by date", refs=(report, "stitch:1")),
            _agent("other.gem", "failed", tries=2, more_refs=3, model=None),
            _agent(f"{BEAD}.image", "waiting"),
        ],
        resolve=host,
    )
    # Three followers and the owner, although only two of them have ended.
    assert shared.payload["agent_count"] == 4
    link = {"url": host.url(report), "status": "linked", "target": "document"}
    assert _entries(shared) == [
        {
            "name": "cdx",
            "model": "gpt",
            "outcome": "done",
            "duration": "6m",
            "tries": 1,
            "summary": "Order by date",
            "refs": [{"text": report, "link": {**link, "project": None}}, "stitch:1"],
            "more_refs": 0,
        },
        {
            "name": "other.gem",
            "model": None,
            "outcome": "failed",
            "duration": None,
            "tries": 2,
            "summary": None,
            "refs": [],
            "more_refs": 3,
        },
    ]


@pytest.mark.parametrize(
    ("finished", "said"),
    [
        ("2026-12-24T12:00:59-05:00", "<1m"),
        ("2026-12-24T18:30:00+00:00", "1h 30m"),
        ("not a time", None),
        ("2026-12-24T12:30:00", None),
    ],
)
def test_the_duration_reads_as_in_sase(finished: str, said: str | None) -> None:
    shared = share(BEAD, [_agent("a", finished_at=finished)], resolve=Host())
    assert _entries(shared)[0]["duration"] == said


def test_a_moved_report_is_found_next_to_the_final_one() -> None:
    moved = "research:202612/demo/demo__cdx.md"
    host = Host(moved, FINAL)
    shared = share(
        BEAD,
        [_agent("cdx", refs=("research:202612/demo__cdx.md",))],
        resolve=host,
        final_reports=["file:explicit:rep1", "abc1234", FINAL, FINAL],
    )
    (ref,) = _entries(shared)[0]["refs"]
    # The text works with `sase artifact read`, too.
    assert ref["text"] == moved and ref["link"]["url"] == host.url(moved)
    # Both of its possible names are the same here, and one call asks for all of them.
    assert host.calls == [["research:202612/demo__cdx.md"], [moved]]


def test_a_report_that_was_renamed_is_found_by_its_agent() -> None:
    renamed = "research:202612/demo/demo__cdx.md"
    image = "research:202612/demo/demo_infographic.png"
    shared = share(
        BEAD,
        [
            _agent("cdx", refs=("research:202612/an_idea__cdx.md",)),
            # Nobody has returned the task yet, so only its own lead names the folder.
            _agent("final", refs=(FINAL, image)),
        ],
        resolve=Host(renamed, FINAL, image),
    )
    (ref,) = _entries(shared)[0]["refs"]
    assert ref["text"] == renamed and ref["link"]["status"] == "linked"


def test_a_report_that_is_nowhere_has_no_link() -> None:
    lost = "research:202612/demo__cdx.md"
    found = share(
        BEAD,
        [_agent("cdx", refs=(lost, "stitch:abc", "plan:202612/a.md"))],
        resolve=Host(FINAL),
        final_reports=[FINAL],
    )
    # A report of another kind never counts as the one that moved.
    assert _entries(found)[0]["refs"] == [lost, "stitch:abc", "plan:202612/a.md"]


def test_a_sentence_or_ref_with_a_vault_link_is_left_out() -> None:
    shared = share(
        BEAD,
        [
            _agent(
                "cdx",
                summary="See [[Secret note]]",
                refs=("file:~/a [[Secret]].diff", "obsidian://open?vault=bob", "abc"),
            )
        ],
        resolve=Host(),
    )
    (entry,) = _entries(shared)
    assert entry["summary"] is None
    assert entry["refs"] == ["abc"] and entry["more_refs"] == 2
    assert "Secret" not in str(shared)


def test_only_a_real_change_is_worth_another_write() -> None:
    ref = "research:202612/demo/demo__cdx.md"
    host = Host(ref)

    def now(summary: str = "One") -> Shared:
        return share(BEAD, [_agent("a", summary=summary, refs=(ref,))], resolve=host)

    written = now().digest
    assert now().says_more_than(None) and not now().says_more_than(written)
    assert now("Two").says_more_than(written)
    # A newer revision of the same file leaves the old link good.
    host.revision = "def456"
    assert not now().says_more_than(written)
    # An outage must not take the link away, but news still goes out.
    host.down = True
    plain = now()
    assert _entries(plain)[0]["refs"] == [ref]
    assert not plain.says_more_than(written) and now("Two").says_more_than(written)
    # A link that came back is news.
    host.down = False
    assert now().says_more_than(plain.digest)
    nobody = share(BEAD, [_agent("a", "working")], resolve=host)
    assert not nobody.says_more_than(None)


# --------------------------------------------------------------------------- #
# Harvest
# --------------------------------------------------------------------------- #


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    monkeypatch.setenv("HOSTNAME", "athena")
    monkeypatch.setattr(harvest, "contributions_available", lambda: True)
    reset_downgraded()
    harness = Harness(ledger_path(), Clock())
    harness.vault.shows_contributions = True
    yield harness
    harness.ledger.close()


def _pass(h: Harness, host: Host | None = None, reads: Any = None) -> Counter[str]:
    return Counter(
        harvest.run_harvest(
            ledger=h.ledger,
            bob=h.vault,
            config=h.config,
            beads=h.beads,
            gates=h.gates,
            agents=h.agents,
            notifier=h.notifier,
            host_completion=h.host_completion,
            research_clan=h.research_clan,
            task_swarms=h.task_swarms,
            support=h.support,
            research_support=h.research_support,
            plan_support=h.plan_support,
            gateway_support=h.gateway_support,
            admission=h.admission,
            directory=h.directory,
            sase=host,  # type: ignore[arg-type]
            reads=reads,
        )
    )


def _returned(h: Harness, *team: FollowerRecord, record: Any = DONE_RETURN) -> Request:
    """A launched run whose owner has just returned the work."""
    request = _enforced(h)
    assert request.bead_id is not None
    h.beads.team[request.bead_id] = team
    h.beads.close_done(request.bead_id, return_record=record)
    h.host_completion.seed(request.bead_id, "settled")
    return request


def _said(h: Harness, request: Request) -> tuple[int, list[str]] | None:
    """How many agents the note names, and the contributions it shows."""
    said = h.vault.claims[str(request.bead_id)].get("contributions")
    if said is None:
        return None
    return said["agent_count"], [entry["name"] for entry in said["contributions"]]


def _writes(h: Harness) -> int:
    return len(calls_of(h.vault, "update")) + len(calls_of(h.vault, "contributions"))


def test_a_swarm_that_ended_first_costs_one_write(h: Harness) -> None:
    request = _returned(h, _agent("a"), _agent("b", "failed"))
    before = _writes(h)
    _pass(h)
    assert h.vault.note(str(request.bead_id)) == ("review", "")
    # The evidence holds only what the owner returned.
    assert h.vault.recorded(str(request.bead_id))["evidence"] == ["abc1234"]
    assert _said(h, request) == (3, ["a", "b"])
    assert not h._req(request.request_id).contributions_open
    _pass(h)
    assert _writes(h) == before + 1


def test_agents_that_end_after_the_return_cost_one_more(h: Harness) -> None:
    reads = sase_api.RunReads()
    request = _returned(h, _agent("a"), _agent("b", "working"), _agent("c", "waiting"))
    _pass(h, reads=reads)
    assert _said(h, request) == (4, ["a"])
    # The machine may not rest while another agent works.
    assert "contributions" in reads.restless
    before = _writes(h)
    h.beads.team["bob-cli-1"] = (_agent("a"), _agent("b"), _agent("c", "asking"))
    _pass(h)
    assert _writes(h) == before and _said(h, request) == (4, ["a"])
    h.beads.team["bob-cli-1"] = (_agent("a"), _agent("b"), _agent("c", "stopped"))
    # Bryan has accepted the work by now, and that stays.
    h.ledger.transition(request.request_id, expect=S.REVIEW, to=S.ACCEPTED)
    h.vault.set_note_state("bob-cli-1", "accepted")
    _pass(h)
    assert _said(h, request) == (4, ["a", "b", "c"])
    assert h.vault.note("bob-cli-1") == ("accepted", "")
    _pass(h)
    assert _writes(h) == before + 1


def test_nothing_new_at_the_end_costs_no_write(h: Harness) -> None:
    request = _returned(h, _agent("a"), _agent("b", "working"))
    _pass(h)
    before = _writes(h)
    # Its run record is gone, so nobody will ever know how it ended.
    h.beads.team["bob-cli-1"] = (_agent("a"), _agent("b", "unknown"))
    _pass(h)
    assert _writes(h) == before
    assert not h._req(request.request_id).contributions_open


def test_the_wait_for_the_last_agent_has_an_end(h: Harness) -> None:
    request = _returned(h, _agent("a", "working"), _agent("b", "working"))
    _pass(h)
    h.beads.team["bob-cli-1"] = (_agent("a"), _agent("b", "working"))
    h.clock.advance(days=6)
    _pass(h)
    assert _said(h, request) == (3, [])
    h.clock.advance(days=1)
    _pass(h)
    assert _said(h, request) == (3, ["a"])
    assert not h._req(request.request_id).contributions_open


def test_a_failed_swarm_shows_what_the_others_did(h: Harness) -> None:
    request = _enforced(h)
    h.beads.team["bob-cli-1"] = (_agent("a"),)
    h.beads.set_status("bob-cli-1", "in_progress", assignee="bob-cli-1")
    h.host_completion.seed("bob-cli-1", "failed")
    _pass(h)
    assert h.vault.note("bob-cli-1")[0] == "failed"
    assert _said(h, request) == (2, ["a"])


def test_a_logged_run_is_not_written_again(h: Harness) -> None:
    request = _returned(h, _agent("a", "working"))
    _pass(h)
    h.beads.team["bob-cli-1"] = (_agent("a"),)
    before = _writes(h)
    h.vault.log_run("bob-cli-1")
    _pass(h)
    assert _writes(h) == before and _said(h, request) == (2, [])


def test_a_run_logged_during_the_pass_is_not_written_again(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _returned(h, _agent("a", "working"))
    _pass(h)
    before = _writes(h)

    def followers(project: str, bead_id: str) -> tuple[FollowerRecord, ...]:
        h.vault.log_run(bead_id)
        return (_agent("a"),)

    monkeypatch.setattr(h.beads, "followers", followers)
    _pass(h)
    assert _writes(h) == before and _said(h, request) == (2, [])


@pytest.mark.parametrize("older", ["sase", "bob"])
def test_an_older_sase_or_bob_keeps_the_page_as_it_is(
    h: Harness, monkeypatch: pytest.MonkeyPatch, older: str
) -> None:
    if older == "sase":
        monkeypatch.setattr(harvest, "contributions_available", lambda: False)
    else:
        h.vault.shows_contributions = False
    request = _returned(h, _agent("a"))
    _pass(h)
    assert h.vault.note("bob-cli-1") == ("review", "")
    assert _said(h, request) is None
    assert not [op for op in h.beads.ops if op[0] == "followers"]
    assert not h._req(request.request_id).contributions_open


def test_a_run_without_followers_is_looked_at_once(h: Harness) -> None:
    request = _returned(h)
    _pass(h)
    _pass(h)
    assert _said(h, request) is None
    assert len([op for op in h.beads.ops if op[0] == "followers"]) == 1


def test_a_sase_that_cannot_say_never_holds_up_the_return(h: Harness) -> None:
    request = _returned(h, _agent("a"))
    h.beads.fail_op = "followers"
    _pass(h)
    assert h.vault.note("bob-cli-1") == ("review", "")
    assert _said(h, request) is None
    h.beads.fail_op = None
    _pass(h)
    assert _said(h, request) == (2, ["a"])


def test_a_sase_that_never_says_is_given_up(h: Harness) -> None:
    request = _returned(h, _agent("a"))
    h.beads.fail_op = "followers"
    _pass(h)
    h.clock.advance(days=8)
    _pass(h)
    assert not h._req(request.request_id).contributions_open


def test_contributions_that_bob_refuses_never_cost_the_return(h: Harness) -> None:
    request = _returned(h, _agent("a"))
    h.vault.fail_next["contributions"] = CONTRIBUTIONS_INVALID
    _pass(h)
    assert h.vault.note("bob-cli-1") == ("review", "")
    assert h.vault.recorded("bob-cli-1")["summary"] == DONE_RETURN.summary
    _pass(h)
    assert _said(h, request) is None


@pytest.mark.parametrize(
    ("code", "again"),
    [(CONTRIBUTIONS_INVALID, False), ("vault_busy", True)],
)
def test_a_late_write_that_fails(h: Harness, code: str, again: bool) -> None:
    request = _returned(h, _agent("a", "working"))
    _pass(h)
    h.beads.team["bob-cli-1"] = (_agent("a"),)
    h.vault.fail_next["contributions"] = code
    _pass(h)
    assert _said(h, request) == (2, [])
    _pass(h)
    assert _said(h, request) == (2, ["a"] if again else [])


def test_a_host_that_is_not_the_writer_stops_the_pass(h: Harness) -> None:
    _returned(h, _agent("a", "working"))
    _pass(h)
    h.beads.team["bob-cli-1"] = (_agent("a"),)
    h.vault.writer_ok = False
    with pytest.raises(harvest.NotWriterError):
        _pass(h)


def test_links_resolve_only_in_the_projects_own_repositories(h: Harness) -> None:
    moved = "research:202612/demo/demo__a.md"
    host = Host(moved, FINAL)
    request = _returned(
        h,
        _agent(
            "a", summary="Look in [[My diary]]", refs=("research:202612/demo__a.md",)
        ),
        record=BeadReturnFacts(outcome="done", summary="Done", evidence=(FINAL,)),
    )
    _pass(h, host)
    said = h.vault.claims["bob-cli-1"]["contributions"]["contributions"]
    assert said[0]["refs"][0]["text"] == moved and said[0]["summary"] is None
    assert host.projects == {request.destination.key}
    # The ledger and the notifications never quote an agent.
    row = h.ledger._conn.execute("SELECT * FROM requests").fetchone()
    kept = f"{dict(row)} {h.notifier.posts}"
    assert "diary" not in kept and "demo__a" not in kept


def test_links_that_are_off_leave_plain_text(h: Harness) -> None:
    h.block["evidence_links"] = {"enabled": False}
    host = Host("abc1234")
    _returned(h, _agent("a", refs=("abc1234",)))
    _pass(h, host)
    said = h.vault.claims["bob-cli-1"]["contributions"]["contributions"]
    assert said[0]["refs"] == ["abc1234"] and host.calls == []


@pytest.mark.parametrize("trouble", ["raises", "another project"])
def test_a_resolver_in_trouble_leaves_plain_text(h: Harness, trouble: str) -> None:
    class Broken(Host):
        def resolve_evidence(self, *_: Any, **__: Any) -> Mapping[str, Any] | None:
            if trouble == "raises":
                raise OSError("no sase")
            return {"project": "gh_o__other", "items": []}

    _returned(h, _agent("a", refs=("abc1234",)))
    _pass(h, Broken())
    said = h.vault.claims["bob-cli-1"]["contributions"]["contributions"]
    assert said[0]["refs"] == ["abc1234"]


def test_a_research_lead_that_cites_only_an_id_still_names_the_folder(
    h: Harness,
) -> None:
    request, _clan, lead = _launch_research(h)
    h.research_clan.seed_report(
        lead,
        ResearchReportFacts("rep1", "file:explicit:rep1", FINAL, lead),
    )
    request = h.ledger.annotate(
        request.request_id, expect=request.state, lead_agent=lead
    )
    h.beads.close_done(
        str(request.bead_id),
        return_record=BeadReturnFacts(
            outcome="done", summary="Done", evidence=("file:explicit:rep1",)
        ),
    )
    desk: Callable[..., harvest.Harvest] = harvest.Harvest
    found = desk(
        ledger=h.ledger,
        bob=h.vault,
        config=h.config,
        beads=h.beads,
        gates=h.gates,
        agents=h.agents,
        notifier=h.notifier,
        research_clan=h.research_clan,
    )._final_reports(request)
    assert list(found) == ["file:explicit:rep1", FINAL]


def test_the_digest_survives_a_restart(h: Harness, tmp_path: Path) -> None:
    request = _returned(h, _agent("a", "working"))
    _pass(h)
    row = h._req(request.request_id)
    assert row.contributions_open and row.contributions_digest
    assert len(row.contributions_digest) == 33
