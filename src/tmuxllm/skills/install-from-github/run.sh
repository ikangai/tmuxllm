#!/usr/bin/env bash
# install-from-github — clone a GitHub repo and run the canonical install.
# Procedure skill: deterministic shell, no LLM loop. Detects the build
# system from the file layout, attempts the install, writes a result.json
# envelope matching the rest of the skills ecosystem.
#
# Usage:  install-from-github <repo>
#   <repo>: https URL, ssh URL, owner/repo, or github.com/owner/repo
#
# Env vars (see SKILL.md):
#   URL      override positional arg
#   WS       workspace dir (default /tmp/install-from-github-<pid>)
#   METHOD   force install method: npm|cargo|go|pipx|pip|make|script

set -u
set -o pipefail

URL="${URL:-${1:-}}"
WS="${WS:-/tmp/install-from-github-$$}"
METHOD="${METHOD:-}"

mkdir -p "$WS"

# Canonical envelope writer — same shape as dev-env-setup so the A/B
# harness and any downstream skill consumer can read it without branching.
write_result() {
    local status="$1"
    local summary="$2"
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

if [ -z "$URL" ]; then
    write_result "failure" "usage: install-from-github <repo-url-or-owner/repo>"
    cat "$WS/result.json"
    exit 2
fi

# Normalise URL → full https form. Accept ssh URLs as-is.
case "$URL" in
    https://*|http://*|git@*)
        ;;
    github.com/*)
        URL="https://$URL"
        ;;
    */*)
        # bare owner/repo (no host, no scheme) → assume github.com
        case "$URL" in
            */*/*) write_result "failure" "ambiguous repo path: $URL"; cat "$WS/result.json"; exit 2 ;;
            *) URL="https://github.com/$URL" ;;
        esac
        ;;
    *)
        write_result "failure" "cannot parse repo: $URL"
        cat "$WS/result.json"
        exit 2
        ;;
esac

if ! command -v git >/dev/null 2>&1; then
    write_result "failure" "git not installed"
    cat "$WS/result.json"
    exit 1
fi

REPO_NAME="$(basename "$URL" .git)"
SRC="$WS/$REPO_NAME"

if [ -d "$SRC/.git" ]; then
    echo "[install-from-github] $SRC already cloned, reusing" >&2
else
    echo "[install-from-github] cloning $URL → $SRC" >&2
    if ! git clone --depth 1 "$URL" "$SRC" >"$WS/clone.log" 2>&1; then
        TAIL=$(tail -3 "$WS/clone.log" 2>/dev/null | tr '\n' ' ')
        write_result "failure" "git clone failed: $TAIL"
        cat "$WS/result.json"
        exit 1
    fi
fi

cd "$SRC"

# Capture README head so a calling agent inspecting $WS has the project's
# own install instructions to fall back on if our detection misses.
README=$(ls README* 2>/dev/null | head -1 || true)
if [ -n "$README" ]; then
    head -80 "$README" > "$WS/readme.head" 2>/dev/null || true
fi

# Attempt one install method. On success, set $METHOD_USED and return 0.
attempt() {
    local label="$1"; shift
    echo "[install-from-github] attempting: $label" >&2
    {
        echo "=== $label ==="
        "$@"
    } >>"$WS/install.log" 2>&1
    local rc=$?
    if [ "$rc" -eq 0 ]; then
        METHOD_USED="$label"
        echo "[install-from-github] OK: $label" >&2
        return 0
    fi
    echo "[install-from-github] failed ($rc): $label" >&2
    return 1
}

# Resolve methods to try. If METHOD is forced, try only that one.
# Otherwise scan the file layout in priority order.
declare -a METHODS=()
if [ -n "$METHOD" ]; then
    METHODS=("$METHOD")
else
    [ -f package.json ] && METHODS+=("npm")
    [ -f Cargo.toml ] && METHODS+=("cargo")
    [ -f go.mod ] && METHODS+=("go")
    if [ -f pyproject.toml ] || [ -f setup.py ]; then
        METHODS+=("pipx" "pip")
    fi
    if [ -f Makefile ] && grep -qE '^install:' Makefile; then
        METHODS+=("make")
    fi
    [ -x ./install.sh ] && METHODS+=("script")
fi

if [ "${#METHODS[@]}" -eq 0 ]; then
    LISTING=$(ls -1 | head -10 | tr '\n' ' ')
    write_result "failure" "no install method detected in $REPO_NAME (top-level: $LISTING)"
    cat "$WS/result.json"
    exit 1
fi

METHOD_USED=""

for m in "${METHODS[@]}"; do
    case "$m" in
        npm)
            command -v npm >/dev/null 2>&1 || { echo "[install-from-github] skip npm: not installed" >&2; continue; }
            attempt "npm install -g ." npm install -g . && break
            ;;
        cargo)
            command -v cargo >/dev/null 2>&1 || { echo "[install-from-github] skip cargo: not installed" >&2; continue; }
            attempt "cargo install --path ." cargo install --path . && break
            ;;
        go)
            command -v go >/dev/null 2>&1 || { echo "[install-from-github] skip go: not installed" >&2; continue; }
            attempt "go install ./..." go install ./... && break
            ;;
        pipx)
            command -v pipx >/dev/null 2>&1 || { echo "[install-from-github] skip pipx: not installed" >&2; continue; }
            attempt "pipx install ." pipx install . && break
            ;;
        pip)
            if command -v pip3 >/dev/null 2>&1; then
                attempt "pip3 install --user ." pip3 install --user . && break
            elif command -v pip >/dev/null 2>&1; then
                attempt "pip install --user ." pip install --user . && break
            else
                echo "[install-from-github] skip pip: not installed" >&2
            fi
            ;;
        make)
            command -v make >/dev/null 2>&1 || { echo "[install-from-github] skip make: not installed" >&2; continue; }
            attempt "make install" make install && break
            ;;
        script)
            [ -x ./install.sh ] || { echo "[install-from-github] skip script: ./install.sh not executable" >&2; continue; }
            attempt "./install.sh" ./install.sh && break
            ;;
        *)
            echo "[install-from-github] unknown method: $m" >&2
            ;;
    esac
done

if [ -n "$METHOD_USED" ]; then
    write_result "success" "installed via: $METHOD_USED (logs: $WS/install.log)"
    cat "$WS/result.json"
    exit 0
fi

# All attempts failed — extract last error tail for the summary.
TAIL=$(tail -5 "$WS/install.log" 2>/dev/null | tr '\n' ' ')
write_result "failure" "all install attempts failed; last log tail: $TAIL"
cat "$WS/result.json"
exit 1
