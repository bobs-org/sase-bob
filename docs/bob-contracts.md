# The bob contracts bob-sase reads

bob-sase talks to the Bob vault only through `bob agents … -f json`, via
`bob_sase.bob_client.BobClient`. This page lists the fields bob-sase reads from each
answer. bob-cli documents the full contracts in its `docs/reference/json-outputs.md`.

## Framing

- JSON is on stdout and chatter on stderr, as in every bob JSON output.
- Every answer is an object with an integer `schema_version`. bob-sase checks it
  against `bob_sase.bob_client.CONTRACTS`:
  - A **newer** version than bob-sase understands raises `BobSchemaVersionError`, with
    a hint to update bob-sase.
  - An **older** version raises the same error, with a hint to update bob-cli to
    0.10.0 or newer (the first release to ship `bob agents bind`).
- A refusal is `{"ok": false, "schema_version": 1, "error": {"code", "message"}}` with
  a non-zero exit, and raises `BobCommandError` carrying bob's `error.code` and
  `error.message`. bob exits 3 on an `--expect` digest mismatch (`digest_mismatch`), 1
  on a transient problem (`stale_note`, `io_error`, `lock_busy`), and 2 on every other
  refusal: `invalid_locator`, `task_not_found`, `task_closed`, `agent_run_bound`,
  `agent_note_missing`, `state_regression`, `vault_missing`, ….
- A bob without the `agents` noun (clap's `unrecognized subcommand 'agents'`) raises
  `BobAgentsUnavailableError`.
- Fields bob-sase does not name below are kept in each model's `raw` mapping, so bob
  can add fields within a `schema_version` without breaking the bridge.

| Verb                   | Version | Writes | Envelope keys bob-sase reads           | Model            |
| ---------------------- | ------- | ------ | -------------------------------------- | ---------------- |
| `bob agents requests`  | 1       | no     | `requests[]`, `warnings[]`             | `RequestsReport` |
| `… requests --task L`  | 1       | no     | `request`, `warnings[]`                | `AgentRequest`   |
| `bob agents list`      | 1       | no     | `agents[]`, `warnings[]`               | `AgentList`      |
| `bob agents show`      | 1       | no     | `agent_note`                           | `AgentNote`      |
| `bob agents bind`      | 1       | yes    | top level + `agent_note`               | `BindResult`     |
| `bob agents update`    | 1       | yes    | top level + `agent_note`               | `UpdateResult`   |

`sase bob status` and `sase bob doctor` never call a write verb. The `#bob` macro
([macro.md](macro.md)) calls `requests --task`, `bind`, and `update`. Of the bridge
commands ([commands.md](commands.md)), `sase bob bind` calls `bind` (and `update` for
an agent that already finished), `sase bob refresh` calls `list` and `update`, and
`sase bob scan --dry-run` calls only `requests`.

## Request records (`requests`)

One object per live task carrying `#agent`, `#agent_plan`, or `#agent_research`.
`requests --task L` answers one such object under `request`, whatever locator form `L`
takes (`note:block-id`, `[[note#^block-id]]`, `note#^block-id`, or a stable key).

- **Required:** `locator` (the stable task key, `path#^id` or `path@hex8`), `digest`,
  `lane`, `residence`, and `snapshot.title`.
- **Optional:**
  - `block_id`, `line`;
  - `blocked_reason`;
  - `eligible` (defaults to "no `blocked_reason`");
  - `mode` (`agent | agent_plan | agent_research | null`);
  - `parent_chain[]`: `stem`, `path`, `kind`, `project_name_aliases[]`,
    `sase_project`;
  - `snapshot.reqs[]`: `{n, path, depth, state, text}` (bare strings also accepted);
  - `snapshot.notes[]`: `{stamp, signer, depth, text}` (bare strings also accepted);
  - `snapshot.images[]` (vault-relative paths);
  - `flags`: `gmail`, `recurring`, `prj_line`;
  - `agent_links[]`: objects with `target` (also `stem` and `alias`).

## Agent notes (`list`, `show`, and `agent_note` in bind and update results)

- **Required:** `stem` and `state`.
- **Optional:** `path`, `agent`, `run`, `task`, `project`, `mode`, `origin`,
  `state_since`, `model`, `host`, `launched_at`, `ended_at`, `terminal`, `outcome`,
  `summary`, `verify`, `evidence` (a count), `evidence_items[]`, and `no_evidence`.

**States.** bob reserves `claimed`, `queued`, `held`, `running`, `needs_you`, `review`,
`review_thin`, `declined`, `failed`, `unknown`, `accepted`, and `dropped`.

- The first five mean the agent has not yet returned. `status` counts them as bound
  agents not yet returned.
- `doctor` warns about any state outside this list.

## Bind results

- **Required:** `task` (the bound task's locator) and `agent_note`.
- **Optional:** `changed` (false on an idempotent replay), `block_id`,
  `block_id_minted`, `lane_before`, `lane`, `lane_raised`, `digest`, `link`,
  `replaced` (the previously linked agent, if any), `work_log`, and `note_created`.

The macro passes `--task`, `--agent`, `--expect` (the digest it just read), `--run`,
and, when known, `--model` and `--project`. bob picks the host (its hostname slug) and
the mode (from the task's family tag).

## Update results

- **Required:** `agent_note`.
- **Optional:** `changed`, `state_before`, `state`, `stale_run`, and `events_added`.

The macro passes `--agent`, `--run`, `--state`, and, when the return block has them,
`--outcome`, `--summary`, `--verify`, `--evidence-json @file` (a list of strings or
`{"no_evidence": "<reason>"}`), and `--event`. bob allows a terminal state to move to
another terminal state, and refuses a move back to an active one (`state_regression`).

## Fixtures

`tests/fixtures/bob/` holds one JSON file per answer, and the fake `bob` replays them.
They are recorded from a real bob against a throwaway fixture vault by
`tools/record_bob_fixtures.py`; see `tests/fixtures/bob/README.md`. Re-record whenever
bob-cli changes a `bob agents` contract, then reconcile this page and
`bob_sase/models.py`.
