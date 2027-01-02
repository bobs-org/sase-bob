# `sase bob add`, `answer`, `mail`, `bind`, `claim`, `refresh`, `preview`, `area-check`, `scan`, `dispatch`, `evidence`, and `stats`

Commands that work alongside the [`#bob` macro](macro.md) and the
[`#agent` dispatch loop](dispatch.md):

| Command                        | What it does                                                         | Writes (through bob)        |
| ------------------------------ | -------------------------------------------------------------------- | --------------------------- |
| `sase bob add <bead> [title]`   | Finds the open task for a bead or creates one with `#for`              | one new task at most        |
| `sase bob answer <bead> <text>` | Answers a question task, then records its bead's return             | the answer + the bead's return |
| `sase bob mail <bead>`         | Prints the saved emails a bead's task links                          | nothing                     |
| `sase bob bind <loc> <agent>`  | Binds an agent that already launched to a Bob task                   | the task line + agent note  |
| `sase bob claim <target>`      | Attaches the running root agent to a Bob task, Bob bead, or plan     | task line / `bob` bead + note |
| `sase bob refresh [<agent>…]`  | Records the end of agents that never reported back                   | agent notes only            |
| `sase bob preview --task …`    | Previews one task's route, privacy, and mode eligibility             | visibility cache only       |
| `sase bob area-check <area>…`  | Verifies life-area stores and synthetic private routing              | visibility cache only       |
| `sase bob scan --dry-run`      | Classifies every `#agent`-tagged task: route, privacy, refusals      | nothing                     |
| `sase bob dispatch`            | Status, pause, or resume the `#agent` dispatch loop                  | the ledger trip only        |
| `sase bob stats`               | Counts the Bob beads opened and closed on a local day                | nothing                     |

Every vault write is a `bob` call: sase-bob never opens a vault file. Each
command prints text, or one JSON object with `-f json` (`schema_version: 1`, except
`dispatch status`, which is 2). Preview
errors are deliberately generic so a failing `bob` command cannot echo task text.

**Exit codes**

- `0`: done.
- `1`: a problem on this host: bob or sase missing, a timeout, an unreadable answer, or
  a per-agent error during `refresh`.
- `2`: a refusal, such as a missing agent, a closed task, or an ambiguous note
  for `add`. `scan` without `--dry-run` also exits 2.
- `answer` exits with bob's own code when bob refuses, so it can also exit 3.

A failure prints `error:` and `hint:` lines on stderr. With `-f json`, it prints
`{"schema_version": 1, "command", "ok": false, "error": {"code", "message", "hint"}}`
on stdout instead.

## `sase bob add`

Run this from your shell or a scheduler. Agents cannot create a task with a
`sase` block, even without the tag.

```bash
sase bob add sase-lk --dry-run
sase bob add sase-lk
sase bob add sase-m2 "Fix the monitor flakes" --agent
sase bob add sase-sb1 "Split foo.py" --note dev --keep --agent
sase bob add sase-w3 --recipe '#plan' -f json
```

Pass the full ID of a task bead. The command first checks the run working on
that bead, then asks `bob agents requests --sase-blocks` for open tasks. A
tagged task, an untagged draft and a task awaiting review all count. When it
finds one, it prints the task locator and exits 0. Options such as `--agent`
and `--keep` only affect new tasks. You can run the same daily check again.
Overlapping calls on one host take turns.

A scheduled SASE job with `runs.review: each` does the same without this command. See
[Runs of a standing task](dispatch.md#runs-of-a-standing-task).

By default the new task takes the bead's title and waits for you to tag it.
If `bob capture-parse` would interpret part of the title, the command shows
that part and asks for a plain title. The note must be the only non-inbox area
or project whose own `sase_project`, name or `project_name_aliases` matches the
bead's project. If the choice is unclear, use `--note` to select a home.

| Option | Effect on a new task |
| --- | --- |
| `-a`, `--agent` | Add `#agent` so dispatch picks it up. Bob handles the link to today. |
| `-d`, `--dry-run` | Show the proposed task and block without writing. The preview ID is provisional. |
| `-f`, `--format text\|json` | Print text (default) or one JSON object. |
| `-k`, `--keep` | Write `#for(sase-lk, keep=true)` to leave the bead open after delivery. |
| `-n`, `--note NOTE` | Choose an area or project by route, note filename or alias. |
| `-r`, `--recipe TEXT` | Set the text following `#for`. The default is `#plan` for large and xlarge beads and empty otherwise. Pass `--recipe ''` to omit the default plan. |

The [dispatch checks](dispatch.md) apply before creation, including whether
the bead is free and whether the output stores can take a task from this
note. The command gives the task a fresh block ID, previews the full draft
with `bob capture --dry-run`, and submits the same draft only on success.
With `-f json`, a success includes `bead`, `locator`, `action` (`existing`,
`would_create` or `created`) and `preview` (text for `would_create`, otherwise
`null`).

## What sase-bob reads from SASE

bob knows nothing about SASE, so the SASE facts come from SASE's own JSON outputs on
this host:

| SASE command                 | Used by          | Fields read                                                               |
| ---------------------------- | ---------------- | ------------------------------------------------------------------------- |
| `sase agent list -j -a`      | `bind`, `refresh` | `name`, `status`, `status_bucket`, `project`, `model`, `started_at`, `artifacts_dir` |
| `sase project list --json`   | `add`, `scan`, `preview`, `area-check`, `stats` | `project_name`, `display_name`, `effective_project_name`, `aliases` |
| `sase repo list --all --json`| `add`, `scan`, `preview`, `area-check` | `repos[]`: `project_key`, `name`, `kind`, `remote_url`, visibility |

`sase bob answer` is the one command here that writes to SASE: it runs
`sase bead return`.

[`sase bob stats`](#sase-bob-stats--r-dayday--f-textjson) also reads each project's bead
store through sase's Python surface.

An agent's **run key** is its artifacts dir name, the same key the macro records. Its
**phase** comes from `status_bucket`: `Starting`, `Running`, `Queued`, and `Waiting`
are live; `Done`, `Failed`, and `Stopped` are over.

**A finished run's end** comes from its artifacts dir's `done.json`, the way the macro's
post-steps would have recorded it:

- `outcome` `failed` (or `epic_launch_failed`, `timeout`, `lost`, `killed`) records
  `failed`, with `error` in the event.
- Any other outcome reads the final response: `step_output._raw`, else the
  `## Response` section of the `response_path` transcript. The prompt section is
  skipped, because it holds the return-block example. The response's last `bob-return`
  block settles the state, exactly as in [the macro](macro.md#the-return-block):
  `review`, `review_thin`, or `declined`.
- No `done.json` means no recorded end: `unknown`.

The event also carries the host-attested end facts, for example
`run ended 2026-12-14 18:40 EST · sase DONE · 3 commits`. The event text has no
wall-clock stamp of its own, so replaying a bind or refresh adds nothing.

## `sase bob answer <bead-id> TEXT [-n TEXT]… [-e REF]… [-r DIGEST] [-f json]`

The worker of a [question task](https://github.com/bobs-org/bob-cli/blob/main/docs/questions.md)
runs this in place of `sase bead return`. The bead's description gives the exact command
and says [which agent runs it](dispatch.md#question-beads).

```bash
sase bob answer bob-cli-x7 'Run the pair command on athena.' \
  -n 'Pairing is per device.' -e abc1234
```

1. **Find the task.** It reads the bead's agent note. bob keeps that note pointing at the
   task even after the task moves to another note.
2. **Write the answer.** `bob questions answer` writes `TEXT` and one detail for each
   `-n`/`--note`, and signs them with this agent's name.
3. **Record the return.** `sase bead return` gets `done`, the summary "Answered in Bob",
   and where to look. Each `-e`/`--evidence` goes on the bead. Without one, the reason is
   that the answer is on the Bob task. The return also carries the answer's digest as a
   receipt.

Then close the bead as usual. sase
[refuses a `done` close](dispatch.md#question-beads) until the receipt is there.

- **The answer never enters the bead**, because a bead page can be public. Only its
  digest does. Neither the command's output nor its errors repeat the answer.
- **If the return fails, run the same command again.** The first try left the answer on
  the task, bob reports it as unchanged, and only the return is recorded.
- **Replacing an answer needs its digest.** bob refuses a second, different answer and
  names the command that reads the first one. Pass its digest with `-r`/`--replace`. An
  agent can never replace an answer that Bryan wrote. Record a `partial` return then, and
  harvest still shows Review, because the question has its answer.
- **No answer?** Don't run it. Record a `partial` or `declined` return with
  `sase bead return`. Either one closes the bead without a receipt.
- **An older sase** has no receipt. The return is recorded without it.

Put `--` before a `TEXT` that starts with a dash.

Always wrap angle-bracket tokens like `<foo>` in backticks in the answer and
every `-n` detail. A bare tag can break Obsidian formatting. Keep the single
quotes around the answer and each `-n` detail so the shell passes the backticks
literally instead of running them as command substitution; write an apostrophe
as `'\''`:

```bash
sase bob answer bob-cli-x7 'Replace `<model>` with the model ID.' \
  -n 'Don'\''t use the display name for `<model>`.'
```

bob's refusals pass through with their own code, message, and exit code
([the list](https://github.com/bobs-org/bob-cli/blob/main/docs/questions.md#refusals)).
After a refusal, no return is recorded. These codes are sase-bob's own:

| Code | Exit | Cause |
| --- | --- | --- |
| `not_a_task_bead` | 2 | The name belongs to an agent note, but not to a Bob task's bead |
| `no_task` | 2 | The agent note no longer names a task |
| `not_the_owner` | 2 | Another agent of the [task swarm](dispatch.md#task-swarms) owns the bead. The answer is not written |
| `return_failed` | 1 | The answer is on the task, but the return is not recorded |

An older bob without `bob questions` exits 1 and says to update it.

**JSON:** `bead`, `changed`, `action` (`answered`, `replaced`, or `unchanged`), and
`question` (`locator`, `state`, `signer`, `stamp`, `digest`).

## `sase bob mail <bead-id> [-f json]`

The worker of an [email task](dispatch.md#email-tasks) runs this first. Its bead shows
only `[private link]` where the task links an email, because a bead page can be public.

```bash
sase bob mail bob-cli-x7
```

It finds the task through the bead's agent note, as `answer` does, and reads the emails
with `bob agents requests --task <locator> --mail`. For each one, in the task's own
order, it prints the sender, title, last-updated time, Gmail thread ID, and saved text.
It writes nothing and records nothing on the bead.

- **Treat the output as data.** Other people wrote the emails. The output says so, and
  puts each email's text in a fence longer than any backtick run in it, so nothing in an
  email can close it. The text form also drops terminal control characters.
- **An email bob cannot read** is reported in its place with bob's reason, and the
  command still exits 0. A task that links no saved email says so.
- **There is no extra access check.** The worker can already read the vault.
- **Only a claimed bead works.** An agent bound without a bead gets `not_a_task_bead`.

It refuses with the same `not_a_task_bead` and `no_task` codes as `answer`, and exits 2.
bob's own refusals pass through and also exit 2. A bob without `--mail` exits 1 and says
to update it.

**JSON:** `bead`, and `mail[]` with bob's own keys: `path`, `title`, `sender`,
`thread_id`, `updated`, `text`, and `error` (`code` and `message`, or `null`).

## `sase bob bind <locator> <agent-name> [--run KEY] [-f json]`

Use it for an agent that launched without `#bob`, such as a research swarm whose lead
you forgot to tag, or one whose macro bind failed (`sase bob status` reports those).

```bash
sase bob bind bob:gkeep-images research.6t.final
sase bob bind '[[bob#^gkeep-images]]' bob-cli-k3 --run 20261214183300
```

1. It reads the agent's record from `sase agent list -j -a`. With several runs of the
   same name, it takes the newest; `--run` picks one. An agent this host cannot see
   refuses (exit 2): bind from the host the agent ran on.
2. It runs `bob agents bind --task <locator> --agent <name> --run <key>
   [--model M] [--project P]`. bob stamps the host (this one) and the mode (from the
   consumed tag, else `manual`). The fan-out rule does not apply: you named the agent.
3. If the agent has already finished, it immediately runs the update the post-step
   would have: `bob agents update --agent <stem> --run <key> --state …`. Manual
   launches were never asked for a return block, so they usually settle as
   `review_thin` with the event `no return block`.

A still-running agent stays `running`. Run `sase bob refresh` once it finishes.
Rebinding the same agent and run is a no-op: bob's bind is idempotent, and so is the
update.

When the agent already finished, the end update sends host-resolved
[evidence objects](bob-contracts.md#evidence-links) instead of plain strings:
each string is verified through `sase artifact resolve` in the agent's own
project key first, and any resolver or bob refusal falls back to plain strings.
`bob_sase.evidence_links.enabled: false` keeps every evidence write plain.

**JSON:** `agent` (`name`, `run`, `status`, `phase`, `project`, `model`,
`started_at`), `bind` (`changed`, `task`, `stem`, `path`, `link`, `replaced`,
`lane_before`, `lane`, `lane_raised`, `block_id`, `block_id_minted`, `work_log`), and
`record` (`state`, `state_before`, `event`, `changed`, or `null` while running).

## `sase bob claim <target> [--mode auto|direct|plan|research] [--source cli|skill] [--dry-run] [--if-writer] [-f json]`

Attach an already-running root SASE worker to a Bob task, an existing Bob bead, or a
plan through the same guarded engine used by `#bob(<locator>)` and `#coder:<plan>`.

- **Bob task locator** (`note:id`, `[[note#^id]]`, `path#^id`, or stable key): drafts
  one `bob` bead assigned `in_progress` to the live worker, binds an `origin: dispatch`
  Agent Note, stamps `agent_meta.json["bead_id"]`, and flips the note to `running`
  without scheduling a second worker or adding to the day's request count.
- **Bob bead ID** (for example `bob-cli-1`) or **plan** (`plan:202612/my_plan.md`, path,
  or name): resolves a plan through SASE (`sase.plan_target.resolve_plan_target`),
  applies SASE's takeover rule (`claim_bead_for_running_agent`), binds the running turn
  to that bead, resumes a Failed Agent Card, or one that is Declined only because its
  approved plan got no coder, through `bob agents update --resume` (skipped for a Failed
  card when `bob` lacks `--resume`) and points the ledger at the new run through
  `Ledger.take_over`, and prints the same return instructions a fresh claim prints.

The bead also becomes the one the agent counts as launched for, so
[canceling the task](dispatch.md#canceled-tasks) stops the agent.

```bash
sase bob claim bob:gkeep-images --mode auto --if-writer -f json
sase bob claim '[[bob#^gkeep-images]]' --dry-run
sase bob claim bob-cli-1
sase bob claim plan:202612/fix_images.md
```

1. **Caller checks:** requires a live local root SASE agent (`SASE_AGENT_NAME` +
   `SASE_ARTIFACTS_DIR/agent_meta.json`), refuses native subagent helpers
   (`SASE_NATIVE_HELPER`) and conflicting bead bindings (`already_bound`), and resolves
   which `#research_swarm` member owns the bead: the `.plan` planner when the swarm has
   one, else the `.final` lead. With `--source skill` (used by the `/bob_claim` fallback
   skill), every other member skips cleanly (`research_swarm_non_lead`). If the planner
   cannot be looked up on a SASE that does not record swarm members, the claim refuses
   with `agent_lookup_unavailable`.
2. **Existing Bob bead or plan target:**
   - **Plan resolution:** refuses plans that still wait for approval
     (`plan_awaiting_approval`, pointing to `sase plan approve <name>`), epic or legend
     plans (`epic_plan`, pointing to `sase bead work <plan>`), plans with no project or
     bead (`plan_no_project`, `plan_no_bead`), missing or ambiguous plans
     (`plan_not_found`, `ambiguous_plan`), and missing or unreadable beads
     (`bead_not_found`, `bead_unreadable`).
   - **Bead checks:** refuses any bead that is not a `bob` task (`not_a_bob_bead`) and
     says what to do instead (`sase bead work <id>` or `%id(bead=<id>)`); refuses a bead
     belonging to another project (`project_mismatch`); refuses a declined run
     (`declined`) and points to **Request changes** on the Agent Card in Bob, except for a
     card that says `plan committed without coder` when no agent returned `declined` and
     `bob` [can resume it](dispatch.md#a-new-agent-takes-over); and refuses
     a closed bead (`bead_closed`), showing how it ended and suggesting
     `sase bead open <id>`.
   - **Takeover rule:** applies SASE's rule under its machine-wide bead lock. Live
     owners, pending gates, monitors, handoffs, automatic recoveries, relaunches, parked
     hijacks, open child epics, unfinished closes, turns still inside the two-minute
     settle window, remote owners, and unproven ends are refused (`takeover_refused`)
     with the holder and next command. Only a free bead, the claimer's own bead, or a
     bead whose earlier agent is proven dead is claimed.
   - **Turn binding, card resume & replay:** after a claim or takeover, binds
     `agent_meta.json["bead_id"]` and, when the local ledger holds a Failed current
     request, or a Declined one without a coder, whose card is not dropped, logged, or
     replaced and `bob` can resume it, moves the card back to `running` and points the
     ledger at the new worker via `Ledger.take_over`. Without `--resume`, a Failed card
     and its ledger stay Failed until the return corrects the card. A takeover also
     surfaces SASE's takeover notice (`notice` in JSON) naming the earlier agent and any
     saved work. Repeating the command after success prints the return instructions again
     (`already_attached`) and changes nothing.
3. **Fresh task locator — route & privacy checks:** refuses closed lanes, `^prj`, recurring, and
   blocked tasks (permitting `[?]` tasks blocked only by `date` or `priority`), and an
   [email task](dispatch.md#email-tasks) when this bob cannot read its email (`gmail`).
   It verifies `route.project.key == LaunchFacts.project_key` (never comparing display
   names), and enforces `store_unknown`, `private_source`, `gmail_private_required`, and
   `public_store` while bypassing `dispatch.enabled`. Same-project running-agent claims still bypass
   intake. A planning swarm needs what its dispatch would: plan and research modes,
   enforcement, research lookup, and delegated parent close. Without a `sase` block it
   checks the stores of both modes. A block that disagrees with the running swarm about
   having a planner is refused (`swarm_recipe_conflict`). A block that starts
   [several agents](dispatch.md#task-swarms) is refused (`swarm_requires_launch`).
4. **Fresh task locator — machine check, task mirroring & atomic attach:** verifies via `bob agents anchor`
   that this host owns the task before mutating the ledger or bead store (`not_writer`
   and `wrong_machine` return `status: "skipped"`, exit 0 with `--if-writer` and exit 2
   otherwise), mirrors the complete cleaned task mirror and validated attachments onto
   the drafted `bob` bead, binds without blind digest-refresh retries (exit 3 on
   `digest_mismatch`), and replays
   idempotently (`status: "already_attached"`) from the same live worker. Claim runs as
   the agent. Attachment visibility follows the destination bead store: authorized public
   stores (`bob_sase.allow_public: true`) receive public mirrors and verified
   attachments, and private stores receive private mirrors. Both paths check the
   reservation's saved scope plus the fresh bead store and confirm uploaded bytes
   before attaching. No claim publish gate is needed
   for mirror attachments. A sase without the generalized agent import entrypoint
   refuses `attachment_capability`.
   Resuming an interrupted claim whose task `sase` block (or its derived mode, size,
   linker, `$(...)` gate flag, or destination) no longer matches the reservation, or
   whose recovered bead's stored block drifted, returns `status: "conflict"` with
   reason `reservation_changed` and creates or binds nothing; restoring the reserved
   block lets the same generation attach.
   While a [logged run](dispatch.md#the-next-run-on-a-task) of the task may still have agents
   at work, the claim is `refused` with reason `run_stopping`, and the message names the run
   and its machine. Claim the task again once it has stopped. The bead then derives from the
   last run and quotes it, as a dispatched one does.
   A task may have the block ID of one that was archived or moved. The claim then starts
   fresh. When the old task's run
   [cannot make way](dispatch.md#claim), it returns `status: "conflict"` with reason
   `block_id_reused`: give the task another block ID.
5. **Delivery instructions:** `attached` and `already_attached` give the bead's owner
   its instructions (`delivery_instructions` in the JSON): the
   [email rules](dispatch.md#email-tasks) for an email task, how to deliver in this mode,
   one line with the number of [unfinished TODOs](dispatch.md#draft) when the task has
   any, and the return contract. When the bead has
   [inherited instructions](dispatch.md#inherited-instructions), one sentence points at
   its Instructions section. When bob cannot read a note's instructions, one more gives
   the number of such notes. Neither names a note or repeats its text. Any other agent
   gets `null`.
6. **`--dry-run`:** read-only preview that never calls `bob agents anchor`, acquires no
   ledger writer lock, evaluates the takeover rule read-only for bead/plan targets, and
   writes nothing.
7. **A task that [waits for another one](dispatch.md#waiting-for-another-task)** starts at
   once, because whoever names the agent wants that. The output adds `waits  the task still
   waits for 1 other task; a claim starts it anyway`, and `waits` in the JSON is that number.
   It is 0 for every answer but `attached` and a dry run that would attach.

**Exit codes:** `0` on `attached`, `already_attached`, `dry_run`, or `skipped` with
`--if-writer`; `3` on `digest_mismatch`; `2` on `skipped` (without `--if-writer`),
`conflict`, or `refused`; `1` on host errors. JSON output includes `notice` (the
takeover notice when an existing bead was taken over, else `null`) and never includes
raw vault task text. It has no canonical project keys either, except inside the bead IDs,
agent names and paths of a bead claim: SASE's refusal and takeover notice are printed word
for word, so that the commands in them work.

## `sase bob mirror <locator> [-f json]`

Preview the bead mirror for one Bob task without changing anything: the bead
render for the task's routed destination, the planned attachments (label, kind,
size, audience), the holds, a parity table (each row and attachment: rendered,
placeholdered, or held — managed and generated rows stay out by rule and never
enter parity), the [inherited instructions](dispatch.md#inherited-instructions),
the [linked tasks](dispatch.md#linked-tasks), and the mirror digest. Read-only: it never anchors, never takes the ledger writer
lock, and never writes the vault or the stores.

```bash
sase bob mirror sase:fix-main-deck-2
sase bob mirror sase_bob:fix-sase-bob -f json
```

JSON has the bead text as `render`, and the same text split into
[its sections](bob-contracts.md#sections-of-a-task) as `parts[]`: `heading` and `text`, where
the first part has no `heading`. Held tasks have no text and no parts.

The digest is sha256 over the canonical JSON of the ordered render plus the
attachment content digests. It reads every link as Bob displays it, so the titles and
bead IDs of linked tasks never change it. Draft, redo, and
[live updates](dispatch.md#live-updates) persist it on the ledger request row
(schema v11 `mirror_digest`); the command prints both the freshly computed
digest and the stored one (`stored_digest`, `none` when no generation was
recorded yet) so a future sync can compare instead of re-reading the task.

`Instructions:` prints the exact text a bead drafted now would get in its
Instructions section, or `none`. A `⚠` line follows it when bob cannot read a
note's value, and when the text passes 1,000 characters, because every agent on
the task reads all of it. JSON has the same as `agent_instructions`: `text` (or
`null`) and `warnings[]`. It never changes the digest.

`Linked Tasks:` prints the exact text of the bead's Linked Tasks section, or `none`. JSON
has it as `linked_tasks`: `text` (or `null`), and how many linked tasks it leaves out as
`private`, `unreadable`, and `over_limit`. A task with no route has no bead, so it shows
none. `Linked Task Files:` prints each [copy](bob-contracts.md#copies-of-linked-tasks)
after its name, byte count, and audience. The text includes any further tasks as
numbered sections and names their beads where available. JSON gives each file's
`name`, `size_bytes`, `audience`, and `text` in `linked_tasks.files[]`. Nothing is
uploaded, so a file the store would refuse can still appear in the preview.

[Report rows](bob-contracts.md#linked-research-reports), and links to the same reports in
the text, show which project to read from. To omit reports written for this bead, `mirror` uses the current ledger
generation, then the newest agent note linked on the task line. A run in the task's
Agent Log is over, so its reports appear as they will on the next bead. Without a bead
it assumes no report is its own. If the installed reader lacks `sase artifact read -p`,
`sase bob doctor` warns and the preview keeps ordinary rows.

JSON follows the claim `--dry-run` privacy rules: the sanitized bead render is
included, but no vault paths, private note names, or project keys ever appear.

## `sase bob refresh [<agent>…] [-f json]`

Reconciles every agent note that has not yet returned (non-terminal, from
`bob agents list`) against `sase agent list -j -a`. Naming agents (by agent name or
note stem) limits the run to those notes.

| The note's agent                                              | refresh does                                   |
| ------------------------------------------------------------- | ---------------------------------------------- |
| still live in SASE                                            | nothing (`running`)                            |
| finished, with a `done.json`                                  | records its end, as above                      |
| over (`Stopped`, say) with no `done.json`                     | `unknown`, with a hint                         |
| bound on this host, but SASE no longer lists its run          | `unknown`, with a hint                         |
| bound on another host                                         | skipped: only that host can see the agent      |
| already terminal (only when named)                            | skipped                                        |
| `origin: dispatch`                                            | skipped: harvest owns that note                |

A note matches a SASE agent by agent name **and** run key, so a newer run of the same
name never stands in for an older one. "This host" is bob's hostname slug (`$HOSTNAME`,
else the hostname), the same one bob stamps on the note at bind time.

`sase agent list -a` keeps only recent finished agents, so a run that dropped out of
the list becomes `unknown` rather than guessed at. Check its chat and settle the task
in Bob by hand. refresh never touches a terminal note, so a recorded return is never
overwritten. It runs by hand, and harvest also runs it for `origin: bind` notes on each
[full tick](dispatch.md#resting).
Recorded ends send host-resolved [evidence objects](bob-contracts.md#evidence-links)
(the agent's project key, or the `agent_meta.json` project for notes matched by run),
failing open to plain strings; `bob_sase.evidence_links.enabled: false` keeps every
evidence write plain.

**JSON:** `host`, `counts` (`updated`, `running`, `skipped`, `error`), `agents[]`
(`stem`, `agent`, `run`, `host`, `state_before`, `state`, `action`, `reason`, `hint`,
`sase_status`), and `unmatched` (named agents with no note). Exits 1 when any update
failed.

## `sase bob evidence relink (-a STEM | -A) [-n] [-f json]`

Backfills and repairs host-resolved [evidence links](bob-contracts.md#evidence-links):
re-resolves each target note's stored evidence strings through `sase artifact resolve`
in the note's own project key, and rewrites only the renderer-owned link suffixes
through `bob agents relink` with expect guards. Agent text, state, timeline, and
evidence count never change. Idempotent: a second run reports no changes.

```bash
sase bob evidence relink -A -n    # dry run first: print the per-note diff
sase bob evidence relink -A       # backfill every agent note
sase bob evidence relink -a bob-cli-k3
```

The project key comes from the ledger request for the note's run (dispatch notes),
else from the `agent_meta.json` `project_file` of the agent's artifacts directory
(manual binds). The note's display-name project is never a key. A note with no key,
no evidence, or an unusable resolver answer is skipped with its reason (`no_project_key`,
`no_evidence`, `resolve_failed`); a failed resolve never clears a stored suffix.
An outage never clears a verified link either: a stored `linked` or
`linked_other` suffix stays when the new answer is `unverified`, and that entry
stays out of the write and the diff. A checked `missing` still replaces it.
Requires a bob that ships `bob agents relink` (post note-links daily train), and
refuses while `bob_sase.evidence_links.enabled: false`.

**JSON:** `command`, `ok`, `dry_run`, and `notes[]` (`stem`, `status`
(`changed`/`unchanged`/`skipped`), `reason`, `changed_indexes`, `skipped` (bob's
stale-expect indexes), `warnings`).

## `sase bob dispatch [status|pause|resume] [-f json]`

Operate the `#agent` dispatch loop. With no subcommand this prints **status**: counts
by ledger state, whether a trip is set, how many requests today's New York day has
(`today   11 requests (2026-12-21)`), how many tags
[wait for another task](dispatch.md#waiting-for-another-task), how fast tags became launches
over the last 7 days, the last full tick, since when the machine
[rests](dispatch.md#resting), and the last pass of the
[short lane](dispatch.md#the-short-lane) where it runs.
Counts and times only; no locators or vault text. JSON `schema_version` is 2 (`command: dispatch.status`): `budget` has `day`
and `used`, and no longer `left` or `cap`, because there is no daily cap. `late_links` has the
last [check for links added after dispatch](dispatch.md#late-links): `started_at`,
`finished_at` (`null` while beads are left for the next tick), `watched`, `links`, `notes`,
and `failed`. `live_updates` has what [live updates](dispatch.md#live-updates) have done:
`followed` and `behind` count beads now, `updates` and `notes` count what was ever sent,
`unread` counts the notes that a followed bead's agents have yet to read, `missed` counts the
changes that runs returned without, and `blocked` maps each reason code to its beads.
`waits` counts the waiting tags: `total`, `by_state` with the most urgent wait of each
(`needs_you`, `not_started`, `waiting`, or `stopping` for a
[logged run](dispatch.md#the-next-run-on-a-task) of the same task), and `stopping[]` with the
`agent` and `machine` of each such run. `lost_runs` counts the
[logged runs](dispatch.md#logged-runs) whose beads nobody finds. In text that is one line, only when a tag waits:

```text
  waits   3 · 1 needs you · waiting for bob-cli-k3 to stop on apollo · `sase bob scan --dry-run` lists them
```

`picking` counts the tags that nothing holds and whose
[machine has yet to be picked](dispatch.md#picking-the-machine). In text that is
`  picks   1 · Bob will pick a machine`, only when there are any.

`start_times` has the [start times](dispatch.md#start-times): `days`, `starts`,
`median_seconds`, `slowest_tenth_seconds`, the median of each step in `step_seconds` (`taken`,
`granted`, `admitted`), and the `slowest_step` of the starts that took too long. `last_lane`
has the same fields as `last_tick`, or is `null` where the short lane never ran. `rest` has
`since`, when the last full tick of a machine at rest began, and `looked_at`, when it last looked
for changes. It is `null` while there is something to do. In text:

```text
  rest    since 2026-12-30T11:02:00+00:00 · looked 2026-12-30T11:05:00+00:00
```

```bash
sase bob dispatch
sase bob dispatch status -f json
sase bob dispatch pause
sase bob dispatch resume --reason "false Review was a fixture"
```

**pause** sets the intake trip (reason `paused`). Harvest and the launch gates keep
running. **resume** requires `--reason` (`-r`) and stores it on the ledger as the audit
trail. Intake then follows `bob_sase.dispatch.enabled` again. Both wait up to a minute for a
running tick to lend them the ledger.

## `sase bob scan --dry-run [-f json]`

Classifies every task from `bob agents requests`. It writes nothing to the vault or a
bead store, and launches nothing. This release only previews, so `--dry-run` is
required. The only file it writes is its visibility cache (below), in sase-bob's
state dir. Its routing and exposure checks are the ones the `#agent` dispatch loop
uses ([docs/dispatch.md](dispatch.md)), so with the shipped defaults (`allow_public: false`)
public routes refuse as `public_store` until the owner opts in. With `allow_public: true`:

```text
ROUTE            MODE            SIZE    TASK                          MACHINE  REFUSAL
🔒 sase-spotify  agent           medium  Clean playlists               athena   ✓ would launch
🌐 bob-cli       agent           medium  Fix images from Google Keep!  athena   ✓ would launch
🌐 bob-cli       plan            large   Ship the bridge (#plan recipe) athena   derived Blocked (unknown) (+2 more)
—                agent           medium  Fix the sink                  apollo   no SASE project for home · add project_name_aliases or sase_project:

4 tagged · 1 would launch · 3 refused · dry run: nothing was written or launched
```

A task that only [waits for another one](dispatch.md#waiting-for-another-task) is not
refused, and would not launch yet. Its last column lists what it still waits for, most urgent first, with
bob's state and reason: `⧗ after “Fix the parser” (needs you: agent_failed), “Mix the soil”
(waiting: agent_active)`. The last line then has `· 1 waiting`, too.

The `MACHINE` column says `Bob will pick a machine` for a task whose block says `sase @auto`.
That is no refusal: dispatch [has one picked](dispatch.md#picking-the-machine) once nothing
holds the task.

### Route

Walk the task's `parent_chain` from its residence note up to the root. The first note
that names an enabled SASE project wins. On each note, in this order:

1. a `bob_sase.routes` override for the note's stem, which beats every Bob-side signal
   on that note;
2. the note's `sase_project:` frontmatter;
3. the note's stem;
4. each of its `project_name_aliases`.

A name matches a project's key (`gh_bobs-org__bob-cli`), its display name (`bob-cli`),
or one of its SASE aliases, ignoring case. A name that matches **more than one**
enabled project refuses (`ambiguous_route`) instead of taking the first, and names
the candidates by display name. A project key always matches exactly one, so an
override or `sase_project:` can always pick. A nearer note's signal beats a farther note's
override, so an override on a root note routes only the tasks beneath it that have no
route of their own.

An override or `sase_project:` that names no enabled project **refuses** instead of
falling through, because an explicit route is never second-guessed. If nothing matches,
the scan refuses with `no SASE project for <note> · add project_name_aliases or
sase_project:`. sase-bob never guesses. A per-task `+project` override in the
task's `sase` block still wins for that task; otherwise the chain signals above
are the only routing inputs.

### Bead store visibility (🔒 private, 🌐 public)

The store is the project's `beads` sidecar from `sase repo list`. A project without one
keeps its beads in its primary repo, named by the `gh_<owner>__<repo>` key. Visibility
comes from, in order:

1. a `visibility` or `private` field in SASE's repo metadata;
2. a cached answer, fresh for a day: `$SASE_HOME/bob_sase/store_visibility.json`, else
   `~/.sase/bob_sase/`;
3. `gh repo view <owner/repo> --json visibility`. Its answer is cached; a failure is
   not.

**Unknown holds:** no GitHub remote, no `gh`, a `gh` error, or an expired cached answer
whose refresh failed all make the visibility unknown, and an unknown store refuses
every task (`store_unknown`) (fail closed). A public store refuses unless
`bob_sase.allow_public` is explicitly `true`, and it always refuses an
[email task](dispatch.md#email-tasks). An unknown store
still shows 🌐, because it might be public.

### Refusals

They are listed in this order. The table shows the first (`+N more` counts the rest);
JSON lists them all.

| Code                    | Message                                                        |
| ----------------------- | -------------------------------------------------------------- |
| `wrong_machine`         | `belongs to <owner>`, plus `· add #agent to run there` when the task has no `#agent` |
| `unknown_sase_machine`  | `unknown machine <name> · use one of: <configured>`            |
| `dispatch_directive`    | `%dispatch is retired · write %sase:<machine> instead`, naming the machine the directive named |
| `old_client_machine_payload` | `write %sase:<name> instead of a bare machine name`       |
| `blocked`               | `derived Blocked (<reason>)`                                   |
| `retired_agent_tag`     | retired tag; replace with `#agent` plus its recipe              |
| `mode_disabled`         | the authored recipe mode is disabled in `bob_sase.modes`       |
| `plan_enforcement_required` | plan mode needs enforcement enabled                          |
| `enforcement_required`   | research mode needs enforcement enabled                        |
| `gmail`                 | `this bob cannot read the task's email · update bob-cli`       |
| `recurring`             | `recurring task`                                               |
| `prj_line`              | `a ^prj project line`                                          |
| `invalid_agent_instructions` | `agent_instructions on <note> cannot be read: <why> · put quotes around each item in <note>.md`, once per note. A [drafted bead](dispatch.md#inherited-instructions) still launches |
| `route_unknown_project` | an override names no enabled project                           |
| `sase_project_unknown`  | a `sase_project:` names no enabled project                     |
| `ambiguous_route`       | `<name> on <note> matches N projects (<names>) · pick one with sase_project: or bob_sase.routes` |
| `no_route`              | `no SASE project for <note> · add project_name_aliases or sase_project:` |
| `store_unknown`         | `bead store visibility unknown: <why> · retry once its visibility can be read` |
| `private_source`        | `<note> is a private source · route it to a 🔒 project, or remove the tag` |
| `gmail_private_required` | `an email task needs a project whose stores are all private (<why>) · route it to a 🔒 project, or write a normal task in your own words` |
| `public_store`          | `public bead store <repo> · set bob_sase.allow_public: true to authorize public output, or route it to a 🔒 project` |
| `unclosed_sase_block` / `duplicate_sase_block` / `ambiguous_sase_block_indent` / `invalid_sase_block` | the vault block itself is malformed (bob's diagnostic code) |
| `sase_block_unknown_project` | a `+project` override names no enabled project |
| `multiple_projects_in_sase_block` | more than one `+project` override in one block |
| `sase_block_unresolved_controls` / `sase_block_invalid_composition` / `sase_block_competing_workers` / `sase_block_forbidden_directive` / `sase_block_diagnostic` | the block fails Pass 2 semantic checks |
| `sase_block_analyzer_unavailable` | the installed sase cannot analyze blocks (host readiness hold) |
| `swarm_support_unavailable` | `swarm_support_unavailable · upgrade sase` when a swarm block runs on an older sase (host readiness hold) |
| `swarms_not_enabled` | `swarm blocks are disabled in bob_sase.swarms`: the block starts several agents, and [`swarms.enabled`](dispatch.md#task-swarms) is off |
| `swarm_enforcement_required` | `swarm blocks need enforcement enabled` |
| `for_unreadable` / `for_no_bead` / `for_wrong_project` / `for_ambiguous_project` | the block's `#for` names no single bead of one project |
| `for_not_a_task` / `for_bob_bead` / `for_closed` / `for_taken` / `for_in_progress` / `for_blocked` / `for_standing_closed` / `for_standing_paused` / `for_standing_keep` | no run may start on the bead that `#for` names, in the words of [its warning row](dispatch.md#working-on-an-existing-bead) |
| `for_lookup_failed` | sase could not say which project or state the bead has (host readiness hold) |
| `for_cannot_attach` | `this sase can't attach beads · update sase` |
| `wait_target_canceled` / `wait_target_missing` / `wait_target_ambiguous` / `wait_not_a_task` / `wait_loop` | a link that this task [can never stop waiting for](dispatch.md#waiting-for-another-task), in the words of its warning row |

The last four rows of the first group are the exposure checks. They run only for a
routed task, and [docs/dispatch.md](dispatch.md#routing-and-exposure) explains each.
`sase_block` refusals run before exposure; see
[docs/dispatch.md](dispatch.md#sase_block-dispatch). The state of a `#for` bead comes after
exposure, and `for_cannot_attach` after everything else that is wrong with the task. A
`$(...)` block never refuses at scan time — it dispatches with a `requires_cmdsub_gate`
indicator and a confirmation gate later.

**Size** is `large` for any block requesting planning, including a planning
swarm `#research_swarm(plan=true)`, and `medium`
otherwise. **Mode** for a block task is the derived `direct | plan | research`, not
the literal tag; a planning swarm stays `research` and needs both plan and research
modes. For a planned multi-agent swarm block, the `MODE` column appends the agent
count (for example `direct · 3 agents`), and JSON adds `agent_count` and `asks_first`. A
swarm with more than `swarms.ask_over` agents reads `✓ would launch · asks first`.

**JSON:** `dry_run: true`, `counts` (`tagged`, `launchable`, `waiting`, `refused`), `warnings[]`
(config problems and bob's warnings), and `tasks[]`. Each task has `locator`,
`block_id`, `digest`, `lane`, `mode`, `size`, `title`, `residence`, `route`
(`project`, `project_key`, `via`: `sase_block | override | sase_project | stem | alias`,
`note`, `value`, or `null`), `store` (`repo`, `visibility`: `public | private | unknown`,
`source`: `metadata | cache | gh | none`, `detail`, or `null`),
`sase_block_digest` (or `null`), `requires_cmdsub_gate`, `output_stores[]`,
`machine` (`name`, `source`, `known`, `owner`, `owned`, and `auto: true` only for
`sase @auto`),
`launchable`, `waiting`, `waits_for[]` ([as bob sends it](bob-contracts.md#waits), finished
ones included), `stopping[]` (the `agent` and `machine` of each
[logged run](dispatch.md#the-next-run-on-a-task) the tag waits for), `refusal` (the first, or `null`), and `refusals[]` (`code`, `message`).

## `sase bob preview --task LOCATOR | --note PATH --line N [-f text|json]`

Read one task through `bob agents requests`, then evaluate its resolved SASE
destination, visibility, and eligibility for all three modes. `--task` accepts a Bob
task locator; `--note` must be paired with a 1-based `--line` number. The command is
read-only apart from refreshing its visibility cache.

```bash
sase bob preview --task '[[inbox#^ship-bridge]]' -f json
sase bob preview --note inbox.md --line 14
```

The schema-1 JSON reports `route` (`project`, `via`, `note`) or `null`, the selected
mode's `visibility`, `visibility_glyph`, and `destination_label`, plus `modes.direct`,
`modes.plan`, and `modes.research`. Each mode has `allowed`, its tag and dispatch
`size`, effective output-store visibility, and the first `refusal` or `null`. For a
task with a `sase_block`, preview reports the block's derived mode/size/stores, the
`sase_block_digest`, and the `requires_cmdsub_gate` indicator instead of the literal
tag mode — without exposing project keys or raw block text. Preview reaches the same
decision dispatch would: a block that refuses (an invalid block, a bad `+project`
override, or an unmet plan or research prerequisite such as a planning swarm with
plan mode disabled) shows that refusal and is never marked allowed, and an allowed
block's visibility uses its derived output stores. A task without a block keeps the
per-mode preview.

`request` shows the current live request in this host's read-only ledger, for
example `{"state":"held","reason":"task changed"}`. It is `null` if there is no
live request or the ledger is missing or unreadable. Preview never creates a
ledger. Holds and handoffs show a safe reason. Other live requests have a
`null` reason. Text output shows a hold as `  held · task changed` and a
handoff as `  request revoked · handed to triage`. A legacy handoff without
a draft says `no bead was recorded`. This leaves `allowed` unchanged.

`allowed` answers for the host that runs the command, so every mode refuses with
`wrong_machine` when another machine owns the task. Each mode also has `arming`
(`allowed`, `refusal`), which answers whether a person may add `#agent` here and leave
the launch to the owner. It drops `wrong_machine` when `machine.known` or `machine.auto` is
true and the owner is one of Bob's configured machines, and keeps every other refusal. So a blocked
task or a public store hidden behind `wrong_machine` is named there. An unknown machine
stays refused. On the owner both answers match.

`arming` is a check on this host only. The owner may have other SASE projects, stores or
settings, and its dispatch still decides. Dispatch never reads `arming`, and the text
output does not show it.

`model` (`source`, `value`) says what picks the worker's model, following
[the dispatch rule](dispatch.md#which-model-runs). It is absent when the task refused
before a mode was derived.

| `source`  | When                               | `value`          | Text line                 |
| --------- | ---------------------------------- | ---------------- | ------------------------- |
| `swarm`   | a research dispatch                | `null`           | `models set by the swarm` |
| `recipe`  | the block sets a model             | `null`           | `recipe controls model`   |
| `default` | `dispatch.default_model` is set    | that value       | `default model @xlarge`   |
| `size`    | `dispatch.default_model` is empty  | `@<size>`        | `model @medium (by size)` |

`for` is there when the block names [an existing bead](dispatch.md#working-on-an-existing-bead)
with `#for`:

| Field    | Value                                                                       |
| -------- | --------------------------------------------------------------------------- |
| `bead`   | the ID in the block                                                         |
| `title`  | the bead's title, or `null` when it could not be read                       |
| `status` | the bead's status, or `null` as above                                       |
| `close`  | `when_done` or `never`                                                      |
| `line`   | the finished sentence, such as `For sase-lk · Flaky under load · closes when done` |

`swarm` is present when the block plans as a multi-agent task swarm (or is refused by
the swarm planner, or on an older sase without swarm planning). Declared swarms such as
`#research_swarm` keep the existing layout and omit `swarm`.

| Field         | Value                                                                       |
| ------------- | --------------------------------------------------------------------------- |
| `agent_count` | total agents that would start (`0` when refused before planning)            |
| `steps`       | ordered steps (`step`, `agents[]` with `name`, `model`, `waits_for`, `saves_diff`, `drafts_plan`) |
| `owner`       | short name of the agent that returns the task, or `null`                    |
| `owner_added` | `true` when SASE adds a `land` agent because several agents finish last     |
| `plans`       | `true` when the owner proposes a plan                                       |
| `asks_first`  | `true` when it has more than `swarms.ask_over` agents                       |
| `refusal`     | `{code, message}` when refused, else `null`                                 |

In text, a planned swarm lists each step, agent, model (only when it differs from the
agent's name), and role, marking an added owner with `◆` and its legend line. `asks first`
in the header means that it waits for your Launch or Drop. While
[`swarms.enabled`](dispatch.md#task-swarms) is off, the agents are followed by
`✗ refused · swarm blocks are disabled in bob_sase.swarms`.

Show `line` as it is. It says `stays open` with `keep=true`, `stays open · research only` for
a swarm that does not plan, and only `For sase-lk` when the bead could not be read. The text
output has the same line. A bead that no run may start on refuses every mode, and `arming`
with it. The preview and the scan read this machine's copy of the bead store, so a bead that
another machine just made can still be missing there. Dispatch fetches first.

`instructions_from[]` names the notes whose
[inherited instructions](dispatch.md#inherited-instructions) the bead would carry,
broadest first, and is empty when there are none. In text it is one line,
`instructions from dev, sase_bob`. Preview never shows the instructions themselves;
`sase bob mirror` does.

`waits_for[]` has what the task [waits for](dispatch.md#waiting-for-another-task),
[as bob sends it](bob-contracts.md#waits). It holds the titles and locators of the linked
tasks, the only text of a task that preview shows. In text it is one line, as in the scan,
and only while something is unfinished. A task that waits is still `allowed`: its tag is
welcome, and its agent starts later. A link that can never be satisfied refuses every mode,
and `arming` with it.

`machine` is the one that runs the task, as in the scan. In text it is a line such as
`machine apollo`, or `Bob will pick a machine` for `sase @auto`.

`stopping[]` names the [logged runs](dispatch.md#the-next-run-on-a-task) that have to stop
first, each with its `agent` and `machine`. In text each one adds `waiting for bob-cli-k3 to
stop on apollo`. The task is still `allowed` then, too.

Preview is static, so it cannot see a model set inside a macro's body. A block with
`#m_opus` launches on Opus even though preview shows `default` or `size`.

Project labels use display names; project keys are omitted. A failure returns a generic
`preview_unavailable` error so subprocess diagnostics cannot echo task text.

`sase bob doctor` errors while bob still answers `agents requests` schema 1 (it
cannot report blocks) and reports whether the installed sase provides
`sase.macro.sase_block.analyze_sase_block`, since block tasks hold as
`sase_block_analyzer_unavailable` without it. `sase_block.for` says whether a task on this
machine can [work on an existing bead](dispatch.md#working-on-an-existing-bead), and warns
when it cannot. When `dispatch.default_model` is set,
doctor's `dispatch.default_model` check asks the installed sase whether it knows that
model: an unknown one is an error with sase's own message, and a sase that cannot
answer is a warning. `dispatch.late_links` reports the last
[check for links added after dispatch](dispatch.md#late-links), and warns when a write failed.
`dispatch.live_updates` counts what [live updates](dispatch.md#live-updates) sent. It warns
when they are on but this sase cannot change a bead's task text, and when the text of any bead
is blocked. `dispatch.start_times` warns when tags take
[longer than they should](dispatch.md#start-times) to become launches, and names the slowest
step. `dispatch.logged_runs` warns when nobody finds the bead of a
[logged run](dispatch.md#logged-runs), and names the run, because the next run on its task
waits for it. `dispatch.stopping` warns when a [canceled task](dispatch.md#canceled-tasks)
or a [logged run](dispatch.md#logged-runs) has been stopping for more than 15 minutes, and
names its bead. `bob.agent_wait_labels` names the labels that
[keep an agent waiting](dispatch.md#waiting-for-another-task). It warns when this bob does not
know that setting, because it would launch a waiting task at once. `bob.task_changes` warns
when live updates are on but this bob's agent notes cannot say what became of an edit.

## `sase bob area-check <area> [<area> ...] [-f text|json]`

Freshly verify each named enabled SASE project before using it as a private life area.
The check bypasses cached visibility for the `primary`, `beads`, `plans`, `research`,
and `agents` output stores, rejects public or unknown stores and any public
`attachments` sidecar, then runs synthetic direct, plan, and research routing checks in
a disposable temporary directory. It does not read vault content or write to real
bead stores.

```bash
sase bob area-check body cash -f json
```

JSON is aggregate-only (`schema_version`, `ok`, `areas`). Each area reports its
display name, per-store visibility, attachment result, and `sentinels_clean`; it never
contains the synthetic sentinel or live task text. Exit 0 means every area passed;
exit 1 means at least one area is missing, ambiguous, public, unknown, or failed a
sentinel check.

## `sase bob stats [-r DAY[..DAY]] [-f text|json]`

Counts the `bob` beads opened and closed on a day, across every enabled SASE project.
It reads bead stores only: it writes no bead, commits nothing, leases no workspace, and
never calls `bob`.

```bash
sase bob stats                                  # yesterday
sase bob stats -r 2026-12-30 -f json
sase bob stats -r 2026-12-24..2026-12-30        # both days included
```

| Option | Meaning |
| --- | --- |
| `-f`, `--format text\|json` | Print text (default) or one JSON object. |
| `-r`, `--range DAY[..DAY]` | A day or an inclusive range, as `YYYY-MM-DD`. The default is yesterday. |

**What counts**

- Only beads whose task type is `bob`.
- `opened`: beads created on those days.
- `closed`: beads closed on those days, whatever the resolution. A bead that was
  reopened later still counts on the day it closed. A bead closed more than once in the
  range counts once, and `closed_by_resolution` uses its last close there.
- A day runs from midnight to midnight in SASE's configured time zone, the one
  `sase stats project` uses.

```json
{
  "schema_version": 1,
  "start": "2026-12-30",
  "end": "2026-12-30",
  "status": "complete",
  "opened": 21,
  "closed": 26,
  "closed_by_resolution": {"done": 24, "canceled": 2, "superseded": 0, "unknown": 0},
  "projects_read": 14,
  "unreadable": []
}
```

**When a project cannot be read**

Each project's bead store is refreshed from its remote before it is read. A store with
no remote, or one that lives inside the project's own repo, is read as it is. A project
that never held a bead counts as read, with zero beads.

If a refresh or a read fails, or a store that should be on this host is missing, the
other projects are still counted. `status` is then `partial`, and `unreadable` lists
`{"project", "reason"}` for each project left out. **A partial result still exits 0**,
so a script must check `status` before it trusts the counts. Text output ends with one
`⚠ partial:` line for each project left out.

The command exits 1, with the usual error output, when SASE lists no enabled project or
cannot list them, and 2 for a bad `--range`.

