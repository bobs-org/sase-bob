# sase-bob task runner

venv_dir := ".venv"
venv_bin := venv_dir / "bin"

default:
    @just --list

_setup:
    @[ -x {{ venv_bin }}/python ] || (uv venv {{ venv_dir }} && just install-venv)

# Build sase (and its Rust core) from source checkouts into the given Python.
[private]
install-source-sase python:
    @set -eu; \
    sase_python_path="${SASE_PYTHON_PATH:-}"; \
    sase_rust_core_path="${SASE_RUST_CORE_PATH:-}"; \
    if [ -z "$sase_python_path" ] || [ -z "$sase_rust_core_path" ]; then \
        printf '%s\n' \
            'SASE_PYTHON_PATH and SASE_RUST_CORE_PATH must be set together' >&2; \
        exit 2; \
    fi; \
    sase_python_path="$(realpath "$sase_python_path")"; \
    sase_rust_core_path="$(realpath "$sase_rust_core_path")"; \
    python_dir="$(cd "$(dirname "{{ python }}")" && pwd)"; \
    python_path="$python_dir/$(basename "{{ python }}")"; \
    venv_path="$(dirname "$python_dir")"; \
    uv pip install --python "$python_path" -e "$sase_python_path"; \
    uv pip install --python "$python_path" maturin; \
    ( \
        cd "$sase_rust_core_path/crates/sase_core_py"; \
        VIRTUAL_ENV="$venv_path" \
            PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1 \
            "$venv_path/bin/maturin" develop --release; \
    ); \
    uv pip install --python "$python_path" --no-deps -e "$sase_python_path"

[group('install')]
[doc("Set up this checkout's .venv (sase from PyPI, or from SASE_PYTHON_PATH + SASE_RUST_CORE_PATH)")]
install-venv:
    @[ -x {{ venv_bin }}/python ] || uv venv {{ venv_dir }}
    @set -eu; \
    sase_python_path="${SASE_PYTHON_PATH:-}"; \
    sase_rust_core_path="${SASE_RUST_CORE_PATH:-}"; \
    if [ -z "$sase_python_path" ] && [ -z "$sase_rust_core_path" ]; then \
        rm -f {{ venv_dir }}/sase-overrides.txt; \
        uv pip install --python {{ venv_bin }}/python -e ".[dev]"; \
    elif [ -z "$sase_python_path" ] || [ -z "$sase_rust_core_path" ]; then \
        printf '%s\n' \
            'SASE_PYTHON_PATH and SASE_RUST_CORE_PATH must be set together' >&2; \
        exit 2; \
    else \
        sase_python_path="$(realpath "$sase_python_path")"; \
        venv_path="$(realpath {{ venv_dir }})"; \
        printf -- '-e %s\n' "$sase_python_path" > "$venv_path/sase-overrides.txt"; \
        uv pip install --python "$venv_path/bin/python" \
            --overrides "$venv_path/sase-overrides.txt" -e ".[dev]"; \
        just install-source-sase "$venv_path/bin/python"; \
    fi

[group('check')]
[doc("ruff, ruff format --check, mypy --strict")]
lint: _setup
    {{ venv_bin }}/ruff check src/ tests/
    {{ venv_bin }}/ruff format --check src/ tests/
    {{ venv_bin }}/mypy

[group('dev')]
[doc("Format and auto-fix")]
fmt: _setup
    {{ venv_bin }}/ruff format src/ tests/
    {{ venv_bin }}/ruff check --fix src/ tests/

[group('check')]
[doc("Tests with coverage (fake bob only; never a real vault)")]
test *args: _setup
    {{ venv_bin }}/pytest --cov --cov-report=term-missing {{ args }}

# Real-binary dispatch crash suite. Never falls back to PATH: BOB_E2E_BIN
# must be an absolute, executable debug `bob` (so the bind fault points exist).
[group('check')]
[doc("End-to-end dispatch suite against BOB_E2E_BIN (a debug bob)")]
e2e *args: _setup
    @set -eu; \
    bin="${BOB_E2E_BIN:-}"; \
    cargo_dir="${CARGO_TARGET_DIR:-}"; \
    cargo_bob=""; \
    if [ -n "$cargo_dir" ]; then \
        cargo_bob="$cargo_dir/debug/bob"; \
    fi; \
    if [ -z "$bin" ]; then \
        printf '%s\n' \
            'just e2e needs BOB_E2E_BIN set to an absolute debug bob executable.' \
            'Build it from the bob-cli checkout (debug profile, so fault points exist):' \
            '  cargo build --locked --bin bob' \
            '  BOB_E2E_BIN="$(pwd)/target/debug/bob" just e2e' \
            'If CARGO_TARGET_DIR is set, use "$CARGO_TARGET_DIR/debug/bob" instead of target/debug/bob.' \
            '(run `just e2e` from the sase-bob checkout). It never falls back to PATH.' \
            >&2; \
        if [ -n "$cargo_bob" ] && [ -x "$cargo_bob" ]; then \
            printf '%s\n' "Found a debug bob at $cargo_bob; set BOB_E2E_BIN to that path." >&2; \
        fi; \
        exit 2; \
    fi; \
    case "$bin" in \
        /*) ;; \
        *) \
            printf '%s\n' "BOB_E2E_BIN must be an absolute path, got: $bin" >&2; \
            exit 2; \
            ;; \
    esac; \
    if [ ! -x "$bin" ]; then \
        printf '%s\n' "BOB_E2E_BIN is not an executable file: $bin" >&2; \
        if [ -n "$cargo_bob" ]; then \
            printf '%s\n' "CARGO_TARGET_DIR is $cargo_dir; cargo put the debug binary at $cargo_bob." >&2; \
        fi; \
        exit 2; \
    fi; \
    printf '%s\n' "using BOB_E2E_BIN=$bin"; \
    {{ venv_bin }}/pytest -m e2e {{ args }}

# Agents must run guarded tools through `sase tool run` (sase docs/tool.md).
# The guard is the first dependency, ahead of `_setup`, so a refusal costs
# milliseconds rather than a dependency sync.
[private]
_require-tool-run name:
    @tools/require_tool_run {{ name }}

[group('check')]
[doc("lint + test (guarded: agents run `sase tool run check`)")]
check: (_require-tool-run "check") lint test

[group('dev')]
[doc("Remove build, cache, and coverage output")]
clean:
    rm -rf build/ dist/ *.egg-info src/*.egg-info .mypy_cache/ .ruff_cache/ .pytest_cache/ htmlcov/ .coverage

[group('dev')]
[doc("Build the sdist and wheel into dist/")]
build: _setup
    uv build
