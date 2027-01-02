# Recorded `bob agents` JSON

The fake `bob` (`tests/fakes/fake_bob.py`) replays these files.

Every file except the `agents_requests_*v2.json` request envelopes (recorded
or derived for schema 2, below) and the hand-derived variants was recorded
from a real `bob` (a debug build of bob-cli `02f9dc36`, which has `bob agents refuse` and the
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
| `agents_requests.json`       | `requests` (v1 wire; rejection coverage)     | 0    |
| `agents_requests_task.json`  | `requests -t bob:gkeep-images` (v1 wire)     | 0    |
| `agents_requests_migrated.json` | v1 `requests` identity + absent `sase_block` at schema 2 | 0 |
| `agents_requests_task_migrated.json` | v1 `--task` identity + absent `sase_block` at schema 2 | 0 |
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
| `agents_requests_twins.json` | `requests` after that anchor (v1 wire)       | 0    |
| `agents_refuse.json`         | `refuse -t garden.md#^water-plants -r … -F …`| 0    |
| `agents_refuse_replay.json`  | the same refuse again (`unchanged`)          | 0    |
| `agents_refuse_clear.json`   | `refuse … -c`                                | 0    |
| `agents_bind_claim.json`     | `bind … -s claimed -o dispatch -q … -B sase-q1` of that twin | 0 |
| `agents_bind_claim_replay.json` | the same claim again (`changed: false`)   | 0    |
| `error_request_conflict.json` | a claim of that twin by another request     | 2    |
| `agents_update_dispatch.json` | `update -a sase-q1 … -s needs_you -R launch -q … -O dispatch` | 0 |
| `agents_update_dispatch_older.json` | the same note updated for another request (`stale_run`) | 0 |
| `question_request.json`      | `requests -t bob:pair`, a question nobody answered | 0 |
| `question_agents_show.json`  | `show -a sase-q1` once that question is claimed | 0 |
| `question_answer.json`       | `bob questions answer '[[bob#^pair]]' …`     | 0    |
| `question_request_answered.json` | `requests -t bob:pair` after that answer | 0    |
| `question_answer_unchanged.json` | the same answer again                    | 0    |
| `question_answer_replaced.json` | another answer with `--replace <digest>`  | 0    |
| `error_question_answer_exists.json` | another answer without `--replace`    | 2    |
| `error_question_digest_mismatch.json` | another answer with a stale digest  | 3    |
| `error_question_not_a_question.json` | an answer to an ordinary task        | 2    |
| `mail_request_line.json`     | `requests -t bob:k7m2 --mail`, an email linked on the task line | 0 |
| `mail_request_child.json`    | the same for one linked in a child bullet    | 0    |
| `mail_request_bare.json`     | the same for one linked by bare name, outside the mail folder | 0 |
| `mail_request_missing.json`  | the same for a saved email and one that is missing | 0 |
| `mail_agents_show.json`      | `show -a sase-q1` once `bob:k7m2` is claimed | 0    |
| `instructions_request.json`  | `requests -t bob:water`, under a project and an area that each set `agent_instructions` | 0 |
| `instructions_request_unreadable.json` | the same once the area's item is `- Run #plan first` | 0 |
| `waits_requests.json`        | `requests` with `relations.agent_wait_labels: [starts after]` (schema 4) | 0 |
| `waits_request_task.json`    | `requests -t bob:docs` there (schema 4)      | 0    |
| `agents_place_request.json`  | `requests -t bob:fix-gate`, whose block says `sase @auto` | 0 |
| `agents_place.json`          | `place -t bob.md#^fix-gate -o dispatch` of it | 0   |
| `error_wait_labels_invalid.json` | `requests` with the list `[starts after, 7]` | 2 |

The `waits_*` files and `error_wait_labels_invalid.json` were recorded from a debug build
of bob-cli `f7036419`, the first with `relations.agent_wait_labels`, against a sixth
throwaway vault. Without that list, a bob answers at schema 3 with
`agent_wait_labels: []`, and an older one sends no such key.

The `instructions_*` files were recorded from a debug build of bob-cli `7209b3c0`, the
first that reports `agent_instructions`, against a fifth throwaway vault. An older bob
sends no such key, as every other file here shows.

The `mail_*` files were recorded from a debug build of bob-cli `f4227af1`, the first with
`--mail`, against a fourth throwaway vault. Every sender, subject, and body is made up.
Tests use their words to check that no email reaches a bead or a prompt.

The `question_*` and `error_question_*` files were recorded from a debug build of
bob-cli `01b2dac2`, the first with `bob questions`, against a third throwaway vault.
Its Bob config has a `questions:` block, and the answers are signed by `athena.k3`.
An older bob sends no `question` field, as every other file here shows.

Successful `agents requests` answers this sase-bob reads are schema 3 or 4. The v1
and v2 files above stay byte-identical as explicit rejection coverage (missing,
0, 1, 2, and future versions fail closed). Tests wrap recorded v2 envelopes with
`v3_envelope` (adds `machines`, per-request `machine`, and an empty
`agent_wait_labels`) or `v4_envelope` (adds `waits_for`, too). `agents_requests_v2.json`
is recorded separately, because a current bob answers every `requests` call at
`schema_version: 2` and the recorder keeps that wire:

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

`agents_requests_migrated.json` and `agents_requests_task_migrated.json` are
the recorded v1 collection and `--task` envelopes lifted to schema 2 with an
absent `sase_block` on every request, so FakeBob.modern() keeps the v1
identity fields (locators, digests, launchable counts) while answering the
required wire. `agents_requests_task_v2.json` is the mixed-state present-block
task as a targeted `--task` envelope. `agents_requests_twins_v2.json` and
`agents_requests_image_v2.json` keep the recorded identity fields and add the
v2 `sase_block` (absent) plus `schema_version: 2`.

Hand-derived variants (edit by hand, keep the real envelope):

- `agents_list_unknown_state.json`: one note in a state this sase-bob does not know.
- `agents_requests_v3.json`: an empty schema-3 stub without `machines` (unused).
- `agents_requests_v5.json`: a future `schema_version: 5` answer, for the
  "update sase-bob" teaching error.
- `agents_requests_image.json`: v1 `requests -t … -f json --image-index 1 --expect …`
  with a synthetic 1×1 PNG (never a vault screenshot); rejection coverage.
