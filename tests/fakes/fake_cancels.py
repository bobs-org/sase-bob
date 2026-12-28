"""In-memory :class:`~bob_sase.sase_api.BeadCancels` for tests of canceled tasks.

:class:`FakeBeadCancels` closes beads in a :class:`~fakes.fake_beads.FakeBeads` and
plays the agents behind them. ``rounds`` says how many calls it takes to stop a
bead's agents, ``commits`` what they landed, and ``on_stopped`` runs once they are
gone, so a test can show the run as killed. ``crash_next`` raises after the bead
closed and before anybody is stopped. ``available`` False plays an older sase.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from bob_sase.ledger import Request
from bob_sase.sase_api import CanceledWork, SaseApiError, withdrawal_target
from fakes.fake_beads import FakeBeads, StoredBead


class Crash(BaseException):
    """The process died. No stage may catch this."""


@dataclass
class FakeBeadCancels:
    beads: FakeBeads
    available: bool = True
    rounds: dict[str, int] = field(default_factory=dict)
    commits: dict[str, int] = field(default_factory=dict)
    on_stopped: Callable[[str], None] | None = None
    fail_next: bool = False
    crash_next: bool = False
    #: Every ``cancel`` call as ``(bead, reason)``, and every ``inspect`` call.
    cancels: list[tuple[str, str]] = field(default_factory=list)
    inspects: list[str] = field(default_factory=list)
    #: Beads that a person canceled, here or in SASE.
    by_person: set[str] = field(default_factory=set)

    def ready(self) -> bool:
        return self.available

    def target_canceled(self, project: str, bead_id: str) -> bool:
        return (
            bead_id in self.by_person
            and self._bead(project, bead_id).status == "closed"
        )

    def cancel(
        self,
        project: str,
        bead_id: str,
        *,
        reason: str,
        seconds: float,
        withdrawal: Request | None = None,
    ) -> CanceledWork | None:
        if withdrawal:
            draft = withdrawal_target(
                withdrawal,
                self.beads.draft(project, withdrawal.external_ref, None).matches,
            )
            if draft.id != bead_id:
                raise SaseApiError("withdrawal_conflict")
        assert seconds > 0
        self.cancels.append((bead_id, reason))
        if self.fail_next:
            self.fail_next = False
            raise SaseApiError("bead_cancel", RuntimeError("injected"))
        bead = self._bead(project, bead_id)
        if bead.status == "closed" and bead_id not in self.by_person:
            return None
        self.close(project, bead_id, reason=reason)
        if self.crash_next:
            self.crash_next = False
            raise Crash
        left = self.rounds.get(bead_id, 0)
        self.rounds[bead_id] = max(0, left - 1)
        if left == 1:
            self._stopped(bead_id)
        return self._work(bead_id)

    def inspect(self, project: str, bead_id: str) -> CanceledWork | None:
        self.inspects.append(bead_id)
        if self.fail_next:
            self.fail_next = False
            raise SaseApiError("bead_inspect_agents", RuntimeError("injected"))
        return self._work(bead_id) if bead_id in self.by_person else None

    # Test helpers ------------------------------------------------------

    def close(
        self, project: str, bead_id: str, *, reason: str = "not needed"
    ) -> StoredBead:
        """A person cancels the bead, with everything open below it."""
        bead = self._bead(project, bead_id)
        self.by_person.add(bead_id)
        for row in self.beads.stores[project]:
            below = row is bead or row.id.startswith(f"{bead_id}.")
            if below and row.status != "closed":
                row.status, row.resolution = "closed", "canceled"
                row.close_reason = reason
        return bead

    def stop(self, bead_id: str) -> None:
        """SASE's own job finishes stopping the agents, without the bridge."""
        self.rounds[bead_id] = 0
        self._stopped(bead_id)

    def _stopped(self, bead_id: str) -> None:
        if self.on_stopped is not None:
            self.on_stopped(bead_id)

    def _work(self, bead_id: str) -> CanceledWork:
        return CanceledWork(
            remaining=self.rounds.get(bead_id, 0) > 0,
            commits=self.commits.get(bead_id, 0),
        )

    def _bead(self, project: str, bead_id: str) -> StoredBead:
        return next(row for row in self.beads.stores[project] if row.id == bead_id)


__all__ = ["Crash", "FakeBeadCancels"]
