# Source-backed dispatch e2e

The marked suite defaults to fake SASE adapters and skips the real-binary cases
unless `BOB_E2E_BIN` names an absolute debug Bob executable. The explicit e2e
lane runs source SASE, the matching `sase-core` binding, this `sase-bob`
checkout, and the debug Bob binary. It never falls back to a `bob` found on
`PATH`.

Open the SASE, `sase-core`, and `bob-cli` checkouts through `/sase_repo`. From
this `sase-bob` checkout, install the source environment and build Bob:

```bash
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> just install-venv
```

```bash
# In the opened bob-cli checkout:
cargo build --locked --bin bob
```

Then run the suite here, using the absolute debug executable path:

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> just e2e
```

Each real-SASE case launches a fresh `python -I` process with an explicit
environment and a pytest-owned sandbox. It registers a local Git fixture with
source `sase project add`, initializes and reads its bead store through the
source CLI, and keeps the Bob vault, SASE state, Git identity, XDG roots, and
dispatch ledger inside that sandbox. The visibility cache is seeded with a
synthetic private result. The child PATH exposes the venv and a sandbox-local
`git` shim, with no `gh` client, so project probing cannot reach GitHub. The
only mocked service is the worker submit boundary; each call is recorded
durably and receives a unique proc acknowledgement without starting a worker.

Authority cases reuse that isolated driver (`E2E_DRIVER_MODE=authority`) and
the helpers in `real_sase_authority.py`. They answer a real Launch gate,
exercise mounted `sase bob dispatch handoff --check/--apply/--revert`,
persist `approved_launch` only after machine identity and a stopped
scheduler resolve under the sandbox home, then prove grant journal
admission, one submit per request, interrupted applies, lost
acknowledgements, and fenced rollback. Parent pytest never imports SASE;
the child process is the only place those helpers load.

The redo proof runs the debug `bob agents redo` command against a completed
Review, retries the same change request, interrupts the real bead-link write
after bead creation, reopens the stores, and follows the repaired generation
through its Launch gate and completion. The privacy proof reuses those
helpers, plants snapshot and redo-feedback markers, and scans returns,
grants, journals, CLI streams, notifications and logs. Run either alone
with the same source checkouts and debug binary:

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> \
just e2e tests/e2e/test_real_sase_redo.py
just e2e tests/e2e/test_real_sase_privacy.py
```

The mixed-mode sandbox (`E2E_DRIVER_MODE=sandbox`) builds distinct private
`body` and public `sase` projects with real primaries, bead stores and
separate operation contexts. Visibility resolves per store through a
sandbox-only `gh` responder restricted to the expected
`gh repo view … --json visibility` calls, with a query log and no
forwarding. One recorded submit replays through the real
`sase bead work` task handler with its final spawn intercepted, proving
matching acknowledgements and no duplicate durable submission. The
`real_sase_sandbox` helpers are reusable for research, plan and privacy.
Per-store visibility overrides travel as
`E2E_SANDBOX_VISIBILITY_JSON`:

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> \
just e2e tests/e2e/test_real_sase_sandbox.py
```

The research delivery and refusal proofs (`E2E_DRIVER_MODE=research`) build on
`MixedSaseWorld` with local `plans`/`beads`/`research` sidecars, installed
`sase-research-artifacts`, and sealed host/index clan state (`cdx`, `cld`,
`final`, `linker`). Each scenario runs in a separate world across approved launch
and compatibility Launch gates for both default and linker research clans,
plus negative/refusal histories:

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> \
just e2e tests/e2e/test_real_sase_research.py
```

The capture proof (`E2E_DRIVER_MODE=capture`) adds the installed
`research-highlights` hook and runs the read-only chezmoi capture script against
synthetic research commits. It uses debug Bob in an isolated vault and a local
`sase agent url` responder for controlled HTTPS success and lookup failure. Open
chezmoi with `/sase_repo` to get the capture script path, then run:

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
BOB_E2E_RESEARCH_CAPTURE=<chezmoi-checkout>/home/bin/executable_bob_research_capture \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> \
just e2e tests/e2e/test_real_sase_capture.py
```
