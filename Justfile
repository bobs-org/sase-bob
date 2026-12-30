# sase-bob task runner

venv_dir := ".venv"
venv_bin := venv_dir / "bin"
research_artifacts_git_url := "git+https://github.com/sase-org/sase-research-artifacts"

default:
    @just --list

_setup:
    @[ -x "{{ venv_bin }}/python" ] || just --justfile "{{ justfile() }}" install-venv

# Install sase-research-artifacts with --no-deps into the given Python.
[private]
_install-research-provider python:
    @set -eu; \
    provider_path="${SASE_RESEARCH_ARTIFACTS_PATH:-}"; \
    if [ -n "$provider_path" ]; then \
        if [ ! -d "$provider_path" ] || [ ! -f "$provider_path/pyproject.toml" ]; then \
            printf 'SASE_RESEARCH_ARTIFACTS_PATH is not a checkout: %s\n' "$provider_path" >&2; \
            exit 2; \
        fi; \
        provider_path="$(realpath "$provider_path")"; \
        uv pip install --python "{{ python }}" --no-deps -e "$provider_path"; \
    else \
        rc=0; \
        uv pip install --python "{{ python }}" --no-deps "{{ research_artifacts_git_url }}" || rc=$?; \
        if [ "$rc" -ne 0 ]; then \
            printf '%s\n' \
                'Failed to install sase-research-artifacts from {{ research_artifacts_git_url }}; set SASE_RESEARCH_ARTIFACTS_PATH to a local checkout.' >&2; \
            exit "$rc"; \
        fi; \
    fi

# Compare sase-core-sha.txt beside the wheel with sase-core-revision.txt in sase.
[private]
_report-wheel-revision wheel sase_python_path:
    @set -eu; \
    wheel_sha_file="$(dirname "{{ wheel }}")/sase-core-sha.txt"; \
    sase_rev_file="{{ sase_python_path }}/sase-core-revision.txt"; \
    wheel_sha=""; \
    sase_rev=""; \
    if [ -f "$wheel_sha_file" ]; then \
        wheel_sha="$(tr -d '[:space:]' < "$wheel_sha_file")"; \
    fi; \
    if [ -f "$sase_rev_file" ]; then \
        sase_rev="$(tr -d '[:space:]' < "$sase_rev_file")"; \
    fi; \
    if [ -z "$wheel_sha" ] && [ -z "$sase_rev" ]; then \
        printf 'sase-core-rs revision: unknown (sase-core-sha.txt and sase-core-revision.txt not found)\n'; \
    elif [ -z "$wheel_sha" ]; then \
        printf 'sase-core-rs revision: unknown (sase-core-sha.txt not found beside wheel; sase-core-revision.txt is %s)\n' "$sase_rev"; \
    elif [ -z "$sase_rev" ]; then \
        printf 'sase-core-rs revision: unknown (sase-core-revision.txt not found in sase checkout; wheel is %s)\n' "$wheel_sha"; \
    elif [ "$wheel_sha" = "$sase_rev" ]; then \
        printf 'sase-core-rs revision: matches sase-core-revision.txt (%s)\n' "$wheel_sha"; \
    else \
        printf 'WARNING: sase-core-rs revision differs (wheel: %s, sase-core-revision.txt: %s)\n' "$wheel_sha" "$sase_rev" >&2; \
    fi

# Build or install sase (and its Rust core) from source checkouts into the given Python.
[private]
install-source-sase python:
    @set -eu; \
    sase_python_path="${SASE_PYTHON_PATH:-}"; \
    sase_rust_core_path="${SASE_RUST_CORE_PATH:-}"; \
    sase_core_wheel="${SASE_CORE_WHEEL:-}"; \
    sase_research_artifacts_path="${SASE_RESEARCH_ARTIFACTS_PATH:-}"; \
    if [ -z "$sase_python_path" ] && [ -n "$sase_core_wheel" ]; then \
        printf '%s\n' 'SASE_CORE_WHEEL requires SASE_PYTHON_PATH to be set' >&2; \
        exit 2; \
    elif [ -n "$sase_python_path" ] && [ -z "$sase_rust_core_path" ] && [ -z "$sase_core_wheel" ]; then \
        printf '%s\n' 'SASE_PYTHON_PATH requires SASE_RUST_CORE_PATH or SASE_CORE_WHEEL to be set' >&2; \
        exit 2; \
    elif [ -z "$sase_python_path" ]; then \
        printf '%s\n' 'SASE_PYTHON_PATH and SASE_RUST_CORE_PATH must be set together' >&2; \
        exit 2; \
    fi; \
    if [ ! -d "$sase_python_path" ] || [ ! -f "$sase_python_path/pyproject.toml" ]; then \
        printf 'SASE_PYTHON_PATH is not a sase checkout: %s\n' "$sase_python_path" >&2; \
        exit 2; \
    fi; \
    if [ -n "$sase_research_artifacts_path" ] && { [ ! -d "$sase_research_artifacts_path" ] || [ ! -f "$sase_research_artifacts_path/pyproject.toml" ]; }; then \
        printf 'SASE_RESEARCH_ARTIFACTS_PATH is not a checkout: %s\n' "$sase_research_artifacts_path" >&2; \
        exit 2; \
    fi; \
    sase_python_path="$(realpath "$sase_python_path")"; \
    python_dir="$(cd "$(dirname "{{ python }}")" && pwd)"; \
    python_path="$python_dir/$(basename "{{ python }}")"; \
    venv_path="$(dirname "$python_dir")"; \
    if [ -n "$sase_core_wheel" ]; then \
        case "$sase_core_wheel" in \
            *.whl) ;; \
            *) \
                printf 'SASE_CORE_WHEEL must be an existing .whl file: %s\n' "$sase_core_wheel" >&2; \
                exit 2; \
                ;; \
        esac; \
        if [ ! -f "$sase_core_wheel" ]; then \
            printf 'SASE_CORE_WHEEL must be an existing .whl file: %s\n' "$sase_core_wheel" >&2; \
            exit 2; \
        fi; \
        sase_core_wheel="$(realpath "$sase_core_wheel")"; \
        printf -- '-e %s\nsase-core-rs @ file://%s\n' "$sase_python_path" "$sase_core_wheel" > "$venv_path/sase-overrides.txt"; \
        uv pip install --python "$python_path" \
            --overrides "$venv_path/sase-overrides.txt" \
            --reinstall-package sase-core-rs \
            -e "$sase_python_path"; \
        just --justfile "{{ justfile() }}" _install-research-provider "$python_path"; \
        printf 'sase-core-rs: installed prebuilt wheel %s\n' "$sase_core_wheel"; \
        just --justfile "{{ justfile() }}" _report-wheel-revision "$sase_core_wheel" "$sase_python_path"; \
    else \
        if [ ! -d "$sase_rust_core_path" ] || [ ! -d "$sase_rust_core_path/crates/sase_core_py" ]; then \
            printf 'SASE_RUST_CORE_PATH is not a sase-core checkout: %s\n' "$sase_rust_core_path" >&2; \
            exit 2; \
        fi; \
        sase_rust_core_path="$(realpath "$sase_rust_core_path")"; \
        uv pip install --python "$python_path" -e "$sase_python_path"; \
        uv pip install --python "$python_path" maturin; \
        ( \
            cd "$sase_rust_core_path/crates/sase_core_py"; \
            VIRTUAL_ENV="$venv_path" \
                PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1 \
                "$venv_path/bin/maturin" develop --release; \
        ); \
        uv pip install --python "$python_path" --no-deps -e "$sase_python_path"; \
        just --justfile "{{ justfile() }}" _install-research-provider "$python_path"; \
        printf 'sase-core-rs: built from source %s\n' "$sase_rust_core_path"; \
    fi; \
    if ! "$python_path" -c "import sase_core_rs"; then \
        printf '%s\n' 'Failed to import sase_core_rs from the installed environment' >&2; \
        exit 1; \
    fi

[group('install')]
[doc("Set up this checkout's .venv (sase from PyPI, or from SASE_PYTHON_PATH + SASE_RUST_CORE_PATH/SASE_CORE_WHEEL)")]
install-venv:
    @set -eu; \
    sase_python_path="${SASE_PYTHON_PATH:-}"; \
    sase_rust_core_path="${SASE_RUST_CORE_PATH:-}"; \
    sase_core_wheel="${SASE_CORE_WHEEL:-}"; \
    sase_research_artifacts_path="${SASE_RESEARCH_ARTIFACTS_PATH:-}"; \
    if [ -z "$sase_python_path" ] && [ -z "$sase_rust_core_path" ] && [ -z "$sase_core_wheel" ]; then \
        [ -x "{{ venv_bin }}/python" ] || uv venv "{{ venv_dir }}"; \
        rm -f "{{ venv_dir }}/sase-overrides.txt"; \
        uv pip install --python "{{ venv_bin }}/python" -e ".[dev]"; \
    elif [ -z "$sase_python_path" ] && [ -n "$sase_core_wheel" ]; then \
        printf '%s\n' 'SASE_CORE_WHEEL requires SASE_PYTHON_PATH to be set' >&2; \
        exit 2; \
    elif [ -n "$sase_python_path" ] && [ -z "$sase_rust_core_path" ] && [ -z "$sase_core_wheel" ]; then \
        printf '%s\n' 'SASE_PYTHON_PATH requires SASE_RUST_CORE_PATH or SASE_CORE_WHEEL to be set' >&2; \
        exit 2; \
    elif [ -z "$sase_python_path" ] && [ -n "$sase_rust_core_path" ]; then \
        printf '%s\n' 'SASE_PYTHON_PATH and SASE_RUST_CORE_PATH must be set together' >&2; \
        exit 2; \
    else \
        if [ ! -d "$sase_python_path" ] || [ ! -f "$sase_python_path/pyproject.toml" ]; then \
            printf 'SASE_PYTHON_PATH is not a sase checkout: %s\n' "$sase_python_path" >&2; \
            exit 2; \
        fi; \
        if [ -n "$sase_research_artifacts_path" ] && { [ ! -d "$sase_research_artifacts_path" ] || [ ! -f "$sase_research_artifacts_path/pyproject.toml" ]; }; then \
            printf 'SASE_RESEARCH_ARTIFACTS_PATH is not a checkout: %s\n' "$sase_research_artifacts_path" >&2; \
            exit 2; \
        fi; \
        if [ -n "$sase_core_wheel" ]; then \
            case "$sase_core_wheel" in \
                *.whl) ;; \
                *) \
                    printf 'SASE_CORE_WHEEL must be an existing .whl file: %s\n' "$sase_core_wheel" >&2; \
                    exit 2; \
                    ;; \
            esac; \
            if [ ! -f "$sase_core_wheel" ]; then \
                printf 'SASE_CORE_WHEEL must be an existing .whl file: %s\n' "$sase_core_wheel" >&2; \
                exit 2; \
            fi; \
            sase_python_path="$(realpath "$sase_python_path")"; \
            sase_core_wheel="$(realpath "$sase_core_wheel")"; \
            [ -x "{{ venv_bin }}/python" ] || uv venv "{{ venv_dir }}"; \
            venv_path="$(realpath "{{ venv_dir }}")"; \
            printf -- '-e %s\nsase-core-rs @ file://%s\n' \
                "$sase_python_path" "$sase_core_wheel" > "$venv_path/sase-overrides.txt"; \
            uv pip install --python "$venv_path/bin/python" \
                --overrides "$venv_path/sase-overrides.txt" \
                --reinstall-package sase-core-rs \
                -e ".[dev]"; \
            just --justfile "{{ justfile() }}" _install-research-provider "$venv_path/bin/python"; \
            printf 'sase-core-rs: installed prebuilt wheel %s\n' "$sase_core_wheel"; \
            just --justfile "{{ justfile() }}" _report-wheel-revision "$sase_core_wheel" "$sase_python_path"; \
            if ! "$venv_path/bin/python" -c "import sase_core_rs"; then \
                printf '%s\n' 'Failed to import sase_core_rs from the installed environment' >&2; \
                exit 1; \
            fi; \
        else \
            if [ ! -d "$sase_rust_core_path" ] || [ ! -d "$sase_rust_core_path/crates/sase_core_py" ]; then \
                printf 'SASE_RUST_CORE_PATH is not a sase-core checkout: %s\n' "$sase_rust_core_path" >&2; \
                exit 2; \
            fi; \
            sase_python_path="$(realpath "$sase_python_path")"; \
            [ -x "{{ venv_bin }}/python" ] || uv venv "{{ venv_dir }}"; \
            venv_path="$(realpath "{{ venv_dir }}")"; \
            printf -- '-e %s\n' "$sase_python_path" > "$venv_path/sase-overrides.txt"; \
            uv pip install --python "$venv_path/bin/python" \
                --overrides "$venv_path/sase-overrides.txt" -e ".[dev]"; \
            just --justfile "{{ justfile() }}" install-source-sase "$venv_path/bin/python"; \
        fi; \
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
