"""The short lane: new tags and edits, seconds after the vault sync that brought them.

The tick (:mod:`bob_sase.tick`) comes once a minute and spends most of its time on
agents at work. This job runs beside it on machines that turn it on. Bob touches one
file when a sync brings in a change to an agent's task, and that wakes the job
(``bob_dispatch_lane`` in ``default_config.yml``). It then:

1. **Runs a pass** of the stages that a tag or an edit needs, under the ledger's lock:
   cancels, intake, draft, claim, the launch gates, and live updates. It never harvests.
   These are the tick's own stages, admission report included, so it makes no difference
   which of the two takes a tag, and only one of them can.
2. **Follows what the pass left open.** A new tag counts only after another vault sync,
   and an edit only once it has settled. So the lane looks every few seconds, without
   the lock, and runs another pass when there is something to decide.
3. **Stops** when nothing is left that it could still decide, and after
   :data:`FOLLOW_SECONDS` in any case. The tick does the rest.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Final, Protocol, cast

from bob_sase.bob_client import BobClient
from bob_sase.cancel import CANCELING, FINISHED
from bob_sase.cancel import SETTLE as CANCEL_SETTLE
from bob_sase.config import BobSaseConfig
from bob_sase.harvest import LAST_LANE_KEY
from bob_sase.launch_gate import GRANT_STATES
from bob_sase.ledger import (
    UNSYNCED_SETTLE_SECONDS,
    Clock,
    Ledger,
    LedgerBusyError,
    LedgerState,
    Request,
    ledger_path,
    only_run,
    readonly_ledger,
)
from bob_sase.ledger.rows import iso, utc_now
from bob_sase.live_updates import PATIENCE, is_followed
from bob_sase.live_updates import SETTLE as TEXT_SETTLE
from bob_sase.models import VaultSync
from bob_sase.sase_api import live_updates_on
from bob_sase.tick import (
    CANCELS,
    CLAIM,
    DRAFT,
    GATES,
    INTAKE,
    UPDATES,
    Clients,
    Outcome,
    Stage,
    TickResult,
    run_pass,
)

S = LedgerState

#: The axe routine and job that run the lane (``default_config.yml``).
LANE_ROUTINE_NAME: Final = "bob_dispatch_lane"
LANE_JOB_NAME: Final = "dispatch_lane"
#: Keeps two lanes apart (:func:`~bob_sase.ledger.only_run`).
LANE_RUN: Final = "lane"
#: Live updates come last here, because a new tag is waiting and an edit has to settle
#: for longer than a pass takes anyway.
LANE_STAGES: Final[tuple[Stage, ...]] = (CANCELS, INTAKE, DRAFT, CLAIM, GATES, UPDATES)
#: How long one run follows what it found, and how often it looks.
FOLLOW_SECONDS: Final = 45.0
LOOK_SECONDS: Final = 3.0
#: How often a run tries again something that a pass could have decided and did not, as
#: when bob was busy with a sync.
TRIES: Final = 3


class LaneBob(Protocol):
    """What the lane itself asks bob, between two passes."""

    def vault_sync(self) -> VaultSync: ...


@dataclass(frozen=True)
class LaneResult(TickResult):
    """What all the passes of one run did together."""

    passes: int = 0

    def summary_fields(self) -> dict[str, str | int]:
        return {**super().summary_fields(), "passes": self.passes}

    @classmethod
    def of(cls, passes: Sequence[TickResult]) -> LaneResult:
        """The sum of the counts and times, under the outcome that says the most."""
        order: tuple[Outcome, ...] = ("refused", "failed", "ok", "no_op", "busy")
        said = min(passes, key=lambda result: order.index(result.outcome))
        counts: Counter[str] = Counter()
        stage_ms: Counter[str] = Counter()
        reads: Counter[str] = Counter()
        for result in passes:
            counts.update(result.counts)
            stage_ms.update(result.stage_ms)
            reads.update(result.reads)
        return cls(
            outcome=said.outcome,
            intake=said.intake,
            counts=dict(counts),
            reason=said.reason,
            stages=tuple(dict.fromkeys(n for result in passes for n in result.stages)),
            errors=tuple(dict.fromkeys(e for result in passes for e in result.errors)),
            stage_ms=dict(stage_ms),
            reads=dict(reads),
            passes=len(passes),
        )


@dataclass(frozen=True)
class _Open:
    """Something that a later pass can decide."""

    #: What it is and since when. An edit makes it another one.
    key: tuple[str, str, str]
    #: It has to last until then.
    ready_at: datetime
    #: And a vault sync that began no earlier than this has to have finished.
    sync_from: datetime | None = None

    def is_ripe(self, now: datetime, sync: VaultSync) -> bool:
        if self.sync_from is not None and (
            sync.began_at is None or sync.began_at < self.sync_from
        ):
            return False
        return now >= self.ready_at


def run_lane(
    config: BobSaseConfig,
    *,
    env: Mapping[str, str] | None = None,
    clock: Clock | None = None,
    clients: Clients | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> LaneResult:
    """Run the lane once, or report ``busy`` while another one runs."""
    clients = clients or Clients()
    if clients.bob is None:
        clients = replace(clients, bob=BobClient(config.bob_bin, env=env))
    lane = _Lane(
        config=config,
        clients=clients,
        bob=cast(LaneBob, clients.bob),
        env=env,
        clock=clock or utc_now,
        sleep=sleep,
        monotonic=monotonic,
    )
    try:
        with only_run(LANE_RUN, env):
            return lane.run()
    except LedgerBusyError:
        return LaneResult(outcome="busy", reason="busy")


@dataclass
class _Lane:
    """One run of the lane."""

    config: BobSaseConfig
    clients: Clients
    bob: LaneBob
    env: Mapping[str, str] | None
    clock: Clock
    sleep: Callable[[float], None]
    monotonic: Callable[[], float]
    ends_at: float = 0.0
    #: Bob's last news about an agent's task before the latest pass.
    news_at: datetime | None = None
    tries: Counter[tuple[str, str, str]] = field(default_factory=Counter)

    def run(self) -> LaneResult:
        self.ends_at = self.monotonic() + FOLLOW_SECONDS
        self.news_at = self.bob.vault_sync().agent_tasks_at
        passes = [self._pass()]
        while passes[-1].outcome not in ("refused", "busy") and self._more_to_decide():
            passes.append(self._pass())
        return LaneResult.of(passes)

    def _pass(self) -> TickResult:
        return run_pass(
            self.config,
            self.clients,
            stages=LANE_STAGES,
            env=self.env,
            clock=self.clock,
            wait_seconds=max(self._seconds_left(), LOOK_SECONDS),
            record_as=LAST_LANE_KEY,
            trust_unlinked=True,
        )

    def _seconds_left(self) -> float:
        return self.ends_at - self.monotonic()

    def _more_to_decide(self) -> bool:
        """Look, without the lock, until another pass has something to decide.

        False when nothing is left to wait for in this run.
        """
        sync = self.bob.vault_sync()
        while self._seconds_left() >= LOOK_SECONDS:
            last_look = self.clock() + timedelta(seconds=self._seconds_left())
            waiting = [
                item
                for item in self._undecided(sync)
                if item.ready_at <= last_look and self.tries[item.key] < TRIES
            ]
            if not waiting:
                return False
            self.sleep(LOOK_SECONDS)
            sync = self.bob.vault_sync()
            ripe = [item for item in waiting if item.is_ripe(self.clock(), sync)]
            self.tries.update(item.key for item in ripe)
            news_at, self.news_at = self.news_at, sync.agent_tasks_at
            if ripe or news_at != self.news_at:
                return True
        return False

    # ------------------------------------------------------------------ #
    # What is open
    # ------------------------------------------------------------------ #

    def _undecided(self, sync: VaultSync) -> list[_Open]:
        with readonly_ledger(ledger_path(self.env)) as ledger:
            if ledger is None:
                return []
            found = self._cancels(ledger) + self._logged(ledger)
            if self.config.dispatch.enabled and ledger.active_trip() is None:
                found += self._tags(ledger, sync) + self._requests(ledger)
            if live_updates_on(self.config):
                found += self._edits(ledger)
            return found

    def _tags(self, ledger: Ledger, sync: VaultSync) -> list[_Open]:
        """New tags that have to last, and settled ones that nobody took yet."""
        settle = self.config.dispatch.settle_seconds
        if sync.began_at is None:
            settle = max(settle, UNSYNCED_SETTLE_SECONDS)
        found = []
        for obs in ledger.observations(S.OBSERVED, S.SETTLED, S.ANCHORED):
            if obs.wait_state is not None:
                continue  # It waits for another task or its last run, look or not.
            if obs.state is S.OBSERVED:
                found.append(
                    _Open(
                        ("tag", str(obs.id), iso(obs.first_seen)),
                        obs.first_seen + timedelta(seconds=settle),
                        None if sync.began_at is None else obs.first_seen,
                    )
                )
            else:
                key = ("tag", str(obs.id), obs.state.value)
                found.append(_Open(key, obs.state_since))
        return found

    @staticmethod
    def _requests(ledger: Ledger) -> list[_Open]:
        """Requests that a pass left on their way to a launch."""
        return [
            _Open(
                ("request", request.request_id, request.state.value),
                request.state_since,
            )
            for request in ledger.requests(S.RESERVED, S.DRAFTED, S.CLAIMED)
            if request.claim_source == "intake"
            and request.cancel_seen_at is None
            and request.grant_state not in GRANT_STATES
        ]

    @staticmethod
    def _cancels(ledger: Ledger) -> list[_Open]:
        """Tasks that read canceled, until that is sure."""
        found = []
        for request in ledger.requests():
            seen_at = request.cancel_seen_at
            if (
                seen_at is not None
                and not request.is_terminal
                and request.bead_settled not in (CANCELING, FINISHED)
            ):
                key = ("cancel", request.request_id, iso(seen_at))
                sure_at = seen_at + CANCEL_SETTLE
                found.append(_Open(key, sure_at, sure_at))
        return found

    @staticmethod
    def _logged(ledger: Ledger) -> list[_Open]:
        """Logged runs that a pass found something left of (bob_sase.logged_runs)."""
        return [
            _Open(("logged", request.request_id, ""), request.updated_at)
            for request in ledger.requests()
            if request.bead_settled == CANCELING and request.cancel_seen_at is None
        ]

    @staticmethod
    def _edits(ledger: Ledger) -> list[_Open]:
        """Edited or finished tasks whose agent has yet to hear of it."""
        requests: dict[str, Request] = {
            request.request_id: request
            for request in ledger.requests()
            if is_followed(request)
        }
        found = []
        for text in ledger.live_texts():
            if text.request_id not in requests:
                continue
            if text.watch_digest is not None and text.watch_since is not None:
                ready_at = text.watch_since + TEXT_SETTLE
                if text.unsent_since is not None:
                    ready_at = min(ready_at, text.unsent_since + PATIENCE)
                key = ("text", text.request_id, iso(text.watch_since))
                found.append(_Open(key, ready_at, text.watch_since))
            if text.done_since is not None and not any(
                note.done for note in ledger.live_notes(text.request_id)
            ):
                key = ("done", text.request_id, iso(text.done_since))
                ready_at = text.done_since + TEXT_SETTLE
                found.append(_Open(key, ready_at, text.done_since))
        return found


__all__ = [
    "FOLLOW_SECONDS",
    "LANE_JOB_NAME",
    "LANE_ROUTINE_NAME",
    "LANE_RUN",
    "LANE_STAGES",
    "LOOK_SECONDS",
    "TRIES",
    "LaneBob",
    "LaneResult",
    "run_lane",
]
