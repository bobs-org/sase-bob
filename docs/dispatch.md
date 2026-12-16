# `#agent` dispatch: config, the tick, intake, the ledger, and the `bob` task type

The `#agent` dispatch loop turns one tag on an open Bob task into one request, one
`bob` bead, one claimed agent note, and one "Launch <bead>?" gate. This page covers
the parts that hold its state and policy: the config keys, the routine and tick that
run it, intake, the athena-local ledger, the `bob` task type, and the routing and
exposure rules it shares with
[`sase bob scan --dry-run`](commands.md#sase-bob-scan---dry-run--f-json).

**Everything here is inert by default.** The routine's job is disabled, intake is off,
no project is open for dispatch, and bob's `agents.writer` pin is unset (which refuses
every dispatch write). Turning it on is a deliberate rollout step.

## Config

All keys live under `bob_sase:` in your `sase.yml`, next to `bob_bin`, `public_ok`,
and `routes`. The defaults ship in
[`src/bob_sase/default_config.yml`](../src/bob_sase/default_config.yml):

```yaml
bob_sase:
  dispatch_ok: [] # destinations open for dispatch; empty = none
  private_sources: [] # note stems whose subtree may never route to a 🌐 project
  dispatch:
    enabled: false # intake kill switch; harvest ignores it
    daily_cap: 12 # new generations per New York day
    tick_launch_cap: 5 # launches executed per tick (burst breaker)
    unreviewed_hold: 8 # hold intake at this many review/review_thin notes
    batch_gate_over: 5 # more new claims than this in one tick → one batch gate
    settle_seconds: 60
    held_revoke_hours: 24
    max_failed_launches: 2
```

| Key                            | Type                | Meaning                                                                    |
| ------------------------------ | ------------------- | -------------------------------------------------------------------------- |
| `dispatch_ok`                  | list of projects    | SASE projects open for dispatch (key, display name, or alias)              |
| `private_sources`              | list of note stems  | a task anywhere beneath one of these notes never routes to a 🌐 store      |
| `dispatch.enabled`             | `true` / `false`    | the intake kill switch                                                     |
| `dispatch.daily_cap`           | whole number ≥ 0    | new request generations reserved per New York day                          |
| `dispatch.tick_launch_cap`     | whole number ≥ 0    | launches executed per tick                                                 |
| `dispatch.unreviewed_hold`     | whole number ≥ 1    | intake holds while this many `review`/`review_thin` notes wait             |
| `dispatch.batch_gate_over`     | whole number ≥ 0    | more new claims than this in one tick get one batch gate                   |
| `dispatch.settle_seconds`      | whole number ≥ 0    | a tag settles after two sightings at least this far apart                  |
| `dispatch.held_revoke_hours`   | whole number ≥ 1    | a request held this long is handed to ordinary triage                      |
| `dispatch.max_failed_launches` | whole number ≥ 1    | failed launches before a request is handed to ordinary triage              |

A bad value never crashes anything: that one key keeps its default and
`sase bob doctor` names the problem. An unknown key under `dispatch:` is reported with
a did-you-mean, so a typo such as `enabeld: true` never turns intake on. Lists in your
`sase.yml` replace the defaults; they do not append. `sase bob status` shows the intake
switch and the two lists on its `dispatch` row.

## Routing and exposure

Dispatch routes a task exactly as `scan` does (see
[Route](commands.md#route)), with one more rule: **a name that matches more than one
enabled project refuses** (`ambiguous_route`) and names the candidates by display name.
A route resolves to a **destination**: the project key plus its display name. The
ledger stores it at reserve, and every later write and launch re-checks it
(`recheck_destination`). A task that now routes elsewhere refuses with
`destination_changed`; one whose destination fails exposure refuses with that reason.

**Exposure** (`qualify_exposure`) fails closed. In order:

1. `not_dispatchable`: the destination is not in `dispatch_ok`.
2. `store_unknown`: the bead store's visibility is unknown, including an expired
   cached answer whose refresh failed. This **holds**, even for a project in
   `public_ok`: an unknown store is never treated as public.
3. `private_source`: the store is (or might be) 🌐, and a note in the task's parent
   chain is in `private_sources`. The note's whole subtree is covered, whichever note
   supplied the route, and `public_ok` cannot lift it.
4. `public_store`: the store is 🌐 and the destination is not in `public_ok`.

## The tick

The `bob_dispatch` axe routine runs one **tick** every 60 seconds, through the
`bob-sase-dispatch-tick` console script (built on the `sase.jobs` SDK). sase-bob's
plugin defaults declare it with the job **disabled**:

```yaml
axe:
  routines:
    bob_dispatch:
      interval: 60
      job_timeout: "3m"
      jobs:
        dispatch_tick:
          script: bob-sase-dispatch-tick
          enabled: false # rollout enables it on athena only
```

Each tick:

1. Takes the ledger's writer lock. A tick that finds it held exits at once with outcome
   `busy`, so two ticks never overlap.
2. Runs **intake** only while `dispatch.enabled` is true and no trip is set. This is the
   kill switch: with intake off, no stage before claim runs, and intake makes no bob
   call at all.
3. Runs the stages that do not depend on intake on every tick (launch gates, then
   harvest, as later releases register them).

A stage that fails is reported by its name and error class, never its message, and the
next stage still runs. The tick prints one summary line and writes the job result,
both **counts only**:

```text
dispatch_tick: outcome=ok intake=on tagged=3 baselined=0 settled=1 anchored=1 rows_written=0 rows_cleared=0 reserved=1 joined=0 held=0 raced=0 deferred=0 forgotten=0 errors=0
```

| Outcome   | Job status    | When                                                                |
| --------- | ------------- | ------------------------------------------------------------------- |
| `ok`      | `ok`          | the tick changed something                                          |
| `no_op`   | `no_op`       | nothing to do (`quiet`), intake off (`intake_off`), or `tripped`    |
| `busy`    | `no_op`       | another tick holds the ledger lock                                  |
| `refused` | `no_op`       | bob answered `not_writer`; intake stops and nothing is posted       |
| `failed`  | `check_error` | a stage (or the ledger) failed                                      |

A dry run (`dry_run` in the job context) touches nothing: no ledger, no vault, no bob.

## Intake

Intake turns a settled tag into a reserved request, or into one inline refusal row. It
calls only bob verbs, and every vault write is a dispatch write pinned to bob's
`agents.writer` host.

1. **Observe.** One `bob agents requests` call. Every family-tagged line (`#agent`,
   `#agent_plan`, `#agent_research`) is recorded by its locator, occurrence, and
   `intent_digest`. A bob whose records lack those fields is too old, and intake
   refuses to run.
2. **Settle.** A line settles after two sightings at least `settle_seconds` apart with
   one `intent_digest`. Any edit restarts the clock. A `%o:agent` capture settles the
   same way.
   - **First enable.** The first intake run ever records a **baseline** of every tag
     present and fires none of them. A baselined tag fires only after it disappears
     for one tick and then returns.
3. **Qualify.** In order: epic 1's task refusals (derived Blocked, a later-epic mode,
   Gmail, recurring, a project line), the route and exposure checks below, then the
   caps: `daily_cap` new generations per New York day, and a hold while
   `unreviewed_hold` `review` or `review_thin` notes wait (from `bob agents list`).
4. **Anchor.** `bob agents anchor --expect <intent_digest> --revision <note_revision>
   --occurrence <n>` gives the line a block ID, so every later write names it as
   `path#^id`. Identical twins are told apart by occurrence. A changed line exits 3
   (`digest_mismatch`): the line drops back to observed and settles again. A refused
   line is anchored too, because its refusal row must be clearable after the tag is
   removed, and an id-less locator stops resolving once the line changes.
5. **Refuse or reserve.**
   - A refused line gets one row, `⚠️ AGENT: <reason> · <fix>`, through
     `bob agents refuse`. The row is rewritten only when the reason changes, and
     cleared (`--clear`) once the cause is gone or the tag is removed. A row edit never
     looks like new intent, because settling reads `intent_digest`.
   - A qualified line is reserved: one ledger transaction draws the request ID,
     records the generation, destination, visibility and fingerprint, and debits the
     New York-day budget.

Refusal rows read, for example:

| Cause                | Row                                                                             |
| -------------------- | ------------------------------------------------------------------------------- |
| not in `dispatch_ok` | `⚠️ AGENT: not open for dispatch · add bob-cli to dispatch_ok, or remove the tag` |
| the daily cap        | `⚠️ AGENT: daily cap of 12 reached · runs after midnight`                       |
| the review hold      | `⚠️ AGENT: 8 returns await review · review one to resume`                       |
| derived Blocked      | `⚠️ AGENT: the task is blocked (dep) · unblock it, or remove the tag`            |
| a later-epic mode    | `⚠️ AGENT: plan and research requests come in a later epic · use the plain agent tag, or remove the tag` |
| a re-tag without its link | `⚠️ AGENT: this request already ran · keep its 🤖 link and tag again, or remove the tag` |

A Done or Cancelled task keeps its row: bob never edits a closed task.

**Identity at intake.** These follow the ledger's rules
([identity and generations](#identity-and-generations)):

- A line whose block already has a **live** generation joins it, with no routing, no
  refusal row, and no new debit. If its intent changed, the request is held as
  `changed`.
- A line whose block's generation is **terminal** starts the next generation only when
  it still links that generation's agent (Bryan's explicit re-tag). Otherwise it gets
  the re-tag refusal row.
- An id-less line whose residence and intent match a live request whose anchored line
  has vanished (`bob agents requests --task` answers `task_not_found`) is an older
  copy a sync restored. It holds that request as `changed` and never reserves a new
  generation. A twin whose anchored sibling still exists is its own request.
- Intake holds only from `reserved`, `drafted`, `claimed`, or `gated`, and records the
  hold in the ledger.

**Writer pin.** A `not_writer` refusal from bob stops intake for the tick: the tick's
outcome is `refused`, and nothing is posted. Harvest owns notifications. Any other bob
refusal (`stale_note`, `lock_busy`, a closed task) defers that line to the next tick.

## The ledger

One sqlite database per host, `$SASE_HOME/bob_sase/dispatch.sqlite` (else
`~/.sase/bob_sase/`), in WAL mode with full fsync. It stores locators, block IDs,
digests, and destination identities, but never vault text.

**One writer.** A writer holds an exclusive `flock` on `dispatch.lock` in the same
directory. A second writer never waits: it gets `LedgerBusyError` (`code: busy`) at
once, so a second tick process exits cleanly.

**Schema.** The version lives in `PRAGMA user_version`. Opening the ledger applies
every newer migration in one transaction. A ledger newer than the installed sase-bob
refuses to open rather than be written by code that does not know its shape.

| Table           | One row per                                   | Holds                                                                                 |
| --------------- | --------------------------------------------- | ------------------------------------------------------------------------------------- |
| `observations`  | tagged task line intake is working on         | locator, occurrence, `intent_digest`, sightings, first and last seen, intake state     |
| `baseline`      | tag present when dispatch was first enabled   | locator, occurrence, `intent_digest`                                                  |
| `requests`      | request generation                            | request ID, generation, anchor, block ID, `digest12`, destination and visibility at reserve, fingerprint, state, bead ID, gate request ID, launch attempts, failures, `held_since`, reason, timestamps |
| `budget`        | New York day                                  | reservations debited that day                                                         |
| `notifications` | failure notification posted                   | its dedupe key                                                                        |
| `trips`         | automatic intake trip                         | reason, tripped and cleared times                                                     |

### States

Every state change is a compare-and-set inside one transaction. The caller names the
state it expects: a row that has moved on raises `StaleStateError`, and a move the
table below does not allow raises `IllegalTransitionError`. A crash between two stages
leaves the earlier state, and the next tick resumes from it.

```mermaid
stateDiagram-v2
  direction LR
  observed --> settled
  settled --> refused
  settled --> anchored
  refused --> anchored
  anchored --> reserved
  reserved --> drafted
  drafted --> claimed
  claimed --> gated
  gated --> launching
  launching --> launched
  launching --> gated: failed launch
  gated --> revoked
  launched --> review
  launched --> review_thin
  launched --> declined
  launched --> failed
```

_The main path of one request, from a tag's first sighting to its return. Every request
state before `launched` can also move to `held` or `dropped`; the table lists every
legal move._

| From        | Legal moves                                                                   |
| ----------- | ----------------------------------------------------------------------------- |
| `observed`  | `settled`                                                                     |
| `settled`   | `observed`, `refused`, `anchored`                                             |
| `refused`   | `observed`, `refused` (new reason), `anchored`                                |
| `anchored`  | `observed`, `refused`, `reserved` (only through reserve)                      |
| `reserved`  | `drafted`, `held`, `dropped`                                                  |
| `drafted`   | `claimed`, `held`, `dropped`                                                  |
| `claimed`   | `gated`, `held`, `dropped`                                                    |
| `gated`     | `launching`, `held`, `revoked`, `dropped`                                     |
| `launching` | `launched`, `gated`, `held`, `revoked`, `failed`, `dropped`                   |
| `launched`  | `review`, `review_thin`, `declined`, `failed`, `dropped`                      |
| `held`      | the state it was held from, `held` (new reason), `revoked`, `dropped`         |
| `revoked`   | `launched`, `review`, `review_thin`, `declined`, `failed`, `dropped`          |
| terminal    | nothing: `review`, `review_thin`, `declined`, `failed`, `dropped`             |

The rules the moves enforce:

- `refused`, `held`, and `revoked` need a reason.
- `drafted` needs the bead ID, and a request's bead never changes. One bead belongs to
  one request.
- `gated` needs the gate request ID.
- Entering `held` records `held_since` and the state it was held from. Only that state
  resumes it.
- Entering `launching` counts a launch attempt. Leaving it for `gated`, `revoked`, or
  `failed` counts a failed launch.
- A new sighting with a different `intent_digest` restarts the settle clock (back to
  `observed`), unless the line is already reserved. A reserved line keeps its request
  and records the new digest, so the request can be held as changed.

### Identity and generations

`reserve` hands an anchored observation to a request in one transaction:

- **No generation yet** for the anchored block: it draws a random request ID (UUID4),
  records generation 1, and debits today's budget.
- **A current generation exists:** the line belongs to it. There is no new ID and no
  debit, even when that generation is terminal.
- **An explicit re-tag:** the caller names the terminal generation the re-tag
  supersedes, and gets generation N+1. Naming a live generation, or one that is not
  current, raises.
- **A replay** returns the request it already made.

`digest12` is the first 12 hex of SHA-256 over the request ID. It is a lookup key only:
the bead's `external_ref` is `bob:req:<digest12>`. A fresh ID whose `digest12` is
already taken raises `DigestCollisionError`, and the request is held. `digest_ok`
re-verifies the mapping on every reuse.

### Budgets

`daily_cap` counts new generations per New York calendar day (`America/New_York`), so
the budget rolls over at local midnight through both DST changes. Each request records
the day it was debited, and a replayed reserve never debits again, so a restart across
midnight neither double-debits nor revives a reservation. A reserve past the cap raises
`BudgetExhaustedError` and changes nothing.

## The `bob` task type

sase-bob registers the `bob` task type through the `sase_task_types` entry point
(`bob = "bob_sase.task_types:BOB_TASK_TYPES"`). The bridge drafts one `bob` bead per
request generation.

| Spec key         | Value                                                         |
| ---------------- | ------------------------------------------------------------- |
| `task_type`      | `bob`                                                         |
| `agent_creatable`| `false`: `sase bead create` refuses it                        |
| `default_size`   | `medium` (sase never applies it, so the bridge passes `size`) |
| `triage`         | `min_plus_ones: 0`                                            |

Its fields hold only values the bridge sets:

| Field            | Type                | Value                                              |
| ---------------- | ------------------- | -------------------------------------------------- |
| `request_digest` | string, `^[0-9a-f]{12}$` | the request's `digest12`                      |
| `mode`           | enum                | `direct` (for `#agent`)                            |
| `generation`     | integer             | the request generation                             |

The note path, the block ID, and every other piece of vault text stay out of the
fields. The worker reads its task from the bead's stored description instead.
