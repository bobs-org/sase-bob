# Recorded `bob agents` JSON

The fake `bob` (`tests/fakes/fake_bob.py`) replays these files.

They are authored to the contract in the epic plan `bob_sase_agent_identity`
(phases `agents-requests`, `agent-note`, and `agent-bind`) and documented in
`docs/bob-contracts.md`. bob-cli had not shipped `bob agents` when this
scaffold landed, so re-record them from a real bob, against a fixture vault
(`BOB_DIR` pointed at a temp dir, never the live vault), once it does, and
reconcile any field the real contract names differently.
