#!/usr/bin/env bash
# dev-env-setup — create a venv, install the project editable, run pytest.
# Procedure skill: the LLM is intentionally absent. Steps are deterministic;
# the harness does them and reports the canonical result.json envelope.
#
# Env vars (see SKILL.md):
#   REPO         project directory (default: $PWD)
#   WS           workspace (default: /tmp/dev-env-setup-<pid>)
#   PYTHON       interpreter seed (default: python3)
#   PYTEST_ARGS  args for pytest (default: -m "not e2e" -q)

set -u  # unbound vars are bugs; no `-e` because we want to write result.json
        # on every exit path including failures.
set -o pipefail

REPO="${REPO:-$PWD}"
WS="${WS:-/tmp/dev-env-setup-$$}"
PYTHON="${PYTHON:-python3}"
PYTEST_ARGS="${PYTEST_ARGS:--q}"

mkdir -p "$WS"

# Canonical envelope writer — one place to keep the schema in sync with the
# rest of the skills ecosystem (the A/B harness reads these fields directly).
write_result() {
    local status="$1"
    local summary="$2"
    # Escape summary for JSON: backslash, double-quote, control chars.
    local esc_summary
    esc_summary=$(printf '%s' "$summary" | python3 -c 'import json,sys;print(json.dumps(sys.stdin.read()))')
    cat > "$WS/result.json" <<EOF
{
  "status": "$status",
  "summary": $esc_summary,
  "decisions": 0,
  "tokens": {
    "input_tokens": 0,
    "output_tokens": 0,
    "cache_read_tokens": 0,
    "cache_creation_tokens": 0
  }
}
EOF
}

if ! command -v "$PYTHON" >/dev/null 2>&1; then
    write_result "failure" "interpreter not found: $PYTHON"
    cat "$WS/result.json"
    exit 1
fi

if [ ! -d "$REPO" ]; then
    write_result "failure" "REPO not a directory: $REPO"
    cat "$WS/result.json"
    exit 1
fi

VENV="$WS/venv"
echo "[dev-env-setup] creating venv at $VENV using $PYTHON" >&2
if ! "$PYTHON" -m venv "$VENV" >"$WS/venv.log" 2>&1; then
    write_result "failure" "venv creation failed; see $WS/venv.log"
    cat "$WS/result.json"
    exit 1
fi

PIP="$VENV/bin/pip"

# Detect installable target. Prefer pyproject.toml + dev extras.
if [ -f "$REPO/pyproject.toml" ]; then
    # Cheap detection of `[project.optional-dependencies] dev` block. Tolerates
    # pyproject variants by falling back to bare install on detection miss.
    if grep -qE '^\s*dev\s*=\s*\[' "$REPO/pyproject.toml" 2>/dev/null; then
        INSTALL_TARGET="$REPO[dev]"
    else
        INSTALL_TARGET="$REPO"
    fi
    INSTALL_CMD=("$PIP" "install" "-e" "$INSTALL_TARGET")
elif [ -f "$REPO/requirements.txt" ]; then
    INSTALL_CMD=("$PIP" "install" "-r" "$REPO/requirements.txt")
else
    write_result "failure" "no pyproject.toml or requirements.txt in $REPO"
    cat "$WS/result.json"
    exit 1
fi

echo "[dev-env-setup] installing: ${INSTALL_CMD[*]}" >&2
if ! "${INSTALL_CMD[@]}" >"$WS/install.log" 2>&1; then
    TAIL=$(tail -5 "$WS/install.log" 2>/dev/null)
    write_result "failure" "install failed: ${TAIL//$'\n'/ }"
    cat "$WS/result.json"
    exit 1
fi

# Run the test suite. Use the venv's pytest only if the project actually
# installed pytest (dev extras / requirements may not include it).
PYTEST="$VENV/bin/pytest"
if [ ! -x "$PYTEST" ]; then
    write_result "success" "installed; pytest not in venv (no test step)"
    cat "$WS/result.json"
    exit 0
fi

echo "[dev-env-setup] running: $PYTEST $PYTEST_ARGS" >&2
# Re-parse PYTEST_ARGS into an array so quoted multi-word args survive
# (e.g., the user can pass PYTEST_ARGS='-m "not e2e" -q' and pytest
# receives `not e2e` as one arg). Naked `$PYTEST_ARGS` word-splits
# regardless of quotes; `eval` lets the shell respect the quoting. Safe
# here because PYTEST_ARGS is user-controlled in the same shell, not
# attacker-controlled input.
declare -a _PYTEST_ARGV
eval "_PYTEST_ARGV=($PYTEST_ARGS)"
( cd "$REPO" && "$PYTEST" "${_PYTEST_ARGV[@]}" ) >"$WS/pytest.log" 2>&1
PYTEST_RC=$?

# pytest exit codes: 0 ok, 1 failures, 2 interrupted, 5 no tests collected.
# We treat 5 (no tests) as success — the env is bootstrapped, the project
# just has nothing to run yet.
if [ "$PYTEST_RC" -eq 0 ] || [ "$PYTEST_RC" -eq 5 ]; then
    LAST_LINE=$(tail -1 "$WS/pytest.log" 2>/dev/null)
    if [ "$PYTEST_RC" -eq 5 ]; then
        write_result "success" "env bootstrapped; pytest collected no tests"
    else
        write_result "success" "env bootstrapped; pytest: ${LAST_LINE}"
    fi
    cat "$WS/result.json"
    exit 0
fi

# Failure: extract a useful tail of pytest output for the summary.
FAIL_TAIL=$(grep -E '^FAILED|^ERROR|^=+ short test summary' "$WS/pytest.log" 2>/dev/null | head -10 | tr '\n' ' ')
if [ -z "$FAIL_TAIL" ]; then
    FAIL_TAIL=$(tail -3 "$WS/pytest.log" 2>/dev/null | tr '\n' ' ')
fi
write_result "failure" "pytest exit $PYTEST_RC: ${FAIL_TAIL}"
cat "$WS/result.json"
exit 1
