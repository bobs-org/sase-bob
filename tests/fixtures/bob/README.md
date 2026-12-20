# Recorded `bob agents` JSON

The fake `bob` (`tests/fakes/fake_bob.py`) replays these files.

Every file except `agents_requests_v2.json` (recorded separately, below) and the
hand-derived variants was recorded from a real `bob` (a debug build of bob-cli `02f9dc36`, which has `bob agents refuse` and the
dispatch claim mode) against a throwaway fixture vault by:

```bash
python3 tools/record_bob_fixtures.py --bob /path/to/bob
```

The recorder never touches a live vault: `BOB_DIR`, `HOME`, and every bob state
path point into a temp dir, and `BOB_NOW`, `TZ=UTC`, and `HOSTNAME=athena` pin the
clock and host, so re-recording against the same bob is byte-identical. The
recorder's Bob config sets `agents.writer: athena`, so the dispatch writes
(`anchor`, `refuse`, claims, and `update -O dispatch`) pass bob's writer pin; `error_not_writer.json` runs as `apollo`. Re-record
whenever bob-cli changes a `bob agents` contract, then reconcile
`bob_sase/models.py` and `docs/bob-contracts.md`.

| File                         | bob call                                     | Exit |
| ---------------------------- | -------------------------------------------- | ---- |
| `agents_requests.json`       | `requests`                                   | 0    |
| `agents_requests_task.json`  | `requests -t bob:gkeep-images`               | 0    |
| `agents_bind.json`           | `bind -t bob:gkeep-images -a bob-cli-k3 …`   | 0    |
| `agents_bind_replay.json`    | the same bind again (`changed: false`)       | 0    |
| `agents_show.json`           | `show -a bob-cli-k3`                         | 0    |
| `agents_list.json`           | `list` (running, review, failed)             | 0    |
| `agents_list_empty.json`     | `list` before any bind                       | 0    |
| `agents_update.json`         | `update … -s review -o done -E …`            | 0    |
| `agents_update_replay.json`  | the same update again (`changed: false`)     | 0    |
| `error_digest_mismatch.json` | `bind … -e 000000000000`                     | 3    |
| `error_task_closed.json`     | `bind -t bob:finished …`                     | 2    |
| `error_task_not_found.json`  | `bind -t bob:nope …`                         | 2    |
| `error_invalid_locator.json` | `requests -t '[[bob#gkeep-images]]'`         | 2    |
| `error_agent_run_bound.json` | `bind` of a bound run to a second task       | 2    |
| `error_note_missing.json`    | `update -a nobody …`                         | 2    |
| `error_state_regression.json`| `update … -s running` after `review`         | 2    |
| `error_not_writer.json`      | `anchor … -o dispatch` as host `apollo`      | 2    |
| `error_anchor_digest_mismatch.json` | `anchor … -e 000000000000`            | 3    |
| `agents_anchor.json`         | `anchor` of the second of two twins          | 0    |
| `agents_anchor_replay.json`  | the same anchor again (`changed: false`)     | 0    |
| `agents_requests_twins.json` | `requests` after that anchor                 | 0    |
| `agents_refuse.json`         | `refuse -t garden.md#^water-plants -r … -F …`| 0    |
| `agents_refuse_replay.json`  | the same refuse again (`unchanged`)          | 0    |
| `agents_refuse_clear.json`   | `refuse … -c`                                | 0    |
| `agents_bind_claim.json`     | `bind … -s claimed -o dispatch -q … -B sase-q1` of that twin | 0 |
| `agents_bind_claim_replay.json` | the same claim again (`changed: false`)   | 0    |
| `error_request_conflict.json` | a claim of that twin by another request     | 2    |
| `agents_update_dispatch.json` | `update -a sase-q1 … -s needs_you -R launch -q … -O dispatch` | 0 |
| `agents_update_dispatch_older.json` | the same note updated for another request (`stale_run`) | 0 |

`agents_requests_v2.json` is recorded separately, because a current bob answers
every `requests` call at `schema_version: 2` and the v1 files above must keep the
pre-v2 wire byte-identical:

```bash
python3 tools/record_bob_fixtures.py --bob /path/to/bob --only agents_requests_v2
```

It was recorded from a debug build of bob-cli `746677ae` (the requests-v2
revision; a later bob that adds snapshot fields records the same digests and
`sase_block` objects) against a second throwaway vault whose four open agent tasks each own one `sase` block state, in
request order: `present` (a multi-line recipe with a deeper-indented line),
`absent`, `invalid` (a closed plus an unclosed fence, so `duplicate_sase_block`
and `unclosed_sase_block`), and `absent`. Every value is genuine: the present
`text` is Bob's structural dedent with the single framing newline before the
closing fence removed, its `revision` is the SHA-256 of exactly that text, and
Bob frames the block bytes into `digest` and `intent_digest`, so the two
block-owning tasks hash differently from their v1 twins while the block-free
tasks keep their v1 digests. Two recordings against the same bob are
byte-identical.

Hand-derived variants (edit by hand, keep the real envelope):

- `agents_list_unknown_state.json`: one note in a state this sase-bob does not know.
- `agents_requests_v3.json`: a future `schema_version: 3` answer, for the
  "update sase-bob" teaching error.
- `agents_requests_image.json`: `requests -t … -f json --image-index 1 --expect …`
  with a synthetic 1×1 PNG (never a vault screenshot).
