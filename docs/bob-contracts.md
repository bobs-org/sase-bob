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
    0.10.0 or newer (the first release expected to ship `bob agents`).
- `"ok": false` or a non-zero exit raises `BobCommandError`. It carries bob's
  `error.code` and `error.message` when bob sends them. `bind` exits 2 when it refuses
  (for example, a closed task) and 3 on an `--expect` digest mismatch.
- A bob without the `agents` noun (clap's `unrecognized subcommand 'agents'`) raises
  `BobAgentsUnavailableError`.
- Fields bob-sase does not name below are kept in each model's `raw` mapping, so bob
  can add fields within a `schema_version` without breaking the bridge.

| Verb                   | Version | Writes | Envelope key                     | Model           |
| ---------------------- | ------- | ------ | -------------------------------- | --------------- |
| `bob agents requests`  | 1       | no     | `requests` (list)                | `RequestsReport` |
| `… requests --task L`  | 1       | no     | `requests` (one item) or `request` | `AgentRequest` |
| `bob agents list`      | 1       | no     | `agents` (list)                  | `AgentList`     |
| `bob agents show`      | 1       | no     | `agent`                          | `AgentNote`     |
| `bob agents bind`      | 1       | yes    | top level + `agent`              | `BindResult`    |
| `bob agents update`    | 1       | yes    | `changed` + `agent`              | `UpdateResult`  |

`sase bob status` and `sase bob doctor` never call a write verb.

## Request records (`requests`)

One object per live task carrying `#agent`, `#agent_plan`, or `#agent_research`.

- **Required:** `locator` (the stable task key, `path#^id` or `path@hex8`), `digest`,
  `lane`, `residence`, and `snapshot.title`.
- **Optional:**
  - `block_id`;
  - `blocked_reason`;
  - `eligible` (defaults to "no `blocked_reason`");
  - `mode` (`agent | agent_plan | agent_research | null`);
  - `parent_chain[]`: `stem`, `kind`, `project_name_aliases[]`, `sase_project`;
  - `snapshot.reqs[]`: strings, or `{n, text}`;
  - `snapshot.notes[]`: strings, or `{stamp, text}`;
  - `snapshot.images[]`;
  - `flags`: `gmail`, `recurring`, `prj_line`;
  - `agent_links[]`: strings, or objects with `target`.

## Agent notes (`list`, `show`, and the `agent` in bind and update results)

- **Required:** `stem` and `state`.
- **Optional:** `path`, `agent`, `run`, `task`, `project`, `mode`, `origin`,
  `state_since`, `model`, `host`, `launched_at`, `ended_at`, `outcome`, `summary`,
  `verify`, and `evidence` (a count).

**States.** bob reserves `claimed`, `queued`, `held`, `running`, `needs_you`, `review`,
`review_thin`, `declined`, `failed`, `unknown`, `accepted`, and `dropped`.

- The first five mean the agent has not yet returned. `status` counts them as bound
  agents not yet returned.
- `doctor` warns about any state outside this list.

## Bind results

- **Required:** `task` (the bound task's locator) and `agent` (the agent note).
- **Optional:** `changed` (false on an idempotent replay), `block_id`, `lane`,
  `lane_raised`, and `replaced` (the previously linked agent, if any).

## Fixtures

`tests/fixtures/bob/` holds one JSON file per answer, and the fake `bob` replays them.
They were written by hand from this contract before bob-cli shipped `bob agents`.
Once it ships, re-record them from a real bob against a fixture vault, and reconcile
any field whose real name differs.
