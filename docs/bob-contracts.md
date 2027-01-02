# The bob contracts sase-bob reads

sase-bob talks to the Bob vault only through `bob agents … -f json` and
`bob questions answer … -f json`, via
`bob_sase.bob_client.BobClient`. This page lists the fields sase-bob reads from each
answer. bob-cli documents the full contracts in its `docs/reference/json-outputs.md`.

## Framing

- JSON is on stdout and chatter on stderr, as in every bob JSON output.
- Every answer is an object with an integer `schema_version`. sase-bob checks it
  against `bob_sase.bob_client.CONTRACTS`:
  - A **newer** version than sase-bob understands raises `BobSchemaVersionError`, with
    a hint to update sase-bob.
  - An **older** version raises the same error, with a hint to update bob-cli to
    0.10.0 or newer (the first release to ship `bob agents bind`).
- A refusal is `{"ok": false, "schema_version": 1, "error": {"code", "message"}}` with
  a non-zero exit, and raises `BobCommandError` carrying bob's `error.code` and
  `error.message`. bob exits 3 on an `--expect` digest mismatch (`digest_mismatch`), 1
  on a transient problem (`stale_note`, `io_error`, `lock_busy`), and 2 on every other
  refusal: `invalid_locator`, `task_not_found`, `task_closed`, `agent_run_bound`,
  `agent_note_missing`, `state_regression`, `vault_missing`, ….
- A bob without the `agents` noun (clap's `unrecognized subcommand 'agents'`) raises
  `BobAgentsUnavailableError`. One without the `questions` noun raises
  `BobQuestionsUnavailableError`, and only `sase bob answer` can meet it.
- Fields sase-bob does not name below are kept in each model's `raw` mapping, so bob
  can add fields within a `schema_version` without breaking the bridge.

| Verb                   | Version | Writes | Envelope keys sase-bob reads           | Model            |
| ---------------------- | ------- | ------ | -------------------------------------- | ---------------- |
| `bob agents requests`  | 3 or 4  | no     | `requests[]`, `machines`, `agent_wait_labels[]`, `warnings[]` | `RequestsReport` |
| `… requests --task L`  | 3 or 4  | no     | `request`, `machines`, `warnings[]`    | `AgentRequest`   |
| `… requests --note N --line L` | 3 or 4 | no | `request`, `machines`, `warnings[]` | `AgentRequest` |
| `… requests --task L --image-index N --expect D` | 3 or 4 | no | `request`, `image`, `machines`, `warnings[]` | `RequestImage` |
| `… requests --task L --attachment-index N --expect D` | 3 or 4 | no | `request`, `attachment`, `machines`, `warnings[]` | `RequestAttachment` |
| `… requests --task L --mail` | 3 or 4 | no | `mail[]` | `MailEntry` |
| `bob agents list`      | 1       | no     | `agents[]`, `warnings[]`               | `AgentList`      |
| `bob agents show`      | 1       | no     | `agent_note`                           | `AgentNote`      |
| `bob agents bind`      | 1       | yes    | top level + `agent_note`               | `BindResult`     |
| `bob agents update`    | 1       | yes    | top level + `agent_note`               | `UpdateResult`   |
| `bob agents anchor`    | 1       | yes    | top level                              | `AnchorResult`   |
| `bob agents place`     | 1       | yes    | top level                              | `PlaceResult`    |
| `bob agents refuse`    | 1       | yes    | top level                              | `RefuseResult`   |
| `bob questions answer` | 1       | yes    | top level + `question`                 | `AnswerResult`   |

`bob vault-sync status --json` has no `schema_version`. sase-bob reads three of its fields:

- `last_success_at`, to tell when a [tag](dispatch.md#intake), a
  [canceled](dispatch.md#canceled-tasks) task, or an [edited](dispatch.md#live-updates) one
  has settled. Bob stamps a sync that had nothing to do at its end, so `duration_ms` is taken
  off: a sync never reads as later than it began.
- `agent_task_marker.touched_at`, the last time that a sync brought in a change to an agent's
  task. It says when a tag [came to this machine](dispatch.md#start-times). The
  [short lane](dispatch.md#the-short-lane) watches the file itself.

A missing verb, field, or offset means that bob cannot say.

### Requests `schema_version` 3, `sase_block`, and `machine`

`bob agents requests` answers `schema_version: 3`: every request still carries a
structured `sase_block` for that task's direct `sase` fence, plus a `machine` object,
and the envelope carries a top-level `machines` record. [Version 4](#waits) has all of
that and says what each task waits for. sase-bob reads only these two
(`CONTRACTS["agents requests"].supported == (3, 4)`) and fails closed before
any write:

- A missing `schema_version`, or any version other than 3 and 4 (including 0, 1, 2, and
  future versions), raises `BobSchemaVersionError` on the collection, `--task`,
  `--note` / `--line`, `--image-index`, and `--attachment-index` paths. A missing or
  `null` `sase_block` raises `BobContractError`; it is never decoded as an absent
  recipe. Unit tests may still parse a request dict with
  `AgentRequest.from_json(..., schema_version=2)` (implicit owner, no `machine`).
- `sase_block.state` is `absent`, `present`, or `invalid`. `present` carries
  exact `text`, a one-based `line`, and `revision: "sha256:<64 hex>"`; sase-bob
  recomputes the SHA-256 over the UTF-8 text (`models.sase_block_digest`) and refuses a
  mismatch. One present block has empty `text`: a fence that names a machine and holds
  no recipe (`sase @apollo` over an empty body, with `machine.source: "block"`).
  sase-bob reads it as `absent`, so the task runs like plain `#agent` on that machine.
  Empty text from a fence that names no machine is refused. `invalid` carries no text or
  revision and at least one `{code, line, message}` diagnostic (`unclosed_sase_block`,
  `duplicate_sase_block`, `ambiguous_sase_block_indent`). `absent` carries nothing.
- The block text is vault text: it stays out of `repr` and out of every error message.

`sase bob doctor` errors while bob still answers `schema_version: 1` or `2` (it cannot
report machines) and reports whether the installed sase has
`sase.macro.sase_block.analyze_sase_block`. Doctor also errors when intake is on and
this host is missing from `machines.configured` (an empty `configured` list is a
one-machine world and does not fail).

`tests/fixtures/bob/agents_requests_v2.json` is a genuine recording of a debug bob
(`tools/record_bob_fixtures.py --only agents_requests_v2`) with one task per state.
It shows the wire exactly: a present `text` is the fence interior after Bob's
structural dedent with the single framing newline before the closing fence removed
(deeper indents, blank lines, and trailing spaces stay), and Bob frames the block
bytes into both `digest` and `intent_digest`, so a block-owning task hashes
differently from the same task without one.

Real-binary coverage for the v2 envelope lives in
`tests/e2e/test_real_sase_blocks.py` (driver mode `sase_blocks`), which dispatches
modifier, plan, research-swarm, and planning-swarm blocks against debug bob and the
real source sase, asserts Bob's exact payloads and digests and fail-closed refusals,
and matches each private recipe to its exact v2 `sase_block.text` leaf, the only
place a strict privacy scan allows its marker.

`anchor`, `place`, `refuse`, and `bind` in [claim mode](#claims) are the dispatch writes.
sase-bob always passes `--origin dispatch`, so bob checks this host first. It refuses
with `not_writer` (exit 2) when the host is not in `agents.machines` or the default
machine (`agents.writer`) is unset, and with `wrong_machine` when another machine owns
the task. With no `agents.machines`, `agents.writer` is the only machine.
`anchor`, `place`, and `refuse` live in `bob_client.DISPATCH_CONTRACTS`, apart from `CONTRACTS`,
so `status` and `doctor` keep judging a bob by the verbs every host needs. A claim is a
`bind`, so it shares that verb's contract.

`sase bob status` and `sase bob doctor` never call a write verb. The `#bob` macro
([macro.md](macro.md)) calls `requests --task`, `bind`, and `update`. Of the bridge
commands ([commands.md](commands.md)), `sase bob bind` calls `bind` (and `update` for
an agent that already finished), `sase bob refresh` calls `list` and `update`, and
`sase bob scan --dry-run` calls only `requests`. `sase bob answer` calls `show` and
`questions answer`, and `sase bob mail` calls `show` and `requests --task --mail`. The
answer's write works on any machine, because bob ties no answer to a
writer; its contract is in `bob_client.QUESTION_CONTRACTS`, apart from the others for the
same reason. The dispatch tick's intake
([dispatch.md](dispatch.md#intake)) calls `requests` (and `requests --task` to tell a
restored line from a twin), `anchor`, `place`, and `refuse`; the tick calls `list` for the
review count in its source report. Its
draft and claim stages ([dispatch.md](dispatch.md#draft-and-claim)) call
`requests --task` (to re-check the anchored line before each write) and `bind` in claim
mode.

### Waits

A link whose label is in bob's `relations.agent_wait_labels` keeps the task's agent
[waiting](dispatch.md#waiting-for-another-task) until the linked task has landed. While that
list holds any label, bob answers at `schema_version: 4`, so a sase-bob that does not know
waits stops and launches nothing early. Every request then has `waits_for[]`, with one entry
for each such link (`models.TaskWait`):

| Key       | Meaning                                                                        |
| --------- | ------------------------------------------------------------------------------ |
| `label`   | the link's label, as in bob's config                                           |
| `state`   | `finished`, `waiting`, `not_started`, `needs_you`, or `refused`                |
| `reason`  | why, as a code such as `agent_active`                                          |
| `locator` | the judged task, or `null` when the link finds none                            |
| `title`   | its title, or the link as written                                              |
| `through` | the locators of the replaced tasks between the link and the judged one         |

- bob [judges](https://github.com/bobs-org/bob-cli/blob/master/docs/task-relations.md#24-agent-wait-labels)
  the linked task, and nothing here does so again. The task may start when every `state` is
  `finished`.
- At version 4, a missing or `null` `waits_for` and an unknown `state` raise
  `BobContractError`. An unknown `reason` is kept: it only changes the wording.
- The top level of every answer, at 3 or 4, has `agent_wait_labels[]`. A bob without that key
  ignores the setting and would let a waiting task start at once, which `sase bob doctor`
  warns about.
- A list with a mistake makes every `requests` call exit 2 with `agent_wait_labels_invalid`.
  This says nothing about any one task, so no task is taken for gone.

### Logged runs of a task

Every request, at any version, has `logged_runs[]`: the runs that a person filed in the
task's Agent Log, newest first (`models.LoggedRun`). Bob reads them from the vault, so they
are the same on every machine. A bob without the key logs no runs, and the list is empty.

| Key | Meaning |
| --- | ------- |
| `stem`, `path`, `agent` | the agent note, and the agent's name |
| `bead`, `project`, `visibility` | the run's bead, or `null` for one started by hand, its project, and how public it was |
| `owner` | the machine that [settles the run](dispatch.md#logged-runs) |
| `logged_at`, `log_settled_at` | when it was logged, and when its owner said that nothing of it is left, or `null` |
| `state`, `logged_state` | the note's state now, and the one it had when it was logged |
| `outcome`, `summary`, `verify`, `evidence[]` | what the run returned; each evidence item has its `text` and its `link` (`status`, `url`, `label`, `project`) or `null` |
| `entry` | `false` for a run that is not settled and whose log entry is gone |

A run without `log_settled_at` [holds the next one](dispatch.md#the-next-run-on-a-task). One
with it, and with its entry, does what the 🤖 link on the line did.

## Request records (`requests`)

One object per live task carrying `#agent` or a retired tag that needs a refusal.
`requests --task L` answers one such object under `request`, whatever locator form `L`
takes (`note:block-id`, `[[note#^block-id]]`, `note#^block-id`, or a stable key).
The retired values remain in `mode` only as refusal signals; they never select a live
dispatch mode.

- **Required:** `locator` (the stable task key, `path#^id` or `path@hex8`), `digest`,
  `lane`, `residence`, and `snapshot.title`.
- **Optional:**
  - `block_id`, `line`;
  - `blocked_reason`;
  - `eligible` (defaults to "no `blocked_reason`");
  - `mode` (`agent | agent_plan | agent_research | null`);
  - `parent_chain[]`: `stem`, `path`, `kind`, `project_name_aliases[]`,
    `sase_project`, and [`agent_instructions`](#inherited-instructions);
  - `snapshot.reqs[]`: `{n, path, depth, state, text}` (bare strings also accepted);
  - `snapshot.notes[]`: `{stamp, signer, depth, text}` (bare strings also accepted);
  - `snapshot.images[]` (legacy vault-relative paths). These paths never cross into a
    bead; mirror bytes use the guarded attachment read below;
  - `flags`: `gmail`, `recurring`, `prj_line`. `gmail` marks a task that links a
    [saved email](https://github.com/bobs-org/bob-cli/blob/main/docs/agents.md#email-reads).
    It adds the [email rules](dispatch.md#email-tasks) to the worker's instructions, and
    keeps the task out of every project that is not private;
  - `agent_links[]`: objects with `target` (also `stem` and `alias`);
  - `todo_count`: how many unfinished
    [TODOs](https://github.com/bobs-org/bob-cli/blob/main/docs/task-todos.md) the task
    has. It only [words the worker's instructions](dispatch.md#draft). A missing value,
    or anything but a nonnegative integer, reads as 0 and never refuses the answer, so
    an older bob still works. sase-bob ignores the `todos[]` that bob sends with it;
  - `question`: `{state, signer, stamp, digest}` when the task is a
    [question](https://github.com/bobs-org/bob-cli/blob/main/docs/questions.md#requests),
    else null. It never holds the answer's text. It
    [marks the bead](dispatch.md#question-beads) at draft, and tells harvest whether the
    question has an answer: every `state` except `unanswered` does. An older bob does not
    send it, and then every task is an ordinary one. Any other shape is refused;
  - the dispatch identity fields, which intake requires (a bob without them is too old
    for dispatch, and intake refuses to run):
    - `occurrence`: the 0-based index among the note's identical task lines (twins);
    - `note_revision`: 16 hex of SHA-256 over the residence note's bytes;
    - `intent_digest`: `digest` without managed `⚠️ AGENT:` rows, the line's own block
      ID, and agent links, so anchoring, binding, and refusal rows never change it;
  - `machine`: `{name, source: "block"|"default", known, owner, owned}` — the owning
    machine for this request. `source` is `block` when the recipe named a machine,
    else `default`. `owned` is true when `owner` is this host. A block that says
    `sase @auto` adds `auto: true`, with `name: "auto"`, `known: false`, and the default
    machine as `owner`. Its machine is [yet to be picked](#machine-picks). Without the key,
    `auto` is false.

The envelope also carries `machines`: `{current_host, default, configured: [names]}`.
`current_host` is the machine's [name](dispatch.md#the-tick), or its hostname when bob
does not know the computer.
Intake, draft, claim, and the launch gate skip or drop a request this host does not
own. Scan refuses `wrong_machine` (owned elsewhere) and `unknown_sase_machine`
(named but not in `configured`, and not `auto`).

### Machine picks

[Intake](dispatch.md#picking-the-machine) calls
`bob agents place --task L --expect D --origin dispatch` for a settled `sase @auto` task
that nothing holds. `D` is the record's `intent_digest`. `PlaceResult` reads:

| Field | Meaning |
| --- | --- |
| `changed` | the block got its machine now; false when it named one already |
| `queued` | the name waits in bob's note queue; bob's reads have it at once |
| `locator`, `machine` | the task, and the machine its block names now |
| `intent_digest` | the digest with that name, which the next `requests` reports |

bob also sends `machine_pick`, with the reason of the pick. sase-bob leaves it in `raw`. Of the
refusals, `capacity_pacing_excluded`, `wrong_machine`, and `not_writer` have a meaning of
their own. A bob without `place` never sends `auto: true`.

### Task mirrors

Dispatch, redo, claim, and the local `#bob` prompt share one renderer.
Four additive schema-2 fields on `snapshot` supply the task body.

| Field | What the renderer reads |
| --- | --- |
| `title_parts[]` | Ordered `text`, `link`, `url`, and `embed` parts. An embed references a 1-based attachment number. |
| `rows[]` | Authored rows in document order. Each carries `id`, `parent`, `depth`, and a role. Requirements, notes, drawers, checklists, continuations and subtask stubs use inline parts. Code carries `info` and `text`. |
| `attachments[]` | One entry per distinct target with `n`, `kind`, `ext`, `status`, `owners`, and optional `path` and `size_bytes`. |
| `metadata` | Type, priority, created, scheduled, start and due dates, and authored tags. Only populated fields appear. |
| `relations[]` | Managed Depends-On, Blocks, Links, and Linked-from lines. Each entry has `kind`, `origin` (`authored` or `generated`), and `targets[]` (display plus the same facts as an inline link target, and optional `label`, `label_description`, `default_label` and `mention`, which [say how the tasks are linked](#linked-tasks)). Optional: older snapshots without the field stay mirror-capable. An unknown kind or origin holds the request. |

`AgentRequest.mirror_capable` requires the four core fields and known row roles,
requirement states, part types, link target kinds, attachment kinds and statuses.
When `relations` is present, every entry must use a known kind and origin. Older
responses still parse for other operations. A missing or unrecognized
projection holds the mirror as `media_capability`. The same hold protects
against dangling parent or embed references, inconsistent owners, and empty
notes. The bridge never reconstructs the body from legacy `reqs` or `notes`.

The quoted title and requirements are unabridged. Only the compact bead title
has a 160-character limit, and an email task whose title is only links gets
[a title of its own](dispatch.md#email-tasks). After the title, a bead mirror adds
`Task: <locator> · in <residence stem> ‹ <ancestor stems…>` unless the task
chain is in `private_sources`. Pending requirements retain their paths, birth
minutes and nested notes. Each met, moot, dropped, carried or excluded
requirement gets a marked line under **Retired requirements**. Task notes
retain source order, and [each drawer is a section](#sections-of-a-task). The direct
SASE block stays separate from these rows.

Beads keep inline link display text, with one exception. Bob labels a link that has no
alias with its note's name, which does not say which task inside that note it means. Such
a link shows the task's title instead, as `“title”`, when
[this bead may show that task](#linked-tasks). An alias Bryan wrote always wins. A shown
task that has a bead is followed by `(bead:<id>)` either way. A link to a confirmed
research report [says where the report is](#linked-research-reports).

Vetted `https://` URLs (no userinfo, not an IP literal,
not `localhost` / `*.local` / `*.ts.net`, no credential-like query keys) are
kept as `display <url>`. Other URLs keep display plus `[link withheld]`. A
target whose `chain_stems` meets `private_sources`, or whose `mail` is true,
becomes `[private link]`. `missing` and `ambiguous` targets keep display. Inline
links always keep these placeholders, because each one marks a gap in a sentence.

Managed lines never enter the mirror text. They become rows of the bead's
[Linked Tasks section](#the-linked-tasks-section).

`mirror.RENDERER_VERSION` names the shape of this text. Raise it with any change that
makes the same task render differently. `tests/test_mirror.py` fails until you do, because
a bead keeps the old text and the difference would otherwise look like Bryan's edit.
Version 2 gave each drawer a section of its own. A task without drawers has the same text
and the same digest in both versions. Version 3 says where a linked report is. The digest
leaves those words out, so it is the same in versions 2 and 3.

#### Sections of a task

Below the title, the text has one section per heading. A drawer stands beside the
requirements, on beads and in the `#bob` prompt alike:

```text
Line up the badges
Task: project.md#^item · in project
Created: 2026-12-26

Requirements:
1. [ ] Move the chip

Notes:
- Think hard about the layout

The Goal:
- All of the badges have one color
- They fit on one line
```

| Case | Result |
| --- | --- |
| Order | Requirements, Retired requirements, Notes, then the other drawers in document order |
| A drawer (`role: "drawer"`) | its title and a colon, with its rows one level further left |
| A Notes drawer, in any capitalization | joins the loose notes under `Notes:`, in document order |
| Loose rows after another drawer | stay under `Notes:` |
| Two drawers whose `name` differs only in case or spacing, which bob counts as one | one section, with the first spelling |
| A drawer called like one of the first two sections | `Requirements (drawer):` or `Retired requirements (drawer):` |
| Two drawers whose titles read the same, as two hidden links do | both stay, and the later one gets ` (drawer)`, or ` (drawer 2)` and so on |
| A drawer without rows | its heading alone |
| Prose that goes on with the drawer's own line | a line of its own in the section |

A title gets the same protection as any other row. The raw `name` only decides which
drawers are one, and never leaves the renderer.

`MirrorRender.parts` holds the same sections as data, and `text` is made of them.
[`sase bob mirror -f json`](commands.md) prints them in the shape that a bead's section has
in `sase bead read <id> -f json`. The first part has only a `text`, and each later one has a
`heading` too:

```json
[
  { "text": "Line up the badges\nTask: project.md#^item · in project\nCreated: 2026-12-26" },
  { "heading": "Requirements", "text": "1. [ ] Move the chip" }
]
```

**Reading the text back.** A bead stores only the text. Two readers split it: sase, because
the [`bob_task` field](dispatch.md#the-bob-task-type) is marked `headed`, and
`bob_sase.asks`. Both follow these rules, so change them together:

- The first line is the title, whatever it looks like.
- Outside a code block, a line right after a blank one is a heading if it starts in the
  first column and ends in a colon. Exactly one colon is taken off. A heading may start with
  backticks.
- What stands before the first heading is the first part.
- A code block ends at a line that has the indent of its first line and then only
  backticks: at least three, and more than any run between the two lines. The first line
  starts with as many. Any more there belong to the language.
- A line that no other line closes is prose.
- Some lines can be read in several ways, because prose can start with backticks, a language
  can hold them, and code can hold a fence itself. The reading that leaves the fewest fences
  without a partner counts, and of two such readings, the one with the longer fence. A line
  with more backticks after its first run needs no partner.
- A line on which a run as long as the first one follows may start with a code span, as in
  `` ```make``` runs it ``. It may also open a block with such a language, as in
  `` ```foo```bar ``. It opens one only when that leaves fewer fences without a partner. If
  both readings leave as many, it is prose.

#### Comparing two versions of a task

`bob_sase.asks` reads the `bob_task` text on a bead back into its parts, compares it with a
newer render of the same task, and writes the note that tells the bead's agent what changed.
It does no IO. [Live updates](dispatch.md#live-updates) call it on each full tick, when that
switch is on.

`compare_asks(old, new)` sorts every difference into one of three groups:

| Difference | `update`: new text on the bead | `remind`: a note too |
| --- | --- | --- |
| Title, requirement, note, checklist item, code, subtask, section or file added, reworded or removed | yes | yes |
| Requirement met, dropped or carried, checklist item checked, subtask closed | yes | yes |
| Note signed by one of the bead's own agents, with the unsigned rows that came with it | yes | no |
| Date, priority, type, tag, lane, block ID, or the note the task lives in | no | no |
| A row that only moved, a note's stamp, a code block's language | no | no |
| Another task's new title or bead ID, shown in a link (`task_links`) | no | no |
| Where a linked report is, or its title: the words came, went, or changed | no | no |
| A link that leads to another report now | yes | yes |

- **When neither is set,** the texts can still differ. That difference waits for the next
  real change.
- **What counts as reworded.** Requirements and notes pair by birth minute first, then by
  equal text, and then, if one of them has no minute, by likeness (half their words). A
  requirement without a minute also pairs with the one that has its number. Anything else is
  a removal and an addition.
- **Whose note it is.** Bob signs as `<machine>.<agent>`, and `own_agents` holds the agents'
  names with or without the machine. An unsigned row added later under an agent's note is a
  reply, so it reminds.
- **Rows in a drawer.** The note says where: `+ Note in “The Goal”: …`. A drawer that comes,
  goes, or gets another title is a `Section`. Rows under the three headings that the renderer
  names itself carry no name.
- **Which of two twins.** When a row matches several others equally well, the one in the same
  drawer is taken, even if that drawer was renamed.
- **Which report a link means.** Its saved path decides, even when the lookup failed this
  time. A renamed project is no change, and neither is a report that went from its words to
  `[private link]` or back. Two projects can have a report at the same path, so a new
  project name and a new title together count as another report. With an alias there is no
  title to compare, and such a switch goes unnoticed.
- **Text in another shape,** as from a much older renderer or with a heading that comes twice,
  is compared as a whole. The note then says only that the text was replaced.

`update_note` writes additions, then rewordings, then removals, each in task order:

````text
Bob task updated

```text
+ Requirement 3: Show the old and the new value when a field changes.
~ Requirement 1
    was: Make launches fast
    now: Make launches start within 90 seconds of the tag
- Note: Try polling first
```

The Bob Task section is the current version.
````

It shows whole changes up to 20 lines, then `and N more`, and up to 6 lines of code on each
side. The fence is longer than any backtick run inside it. New files follow the last line as
`@attachment:` references. If the text names a report and nothing has told the agent how to
open one, [live updates](dispatch.md#live-updates) end the note with the
[reading rule](dispatch.md#linked-tasks). An epic has no such section, so `note_for_epic` names the bead:
`The Bob Task section of <bead> is the current version.`

#### Linked tasks

Each draft, redo, and claim reads the tasks that its task links to, on a managed line or
inside its text. It names them in the bead's Linked Tasks section, and records a SASE
link to each one's bead. `sase bob mirror` reads them too, so its preview shows the same
rows, titles, bead IDs, and files. Only direct links reach the bead's section and SASE
links. A [copy](#copies-of-linked-tasks) can follow the task's own links further inside
that file. A link that Bryan adds
[after dispatch](#links-added-after-dispatch) reaches the bead too.

**How they are linked.** The task that holds the link is on the left. When several links
join the same two tasks, the first row here that matches speaks for them:

| Link | Reads as |
| --- | --- |
| Links or Linked-from line with a `label` | `A — <label> → B`, then `label_description` |
| Depends-On or Blocks line | `A — depends on → B` |
| Links or Linked-from line without a label | `A — links to → B` |
| Inside the text, or a managed line with `mention: true` | `A — mentions → B` |

An older bob sends none of the label fields, so its managed links read as
`links to`. A value of the wrong type reads as absent.

**Whose bead.** The bridge looks up the current task's agent links in `bob agents list`,
whichever machine claimed it. It follows `next` to the newest generation. The local
ledger answers for a task drafted moments ago, which has no agent note yet. A
linked task without a bead gets a row but no link, and
[a copy](#copies-of-linked-tasks) when it has rows, media, or a further task to name.
When the list fails, a public bead hides tasks with agent notes because their beads
might be private.

**What a bead may show.** Only a task that could have been dispatched to the bead's own
project:

1. It passes the same exposure checks as the bead's own task, against the visibility the
   bead was reserved for. A private bead can therefore show any task.
2. On a public bead, it must itself route to one project whose bead store is public,
   both by its notes and by its own `sase` block.
3. On a public bead, a linked bead stays hidden unless its agent note says
   `visibility: public`.

A hidden task is counted and never named: its link keeps only the text Bob displays for
it. Links in [inherited instructions](#inherited-instructions) follow the same rules. They
show a bead ID only when the task itself links to that task too, and never a title.

**The SASE link.** It has origin `derived`. Its reason names both beads, because SASE
shows one reason on both, and is cut to 240 characters without cutting an ID:

```text
sase-24k — implemented by → sase-24m · The right task builds what the left one asks for.
```

| Label | Stored as |
| --- | --- |
| `A — implemented by → B` | B `implements` A |
| `A — superseded by → B` | B `supersedes` A |
| Anything else | `related` |

- The bridge writes only to the bead's own store. When the other bead lives in another
  one and would have to hold the link, this bead gets `related` with the same words.
- It never changes an existing link. If either bead already links to the other with a
  `manual`, `migrated`, or `derived` link, nothing is written. For a bead in another
  store, only this bead's own links are checked.
- An ID with this store's own prefix that the store does not have is skipped.
- When another machine publishes the new bead's ID first, SASE renames the bead on its
  first push. The bridge then removes the links it wrote with the old ID and writes them
  again with the new one, in a second commit and push. Links of the bead that won the ID
  stay as they are. A link that cannot be written again is left to
  [the late check](dispatch.md#late-links).

**Never in the way.** A linked task never holds or fails its bead. A task that cannot be
read, or whose label holds a raw link, is only counted. One bead reads at most 20 linked
tasks, and one pass spends at most 30 seconds on them. `bob_sase.linked_tasks.enabled:
false` reads none: no links are written, there is no section, nothing is copied, and links in
the text keep only what Bob displays.

##### The Linked Tasks section

The bead's `linked_tasks` field holds one row per linked task: how it is linked, the
label's sentence if it has one, then its lane, and its bead or the file that copies it.
Managed lines come first, then links inside the text, then notes, then counts of what was
left out:

```text
Other tasks, for context. They are not part of this one.

this task — mentions → “Start requiring that all task relation labels have a description!”
  in progress · bead:bob-cli-15m

“Show label sentences on hover” — implemented by → this task
  The other task does everything it asked for.
  done

“Group links by label” — extended by → this task
  Its own work is done; the other task takes it further.
  ready · snapshot: linked-group-links.md

this task — links to → release_plan (note)

1 more linked task is private and is not shown.
```

- **Titles** come from the bead renderer, never from Bob's raw `title`. They are cut to 160
  characters. Links inside a title keep what Bob displays, because those tasks are a second
  step away. Link syntax that links nothing is reworded (`[[` becomes `[ [`), and an email
  task whose title is only links is named by its block ID.
- **Whole notes** on a managed line get a plain row with the note's name, or its alias. A
  private, `missing`, or `ambiguous` target does not, and neither does a heading or a block
  that is no task.
- **Counts** say how many tasks failed the rules above, could not be read, or were past the
  limit. A row that still holds a raw link counts as one that could not be read.
- **Nothing to show, no section.** Then the bead has no field and no worker line about it.
- **The mirror digest ignores linked tasks.** It covers the task's text with every link as
  Bob displays it, so renaming a linked task, or giving it a bead, never changes the digest.

##### Approved plans on linked tasks

A row can name the linked task's approved plans after its bead ID. For another
project it also gives the project's display name.

```text
this task — mentions → “Check the cache lifetime”
  in progress · bead:atlas-42 · approved plan:202612/cache.md

this task — depends on → “Publish the handbook”
  ready · bead:dale-7 · approved plan in dale · plan:202612/edit.md, plan:202612/print.md
```

- The bridge first gathers the direct rows. With the time left it resolves each
  visible bead ID to one project and reads that project's bead store once per pass.
  Only an incoming, derived `implements` link from a plan with the reason
  `approved plan for this task` counts. An ambiguous ID, failed read or timeout
  leaves the existing row intact.
- Even a filename can be private. For a public or possibly public destination,
  the bridge must freshly confirm that the bead's own project has a public plans
  store, even if the task now routes elsewhere. It sorts the safe, distinct
  references, shows up to three and counts any others as `+N more`. Titles and
  goals stay off the row.
- References stay out of the task text, copied files, mirror digest and bead links.
  A later approval alone never changes the row or sends a note. A redo checks
  again. When a row shows a bead, the [worker instructions](dispatch.md#linked-tasks)
  explain how to check the bead for plans and research before recommending or planning
  related work.

##### Linked research reports

Bob can include a `report` object on a link to an agent report's note or its reading
task. Both links count as one of the 20 targets. The strongest link supplies the label.
The reading task still has to pass all the checks above and keeps its bead or snapshot.
Even a note mentioned only in the task text gets a row. Embeds do not count.

When the report is confirmed, its project and reference take the place of the lane.
A note uses the report title. For example, a link to a reading task might appear as

```text
this task — mentions → “How long the cache lasts”
  report in atlas · research:202611/cache_age/cache_age.md · bead:atlas-42
```

A link to the same report inside the task's own text says it too:

```text
- Check “Where the cache goes stale” (report in atlas · research:202611/cache_age/cache_age.md) first.
```

- **In the text.** Only a report that has such a row gets these words, so the rules below
  hold for both. A link to the note shows the report's title in place of a bare note name,
  as a link to a task does. Bryan's alias stays. The words stand before any `(bead:<id>)`.
  The bead's own title leaves them out, and so do inherited instructions and copied tasks.
- **Source.** The saved `repo.remote` must identify exactly one `research` sidecar
  in `sase repo list`. The bridge matches GitHub owner and repository without regard
  to case and checks `nameWithOwner` for a rename if needed. It never searches by
  filename. A single `sase artifact resolve` batch checks the saved `repo.path` for
  each project, including reports in copied tasks. Only `linked` with the expected
  project key and reference counts. The bridge caches confirmations for this pass.
- **Availability.** The batch gets up to 10 seconds within the 30-second read budget.
  A missing address, failed check, or reader without `-p` leaves an ordinary row.
  Older Bob versions without `report` retain the usual task and note behavior.
- **Privacy.** On a public bead, a saved repository must be known public. A private
  or unknown one adds to the private count and its inline label becomes
  `[private link]`. A private bead can name another project's private report.
  Neither the saved commit nor the contents of the report go on the bead.
- **Authorship.** A report by this generation's worker, lead or clan gets no row
  and no count. A bead ID in the author's name must occupy whole segments separated
  by `.` or `--`. With no author, only an incoming link captured after dispatch is
  presumed to be this bead's work, and only if it has no label or the one that Bob gives
  new reports itself (`default_label`). A redo may name the earlier report.
- **Later links.** A new report waits while an agent runs. Before or after the run
  it goes into the usual note. If the draft lacked the reading rule, the note puts
  it after the quoted rows. The ledger uses a digest to recognize the same report
  through either link without storing its title or path. If a
  [live update](dispatch.md#live-updates) told the agent about the report first, no other
  note follows.

##### Copies of linked tasks

A direct link to a task without a bead gets a file when the task has rows or media.
A title alone also gets a file if it can name a further task. The row names the file
as `snapshot: linked-<block-id>.md`. A number distinguishes tasks with the same ID
(`linked-beds-2.md`).

For the design background, see [why further tasks share a file and the walk stops at beads](https://github.com/bugyi-life/dev--research/blob/main/202612/recursive_task_snapshots/recursive_task_snapshots__final.md).

```text
Context only. This is a copy of another task and may be out of date.
Tasks it links to are copied below, marked §.

Review the card layout
Task: theme.md#^layout · in theme
Created: 2026-12-20

Requirements:
1. [ ] Use the spacing in “Spacing guide” (bead:design-9)

Links:
- mentions → “Spacing guide”
  done · bead:design-9
- depends on → “Check contrast in dark mode”
  ready · copied below as §1

---

§1 · Check contrast in dark mode
Task: theme.md#^contrast · in theme
Created: 2026-12-21

Requirements:
1. [ ] Compare the two disabled states

Links:
- superseded by → “Audit every disabled state”
  in progress · bead:design-14

1 more linked task is private and is not shown.
```

Each task reads as its own bead would. Media get names such as `image-1.png (not copied)`.
A missing file doesn't prevent a copy. A link in the text can name the other task and
its bead. When there are no outgoing links, the copy keeps the original text. The second
line of the introduction appears only when there are numbered sections.

**Which links appear.** Inside a file, follow only Depends-On, Links, and mentions in
the task's title or rows. Ignore Blocks and Linked-from before choosing the strongest
link. Skip the bead's own task entirely. The list uses the first free heading starting
with `Links` and leaves out label descriptions. A whole note on the Links line gets
a plain row such as `- links to → release_plan (note)` if the note may be shown.

**How far to follow.** Visit tasks breadth first, once per file. Each task has its own
rows and counts. The same privacy checks apply at every step. A hidden task counts as
private, its link in the text keeps only what Bob displays, and the walk stops there.
A bead or a research report also ends that path. The label `recurred from` shows the previous occurrence
without copying it or following the chain back through older occurrences.

| After the lane | Meaning |
| --- | --- |
| `bead:design-9` | The task has a bead. |
| `copied below as §1` | The task has rows, media, or further tasks, and this row first names its section. |
| `see §1` | An earlier row already named this section. |
| `see top of this file` | The link leads back to the task this file copies. |
| `not copied` | The task has more to say but no section here. |
| No ending | The title and lane tell the whole story. |

**Limits and recovery**

- Direct links get the first of the 20 reads per bead. Further reads get up to 10 seconds
  per pass, within the 30 seconds for all reads. A failed or timed-out read counts as
  unreadable. Links past the read limit get a separate count.
- A bead can have 8 copies. Tasks with rows or media have first choice. If their file
  cannot be attached, their row says `not copied`. A title-only task without a file
  keeps just its lane.
- Each file can hold 32 KB. A section containing a raw link is left out, along with
  sections reachable only through it. An oversized copy loses its last sections first.
  Rows point only to sections that remain. If the file still fails these checks, the
  bridge tries the original task text alone for a task with rows or media.
- The files have the bead store's audience and pass the same secret scan as the task's
  own files. If the store refuses an expanded copy during preparation, the original
  copy gets one try through the same scan. An upload failure ends the attempt.
- Files go up just before bead creation, after the task's own files. One pass spends up
  to 30 seconds uploading copies. A row names only a confirmed file. A separate note in
  the creation commit attaches the files. Its first line is always `Linked tasks copied
  from Bob, for context.` If the store refuses that note, a plain one says to ignore
  the names.
- A retry compares only the task's own files. A linked task that changed since a crash
  never holds the request. Live edits leave copies alone. A redo makes new ones.
- An older sase without section fields gets no files.

##### Links added after dispatch

[Harvest](dispatch.md#late-links) reads each dispatched task again, once an hour, until 3 days
after its run ended. It only adds. It never edits or removes a link, a row, or a file.

| New link | While the agent runs | Before or after the run |
| --- | --- | --- |
| The linked task has a bead | adds the bead link | adds the bead link |
| It has no bead | waits | adds one note that names every such task, with their copies |

Nothing makes an agent read a new bead link. A new note does, because
[running agents follow the live bead](https://github.com/sase-org/sase/blob/master/sase/memory/decisions/live-bead-not-snapshot.md),
so a linked task without a bead waits until the run is over.

The note says what the section would have said:

````text
Linked since dispatch, for context.

```text
Other tasks, for context. They are not part of this one.

“Group links by label” — extended by → this task
  Its own work is done; the other task takes it further.
  ready · snapshot: linked-group-links.md
```

@attachment:linked-group-links.md
````

- **The same rules apply.** A linked task passes the privacy rule above, and a file the
  limits. The 20 tasks and 8 files are per bead, counting what it was drafted with. A new
  file never takes the name of an earlier one.
- **A bead that comes later** adds the bead link. The earlier row and copy stay.
- **Archived and moved tasks** are followed by their block ID, so neither counts as new. When
  the agent note still gives a task's old address, the check also looks in `done/`.
- **A task the bead could not show before** counts as new once it can, for example one that
  Bob could not read at dispatch.
- **A bead without a record of its rows gets bead links only.** That is one drafted before
  this check existed, while linked tasks were off, or adopted after a crash.
- **The note has origin `bridge`**, because Bryan made the change in Bob. A bead that an agent
  has taken in the meantime gets none.
- **Nothing is written twice**, even when a check is interrupted. A write that fails is tried
  again an hour later.

#### Media and holds

Remote media and embedded notes get labelled placeholders. The local prompt can
show raw locators and read-only attachment paths, but a target whose `mail` is true
becomes `[private link]` there too, because its label is an email's subject. The
renderer accounts for each row ID and attachment number as rendered, placeholdered, or
held. A hold stops the entire draft before export or upload.

| Reason | Cause |
| --- | --- |
| `attachment_not_found` | A target is missing or ambiguous. |
| `attachment_too_large` | A target exceeds Bob's export limit. |
| `attachment_unsupported` | A file, transclusion, remote target, or unsupported attachment kind cannot be imported. |

### Inherited instructions

An area or project note can set
[`agent_instructions`](https://github.com/bobs-org/bob-cli/blob/main/docs/agents.md#agent-instructions)
to tell every agent what to do on a task in that note or beneath it. bob reports it on
that note's `parent_chain[]` entry:

| Key | What sase-bob reads |
| --- | --- |
| `state` | `present` (then `items[]` is not empty) or `invalid` (then `diagnostics[]` is not empty). Any other mix is refused. |
| `items[].parts[]` | One line of text, in the same part shapes as `title_parts[]`. An embed or an unknown part holds the mirror as `media_capability`. |
| `diagnostics[]` | `{code, line, message}`: why bob cannot read the value. A message never quotes the note. |

A missing or null key means the note says nothing. An older bob never sends it, so every
bead is then exactly what it was before the property existed.

`mirror.render_instructions` turns the chain into one text for the bead:

```text
From dev:
- Check the relevant tests first.

From sase_bob:
- Explore the sase, bob-cli, and sase-bob repos before deciding on your plan.
```

- **Order.** The broadest note comes first. The nearest comes last and wins a conflict.
- **Links and text** get the same protection as the task's own lines, described above.
- **Words about links.** Harvest trips on `http://`, `file://`, `obsidian://`, `mailto:`,
  and `[[`, even in a sentence that links nothing. In an instruction they become `http`,
  `file`, `obsidian`, `mailto`, and `[ [`, so one note cannot stop all intake.
- **Private notes.** When any note in the chain is in `private_sources`, the `From …:`
  headings are left out, as the mirror's `Task:` line is.
- **Digests.** The text is not part of the mirror, its digest, or `intent_digest`, so
  editing a parent note never holds or flags the tasks beneath it.

[Dispatch](dispatch.md#inherited-instructions) says how a worker sees it, and what happens
when bob cannot read a value.

### Guarded attachment reads

Ordinary request records are byte-free. Task mirrors use `BobClient.request_attachment`
to opt into one indexed attachment from a targeted JSON request:

```bash
bob agents requests --task <locator> --attachment-index N --expect <digest> -f json
```

The answer keeps the ordinary `request` object and adds `attachment`:

- **Required:** `index` (the 1-based `snapshot.attachments[]` position), `kind`,
  `ext`, `note` (the residence
  note, used only to check identity), `positions[]`
  (`owner_kind` is `title`, `note`, `requirement`, or `checklist`;
  `owner_position` and `embed_position` are 1-based; `line` is the source
  line), `size`, `sha256` (64 hex), and standard `base64` bytes.
- sase-bob verifies the sibling request's digest, the index bounds, the
  residence note, decoded length, and content digest, then drops the bytes
  from repr, error payloads, and durable request fields. It streams one file
  per call and leaves media classification to SASE's verified importer.
- A bob whose `requests --help` does not list `--attachment-index` still
  serves text-only tasks. A task with attachments is held as
  `attachment_capability`, with a hint to update bob-cli. The failure names
  no vault path and includes no bytes.
- Images, video, audio, PDFs, and scan-clean text clips use this entrypoint.
  Remote media and embedded notes remain labelled placeholders. Identical
  bytes share one stored attachment; the initial note contains generated
  attachment references. Source paths and raw bytes stay out of the bead
  description, fields, ledger, and logs.
- Upload visibility follows the destination bead store for dispatch, redo,
  and claim. `bob_sase.allow_public: true` authorizes an eligible public
  destination; a private bead store remains private either way.

The legacy `--image-index` entrypoint remains image-only and strict for callers
that use it directly. Task mirrors use `--attachment-index` for every media kind.

### Email reads

`BobClient.request_mail` reads the saved emails that one task links:

```bash
bob agents requests --task <locator> --mail -f json
```

- **Required:** a `mail` list, and `path` in each entry.
- **Optional:** `title`, `sender`, `thread_id`, `updated`, `text`, and `error`
  (`{code, message}`). An entry with an `error` is an email bob could not read.

Only [`sase bob mail`](commands.md) calls it. An email's words stay out of `repr`, and
never enter a bead, a prompt, the ledger, or the macro journal.

`BobClient.mail_read_available` looks for `--mail` in the requests help. A bob with that
flag also marks every link form as `gmail`, and can accept a run on an email task. A
read on an older bob raises `BobMailUnavailableError`, with a hint to update bob-cli.

`requests` and both single-task reads put that answer on each `gmail` record as
`AgentRequest.mail_readable`. The client reads the help at most once, and never for a list
with no email task. The field is false anywhere else, including after a failed help read,
and a false value refuses the task.

## Agent notes (`list`, `show`, and `agent_note` in bind and update results)

- **Required:** `stem` and `state`.
- **Optional:** `path`, `agent`, `run`, `task`, `project`, `mode`, `origin`,
  `state_since`, `model`, `host`, `owner`, `owned`, `launched_at`, `ended_at`,
  `terminal`, `outcome`, `summary`, `verify`, `evidence` (a count), `evidence_items[]`,
  and `no_evidence`, plus a dispatch claim's `request` and `bead`, the sparse dispatch
  keys `size` (`xsmall`…`xlarge`), `visibility` (`private`|`public`), and `next` (the
  superseding generation's stem), the redo `change_request`
  (`{id, requested_at, feedback}`) when one is pending, `logged_at`, `log_settled_at`,
  and the keys of [task changes](#task-changes).

**States.** bob reserves `claimed`, `queued`, `held`, `running`, `needs_you`, `review`,
`review_thin`, `declined`, `failed`, `unknown`, `accepted`, and `dropped`.

- The first five mean the agent has not yet returned. `status` counts them as bound
  agents not yet returned.
- `doctor` warns about any state outside this list.

## Bind results

- **Required:** `task` (the bound task's locator) and `agent_note`.
- **Optional:** `changed` (false on an idempotent replay), `block_id`,
  `block_id_minted`, `lane_before`, `lane`, `lane_raised`, `digest`, `link`,
  `replaced` (the previously linked agent, if any), `work_log`, `note_created`,
  `adopted` (a manual bind adopted a dispatch claim's note), and `consumed_tags[]`.

The macro passes `--task`, `--agent`, `--expect` (the digest it just read), `--run`,
and, when known, `--model` and `--project`. bob picks the host (its hostname slug) and
the mode (from the task's family tag).

### Claims

The dispatch claim stage (`BobClient.claim`) binds in claim mode (redo passes
`--supersedes` for N+1):

```bash
bob agents bind --task <path#^id> --agent <bead> --run <request-id> \
  --state claimed --origin dispatch --request <request-id> --bead <bead> \
  --project <display name> --mode direct --expect <digest> \
  --size medium --visibility <private|public> [--supersedes <prior-stem>] -f json
```

- The bead ID is the agent name, and the request ID is the run. bob writes the note as
  `claimed` with `origin: dispatch`, `request`, and `bead`, and no `host` or
  `launched_at`. It consumes the tag, links `[[agents/<YYYY>/<bead>|🤖 <bead>]]`,
  raises the lane, and stamps one host-less Work Log pickup.
- `--expect` is the line's current `digest`, read with `requests --task` just before.
  A stale one exits 3 (`digest_mismatch`), **even on a retry**, so a retry re-reads it.
- An exact retry (same agent and request) answers `changed: false` and writes nothing.
  It finishes a task-line write a crash cut short, but it never re-consumes a tag
  restored next to its link.
- Another request for the same task and agent, or the same request with another bead,
  exits 2 (`request_conflict`).

## Update results

- **Required:** `agent_note`.
- **Optional:** `changed`, `state_before`, `state`, `stale_run`, and `events_added`.

The macro passes `--agent`, `--run`, `--state`, and, when the return block has them,
`--outcome`, `--summary`, `--verify`, `--evidence-json @file` (a list of strings or
evidence objects, or `{"no_evidence": "<reason>"}`), and `--event`. bob allows a
terminal state to move to another terminal state, and refuses a move back to an
active one (`state_regression`).

### Evidence links

Before every evidence write (dispatch harvest, the `#bob` macro post-step, and
`sase bob bind` / `refresh`), sase-bob asks the host's `sase artifact resolve`
to verify each string against the run's own project key and sends the verified
items as objects:

```json
{"text": "<agent text>", "link": {"url": "…", "status": "linked", "target": "document", "project": "demo"}}
```

Only a host-resolved URL that passes bob's policy becomes a link; the agent's
text stays first and inert, and bob alone chooses the rendered label:

| Resolver status | Sent as | bob renders |
| --- | --- | --- |
| `linked` | object | `· [open ↗](<url>)` |
| `linked_other` | object | `· [open in <project> ↗](<url>)` |
| `unverified` | object | `· [current ↗](<url>)` (document) or `· [unverified ↗](<url>)` (commit) |
| `missing` | object (no URL) | `` · `not found` `` |
| anything else (`local_only`, `text`, …) | plain string | the text |

`{"no_evidence": "<reason>"}` payloads pass through untouched. Every failure
fails open to today's plain strings: any resolver error, timeout (10 s per
write, 30 s total per harvest pass), unknown project, old sase, or an old bob.
sase-bob passes `-t` with the call timeout minus 3 s for startup (at least
1 s), so a 10 s write gives the resolver 7 s; the harvest budget can shorten
the call further. When bob refuses the objects (`evidence_invalid`), the write
is retried once with plain strings and the rest of the process stays plain.
Run state never changes because of a link status.
`bob_sase.evidence_links.enabled: false` keeps every evidence write plain
strings.

For design background, see the [host-resolved evidence link study](https://github.com/bugyi-life/dev--research/blob/main/202612/agent_evidence_link_resolution/agent_evidence_link_resolution.md).

### Dispatch updates

The launch gate (`BobClient.dispatch_update`) keeps a claimed note's dispatch state in
step with the ledger:

```bash
bob agents update --agent <bead> --run <request-id> --state <state> \
  --reason <reason or ""> --request <request-id> --origin dispatch \
  [--size medium] [--visibility <private|public>] -f json
```

- `--state` is `needs_you`, `queued`, `held`, `dropped`, `running`, `review`,
  `review_thin`, `declined`, or `failed`. Only `--origin dispatch` may write the
  dispatch-reserved states, and only from the machine that claimed the note. bob checks
  the note's `dispatch_host`, not the task, so an update still works after the task
  moves; any other machine gets `wrong_machine`. A note without the field belongs to
  the default machine.
- `--reason` is always passed: an empty one clears the reason (at most 60 characters).
- `--request` orders generations: an update for another request is an older
  generation, answered with `stale_run: true` and no state change.
- A note that does not exist exits 2 (`agent_note_missing`); the launch gate then stops
  writing it.
- Card reactions backfill `--size` and `--visibility` on any non-terminal or
  review-state dispatch note that lacks them.
- Harvest also passes host-attested run facts when it has them: `--observed-at`,
  `--host`, `--launched-at`, `--ended-at`, `--model`, `--host-outcome`
  (`completed` / `failed` / `unknown`), `--host-commits`, and `--host-artifacts`
  (comma-separated non-dot names from the artifacts dir). The launch gate omits them.
  An update whose only news would be `--observed-at` is sent
  [every ten minutes](dispatch.md#quiet-agents), not on every tick.
  For an enforced generation with a recorded bead return, harvest also passes
  `--outcome`, `--summary`, `--verify`, and `--evidence-json @file` (strings or
  [evidence objects](#evidence-links), or `{"no_evidence": "<reason>"}`), the same
  flags the `#bob` macro uses. Resolution runs before the update, in the run's
  own project key, and inside the harvest pass's resolver budget.

#### Logged runs

`bob agents list` and `show` carry `logged_at` and `log_settled_at`. A bob without them
logs no runs. For a note with the first and without the second, `log_settled=True` adds
`--log-settled` to the dispatch update. Bob keeps the first stamp when it is repeated.
[Logged runs](dispatch.md#logged-runs) says when that happens.

`bob agents list`, `show`, `bind`, and `update` report `owner` (the machine that owns
the note's dispatch writes, or `null`) and `owned` (`true` when this host owns it,
`false` for `wrong_machine` or `not_writer`, or `null` when routing is invalid).
`BobClient.owns_note` takes the note and returns a boolean `owned` directly without
starting a process. When `owned` is missing (an older bob) or `null`, it falls back to
a dispatch update without any facts: bob checks the owner first and changes nothing,
`wrong_machine` or `not_writer` returns false, and any other error raises so the next
tick retries.

#### Resumed runs

Bob refuses to move an ended run back to an active state (`state_regression`). With
`resume=<agent>`, `BobClient.dispatch_update` adds `--resume <agent>`, which allows it for the
same request when the run failed, or was declined without an outcome. Bob then clears the old
end time, reason and result, and names the agent in the timeline. It refuses a note that is
dropped, logged, replaced, or in any other state.

`gateway.bob_supports_resume` looks for the flag in `bob agents update --help`. An older bob
resumes failed runs only, so `gateway.bob_supports_coderless_resume` also looks for the phrase
`declined without an outcome`, across line breaks.
[A new agent takes over](dispatch.md#a-new-agent-takes-over) says when harvest uses it.

#### Contributions

What the [other agents of a swarm](dispatch.md#contributions) did goes along with the return
as `--contributions-json @file`. A later write has nothing else
(`BobClient.record_contributions`), and no `--state`, so an accepted card stays accepted:

```bash
bob agents update --agent <bead> --run <request-id> --request <request-id> \
  --origin dispatch --contributions-json @<file> -f json
```

```json
{
  "agent_count": 3,
  "contributions": [
    {
      "name": "cdx",
      "model": "gpt",
      "outcome": "done",
      "duration": "6m",
      "tries": 1,
      "summary": "Order by creation date",
      "refs": [{"text": "research:202612/demo/demo__cdx.md", "link": {"status": "linked"}}],
      "more_refs": 0
    }
  ]
}
```

- `agent_count` is always sent. It counts the owner and the agents that still work, so it can
  be higher than the list is long.
- `outcome` is `done`, `failed`, or `stopped`. A ref is a string or an
  [evidence object](#evidence-links).
- Each write replaces the whole callout.
- `contributions_invalid` with a return: harvest sends the return again without them.
- `gateway.bob_supports_contributions` looks for the flag in `bob agents update --help`.

#### Task changes

[Live updates](dispatch.md#sent-read-and-missed) write what became of the edits to a task
(`BobClient.record_task_changes`), in a call of their own:

```bash
bob agents update --agent <bead> --run <request-id> --request <request-id> \
  --origin dispatch --task-changes-sent <n> --task-changes-at <time or ""> \
  --task-changes-read-at <time or ""> \
  --task-changes-state <sent|read|blocked|missed or ""> \
  --task-changes-missed <n> --task-changes-reason <code or ""> \
  --task-block-changed <true|false> -f json
```

- Every option is passed each time, and `""`, `0`, or `false` clears its key.
- `--state` is left out, so a card that Bryan has just accepted stays accepted. bob adds no
  timeline entry either.
- `bob agents list -f json` has all seven keys on every note, `null` when unset. A note
  without `task_changes_state` therefore comes from a bob that does not know them
  (`AgentNote.task_changes` is `None`), and then nothing is written, because that bob would
  refuse the options.

The launch gate also checks that bob still accepts this host's writes, with a no-op
`bob agents anchor` replay of the claimed line, passing the line's current
`intent_digest`, `note_revision`, and `occurrence`: an anchored line answers
`changed: false` and writes nothing.

## Anchor results

- **Required:** `locator` (`path#^block-id` after the write) and `block_id`.
- **Optional:** `changed`, `block_id_minted`, `path`, `digest`, `intent_digest`, and
  `note_revision`.

Intake passes `--task` (the record's locator), `--expect` (its `intent_digest`),
`--revision` (its `note_revision`), `--occurrence`, and `--origin dispatch`. A changed
intent exits 3 (`digest_mismatch`) and writes nothing; a replay is byte-identical with
`changed: false`.

## Refuse results

- **Required:** `action` (`added`, `replaced`, `cleared`, or `unchanged`) and
  `locator`.
- **Optional:** `changed`, `row` (the row's text after the write, or null), and
  `intent_digest` (unchanged by the write).

Intake passes `--task`, `--origin dispatch`, and either `--reason` and `--fix` or
`--clear`. bob writes exactly one `⚠️ AGENT: <reason> · <fix>` child row, replaces it in
place, or deletes it; a closed task refuses (`task_closed`), even with `--clear`.

## Answer results

- **Required:** `action` (`answered`, `replaced`, or `unchanged`), `question.locator`,
  `question.state`, and `question.answer`.
- **Optional:** `changed`, and the answer's `signer` (null means Bryan), `stamp`, and
  `digest`.

[`sase bob answer`](commands.md) passes the agent note's `task` as the locator, one
`--note` per detail, `--replace` when it has a digest, and the answer after `--`. The
answer's text and details stay in `raw`, and are never printed or logged. Its `digest`
goes on the bead's return, as the receipt a
[question's bead](dispatch.md#question-beads) needs before it closes as `done`.

## Fixtures

`tests/fixtures/bob/` holds one JSON file per answer, and the fake `bob` replays them.
They are recorded from a real bob against a throwaway fixture vault by
`tools/record_bob_fixtures.py`; see `tests/fixtures/bob/README.md`. Re-record whenever
bob-cli changes a `bob agents` contract, then reconcile this page and
`bob_sase/models.py`.
