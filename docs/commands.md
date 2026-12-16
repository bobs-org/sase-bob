# `sase bob bind`, `refresh`, `scan --dry-run`, and `dispatch`

Commands that work alongside the [`#bob` macro](macro.md) and the
[`#agent` dispatch loop](dispatch.md):

| Command                        | What it does                                                         | Writes (through bob)        |
| ------------------------------ | -------------------------------------------------------------------- | --------------------------- |
| `sase bob bind <loc> <agent>`  | Binds an agent that already launched to a Bob task                   | the task line + agent note  |
| `sase bob refresh [<agent>…]`  | Records the end of agents that never reported back                   | agent notes only            |
| `sase bob scan --dry-run`      | Classifies every `#agent`-tagged task: route, privacy, refusals      | nothing                     |
| `sase bob dispatch`            | Status, pause, or resume the `#agent` dispatch loop                  | the ledger trip only        |

Every vault write is a `bob agents …` call: sase-bob never opens a vault file. Each
command prints text, or one JSON object with `-f json` (`schema_version: 1`).

**Exit codes**

- `0`: done.
- `1`: a problem on this host: bob or sase missing, a timeout, an unreadable answer, or
  a per-agent error during `refresh`.
- `2`: a refusal. Either no such agent exists, or bob refused the bind (for example a
  closed task). `scan` without `--dry-run` also exits 2.

A failure prints `error:` and `hint:` lines on stderr. With `-f json`, it prints
`{"schema_version": 1, "command", "ok": false, "error": {"code", "message", "hint"}}`
on stdout instead.

## What sase-bob reads from SASE

bob knows nothing about SASE, so the SASE facts come from SASE's own JSON outputs on
this host:

| SASE command                 | Used by          | Fields read                                                               |
| ---------------------------- | ---------------- | ------------------------------------------------------------------------- |
| `sase agent list -j -a`      | `bind`, `refresh` | `name`, `status`, `status_bucket`, `project`, `model`, `started_at`, `artifacts_dir` |
| `sase project list --json`   | `scan`           | `project_name`, `display_name`, `effective_project_name`, `aliases`       |
| `sase repo list --all --json`| `scan`           | `repos[]`: `project_key`, `name`, `kind`, `remote_url`                    |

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

**JSON:** `agent` (`name`, `run`, `status`, `phase`, `project`, `model`,
`started_at`), `bind` (`changed`, `task`, `stem`, `path`, `link`, `replaced`,
`lane_before`, `lane`, `lane_raised`, `block_id`, `block_id_minted`, `work_log`), and
`record` (`state`, `state_before`, `event`, `changed`, or `null` while running).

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
overwritten. It runs by hand, and harvest also runs it for `origin: bind` notes each tick.

**JSON:** `host`, `counts` (`updated`, `running`, `skipped`, `error`), `agents[]`
(`stem`, `agent`, `run`, `host`, `state_before`, `state`, `action`, `reason`, `hint`,
`sase_status`), and `unmatched` (named agents with no note). Exits 1 when any update
failed.

## `sase bob dispatch [status|pause|resume] [-f json]`

Operate the `#agent` dispatch loop. With no subcommand this prints **status**: counts
by ledger state, whether a trip is set, today's New York-day budget, and the last
tick. Counts only; no locators or vault text. JSON `schema_version` is 1
(`command: dispatch.status`).

```bash
sase bob dispatch
sase bob dispatch status -f json
sase bob dispatch pause
sase bob dispatch resume --reason "false Review was a fixture"
```

**pause** sets the intake trip (reason `paused`). Harvest and the launch gates keep
running. **resume** requires `--reason` (`-r`) and stores it on the ledger as the audit
trail. Intake then follows `bob_sase.dispatch.enabled` again.

## `sase bob scan --dry-run [-f json]`

Classifies every task from `bob agents requests`. It writes nothing to the vault or a
bead store, and launches nothing. This release only previews, so `--dry-run` is
required. The only file it writes is its visibility cache (below), in sase-bob's
state dir. Its routing and exposure checks are the ones the `#agent` dispatch loop
uses ([docs/dispatch.md](dispatch.md)), so with the shipped defaults (no project in
`bob_sase.dispatch_ok`) every routed task shows `not open for dispatch`. With
`sase-spotify` and `bob-cli` in `dispatch_ok`:

```text
ROUTE            MODE            SIZE    TASK                          REFUSAL
🔒 sase-spotify  agent           medium  Clean playlists               ✓ would launch
🌐 bob-cli       agent           medium  Fix images from Google Keep!  public bead store bobs-org/bob-cli--beads · add bob-cli to bob_sase.public_ok
🌐 bob-cli       agent_plan      medium  Ship the bridge               derived Blocked (unknown) (+2 more)
—                agent           medium  Fix the sink                  no SASE project for home · add project_name_aliases or sase_project:

4 tagged · 1 would launch · 3 refused · dry run: nothing was written or launched
```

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
sase_project:`. sase-bob never guesses.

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
every task (`store_unknown`), even for a project in `bob_sase.public_ok` (fail closed).
A public store refuses unless its project is in `bob_sase.public_ok`. An unknown store
still shows 🌐, because it might be public.

### Refusals

They are listed in this order. The table shows the first (`+N more` counts the rest);
JSON lists them all.

| Code                    | Message                                                        |
| ----------------------- | -------------------------------------------------------------- |
| `blocked`               | `derived Blocked (<reason>)`                                   |
| `later_epic`            | `#agent_plan` / `#agent_research` `is supported in a later epic` |
| `gmail`                 | `Gmail-derived task`                                           |
| `recurring`             | `recurring task`                                               |
| `prj_line`              | `a ^prj project line`                                          |
| `route_unknown_project` | an override names no enabled project                           |
| `sase_project_unknown`  | a `sase_project:` names no enabled project                     |
| `ambiguous_route`       | `<name> on <note> matches N projects (<names>) · pick one with sase_project: or bob_sase.routes` |
| `no_route`              | `no SASE project for <note> · add project_name_aliases or sase_project:` |
| `not_dispatchable`      | `not open for dispatch · add <project> to dispatch_ok, or remove the tag` |
| `store_unknown`         | `bead store visibility unknown: <why> · retry once its visibility can be read` |
| `private_source`        | `<note> is a private source · route it to a 🔒 project, or remove the tag` |
| `public_store`          | `public bead store <repo> · add <project> to bob_sase.public_ok` |

The last four are the exposure checks. They run only for a routed task, and
[docs/dispatch.md](dispatch.md#routing-and-exposure) explains each.

**Size** is the dispatch default, `medium`, for every task.

**JSON:** `dry_run: true`, `counts` (`tagged`, `launchable`, `refused`), `warnings[]`
(config problems and bob's warnings), and `tasks[]`. Each task has `locator`,
`block_id`, `digest`, `lane`, `mode`, `size`, `title`, `residence`, `route`
(`project`, `project_key`, `via`: `override | sase_project | stem | alias`, `note`,
`value`, or `null`), `store` (`repo`, `visibility`: `public | private | unknown`,
`source`: `metadata | cache | gh | none`, `detail`, or `null`), `launchable`,
`refusal` (the first, or `null`), and `refusals[]` (`code`, `message`).
