# The `#bob(<locator>)` macro

Put `#bob(...)` in any SASE prompt (a TUI launch, `sase run`, or a research swarm) to
hand that agent a Bob task. The macro names the agent on the task's own line, quotes the
task into the prompt, and records the agent's return on its agent note.

```text
#bob(bob:gkeep-images) Fix this, and keep the old path working.
#bob:`[[bob#^gkeep-images]]` Fix this.
```

The workflow ships as `src/bob_sase/macros/bob.yml` through the `sase_macros` entry
point. Each step is a thin call into `bob_sase.macro_steps`. Every vault write is a
`bob agents …` call: neither sase-bob nor the agent touches a vault file.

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

1. **`bind` (pre-step, hidden).** sase-bob reads the task with
   `bob agents requests --task <locator>`, then runs
   `bob agents bind --task <locator> --agent <name> --expect <digest> --run <key>
   [--model M] [--project P]`. If bob answers `digest_mismatch` (the task line just
   changed), it re-reads the task and retries once.
2. **`task` (prompt part).** The macro reference becomes a `### Bob task` section: the
   vault rules, then the task snapshot (title, numbered requirements, stamped notes,
   absolute image paths) quoted inside one fenced `text` block, then the return-block
   instructions.
3. **The agent runs.** sase-bob never reruns the model to get a result.
4. **`record` (post-step, hidden; only when bound).** sase-bob reads the last
   `bob-return` block from the response and runs
   `bob agents update --agent <stem> --run <key> --state … [--outcome …] [--summary …]
   [--verify …] [--evidence-json @file] [--event …]`.
5. **`failure` (finally step, hidden; only when bound).** When the run ends without a
   response (agent failure, rejected review), sase-bob marks the note `failed` with the
   event `run ended without a return`. After a normal return it does nothing. A run
   suspended on a staged review (`workflow_state.json` status `waiting_hitl`) has not
   failed, so it is left alone.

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
| tribe   | `clan_tribe` in `agent_meta.json`: the clan's kind (see fan-out below)         |

## The prompt part

The task text is Bryan's own writing, so the macro treats it as data. All of it sits
inside one fenced block whose fence is longer than any backtick run in the task. SASE
treats fenced code as a literal zone, so a `#name` macro, a `%` directive, or `$(...)`
inside the task is never expanded. Only sase-bob's own sentences sit outside the
fence:

> This task lives in Bryan's Bob vault. Its task line now links this agent as 🤖
> `<name>`.
>
> Never edit vault files: bob writes every vault byte. Read-only `bob query` is fine.
> Ask through questions when the request is ambiguous.

When the bind did not happen, the "now links" sentence and the return instructions are
left out. When bob could not read the task at all, the fence holds the locator and
bob's reason instead of a snapshot.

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
member (`research.<id>.cdx`, `.cld`, …, `.final`, `.image`, `.plan`), so each member
expands the same `#bob(...)`.

Other SASE agent clans are not swarms. An epic's phase agents (`beads-2.land` in clan
`beads-2`, tribe `epic`) and a chop's agents (tribe `chop`) each got their own prompt,
so each one binds as a single launch.

- A clan is a fan-out swarm when its `clan_tribe` is `research`. When `agent_meta.json`
  has no `clan_tribe` (older SASE), a clan named `research.<id>` is a swarm.
- A launch outside any clan, or in a clan that is not a swarm, binds.
- In swarm `C`, only `C.final` binds: the member that synthesizes the others' work.
- Every other swarm member skips the bind and records nothing, but keeps the task
  snapshot. The macro journal records each skip as `info`, which `status` and `doctor`
  do not report.

Each member decides from its own `agent_meta.json`, so the outcome does not depend on
which member starts first. A swarm with no `.final` member never binds automatically;
bind its lead afterwards with `sase bob bind`.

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
