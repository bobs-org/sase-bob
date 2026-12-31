# sase-bob

The SASE side of the Bob → SASE agent loop. When Bryan hands a Bob task to a SASE
agent, sase-bob names that agent on the task's own line in the Bob vault, through
`bob`, and reports how the bridge is doing.

It is a [SASE](https://github.com/sase-org/sase) plugin (`pip` distribution `sase-bob`,
package `bob_sase`) that mounts `sase bob …`.

## Ownership rules

The loop spans three codebases, and each one owns one thing:

| Who                                                           | Owns                                                  |
| ------------------------------------------------------------- | ----------------------------------------------------- |
| [bob-cli](https://github.com/bobs-org/bob-cli) (`bob`)        | every byte written to the Bob vault                   |
| **sase-bob** (this repo)                                      | the SASE side: macros, `sase bob …`, routing to projects |
| [bob-plugins](https://github.com/bobs-org/bob-plugins)        | Obsidian display only (the agent chip)                |

The boundary this repo keeps:

- **sase-bob calls only `bob` verbs** (`bob agents … -f json`, and
  `bob questions answer`), through one typed client, `bob_sase.bob_client.BobClient`.
  It never opens, parses, or writes a vault file itself.
- **sase-bob never writes the vault.** Even the bind that puts an agent link on a task
  line is a `bob agents bind` call; bob performs the write.
- **The LLM agent never writes the vault either.** Macro steps are host-side workflow
  steps, not agent actions. The one exception is the answer to a question task, which an
  agent writes through `sase bob answer`.
- **bob knows nothing about SASE.** bob-cli has zero SASE imports; routing a Bob task
  to a SASE project is this repo's job.
- **No personal data lives here.** Route overrides, private sources, and host choices live
  in your own `sase.yml` (chezmoi on Bryan's hosts).

## The `#bob` macro

Hand a Bob task to any SASE agent by naming it in the prompt:

```text
#bob(bob:gkeep-images) Fix this, and keep the old path working.
#bob:`[[bob#^gkeep-images]]` Fix this.
```

The macro binds the launching agent to the task with `bob agents bind` (a link on the
task's own line to a Bob-owned agent note), quotes the task into the prompt as data,
and asks the agent to end with a `bob-return` block. After the run, it records that
block on the agent note with `bob agents update`, or marks the note `failed` if the run
ended without a response. A research swarm binds once, through its `.plan` member when
it has a planner and its `.final` member otherwise; every other launch, an epic's or a chop's agents included, binds itself.

The macro never blocks a launch: if bob is missing, the vault is absent, or the task is
closed, the agent runs unbound and the problem goes to a local journal that
`sase bob status` and `sase bob doctor` surface. See [docs/macro.md](docs/macro.md)
for the argument forms, the return block, the state mapping, and the fan-out rule.

## Commands

```bash
sase bob status          # bob + version, contracts, vault, config, bound agents, macro
sase bob doctor          # every status check plus a requests probe, with a hint per problem
sase bob status -f json  # the same report as JSON (schema_version 1)

sase bob bind bob:gkeep-images research.6t.final  # bind an agent that already launched
sase bob refresh                                  # record the end of agents that never reported
sase bob scan --dry-run                           # route + classify every #agent task; writes nothing
sase bob dispatch                                 # dispatch counts, the trip, start times, the last tick
sase bob dispatch pause                           # trip intake off; harvest keeps running
sase bob dispatch resume --reason "…"             # clear the trip
sase bob stats                                    # bob beads opened and closed yesterday
sase bob stats -r 2026-12-30 -f json              # one day as JSON
```

`status` and `doctor` are read-only. `status` always exits 0, and ends with a count of
problems (errors) and warnings when there are any. `doctor` is report-only (it never
fixes anything) and exits 1 when any check is an error, so scripts can gate on it.
Running `sase bob` with no command runs `status`. Both also report `#bob` macro
problems from the last 7 days as a warning.

- **`answer <bead-id> <text>`** puts a question task's answer on the task and records
  the bead's return. The worker of a question runs it; the answer never enters the bead.
- **`stats`** counts the `bob` beads opened and closed on a local day across every
  enabled project, and says `partial` when a project could not be read. It writes
  nothing. See [docs/commands.md](docs/commands.md#sase-bob-stats--r-dayday--f-textjson).
- **`mail <bead-id>`** prints the saved emails a bead's task links. The worker of an email
  task runs it, because the bead shows only `[private link]`. It writes nothing.
- **`bind <locator> <agent>`** binds an agent this host launched without `#bob`. It
  reads the agent from `sase agent list -j -a`, runs `bob agents bind`, and, if the
  agent already finished, records its end from the run's artifacts, as the macro's
  post-steps would have.
- **`refresh [<agent>…]`** reconciles agent notes that have not returned with this
  host's agents. A finished agent gets its end recorded. One that is no longer running
  and has no recorded end becomes `unknown`. Notes bound on other hosts are skipped.
- **`scan --dry-run`** routes every `#agent`-family task to an enabled SASE project
  through its Bob parent chain. It reports the bead store's visibility (🔒/🌐; an
  unknown store holds every task) and every reason a dispatch would be refused. It
  launches nothing.
- **`dispatch`** prints counts by ledger state, the intake trip, today's requests, how fast
  tags became launches, and the last tick. `pause` trips intake off; `resume --reason` clears it. Harvest still
  runs while intake is tripped. See [docs/dispatch.md](docs/dispatch.md#harvest).

See [docs/commands.md](docs/commands.md) for the rules, the SASE fields read, and the
JSON shapes.

## Configuration

Defaults ship in [`src/bob_sase/default_config.yml`](src/bob_sase/default_config.yml)
through the `sase_config` entry point. The package also ships
`src/bob_sase/config.schema.json` for SASE config validation, Config Center browsing,
and YAML LSP completion. Override the defaults in `~/.config/sase/sase.yml`:

```yaml
bob_sase:
  bob_bin: bob # the bob executable; a bare name is looked up on PATH
  allow_public: false # owner opt-in for public bead stores; false refuses every public store
  routes: {} # Bob note stem -> SASE project, beating every other signal on that note
  private_sources: [] # note stems whose subtree never routes to a 🌐 project
  dispatch:
    enabled: false # the #agent intake kill switch
    # ...launch pacing and timers; see docs/dispatch.md
```

- `allow_public` ships `false`, so every public bead store refuses until you allow it
  (fail closed). Setting it `true` authorizes eligible **public** routes to receive
  sanitized Bob task mirrors, stored recipes and their verified attachments;
  private bead stores keep attachments private either way. It never lets a task that
  links a saved email reach one: [email tasks](docs/dispatch.md#email-tasks) run only in
  private projects.
- The `#agent` dispatch keys ship inert: intake is off and `allow_public` is off.
  Every routed project dispatches once exposure passes. See
  [docs/dispatch.md](docs/dispatch.md) for every key, the machine-local dispatch
  ledger, the "Launch <bead>?" gate that is the only launch authority, and the `bob`
  task type sase-bob registers with sase.
- Unknown keys and bad values never crash a command: the key falls back to its default
  and `sase bob doctor` reports the problem, with a did-you-mean for typos.

bob itself finds the vault: `$BOB_DIR`, else `~/bob`. `status` and `doctor` report
that path.

## The bob contracts

sase-bob reads five `bob agents` JSON contracts: `requests` at `schema_version: 3` or
`4` (the structured `sase_block` and `machine` on every request, envelope `machines`,
and at `4` what each task waits for), and `list`, `show`, `bind`, and `update` at `1`.
Every answer's `schema_version` is checked; an unsupported one raises an error that names the
release to install. See [docs/bob-contracts.md](docs/bob-contracts.md) for the
fields sase-bob reads, and `tools/record_bob_fixtures.py` to re-record the test
fixtures from a real bob.

- Public background on [the design of the agent loop, evidence links, copies of linked tasks, and linked research reports](https://github.com/bugyi-life/dev--research/blob/main/202612/public_repositories.md#bobs-orgsase-bob).

The `bob agents` noun first ships in bob-cli 0.10.0. A bob that reports an older
version, such as a dev build, passes when `bob agents --help` lists all five verbs.
Otherwise `sase bob doctor` warns, names the missing verbs, and names the release to
install.

## Install

sase-bob is not published to PyPI. Install it as an editable plugin through sase's
`just install-dev`, which installs your `sase` command from a sase checkout:

1. Clone sase-bob somewhere durable, outside any SASE agent workspace:

   ```bash
   git clone https://github.com/bobs-org/sase-bob <dir>/sase-bob
   ```

2. Make the clone the sibling of your sase checkout, `<sase-checkout>/../sase-bob`.
   That is where install-dev looks for a plugin that is not on PyPI. Clone it there
   directly, or link it there from the sase checkout's parent directory:

   ```bash
   ln -s <dir>/sase-bob <sase-checkout>/../sase-bob
   ```

   install-dev takes the sibling only when that path is outside SASE's agent
   workspaces and its `pyproject.toml` names `sase-bob`.

3. Run install-dev once from the sase checkout, adding sase-bob. Run it yourself:
   install-dev refuses to run inside a SASE agent.

   ```bash
   cd <sase-checkout>
   just install-dev --with sase-bob
   ```

   sase-bob now installs editable from the sibling. Later `just install-dev` runs keep
   it, because they reinstall the current plugin set and keep each plugin's durable
   editable source.

Check the install with `sase bob doctor`.

Avoid these two installs. Each puts a git snapshot of sase-bob into sase's tool
environment, and the next `just install-dev` cannot keep it: without the sibling
checkout, it asks PyPI for `sase-bob`, which is not there.

- `uv tool install sase --with "sase-bob @ git+https://github.com/bobs-org/sase-bob"`
  also rebuilds sase's whole tool environment from that one command line. It installs
  sase from PyPI and drops every other plugin, editable ones included.
- `sase plugin install <git-url>` keeps your other plugins, but installs sase-bob as a
  non-editable git snapshot.

## Development

```bash
just install-venv   # .venv with sase from PyPI and the dev tools
just check          # lint (ruff, ruff format --check, mypy --strict) + tests
just fmt            # format and auto-fix
```

Inside a SASE agent, run guarded recipes through `sase tool run check`.

To test against a source checkout of sase instead of PyPI, set
`SASE_PYTHON_PATH` (a sase checkout) together with either `SASE_RUST_CORE_PATH`
(a sase-core checkout, which compiles the Rust extension; CI does this against
sase's `master`) or `SASE_CORE_WHEEL` (a prebuilt `sase_core_rs` `.whl` file,
which skips `maturin` and `cargo`). `SASE_RUST_CORE_PATH` may also remain set
alongside `SASE_CORE_WHEEL` when running `just e2e`.

On Linux x86-64, you can download the prebuilt wheel from a successful SASE
Master Gate run into a fresh empty directory, compare its `sase-core-sha.txt`
against the checkout's `sase-core-revision.txt`, and install without compiling
Rust (CI builds this wheel for Linux x86-64 only, so macOS still compiles from
`SASE_RUST_CORE_PATH`):

```bash
gh run list -R sase-org/sase -w "Master Gate" -b master -s success -L 5
gh run download "$RUN_ID" -R sase-org/sase -n sase-core-wheel -D "$EMPTY_DIR"
cat "$EMPTY_DIR/sase-core-sha.txt" "$SASE_PYTHON_PATH/sase-core-revision.txt"
SASE_PYTHON_PATH=/path/to/sase \
SASE_CORE_WHEEL="$EMPTY_DIR/<wheel>.whl" \
just install-venv
```

`just install-venv` prints which core was installed, reports whether
`sase-core-sha.txt` matches `sase-core-revision.txt` (warning without stopping
when they differ), verifies that `sase_core_rs` imports in `.venv`, and
installs `sase-research-artifacts` with `--no-deps` from
`SASE_RESEARCH_ARTIFACTS_PATH` if set or from
`git+https://github.com/sase-org/sase-research-artifacts` otherwise.

Tests never touch a real vault or a real `bob`. `tests/fakes/fake_bob.py` puts a fake
`bob` first on `PATH` that replays the recorded JSON in `tests/fixtures/bob/` and logs
every argv it receives, and every test points `BOB_DIR` and `SASE_HOME` at temp dirs.

## License

[MIT](LICENSE)
