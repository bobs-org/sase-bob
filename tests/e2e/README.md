# Source-backed dispatch e2e

The marked suite defaults to fake SASE adapters and skips the real-binary cases
unless `BOB_E2E_BIN` names an absolute debug Bob executable. The explicit e2e
lane runs source SASE, the matching `sase-core` binding, this `sase-bob`
checkout, and the debug Bob binary. It never falls back to a `bob` found on
`PATH`.

Open the SASE, `sase-core`, `bob-cli`, `sase-research-artifacts`, and `chezmoi`
checkouts through `/sase_repo`. From this `sase-bob` checkout, install the source
environment (`just install-venv` installs `sase-research-artifacts` with
`--no-deps` from `SASE_RESEARCH_ARTIFACTS_PATH`, or from GitHub if unset):

```bash
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> \
SASE_RESEARCH_ARTIFACTS_PATH=<sase-research-artifacts-checkout> \
just install-venv
```

On Linux x86-64, you can also pass `SASE_CORE_WHEEL=<path-to-sase_core_rs.whl>`
to `just install-venv` (see `README.md` Development) to install the prebuilt
core without compiling Rust; `SASE_RUST_CORE_PATH` may stay set alongside it
for `just e2e`.

```bash
# In the opened bob-cli checkout:
cargo build --locked --bin bob
```

Then run the suite here, using the absolute debug executable path. If
`CARGO_TARGET_DIR` is set, use `$CARGO_TARGET_DIR/debug/bob` for `BOB_E2E_BIN`.

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
BOB_E2E_RESEARCH_CAPTURE=<chezmoi-checkout>/home/bin/executable_bob_research_capture \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> just e2e
```

`test_questions.py` uses the fake SASE adapters and needs only `BOB_E2E_BIN`. It
answers a question task, harvests it, replaces the answer on a redo, and checks that a
question closed without an answer fails. It skips when that bob has no
`bob questions`.

`test_mail.py` needs only `BOB_E2E_BIN` too. For each way of linking a saved email, it
takes a task from its tag to a claimed bead, reads the right email with `sase bob mail`'s
own code, returns, and accepts. The task must stay open and start nothing until it is
tagged again. Another case checks that a project that is public, or turns public before
the launch, never runs an email task. The privacy scan looks for the made-up emails on
every output. It skips when that bob has no `requests --mail`.

`test_machine_hosts.py` needs only `BOB_E2E_BIN` too. It runs a `sase @mac` task on a
computer that bob knows only by a hostname in the `hosts` of the `mac` row, from the tag to
the harvested return. That bob has to know `hosts`.

`test_live_updates.py` needs only `BOB_E2E_BIN` as well. It edits a running agent's task and
checks what the agent note says: sent, read, blocked, missed, and cleared by a redo. An open
epic gets the same note, and a task marked done one of its own. It skips when that bob has no
`--task-changes-state`.

`test_linked_tasks.py` needs only `BOB_E2E_BIN` too. It dispatches a task that links to
others by a label, a plain link, and a backlink, and checks the bead's Linked Tasks section,
the titles in its text, the file that copies a linked task without a bead, the off switch,
and that a public bead only counts a private task. `test_real_sase_mirror.py` uploads such a
copy through real SASE, for a dispatch and for a claim, and checks that a copy holding a
secret is left out.

`test_logged_runs.py` needs only `BOB_E2E_BIN` too. A run is logged in Bob, and one tick
stops it and stamps its agent note, for an open bead and for a done one. Every other fact of
the note stays as it was. A run that no ledger knows is settled only by the machine that
dispatched it. The next tag on that task waits for a machine that is off, starts once the run
is settled, and its bead links and quotes the logged run. It skips when that bob has no
`--log-settled`.

`test_takeover.py` needs only `BOB_E2E_BIN` too. A run fails and another agent takes its bead:
the card goes to Running and then to Review, or to Failed again with a second alert. A dropped
or logged card stays as it is, and a tick that stops after the card is finished by the next
one. A failed phase of an epic is retried, and the card goes back to Running, or first to
Queued while the retry waits for a slot. It skips when that bob has no `--resume`.

`test_agent_log.py` needs only `BOB_E2E_BIN` too. Here `bob agents drop --log` itself files
each run. Bob stops after each of its two writes, and the owner after each step of its
settling, and a repeat has to finish the job with one log entry and one next run. Other
cases edit the recipe while its run is at work, let the machine of the old run sleep for an
hour, and move the logged task to another note before it runs again.

`test_machine_picks.py` needs only `BOB_E2E_BIN` too. A task that says `sase @auto` waits for
another one, gets its machine once that one has landed, and starts once. Other cases check
a partial result, an open TODO, and the row while every machine is excluded. In the last
ones, servers queue their changes: one picks, the other starts the task from the queue, and
the laptop that slept through it writes both changes into the note, through real vault
syncs of three clones. It skips when that bob has no `agents place`.

`test_real_sase_agent_log.py` has the same loop with source SASE, real bead stores, and
SASE's own stop pass: research, a build and a review on one task, a failed run with an agent
that still works, and a task that goes from a private project to a public one and back. It
runs with the other real-SASE cases.

`test_real_sase_takeover.py` (`E2E_DRIVER_MODE=takeover`) rescues a failed run with source
SASE and real bead stores. `#coder:<plan>` goes through SASE's launch, and each runner claims
its bead in a process of its own, so two of them can race. The cases:

- A killed agent is replaced. Its own restart is then refused, and the card says Review only
  after the replacement has ended, not when it closes the bead.
- Of two replacements that start at once, one runs.
- A planner that waits for approval and a parked hijack keep their bead.
- Each replacement that fails alerts once more.
- A dropped, a logged and a replaced card stay as they are.
- A running agent claims the bead by its ID, and the card follows it.

`E2E_TAKEOVER_SCENARIO` names the one case that a driver runs. They skip when that bob has no
`--resume`.

`test_real_sase_swarms.py` (`E2E_DRIVER_MODE=swarms`) runs task swarms from a Bob task to the
return. `sase bead work` starts SASE's detached runners, which clone workspaces, wait for each
other, save diffs, and push commits to bare remotes. A scripted program stands in for the model
and runs real `sase` commands as the agent. The driver runs axe's `wait_checks` job itself.
The cases:

- Two diffs saved in the same second survive, and one commit lands. A member that returns,
  answers, closes or claims the task is refused.
- A land agent is added for a chain with an agent beside it, and gets the results of both.
- A block's own last step owns the task.
- A retry starts only the agent that failed, and a launch that died after its first agent ends
  with one agent per role.
- Canceling the task during landing stops every agent.
- A `#plan` fork asks for one approval.
- A private task is refused when its swarm could write to a public store.
- An edit in Bob reaches four researchers and their waiting lead, and four branches of a
  fork and their land agent. The tests pause the scripted turns to check reminders, what
  peers can see, and when the Agent Card says read. One follower ignores the edit under
  `enforce`. Its miss is recorded and the swarm still delivers.
- A research linker returns the task and contributes after closing it.

Set `BOB_E2E_LEGACY_BIN` to the absolute path of a second Bob built before contributions
(e.g. bob-cli `ffaf0708a`) to also read the finished research page with the old parser.
Its evidence must match the current Bob's even with a report link in the callout.

`E2E_SWARMS_SCENARIO` names the one case that a driver runs. Two rules keep real runners apart
from everything else on the machine. The driver sets `SASE_DETACH_SCOPE_DISABLE`, because a
runner that ends would otherwise stop the systemd scope that the tests run in. Each world also
has a project name of its own, because SASE finds the processes of a run by that name.

`test_real_sase_live.py` drills live updates with only the launch of the agent faked: two
vault clones with a real `bob vault-sync` and note queue between them, a real bead store,
and a real SASE session as the agent. The Mac tags a task and edits it while the server
claims it, then changes it under the running agent, which SASE reminds and refuses to let
finish until it has read its bead. The case also covers edits that ask for nothing, a move
under a private note, a bridge stopped between commit and push, a task marked done, and the
land agent of a plan's epic. A note filed in a drawer gives an update that names the drawer.
It runs with the other real-SASE cases.

Each real-SASE case launches a fresh `python -I` process with an explicit
environment and a pytest-owned sandbox. It registers a local Git fixture with
source `sase project add`, initializes and reads its bead store through the
source CLI, and keeps the Bob vault, SASE state, Git identity, XDG roots, and
dispatch ledger inside that sandbox. The visibility cache is seeded with a
synthetic private result. The child PATH exposes the venv and a sandbox-local
`git` shim, with no `gh` client, so project probing cannot reach GitHub. Before
that ambient check the driver removes any sandbox-only `gh` responder a previous
run left in a reused world (`record` then `reopen`, for example); every setup and
reopen installs its own. The only mocked service is the worker submit boundary;
each call is recorded durably and receives a unique proc acknowledgement without
starting a worker.

Authority cases reuse that isolated driver (`E2E_DRIVER_MODE=authority`) and
the helpers in `real_sase_authority.py`. They answer a real Launch gate,
exercise mounted `sase bob dispatch handoff --check/--apply/--revert`,
persist `approved_launch` only after machine identity and a stopped
scheduler resolve under the sandbox home, then prove grant journal
admission, one submit per request, interrupted applies, lost
acknowledgements, and fenced rollback. A host-proven reservation ends
`launched`, SASE core's terminal state for a proven launch; `released` is only
a human release of an unproven one. Parent pytest never imports SASE;
the child process is the only place those helpers load.

The claim proof (`E2E_DRIVER_MODE=claim`) claims a plain task through the real
`sase bob claim` CLI under a simulated running worker, then returns it without
`SASE_BEAD_ID` (citing the fixture's real commit as evidence), submits the
finalizer with the worker's run timestamp, and harvests Review. The claim drafts
through a machine operational workspace lease, so the world provisions the same
disposable beads sidecars as the other real suites.

The instructions proof (`E2E_DRIVER_MODE=instructions`) sets `agent_instructions` on an
area and on a project beneath it, and follows the text through `sase bob mirror`,
`sase bob preview`, the drafted bead, `sase bead read`, a compiled research swarm,
`sase bob claim`, and the expanded `#bob(...)` prompt. One item holds `#plan`, `%m:opus`,
and `$(...)`, and must reach both prompts unexpanded. Then it breaks the area's value: the
mirror and the running agent's prompt say so, and the drafted bead keeps its copy.

The sase-block proof (`E2E_DRIVER_MODE=sase_blocks`) is described in
[docs/dispatch.md](../../docs/dispatch.md#sase_block-dispatch).

`test_real_sase_works_on.py` takes a task with a `#for` block from intake through
launch against a Git-backed bead store. It checks the close events in the same
commit for direct and delegated work, the outcomes that leave a bead open,
finalizer recovery, redo, and both directions of cancellation. The stop pass
targets a disposable process. The race uses two isolated homes and ledgers
sharing one bare bead remote. The crash cases exit the driver during attachment
and restart it on the same files. Other cases run `sase bob add` twice,
follow a scheduled job with `runs.review: each` from its check to its verdict, and
simulate an older core without the creation probe. Run these cases with the
source environment above and `just e2e tests/e2e/test_real_sase_works_on.py`.

The redo proof runs the debug `bob agents redo` command against a completed
Review, retries the same change request, interrupts the real bead-link write
after bead creation, reopens the stores, and follows the repaired generation
through its Launch gate and completion. The privacy proof uses the mixed
private `body` and public `sase` fixture. It dispatches real direct, plan and
research tasks, captures `sase bead work` output with only the final spawn
intercepted, completes and harvests the direct task, and replays redo feedback.
Task text may appear on a bead in one field, `bob_task`, and redo feedback in one
other, `requested_changes`. A worker read may show each once, as that field and its
quoted section. A sase that splits the task repeats it in the section's `parts`, where each
marker may stand only under its own heading. The bead description must stay free of both.
Its strict scan covers public repositories (working trees and reachable
commits), shared SQLite tables and WAL bytes, gate and notification records,
raw CLI streams, captured logging, proc/hook logs, submissions, and driver
output. It scans each successful `bob agents requests` response by residence
and intent identity, including warnings and targeted request envelopes. Only
matched Bob input fields may carry private markers in schema 2 title parts,
rows, attachment paths and relation targets. Unrelated fields, public rows,
argv and stderr stay strict. The private-source case checks the persisted
refusal observation and confirms
neither a matching request nor a new approved-launch grant or reservation
appears across either tick. Captured-call leak controls plant markers in
warnings, unrelated metadata, a public request row, and stderr. Run the privacy
proof alone with the same source checkouts and debug binary:

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
BOB_E2E_RESEARCH_CAPTURE=<chezmoi-checkout>/home/bin/executable_bob_research_capture \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> \
just e2e tests/e2e/test_real_sase_privacy.py
```

The mirror proof (`tests/e2e/test_real_sase_mirror.py`) reads the public Git
objects back after dispatch and a marked-agent claim. It checks video, audio,
PDF, HEIC, SVG and inline labels, refuses a synthetic secret and an oversized
file, and verifies that changing video bytes changes the preview digest while
the ledger retains the original. A task with loose notes and three drawers has to show the
same sections in `sase bob mirror`, in `sase bead read` as text and as JSON `parts`, and on
its bead page. The claim subprocess uses the sandbox's SSH
transport and visibility map. The privacy checks allow a residence path only
in the expected task header on worker output, which the first of the `parts` repeats.
`test_worker_leaves.py` tests those checks without a real bob. The fake-SASE suite also checks
that a private ancestor suppresses the header and that a credential-bearing
URL becomes `[link withheld]`.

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

The capture proof (`E2E_DRIVER_MODE=capture`) loads the installed
`research-highlights` hook from the sandbox user's config, as chezmoi does.
The real capture script runs against synthetic commits. Debug Bob handles
`ref show` and `ref create --help` in an isolated vault. A wrapper records the
create request without rendering a PDF. A local `sase agent url` responder
controls HTTPS success and lookup failure. Run just the capture cases with
the following command.

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
BOB_E2E_RESEARCH_CAPTURE=<chezmoi-checkout>/home/bin/executable_bob_research_capture \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> \
just e2e tests/e2e/test_real_sase_capture.py
```

The plan-mode proofs (`E2E_DRIVER_MODE=plans`) drive `#agent` with a bare
`sase` block containing `#plan` in the enforced mixed sandbox through real
`PlanApproval` and `EpicApproval` gate
turns, `<base>--code` tale delivery, `work_from_plan_file` child epic creation
with two phases, sparse `Epic · X/2` progress and waiting land states, opt-in
delegated parent closure (`delegated work landed`) verified by reopening the
store, the non-opted-in `bug` control, missing-return withholding, canceled
epics, failed land finalization, and approved-plan task link publication (tale
`bead:` and epic `parent_bead:`, read back in a synced second checkout and
surfaced on linked tasks' `Linked Tasks` rows, while excluding unapproved
proposals), plus research-reasons proofs (`real_sase_research_reasons.py`:
direct link vs approved tale deduplication, epic and phase research without
`(legend plan)`, second-checkout reads without the report, interrupted redo
recovery with an existing research link, private-report refusal in `propose`
and `link add` against public destinations with leak checks on both stores,
and shipped `#research/plan` YAML validation without `research-inert-field`).
Run just the plan cases with the following
command.

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> \
just e2e tests/e2e/test_real_sase_plans.py
```

The routes proofs (`E2E_DRIVER_MODE=routes`) run mounted `sase bob preview`
and `sase bob area-check` through the source venv CLI against debug Bob and
real SASE inventory in the enforced mixed sandbox with research sidecars and a
routes-local `agents` sidecar, so every output store resolves through its own
slug. The `preview_parity` scenario compares `preview --note PATH --line N`
against `preview --task LOCATOR` on the corresponding real locator for every
mode and both projects, proves the vault bytes are unchanged, and checks the
exact route, project, visibility, tag, size, and eligibility fields against
subsequent dispatch. The `preview_refusals` scenario checks disabled modes,
an unknown required store, and a blocked (`[?]`) task against matching
in-process refusals with no unintended delegation. The `area_check_clean`
scenario requires exit 0 with five private stores and `sentinels_clean` for
`Body Lab`, while `area_check_matrix` varies each store through public and
unknown against a primed private cache (plus attachments absent, private, and
public), asserting fresh `gh` queries, the failing store, and no sentinel
bytes in the output. Run just the routes cases with the following command.

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> \
just e2e tests/e2e/test_real_sase_routes.py
```

## Live gateway and Obsidian plugin

The optional `gateway` driver runs six tests against a loopback `sase_gateway`,
the source SASE CLI, debug Bob, and the built Bob Ledger Tools plugin under
Node. It uses the same source environment as the rest of the suite. Open
`gh:bobs-org/bob-plugins` through `/sase_repo` and use Node with built-in
`fetch`. Prepare the two additional checkouts locally.

```bash
# In sase-core
cargo build --locked -p sase_gateway --bin sase_gateway

# In bob-plugins
npm ci
npm run build:check
```

Run the gateway tests from the sase-bob checkout. Use the debug binaries
under `$CARGO_TARGET_DIR` if Cargo has a custom target directory.

```bash
BOB_E2E_BIN=<bob-cli-checkout>/target/debug/bob \
SASE_PYTHON_PATH=<sase-source-checkout> \
SASE_RUST_CORE_PATH=<sase-core-checkout> \
SASE_GATEWAY_BIN=<sase-core-checkout>/target/debug/sase_gateway \
BOB_PLUGINS_SOURCE=<bob-plugins-checkout> \
just e2e tests/e2e/test_real_sase_gateway.py
```

The full `just e2e` run includes these tests when `SASE_GATEWAY_BIN` is set
and skips just this module when it is absent. Explicitly selecting the file
requires both paths. The driver passes `E2E_GATEWAY_SCENARIO` to an isolated
child for each case. It pairs a disposable device, answers plan, dispatch
and question gates, and checks stale, handled, offline, unauthorized and
replayed requests. The suite also checks for credential leaks, mobile
fallback, filtered status-bar queues and the disabled defaults.

The gateway binds only to loopback. Each case owns a private temporary SASE
home, vault and device storage. The bridge runs the source CLI and intercepts
the final agent spawn so no provider runs. The plugin reads real Markdown
through the Node driver. No live vault, plugin deployment or service is needed.
