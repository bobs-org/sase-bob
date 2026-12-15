# bob-sase

The SASE side of the Bob → SASE agent loop. When Bryan hands a Bob task to a SASE
agent, bob-sase names that agent on the task's own line in the Bob vault, through
`bob`, and reports how the bridge is doing.

It is a [SASE](https://github.com/sase-org/sase) plugin (`pip` distribution `bob-sase`,
package `bob_sase`) that mounts `sase bob …`.

## Ownership rules

The loop spans three codebases, and each one owns one thing:

| Who                                                           | Owns                                                  |
| ------------------------------------------------------------- | ----------------------------------------------------- |
| [bob-cli](https://github.com/bobs-org/bob-cli) (`bob`)        | every byte written to the Bob vault                   |
| **bob-sase** (this repo)                                      | the SASE side: macros, `sase bob …`, routing to projects |
| [bob-plugins](https://github.com/bobs-org/bob-plugins)        | Obsidian display only (the agent chip)                |

The boundary this repo keeps:

- **bob-sase calls only `bob` verbs** (`bob agents … -f json`), through one typed
  client, `bob_sase.bob_client.BobClient`. It never opens, parses, or writes a vault
  file itself.
- **bob-sase never writes the vault.** Even the bind that puts an agent link on a task
  line is a `bob agents bind` call; bob performs the write.
- **The LLM agent never writes the vault either.** Macro steps are host-side workflow
  steps, not agent actions.
- **bob knows nothing about SASE.** bob-cli has zero SASE imports; routing a Bob task
  to a SASE project is this repo's job.
- **No personal data lives here.** Allowlists, route overrides, and host choices live
  in your own `sase.yml` (chezmoi on Bryan's hosts).

## Commands

```bash
sase bob status          # bob + version, contract versions, vault, config, bound agents
sase bob doctor          # every status check plus a requests probe, with a hint per problem
sase bob status -f json  # the same report as JSON (schema_version 1)
```

Both commands are read-only. `status` always exits 0. `doctor` is report-only (it
never fixes anything) and exits 1 when any check is an error, so scripts can gate on
it. Running `sase bob` with no command runs `status`.

Later phases add the `#bob(<locator>)` macro and `sase bob bind`, `refresh`, and
`scan --dry-run`.

## Configuration

Defaults ship in [`src/bob_sase/default_config.yml`](src/bob_sase/default_config.yml)
through the `sase_config` entry point. Override them in `~/.config/sase/sase.yml`:

```yaml
bob_sase:
  bob_bin: bob # the bob executable; a bare name is looked up on PATH
  public_ok: [] # projects whose public bead stores may receive Bob task text
  routes: {} # Bob note stem -> SASE project, beating every other route signal
```

- `public_ok` ships empty, so every public bead store refuses until you allow it
  (fail closed). Lists in your `sase.yml` replace the default; they do not append.
- Unknown keys and bad values never crash a command: the key falls back to its default
  and `sase bob doctor` reports the problem, with a did-you-mean for typos.

bob itself finds the vault: `$BOB_DIR`, else `~/bob`. `status` and `doctor` report
that path.

## The bob contracts

bob-sase reads five `bob agents` JSON contracts, all at `schema_version: 1`:
`requests`, `list`, `show`, `bind`, and `update`. Every answer's `schema_version` is
checked; an unsupported one raises an error that names the release to install. See
[docs/bob-contracts.md](docs/bob-contracts.md) for the fields bob-sase reads.

The `bob agents` noun first ships in bob-cli 0.10.0. Against an older bob,
`sase bob doctor` says so and names the release to install.

## Install

bob-sase is not published to PyPI. Install it into the same environment as `sase`:

```bash
uv tool install sase --with "bob-sase @ git+https://github.com/bobs-org/bob-sase"
```

## Development

```bash
just install-venv   # .venv with sase from PyPI and the dev tools
just check          # lint (ruff, ruff format --check, mypy --strict) + tests
just fmt            # format and auto-fix
```

Inside a SASE agent, run guarded recipes through `sase tool run check`.

To test against a source checkout of sase instead of PyPI, set both
`SASE_PYTHON_PATH` (a sase checkout) and `SASE_RUST_CORE_PATH` (a sase-core
checkout) before `just install-venv`. CI does this against sase's `master`.

Tests never touch a real vault or a real `bob`. `tests/fakes/fake_bob.py` puts a fake
`bob` first on `PATH` that replays the recorded JSON in `tests/fixtures/bob/` and logs
every argv it receives, and every test points `BOB_DIR` and `SASE_HOME` at temp dirs.

## License

[MIT](LICENSE)
