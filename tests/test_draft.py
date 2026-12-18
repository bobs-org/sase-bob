"""Dispatch draft and claim: one reserved request, one ``bob`` bead, one claim."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.config import BobSaseConfig, parse_config
from bob_sase.draft import (
    ID_COLLISION,
    REQUEST_CONFLICT,
    SNAPSHOT_REQ_CHARS,
    SNAPSHOT_REQ_LIMIT,
    TITLE_CHARS,
    UNPUBLISHED,
    UNTITLED,
    VAULT_INSTRUCTIONS,
    WorkerSnapshot,
    bead_description,
    clean_line,
    leaks_links,
    run_claim,
    run_draft,
)
from bob_sase.intake import CHANGED, NotWriterError, run_intake
from bob_sase.ledger import Ledger, LedgerState, Request, request_digest
from bob_sase.models import TaskSnapshot
from bob_sase.returns import FENCE_INFO
from bob_sase.sase_client import SaseProject
from bob_sase.visibility import StoreVisibility
from fakes.fake_beads import FakeBeads, StoredBead
from fakes.fake_vault import FakeVault, Task, calls_of, tagged
from fakes.sase_data import PROJECTS

S = LedgerState
#: 2026-12-15 12:00 New York (EST).
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
PRIVATE = StoreVisibility("o/r", "private", "gh")
PUBLIC = StoreVisibility("o/r", "public", "gh")
BOB_CLI = "gh_bobs-org__bob-cli"
SASE = "gh_sase-org__sase"


class Clock:
    def __init__(self, now: datetime = NOON) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class Directory:
    """Every fixture project, each with a 🔒 store unless told otherwise."""

    def __init__(self) -> None:
        self.projects_list = [
            SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)
        ]
        self.stores: dict[str, StoreVisibility] = {}

    def projects(self) -> list[SaseProject]:
        return self.projects_list

    def visibility(self, project: SaseProject) -> StoreVisibility:
        return self.stores.get(project.name, PRIVATE)


class Harness:
    """A ledger, a fake vault and bead store, ticked through intake/draft/claim."""

    def __init__(self, path: Path, clock: Clock) -> None:
        self.path = path
        self.clock = clock
        self.vault = FakeVault()
        self.beads = FakeBeads()
        self.directory = Directory()
        self.block: dict[str, Any] = {
            "dispatch_ok": ["bob-cli", "sase"],
            "dispatch": {"enabled": True, "settle_seconds": 60},
        }
        self.ledger = Ledger.connect(path, clock=clock, synchronous="OFF")

    @property
    def config(self) -> BobSaseConfig:
        return parse_config(self.block, source="test")

    def _kw(self) -> dict[str, Any]:
        return {
            "ledger": self.ledger,
            "bob": self.vault,
            "directory": self.directory,
            "config": self.config,
            "beads": self.beads,
        }

    def intake(self, *, advance: float = 60) -> dict[str, int]:
        self.clock.advance(seconds=advance)
        report = run_intake(
            ledger=self.ledger,
            bob=self.vault,
            directory=self.directory,
            config=self.config,
        )
        return report.as_counts()

    def draft(self) -> dict[str, int]:
        return run_draft(**self._kw())

    def claim(self) -> dict[str, int]:
        return run_claim(**self._kw())

    def tick(self, *, advance: float = 60) -> Counter[str]:
        """One tick's intake-gated stages: intake, draft, claim."""
        counts: Counter[str] = Counter(self.intake(advance=advance))
        counts.update(self.draft())
        counts.update(self.claim())
        return counts

    def reserve(self, task: Task, path: str = "bob.md") -> Request:
        """Take the baseline, add ``task``, and settle it into a reservation."""
        self.intake(advance=0)
        self.vault.add(path, task)
        self.intake()
        self.intake()
        (request,) = self.ledger.requests(S.RESERVED)
        return request

    def request(self) -> Request:
        (request,) = self.ledger.requests()
        return request


@pytest.fixture
def h(tmp_path: Path) -> Iterator[Harness]:
    harness = Harness(tmp_path / "dispatch.sqlite", Clock())
    yield harness
    harness.ledger.close()


def _req(text: str, state: str = "pending", n: int = 1) -> dict[str, Any]:
    return {"n": n, "path": str(n), "depth": 1, "state": state, "text": text}


# --------------------------------------------------------------------------- #
# What the worker reads
# --------------------------------------------------------------------------- #


def test_clean_line_strips_every_link_and_image() -> None:
    text = (
        "Fix [[Secret Note]] and [[mail/2026/lease|the lease]] see "
        "[docs](https://example.invalid/x) ![[img/a.png]] ![alt](img/b.png) "
        "<https://example.invalid/y> mailto:me@example.invalid "
        "obsidian://open?vault=bob now"
    )
    assert clean_line(text) == "Fix and see now"


def test_the_worker_snapshot_keeps_only_the_title_and_open_reqs() -> None:
    snapshot = TaskSnapshot.from_json(
        {
            "title": "Fix images [[Private Note]]",
            "reqs": [
                _req("render inline", n=1),
                _req("already met", state="met", n=2),
                _req("dropped one", state="dropped", n=3),
                _req("![[img/only.png]]", n=4),
                _req("make Z work", n=5),
            ],
            "notes": [{"text": "a private note", "depth": 1}],
            "images": ["img/secret.png"],
        },
        "snapshot",
    )
    worker = WorkerSnapshot.of(snapshot)
    assert worker.title == "Fix images"
    assert worker.reqs == ("render inline", "make Z work")


def test_the_worker_snapshot_caps_count_and_length() -> None:
    snapshot = TaskSnapshot.from_json(
        {
            "title": "T" * (TITLE_CHARS + 50),
            "reqs": [_req("r" * 500, n=i) for i in range(1, 20)],
        },
        "snapshot",
    )
    worker = WorkerSnapshot.of(snapshot)
    assert len(worker.title) == TITLE_CHARS and worker.title.endswith("…")
    assert len(worker.reqs) == SNAPSHOT_REQ_LIMIT
    assert all(len(req) == SNAPSHOT_REQ_CHARS for req in worker.reqs)
    assert all(req.endswith("…") for req in worker.reqs)


def test_an_all_link_title_falls_back_to_untitled() -> None:
    snapshot = TaskSnapshot.from_json({"title": "[[Only A Link]]"}, "snapshot")
    assert WorkerSnapshot.of(snapshot).title == UNTITLED


def test_the_description_quotes_the_snapshot_and_states_the_contract() -> None:
    text = bead_description(WorkerSnapshot("Water ```the``` plants", ("weekly",)))
    assert VAULT_INSTRUCTIONS in text
    assert "This task lives in Bryan's Bob vault." in text
    assert "Never edit vault files." in text
    assert "Read-only `bob query` is fine." in text
    # The snapshot is fenced longer than any backtick run inside it.
    assert "````text\nWater ```the``` plants\n\nOpen requirements:\n- weekly\n````" in (
        text
    )
    assert f"```{FENCE_INFO}" in text
    for key in ("outcome:", "summary:", "verify:", "evidence:", "no_evidence:"):
        assert key in text
    assert "160 characters" in text and "240 characters" in text


def test_an_enforced_description_asks_for_sase_bead_return() -> None:
    text = bead_description(
        WorkerSnapshot("Water ```the``` plants", ("weekly",)), enforced=True
    )
    assert "bob-return" not in text
    assert "sase bead return <this-bead-id> -o done" in text
    assert "-n '<reason>'" in text


def test_plan_description_proposes_a_plan_and_requires_parent_return() -> None:
    text = bead_description(
        WorkerSnapshot("Plan the work", ()), enforced=True, mode="plan"
    )
    assert "through `/sase_plan`" in text
    assert "PlanApproval or EpicApproval" in text
    assert "land agent must record `sase bead return <this-bob-bead-id>`" in text
    assert "A child epic's close does not replace the sponsoring bead's return." in text


def test_a_description_without_open_reqs_has_no_reqs_header() -> None:
    text = bead_description(WorkerSnapshot("Water", ()))
    assert "Open requirements" not in text


# --------------------------------------------------------------------------- #
# Draft and claim
# --------------------------------------------------------------------------- #


def test_a_reserved_request_becomes_one_bead_and_one_claim(h: Harness) -> None:
    task = tagged(
        "Water the plants",
        reqs=[_req("every Monday"), _req("done already", state="met", n=2)],
        notes=[{"text": "NOTE-SENTINEL", "depth": 1}],
        images=["img/IMAGE-SENTINEL.png"],
    )
    request = h.reserve(task)
    counts = Counter(h.draft())
    assert counts["drafted"] == 1
    (bead,) = h.beads.all()
    assert bead.external_ref == f"bob:req:{request.digest12}"
    assert bead.external_ref == request.external_ref
    assert bead.fields == {
        "request_digest": request_digest(request.request_id),
        "mode": "direct",
        "generation": "1",
    }
    assert bead.size == "medium" and bead.status == "open"
    assert bead.title == "Water the plants"
    assert bead.creation_reason == "Bob #agent request"
    assert "- every Monday" in bead.description
    assert "done already" not in bead.description
    assert "SENTINEL" not in bead.description
    assert h.request().state is S.DRAFTED
    assert h.request().bead_id == bead.id == "bob-cli-1"

    counts = Counter(h.claim())
    assert counts["claimed"] == 1
    assert h.request().state is S.CLAIMED
    assert task.mode is None and task.lane == "in_progress"
    assert task.links == ["agents/2026/bob-cli-1"]
    assert h.vault.pickups() == 1
    (call,) = calls_of(h.vault, "claim")
    assert call[1:4] == (request.anchor, "bob-cli-1", request.request_id)
    assert h.vault.claims["bob-cli-1"]["request"] == request.request_id
    assert h.request().enforced is False
    assert "```bob-return" in bead.description


def test_an_enforced_draft_stamps_the_generation_and_drops_bob_return(
    h: Harness,
) -> None:
    h.block["enforcement"] = {"enabled": True}
    h.reserve(tagged("Water the plants"))
    Counter(h.draft())
    (bead,) = h.beads.all()
    drafted = h.request()
    assert drafted.enforced is True
    assert drafted.bead_id == bead.id
    assert "bob-return" not in bead.description
    assert "sase bead return" in bead.description


def test_only_the_title_and_open_reqs_cross_into_the_bead(h: Harness) -> None:
    """Sentinels in every other part of the vault never reach the bead."""
    task = tagged(
        "Plan the trip [[NOTE-NAME-SENTINEL]] ![[img/TITLE-IMAGE-SENTINEL.png]]",
        reqs=[
            _req("book [[mail/2026/MAIL-LINK-SENTINEL|the thread]] seats", n=1),
            _req("see ![[img/REQ-IMAGE-SENTINEL.png]] and [x](https://URL-SENTINEL)"),
            _req("MET-REQ-SENTINEL", state="met", n=3),
            _req("DROPPED-REQ-SENTINEL", state="dropped", n=4),
        ],
        notes=[{"text": "NOTE-BULLET-SENTINEL", "stamp": "2026-12-14 18:20"}],
        images=["img/IMAGE-PATH-SENTINEL.png"],
    )
    h.intake(advance=0)
    h.vault.add("trip.md", tagged("SIBLING-TASK-SENTINEL", mode=None))
    h.vault.add("trip.md", task)
    h.tick()
    h.tick()
    (bead,) = h.beads.all()
    surfaces = [bead.title, bead.description, *bead.fields.values()]
    assert not any("SENTINEL" in text for text in surfaces)
    assert bead.title == "Plan the trip"
    assert "- book seats" in bead.description
    assert "- see and" in bead.description
    # The ledger holds locators and digests, never vault text.
    dump = "\n".join(h.ledger._conn.iterdump())
    assert "Plan the trip" not in dump and "SENTINEL" not in dump


def test_one_tick_drafts_and_claims_then_the_line_goes_quiet(h: Harness) -> None:
    h.intake(advance=0)
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.tick()
    counts = h.tick()
    assert counts["reserved"] == 1
    assert counts["drafted"] == 1 and counts["claimed"] == 1
    later = h.tick()
    assert later["forgotten"] == 1  # the consumed tag is gone from requests
    assert later["drafted"] == later["claimed"] == 0
    assert len(h.beads.all()) == 1 and h.vault.pickups() == 1
    assert h.ledger.observations() == ()
    assert task.links == ["agents/2026/bob-cli-1"]


def test_draft_uses_the_persisted_destination_and_display_name(h: Harness) -> None:
    request = h.reserve(tagged("Ship it"))
    h.draft()
    h.claim()
    assert h.beads.stores.keys() == {BOB_CLI}
    (call,) = calls_of(h.vault, "claim")
    assert call[2] == "bob-cli-1"
    note = h.vault.claims["bob-cli-1"]
    assert note["task"] == request.anchor


def test_a_crash_after_draft_then_a_retry_gives_one_bead(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.beads.crash_after_create = True
    counts = Counter(h.draft())
    assert counts["deferred"] == 1
    assert h.request().state is S.RESERVED and h.request().bead_id is None
    assert len(h.beads.all()) == 1
    counts = Counter(h.draft())
    assert counts["adopted"] == 1 and counts["drafted"] == 0
    assert len(h.beads.all()) == 1
    assert h.request().state is S.DRAFTED
    assert h.request().bead_id == "bob-cli-1"


def test_a_crash_after_claim_then_a_retry_gives_one_note_and_pickup(
    h: Harness,
) -> None:
    request = h.reserve(tagged("Water"))
    h.draft()
    drafted = h.request()
    assert drafted.bead_id is not None
    # A previous process claimed through bob, then died before the ledger write.
    line = h.vault.request_for_task(request.anchor)
    h.vault.claim(
        task=request.anchor,
        bead=drafted.bead_id,
        request=request.request_id,
        expect=line.digest,
    )
    assert h.request().state is S.DRAFTED
    counts = Counter(h.claim())
    assert counts["claimed"] == 1 and counts["held"] == 0
    assert h.request().state is S.CLAIMED
    assert len(h.vault.claims) == 1 and h.vault.pickups() == 1
    (task,) = h.vault.notes["bob.md"]
    assert task.links == ["agents/2026/bob-cli-1"]


def test_double_reserve_then_draft_gives_one_bead(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.intake()  # the line is seen again: it stays with its request
    h.intake()
    assert len(h.ledger.requests()) == 1
    h.draft()
    h.draft()
    assert len(h.beads.all()) == 1
    assert h.beads.creates() == 1


def test_a_closed_bead_with_the_same_external_ref_is_adopted(h: Harness) -> None:
    request = h.reserve(tagged("Water"))
    h.beads.seed(
        BOB_CLI,
        StoredBead(
            id="bob-cli-9",
            title="Water",
            description="",
            external_ref=request.external_ref,
            fields={
                "request_digest": request.digest12,
                "mode": "direct",
                "generation": "1",
            },
            size="medium",
            status="closed",
        ),
    )
    counts = Counter(h.draft())
    assert counts["adopted"] == 1 and counts["drafted"] == 0
    assert len(h.beads.all()) == 1
    assert h.request().bead_id == "bob-cli-9"


@pytest.mark.parametrize(
    ("task_type", "override"),
    [
        ("bug", {}),
        ("bob", {"request_digest": "0" * 12}),
        ("bob", {"generation": "2"}),
    ],
)
def test_an_id_collision_holds_and_creates_nothing(
    h: Harness, task_type: str, override: dict[str, str]
) -> None:
    request = h.reserve(tagged("Water"))
    fields = {"request_digest": request.digest12, "mode": "direct", "generation": "1"}
    h.beads.seed(
        BOB_CLI,
        StoredBead(
            id="bob-cli-9",
            title="x",
            description="",
            external_ref=request.external_ref,
            fields={**fields, **override},
            size="medium",
            task_type=task_type,
        ),
    )
    counts = Counter(h.draft())
    assert counts["held"] == 1
    held = h.request()
    assert held.state is S.HELD and held.reason == ID_COLLISION
    assert held.bead_id is None
    assert h.beads.creates() == 1 and len(h.beads.all()) == 1


def test_two_matching_beads_are_a_collision(h: Harness) -> None:
    request = h.reserve(tagged("Water"))
    fields = {"request_digest": request.digest12, "mode": "direct", "generation": "1"}
    for n in (8, 9):
        h.beads.seed(
            BOB_CLI,
            StoredBead(
                id=f"bob-cli-{n}",
                title="x",
                description="",
                external_ref=request.external_ref,
                fields=dict(fields),
                size="medium",
            ),
        )
    h.draft()
    assert h.request().reason == ID_COLLISION


def test_a_bead_another_request_owns_is_a_collision(h: Harness) -> None:
    first = h.reserve(tagged("Water"))
    h.draft()
    owner = h.request()
    assert owner.bead_id == "bob-cli-1"
    # A second request whose store answers with the first request's bead.
    h.vault.add("bob.md", tagged("Feed the cat"))
    h.intake()
    h.intake()
    second = next(r for r in h.ledger.requests(S.RESERVED))
    assert second.request_id != first.request_id
    h.beads.seed(
        BOB_CLI,
        StoredBead(
            id="bob-cli-1-copy",
            title="x",
            description="",
            external_ref=second.external_ref,
            fields={
                "request_digest": second.digest12,
                "mode": "direct",
                "generation": "1",
            },
            size="medium",
        ),
    )
    # The copy names a bead the first request already owns.
    h.beads.stores[BOB_CLI][-1].id = "bob-cli-1"
    h.draft()
    held = h.ledger.request(second.request_id)
    assert held is not None and held.reason == ID_COLLISION


def test_a_tampered_ledger_digest_holds_as_an_id_collision(h: Harness) -> None:
    request = h.reserve(tagged("Water"))
    h.ledger._conn.execute(
        "UPDATE requests SET digest12 = ? WHERE request_id = ?",
        ("0" * 12, request.request_id),
    )
    h.draft()
    assert h.request().state is S.HELD and h.request().reason == ID_COLLISION
    assert h.beads.calls == []


def test_a_sase_failure_defers_the_request(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.beads.fail_next = True
    assert Counter(h.draft())["deferred"] == 1
    assert h.request().state is S.RESERVED
    assert Counter(h.draft())["drafted"] == 1


def test_an_unpublished_draft_is_claimed_once_a_lookup_sees_it(
    h: Harness,
) -> None:
    h.reserve(tagged("Water"))
    h.beads.published = False
    counts = Counter(h.draft())
    assert counts["drafted"] == 1 and counts["unpublished"] == 1
    assert h.request().state is S.DRAFTED and h.request().reason == UNPUBLISHED
    # The lookup sees it under its recorded ID: the claim proceeds.
    counts = Counter(h.claim())
    assert counts["claimed"] == 1
    assert h.request().state is S.CLAIMED and h.request().reason is None
    assert h.beads.calls[-1][2] is False  # lookup only, never a create


def test_an_unpublished_draft_waits_while_no_lookup_sees_it(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.beads.published = False
    h.draft()
    h.beads.stores[BOB_CLI].clear()  # not visible from the leased store yet
    counts = Counter(h.claim())
    assert counts["unpublished"] == 1 and counts["claimed"] == 0
    assert h.request().state is S.DRAFTED
    assert calls_of(h.vault, "claim") == []


def test_an_unpublished_draft_relocated_on_publication_holds(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.beads.published = False
    h.draft()
    h.beads.stores[BOB_CLI][0].id = "bob-cli-7"  # integration renamed it
    h.claim()
    assert h.request().state is S.HELD and h.request().reason == ID_COLLISION
    assert calls_of(h.vault, "claim") == []


def test_a_relocated_bead_is_recorded_under_its_published_id(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.beads.relocate = "bob-cli-42"
    h.draft()
    assert h.request().bead_id == "bob-cli-42"
    h.claim()
    assert h.vault.claims.keys() == {"bob-cli-42"}


# --------------------------------------------------------------------------- #
# Drift
# --------------------------------------------------------------------------- #


def test_a_route_change_before_draft_holds_and_drafts_nothing(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.vault.chains["bob.md"][0]["sase_project"] = "sase"
    counts = Counter(h.draft())
    assert counts["held"] == 1
    assert h.request().state is S.HELD and h.request().reason == CHANGED
    assert h.beads.all() == [] and h.beads.creates() == 0
    assert h.beads.calls == [(BOB_CLI, h.request().external_ref, False)]


def test_a_route_change_after_a_lost_draft_adopts_then_holds(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.beads.crash_after_create = True
    h.draft()
    h.vault.chains["bob.md"][0]["sase_project"] = "sase"
    h.draft()
    held = h.request()
    assert held.state is S.HELD and held.reason == CHANGED
    assert held.bead_id == "bob-cli-1"  # recorded, so never drafted twice
    assert [b.id for b in h.beads.all()] == ["bob-cli-1"]


def test_a_route_change_after_draft_keeps_the_original_bead(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.draft()
    h.vault.chains["bob.md"][0]["sase_project"] = "sase"
    counts = Counter(h.claim())
    assert counts["held"] == 1 and counts["claimed"] == 0
    held = h.request()
    assert held.state is S.HELD and held.reason == CHANGED
    assert held.bead_id == "bob-cli-1"
    assert held.destination.key == BOB_CLI
    assert calls_of(h.vault, "claim") == []
    # Ticks later the request never drafts a second bead in the new project.
    for _ in range(3):
        h.tick()
    assert [b.id for b in h.beads.all()] == ["bob-cli-1"]
    assert SASE not in h.beads.stores


def test_a_store_that_turned_public_holds_before_the_claim(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.draft()
    h.directory.stores["bob-cli"] = PUBLIC
    h.block["public_ok"] = ["bob-cli"]  # still allowed, but not what was approved
    h.claim()
    assert h.request().state is S.HELD and h.request().reason == CHANGED


def test_a_destination_closed_to_dispatch_holds(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.draft()
    h.block["dispatch_ok"] = ["sase"]
    h.claim()
    assert h.request().state is S.HELD and h.request().reason == CHANGED


def test_a_tag_removed_before_the_claim_holds(h: Harness) -> None:
    request = h.reserve(tagged("Water"))
    h.draft()
    _, task = h.vault.resolve(request.anchor)
    task.mode = None
    h.claim()
    assert h.request().state is S.HELD and h.request().reason == CHANGED
    assert task.links == []


def test_an_edited_line_holds_before_the_draft(h: Harness) -> None:
    request = h.reserve(tagged("Water"))
    _, task = h.vault.resolve(request.anchor)
    task.title = "Water, edited"
    h.draft()
    assert h.request().state is S.HELD and h.request().reason == CHANGED
    assert h.beads.all() == []


@pytest.mark.parametrize("gone", ["closed", "deleted"])
def test_a_closed_or_vanished_task_holds(h: Harness, gone: str) -> None:
    request = h.reserve(tagged("Water"))
    h.draft()
    if gone == "closed":
        h.vault.resolve(request.anchor)[1].closed = True
    else:
        h.vault.notes["bob.md"].clear()
    h.claim()
    assert h.request().state is S.HELD and h.request().reason == CHANGED


# --------------------------------------------------------------------------- #
# Claim refusals
# --------------------------------------------------------------------------- #


def test_a_claim_digest_race_stays_drafted_and_retries(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.draft()
    h.vault.fail_next["claim"] = "digest_mismatch"
    counts = Counter(h.claim())
    assert counts["raced"] == 1
    assert h.request().state is S.DRAFTED
    assert Counter(h.claim())["claimed"] == 1


def test_a_request_conflict_holds(h: Harness) -> None:
    request = h.reserve(tagged("Water"))
    h.draft()
    h.vault.claims["bob-cli-1"] = {
        "request": "another-request",
        "bead": "bob-cli-1",
        "task": request.anchor,
    }
    h.claim()
    assert h.request().state is S.HELD and h.request().reason == REQUEST_CONFLICT


def test_a_closed_task_at_bind_holds(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.draft()
    h.vault.fail_next["claim"] = "task_closed"
    h.claim()
    assert h.request().state is S.HELD and h.request().reason == CHANGED


def test_a_busy_vault_defers_the_claim(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.draft()
    h.vault.fail_next["claim"] = "lock_busy"
    assert Counter(h.claim())["deferred"] == 1
    assert h.request().state is S.DRAFTED


def test_not_writer_at_claim_stops_the_stage(h: Harness) -> None:
    h.reserve(tagged("Water"))
    h.draft()
    h.vault.writer_ok = False
    with pytest.raises(NotWriterError):
        h.claim()
    assert h.request().state is S.DRAFTED


# --------------------------------------------------------------------------- #
# Re-claim of a joined line
# --------------------------------------------------------------------------- #


def _claimed(h: Harness) -> tuple[Request, Task]:
    request = h.reserve(tagged("Water"))
    h.draft()
    h.claim()
    _, task = h.vault.resolve(request.anchor)
    return h.request(), task


def test_an_exact_restore_of_the_claimed_line_is_reclaimed(h: Harness) -> None:
    _, task = _claimed(h)
    assert h.tick()["forgotten"] == 1  # the consumed tag is gone
    # A sync restores the pre-claim copy: tag back, link and pickup gone.
    task.mode, task.lane, task.links, task.pickups = "agent", "ready", [], 0
    h.tick()  # first sighting
    counts = h.tick()  # settles, joins its live generation, then re-claim
    assert counts["joined"] == 1 and counts["reclaimed"] == 1
    assert task.mode is None and task.links == ["agents/2026/bob-cli-1"]
    assert h.vault.pickups() == 1
    assert len(h.ledger.requests()) == 1 and h.request().state is S.CLAIMED
    assert len(h.beads.all()) == 1


def test_a_restored_tag_next_to_its_link_is_held_not_reclaimed(h: Harness) -> None:
    _, task = _claimed(h)
    task.mode = "agent"  # the tag comes back; the link and pickup stay
    h.tick()
    counts = h.tick()
    assert counts["reclaimed"] == 0
    assert h.request().state is S.HELD and h.request().reason == CHANGED
    assert len(calls_of(h.vault, "claim")) == 1
    assert len(h.beads.all()) == 1


def test_reclaim_skips_lines_that_no_longer_read_as_the_request(
    h: Harness,
) -> None:
    request, task = _claimed(h)
    # A launched request is never held by intake; its line changed.
    h.ledger.transition(
        request.request_id, expect=S.CLAIMED, to=S.GATED, gate_request_id="g"
    )
    h.ledger.transition(request.request_id, expect=S.GATED, to=S.LAUNCHING)
    h.ledger.transition(request.request_id, expect=S.LAUNCHING, to=S.LAUNCHED)
    task.mode = "agent"
    h.tick()
    h.tick()
    assert len(calls_of(h.vault, "claim")) == 1
    assert h.request().state is S.LAUNCHED


def test_a_busy_vault_during_the_recheck_defers_without_holding(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.reserve(tagged("Water"))

    def busy(locator: str) -> Any:
        raise FakeVault._error("requests", "lock_busy", "busy", exit=1)

    monkeypatch.setattr(h.vault, "request_for_task", busy)
    assert Counter(h.draft())["deferred"] == 1
    assert h.request().state is S.RESERVED
    assert h.beads.calls == []


def test_redo_generations_skip_normal_draft_and_claim(h: Harness) -> None:
    """Redo generations stay RESERVED/DRAFTED for reactions' lineage repair."""
    import sqlite3

    request = h.reserve(tagged("Water"))
    conn = sqlite3.connect(str(h.path))
    conn.execute(
        "UPDATE requests SET redo_change_id = ? WHERE request_id = ?",
        ("change-1", request.request_id),
    )
    conn.commit()
    conn.close()

    beads_before = list(h.beads.calls)
    counts = Counter(h.draft())
    assert counts.get("adopted", 0) == 0 and counts.get("drafted", 0) == 0
    assert h.request().state is S.RESERVED and h.request().bead_id is None
    assert h.beads.calls == beads_before

    h.ledger.transition(
        request.request_id, expect=S.RESERVED, to=S.DRAFTED, bead_id="bob-cli-9"
    )
    claims_before = len(h.vault.claims)
    counts = Counter(h.claim())
    assert counts.get("claimed", 0) == 0
    assert h.request().state is S.DRAFTED
    assert len(h.vault.claims) == claims_before


# --------------------------------------------------------------------------- #
# Research mode intake, draft, claim, and drift
# --------------------------------------------------------------------------- #


def test_research_mode_intake_draft_and_claim_default_and_linker(h: Harness) -> None:
    h.intake(advance=0)
    # Default off -> refuses with later_epic after settle.
    h.vault.add("bob.md", tagged("Compare storage engines", mode="agent_research"))
    h.intake()
    h.intake()
    assert h.vault.task("bob.md").row is not None
    assert "later epic" in h.vault.task("bob.md").row

    # modes.research=true without enforcement -> refuses enforcement_required.
    h.block["modes"] = {"research": True}
    h.intake()
    h.intake()
    assert h.vault.task("bob.md").row is not None
    assert "research mode needs enforcement enabled" in h.vault.task("bob.md").row

    # Turn on enforcement -> clears refusal, settles, reserves, drafts, claims!
    h.block["enforcement"] = {"enabled": True}
    h.tick()
    h.tick()
    request = h.request()
    assert request.state is S.CLAIMED
    assert request.mode == "research"
    assert request.enforced is True
    assert request.bead_id is not None

    bead = h.beads.get(request.bead_id)
    assert bead.size == "medium"
    assert bead.fields["mode"] == "research"
    assert "research_linker" not in bead.fields
    assert "sase artifact create" in bead.description
    assert "file:explicit:<id>" in bead.description
    assert not leaks_links(bead.description)

    claim = h.vault.claims[request.bead_id]
    assert claim["mode"] == "research"
    assert claim["size"] == "medium"

    # Linker-enabled config stamps research_linker="true" on new research beads.
    h.block["research"] = {"linker": True}
    h.vault.add("bob.md", tagged("Audit backup strategy", mode="agent_research"))
    h.tick()
    h.tick()
    claimed = [req for req in h.ledger.requests(S.CLAIMED) if req.bead_id != bead.id]
    assert len(claimed) == 1
    linker_bead = h.beads.get(claimed[0].bead_id or "")
    assert linker_bead.fields["mode"] == "research"
    assert linker_bead.fields["research_linker"] == "true"
    assert ".linker" in linker_bead.description
    assert not leaks_links(linker_bead.description)


def test_research_reclaim_recognizes_restored_research_tag(h: Harness) -> None:
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"research": True}
    h.intake(advance=0)
    task = h.vault.add("bob.md", tagged("Compare caches", mode="agent_research"))[0]
    h.tick()
    h.tick()
    request = h.request()
    assert request.state is S.CLAIMED
    assert task.mode is None
    assert h.tick()["forgotten"] == 1
    # Sync restores pre-claim #agent_research line -> joins and reclaims cleanly.
    task.mode, task.lane, task.links, task.pickups = (
        "agent_research",
        "ready",
        [],
        0,
    )
    h.tick()
    counts = h.tick()
    assert counts["joined"] == 1 and counts["reclaimed"] == 1
    assert task.mode is None
    assert h.request().state is S.CLAIMED
    assert h.request().mode == "research"
