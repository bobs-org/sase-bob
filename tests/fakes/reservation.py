"""Create an anchored intake generation in a test ledger."""

from bob_sase.ledger import Ledger, LedgerState, ObservedLine, Request
from bob_sase.scan import Destination

S = LedgerState


def reserve(ledger: Ledger, anchor: str) -> Request:
    residence, block = anchor.split("#^")
    current = ledger.current_request(anchor)
    previous = ledger.observation_at(anchor, 0)
    if previous:
        ledger.forget(previous.id, expect=previous.state)
    obs = ledger.observe(ObservedLine(anchor, 0, residence, "intent"))
    ledger.transition_observation(obs.id, expect=S.OBSERVED, to=S.SETTLED)
    ledger.transition_observation(
        obs.id, expect=S.SETTLED, to=S.ANCHORED, block_id=block
    )
    return ledger.reserve(
        obs.id,
        destination=Destination("gh_bobs-org__bob-cli", "bob-cli"),
        visibility="private",
        fingerprint="f" * 16,
        supersedes=current.request_id if current else None,
    ).request
