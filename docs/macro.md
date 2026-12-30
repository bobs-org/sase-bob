# The `#bob(<locator>)` macro

Put `#bob(...)` in any SASE prompt (a TUI launch, `sase run`, or a research swarm) to
hand that agent a Bob task. On the writer host (with `bob_sase.enforcement.enabled`),
the macro attaches the running worker through the guarded `sase bob claim` engine
(`origin: dispatch`), creating a `bob` bead, an interactive Agent Card, and enforced
`sase bead return` delivery; off-writer it degrades fail-open to an Epic 1
`origin: bind` note and records the agent's `bob-return` block in post-steps. When a
user explicitly assigns one anchored Bob task in prose without `#bob(...)`, root agents
can fall back to the bundled `/bob_claim` skill (`src/bob_sase/skills/bob_claim.md`).

```text
#bob(bob:gkeep-images) Fix this, and keep the old path working.
#bob:`[[bob#^gkeep-images]]` Fix this.
#bob(bob:gkeep-images, mode=plan) Plan this carefully.
```

sase-bob ships one more macro, `#for:<bead-id>`. It goes in a task's `sase` block and names
the bead that the task works on. See [Working on an existing
bead](dispatch.md#working-on-an-existing-bead). It expands to nothing
(`src/bob_sase/macros/for.md`), so the dispatch loop reads it before the launch, and in any
other prompt it has no effect. A `#bob` task that names a bead always uses the claim engine,
even with enforcement off. If the claim fails, the macro leaves the task unbound and tells
the agent to stop work on the bead. Every swarm member gets the same instruction to read the
named bead when the claim succeeds.

The workflow ships as `src/bob_sase/macros/bob.yml` through the `sase_macros` entry
point. Each step is a thin call into `bob_sase.macro_steps`. Every vault write is a
`bob agents …` call: neither sase-bob nor the agent touches a vault file. For design
background, see [why the agent's name goes on the task's own line](https://github.com/bugyi-life/dev--research/blob/main/202612/bob_sase_agent_loop/bob_sase_agent_loop_public_design.md).

## Argument forms

| You write                                   | The macro gets               | Works |
| ------------------------------------------- | ---------------------------- | ----- |
| `#bob(bob:gkeep-images)`                    | `bob:gkeep-images`           | yes   |
| `` #bob:`[[bob#^gkeep-images]]` ``          | `[[bob#^gkeep-images]]`      | yes   |
| `` #bob:`[[bob#^gkeep-images\|Keep]]` ``    | `[[bob#^gkeep-images\|Keep]]` | yes   |
| `#bob(bob#^gkeep-images)`                   | `bob#^gkeep-images`          | yes   |
| `#bob([[bob#^gkeep-images]])`               | `bob#^gkeep-images`          | yes (sase strips `[[ ]]`) |
| `#bob:bob:gkeep-images`                     | `bob`                        | **no**: the colon form stops at the next `:` |
| `` #bob(`[[bob#^gkeep-images]]`) ``         | (broken)                     | **no** |

So use the parenthesized form for `note:block-id`, and the backticked colon form to
paste a block link from Obsidian. bob reads every locator above; a leading embed `!` is
dropped, and a locator with a newline in it is refused. `tests/test_macro_workflow.py`
checks these forms against the installed sase's own parser.

## What happens

1. **`bind` (pre-step, hidden).** When `bob_sase.enforcement.enabled` is true,
   `bind_step` routes through `claim_for_running_agent(..., source="macro", mode=mode)`:
   - On the writer host, the engine verifies caller identity, same-project routing, and
     privacy (`store_unknown`, `private_source`, `gmail_private_required`, and
     `public_store` with `bob_sase.allow_public`), mirrors the complete task snapshot and verified
     attachments onto one `bob` bead assigned
     `in_progress`, writes an `origin: dispatch` Agent Note in state `running`, stamps
     `agent_meta.json["bead_id"]` for the owning worker, and returns
     `origin: "dispatch"` plus enforced delivery instructions. In a `#research_swarm`,
     the first member to run (e.g. `.cdx`) attaches the task early on behalf of the
     swarm's bead owner, so the Obsidian chip flips to `● Running` immediately. The
     owner receives its turn-bead binding and delivery instructions on replay. Without
     a planner, that is `.final`, and `.linker` shares its bead. With one, it is `.plan`
     alone: `.final` and `.linker` get the task snapshot but no binding and no delivery
     instructions.
   - Off-writer (`not_writer`), `bind_step` journals a warning and degrades fail-open
     to the Epic 1 `origin: bind` path (`bob agents bind --task <locator> --agent <name>
     --expect <digest> --run <key> [--model M] [--project P]`, retrying once on
     `digest_mismatch`).
   - Either way, a task that [waits for another one](dispatch.md#waiting-for-another-task)
     starts at once. The step's reason and the journal then end with `still waits for 1 other
     task`.
   - While a [logged run](dispatch.md#the-next-run-on-a-task) of the task may still have
     agents at work, neither path binds. The agent runs unbound, and the reason says which
     run has to stop on which machine.
   - Any other claim refusal or conflict logs to the macro journal and falls back to an
     unbound quoted-task prompt without blocking launch or overwriting foreign links.
2. **`task` (prompt part).** The macro reference becomes a `### Bob task` section: the
   vault rules, then the task snapshot (title, numbered requirements, stamped notes,
   absolute image paths) quoted inside one fenced `text` block, then any
   [inherited instructions](#the-prompt-part) in a fence of their own, followed by either
   the enforced `<bead_id>` delivery instructions (`origin: dispatch`) or the
   `bob-return` instructions (`origin: bind`).
3. **The agent runs.** sase-bob never reruns the model to get a result.
4. **`record` (post-step, hidden; only when `bound` and `origin != 'dispatch'`).**
   For `origin: bind` runs, sase-bob reads the last `bob-return` block from the response
   and runs `bob agents update --agent <stem> --run <key> --state … [--outcome …]
   [--summary …] [--verify …] [--evidence-json @file] [--event …]`. For
   `origin: dispatch` runs, `bob_dispatch` harvest owns the Agent Note and the post-step
   is skipped (and is a defensive no-op if called directly).
5. **`failure` (finally step, hidden; only when `bound` and `origin != 'dispatch'`).**
   For `origin: bind` runs that end without a response (agent failure, rejected review),
   sase-bob marks the note `failed` with the event `run ended without a return`. After a
   normal return or on `origin: dispatch` runs it does nothing. A run suspended on a
   staged review (`workflow_state.json` status `waiting_hitl`) has not failed, so it is
   left alone.

   The event carries no error summary, because SASE gives a `finally` step none. The
   step sees the macro's own context (its input and the `bind` output) and sase's
   global template variables, and none of them describe the failure. When the step
   runs, `workflow_state.json` does not yet hold the failed step's error, and
   `done.json` (with its `error`) does not exist yet.
   A failed note is terminal, so `sase bob refresh` never adds the error later either.
   Once the run ends, its error is the `error` field of the run's `done.json`.

The facts the host can vouch for reach the note without the agent's help: the bind
records the model (`--model`, from `agent_meta.json`) and the host (bob's hostname
slug), and bob stamps `launched_at` at the bind and `ended_at` at the first terminal
update, which give the duration. The run's artifact list (`done.json`: diff, images,
PDFs, response) is written only after the post-steps finish, so the macro cannot read
it; the return block's `evidence` is the agent's own claim.

### Launch facts

| Fact    | Source                                                                         |
| ------- | ------------------------------------------------------------------------------ |
| agent   | `$SASE_AGENT_NAME`, else `name` in `$SASE_ARTIFACTS_DIR/agent_meta.json`       |
| run key | the artifacts dir's name (the launch timestamp), else `$SASE_AGENT_TIMESTAMP`   |
| model   | `model` in `agent_meta.json`                                                   |
| project | `$SASE_AGENT_PROJECT_FILE`'s stem by its repo part (`gh_owner__repo` → `repo`) |
| host    | left to bob (its default is this machine's hostname slug)                       |
| clan    | `agent_clan` in `agent_meta.json` (see fan-out below)                          |
| tribe   | `agent_clan_tribe`, else `clan_tribe`, in `agent_meta.json`: the clan's kind   |
| members | `agent_clan_members` in `agent_meta.json`: every member the swarm launched     |

## The prompt part

The macro treats the task text as data, because it comes from the vault. All of it sits
inside one fenced block whose fence is longer than any backtick run in the task. SASE
treats fenced code as a literal zone, so a `#name` macro, a `%` directive, or `$(...)`
inside the task is never expanded. Only sase-bob's own sentences sit outside the
fences:

> This task lives in Bryan's Bob vault. Its task line now links this agent as 🤖
> `<name>`.
>
> Never edit vault files: bob writes every vault byte. Read-only `bob query` is fine.
> Ask through questions when the request is ambiguous.

When an area or project note above the task sets
[`agent_instructions`](dispatch.md#inherited-instructions), a second fence follows the
task's. Its lead-in tells the agent to follow what is inside, each note under its own
name, so the fence is there only to keep macro-like text literal. The prompt reads the
notes as they are now, while a bead keeps the copy it was drafted with. A note bob cannot
read adds one line with its name and the reason, and the agent works from the rest.

When the task still has [TODOs](dispatch.md#draft), a line between the fences and the
return instructions gives their number and asks the agent to resolve each one. It never
repeats their text.

A link to a saved email shows only as `[private link]`, whether the task was claimed,
refused, or bound without a bead. Its label is the email's subject, so a stranger wrote
it. When the task was claimed, the prompt names the command that prints the email,
[`sase bob mail <bead>`](commands.md). Every member of a swarm gets that, and the bead's
owner also gets the rest of the [email rules](dispatch.md#email-tasks). An agent that is
only bound has no bead, so it cannot read the email this way.

A claimed [question](dispatch.md#question-beads) gets `sase bob answer` in place of the
return instructions. An agent that is only bound has no bead to answer from, so it keeps
its [return block](#the-return-block).

When the bind did not happen, the "now links" sentence, the TODO line, and the return
instructions are left out. When bob could not read the task at all, the fence holds the
locator and bob's reason instead of a snapshot.

## The return block

A bound agent ends its final response with one fenced YAML block:

````text
```bob-return
outcome: done            # done | partial | declined
summary: Pictures from Keep now copy into img/ and render inline.   # ≤160 chars
verify: Run `bob gkeep pull` and open today's note.                 # ≤240 chars
evidence:                # commits, PRs, or file paths
  - abc1234
# or, with nothing to show:
# no_evidence: the fix was a config change on the Mac
```
````

sase-bob reads the **last** `bob-return` block (fenced with ``` or ~~~, at most three
spaces of indent; an unclosed block runs to the end). It reads only the response's last
8000 characters, because the return block ends the response and step code travels
through argv. Longer text is trimmed with `…`. Evidence keeps up to 20 distinct items of
up to 300 characters each.

| The response                                      | Agent note state | Event                          |
| ------------------------------------------------- | ---------------- | ------------------------------ |
| `done` or `partial` with `evidence`               | `review`         |                                |
| `done` or `partial` without `evidence`            | `review_thin`    |                                |
| `outcome: declined`                               | `declined`       |                                |
| no `bob-return` block                             | `review_thin`    | `no return block`              |
| bad YAML, not a mapping, or an unknown `outcome`  | `review_thin`    | `invalid return block: <why>`  |
| the run failed (no response)                      | `failed`         | `run ended without a return`   |

Anything sase-bob had to adjust (several blocks, a trimmed summary, an ignored field)
is added to the event too, for example `2 return blocks; read the last`.

## Fan-out: one bind per swarm

One prompt can start several agents. A research swarm renders the request into every
member (`<clan>.cdx`, `.cld`, …, `.final`, `.image`, `.plan`), so each member expands
the same `#bob(...)`. A swarm's clan is named after its bead (`dev-7.2`) or, without a
bead, gets an auto name (`km`). Older swarms are called `research.<id>`.

Other SASE agent clans are not swarms. An epic's phase agents (`beads-2.land` in clan
`beads-2`, tribe `epic`) and a chop's agents (tribe `chop`) each got their own prompt,
so each one binds as a single launch.

- A clan is a fan-out swarm when its tribe is `research`. `agent_clan_tribe` is the tribe
  that the launch declared, and SASE records it on every member. It wins over
  `clan_tribe`, which a launch can inherit from an earlier one.
- When `agent_meta.json` has neither (older SASE), a clan is a swarm when
  `agent_clan_members` lists its lead `<clan>.final`, or when it is named
  `research.<id>`.
- A launch outside any clan, or in a clan that is not a swarm, binds.
- In swarm `C`, only the bead owner binds: the planner `C.plan` when the swarm launched
  one, else the lead `C.final`, which synthesizes the others' work. A planning swarm's
  report is only its first stage, so the lead does not own the task.
- Every other swarm member skips the bind and records nothing, but keeps the task
  snapshot. The macro journal records each skip as `info`, which `status` and `doctor`
  do not report.

Each member decides from its own `agent_meta.json`, so the outcome does not depend on
which member starts first. `agent_clan_members` names the planner before it is indexed.
On a SASE that does not record it, the planner counts only when it is the caller or an
indexed agent of the same clan generation, because the index also returns dead and
dismissed namesakes. If that lookup is unavailable, a claim refuses with
`agent_lookup_unavailable`, while the Epic 1 bind goes ahead through `.final`.

A swarm's owner never changes once it has an active claim. If `.final` claimed the task
before the planner was visible, later members replay that claim as it stands. A swarm
with neither member never binds automatically; bind one by hand afterwards with
`sase bob bind`.

## Never blocking a launch

A SASE pre-step that fails blocks the launch, so the macro's steps never fail. Each one
prints exactly one JSON object and exits 0, whatever happens: bob missing or too old,
the vault absent, a bad locator, a closed task, a contract surprise, or a bug in
sase-bob itself. The agent still runs, unbound, with whatever snapshot bob could read.

Every step writes one line to the macro journal, `$SASE_HOME/bob_sase/macro_journal.jsonl`
(default `~/.sase/bob_sase/`). It keeps the newest 400 entries once the file passes 256
KiB. `sase bob status` shows a `macro` row and `sase bob doctor` a `macro.journal`
check: a warning that names the latest problem whenever a bind, record, or failure step
hit an error or warning in the last 7 days. A missed bind is fixed with `sase bob bind`
and a missed record with `sase bob refresh`. `doctor -f json` lists each problem under
`macro.problems`.

Public claims in an authorized public store (`bob_sase.allow_public: true`)
receive the verified public mirror and attachments immediately, with no separate
publish gate. Use synthetic examples in tests and docs, never vault text.
