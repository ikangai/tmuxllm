#!/usr/bin/env bash
# bench/cli-suite/run.sh — execute every task in tasks/, sum LLM call counts,
# add a 1000-call penalty per failed-quality task. Print a single number on
# stdout (the metric autoresearch optimises). Diagnostic logs on stderr.
#
# Per-task flow:
#   1. Run the JSON's `setup_sh` to build a clean fixture.
#   2. Invoke `tmuxllm --json --no-dispatch '<goal>'` and capture stdout.
#   3. Parse decisions from stdout (call-count proxy).
#   4. Run the JSON's `verify_sh`. Pass → add decisions to total. Fail → add
#      FAIL_PENALTY to total.
#
# Environment knobs:
#   TMUXLLM_PROFILE       profile YAML name or path (default: openrouter-gemini-3-flash)
#   TMUXLLM_BENCH_TIMEOUT per-task hard cap in seconds (default: 300)
#   TMUXLLM_BENCH_TASKS   space-separated subset of task ids to run (default: all)
#   FAIL_PENALTY          scoring penalty per failed task (default: 1000)
#
# Output (stdout):
#   <integer total>
#
# Output (stderr): per-task line with decisions, status, verify result, plus
# a trailing summary table.

set -uo pipefail

SUITE_DIR="$(cd "$(dirname "$0")" && pwd)"
TASKS_DIR="$SUITE_DIR/tasks"
PROFILE="${TMUXLLM_PROFILE:-openrouter-gemini-3-flash}"
TIMEOUT="${TMUXLLM_BENCH_TIMEOUT:-300}"
FAIL_PENALTY="${FAIL_PENALTY:-1000}"
LOG_DIR="${TMUXLLM_BENCH_LOG_DIR:-/tmp/cli-bench-logs}"
mkdir -p "$LOG_DIR"

# Subset filter — if set, only run tasks whose id is in the list. Build a
# regex anchor pattern instead of an associative array; empty associative
# array members under `set -u` trip a Bash quirk where indexing an unset
# key errors even with the `:-` fallback.
filter_pattern=""
if [[ -n "${TMUXLLM_BENCH_TASKS:-}" ]]; then
    filter_pattern="^($(echo "$TMUXLLM_BENCH_TASKS" | tr ' ' '|'))$"
fi

total=0
total_decisions=0
total_fails=0
declare -a results

for task_json in "$TASKS_DIR"/*.json; do
    id=$(jq -r .id "$task_json")
    if [[ -n "$filter_pattern" && ! "$id" =~ $filter_pattern ]]; then
        continue
    fi
    goal=$(jq -r .goal "$task_json")
    setup_sh=$(jq -r .setup_sh "$task_json")
    verify_sh=$(jq -r .verify_sh "$task_json")
    tier=$(jq -r .tier "$task_json")

    # 1. Setup. A failing setup is operator error, not agent error — bail loud.
    if ! bash -c "$setup_sh" >/dev/null 2>&1; then
        echo "[$id] SETUP FAILED — aborting suite" >&2
        exit 2
    fi

    # 2. Run the agent. Cap total wallclock per task. Capture stdout
    # (the --json blob) and stderr (the trace) to per-task log files
    # for postmortem.
    stdout_log="$LOG_DIR/$id.stdout.json"
    stderr_log="$LOG_DIR/$id.stderr.log"
    rm -f "$stdout_log" "$stderr_log"

    start=$(date +%s)
    # macOS doesn't ship `timeout`; use a portable perl one-liner
    # equivalent. Sends SIGTERM after $TIMEOUT seconds and returns the
    # child's exit code (or 124 on alarm). A stuck agent counts as a
    # quality fail like any other; we don't propagate the timeout.
    perl -e '
        my $timeout = shift @ARGV;
        my $child = fork();
        if ($child == 0) { exec @ARGV; exit 127; }
        local $SIG{ALRM} = sub { kill "TERM", $child; sleep 1; kill "KILL", $child; exit 124; };
        alarm $timeout;
        waitpid($child, 0);
        exit ($? >> 8);
    ' "$TIMEOUT" \
        tmuxllm --profile "$PROFILE" --json --no-dispatch "$goal" \
        > "$stdout_log" 2> "$stderr_log" || true
    elapsed=$(( $(date +%s) - start ))

    # 3. Parse decisions. Empty stdout → assume crash; treat as max penalty.
    if [[ ! -s "$stdout_log" ]] || ! decisions=$(jq -r '.decisions // empty' "$stdout_log" 2>/dev/null); then
        decisions=0
        status="crash"
    else
        status=$(jq -r '.status // "unknown"' "$stdout_log")
        decisions=${decisions:-0}
    fi

    # 4. Verify quality.
    if bash -c "$verify_sh" >/dev/null 2>&1; then
        verify="pass"
        total=$((total + decisions))
    else
        verify="FAIL"
        total=$((total + FAIL_PENALTY))
        total_fails=$((total_fails + 1))
    fi
    total_decisions=$((total_decisions + decisions))

    line=$(printf "  [tier %s] %-26s decisions=%-3s status=%-7s verify=%-4s elapsed=%ss" \
        "$tier" "$id" "$decisions" "$status" "$verify" "$elapsed")
    echo "$line" >&2
    results+=("$line")
done

# Trailing summary on stderr.
{
    echo
    echo "=== suite summary ==="
    for r in "${results[@]}"; do echo "$r"; done
    echo
    echo "  total decisions across passing tasks: $total_decisions"
    echo "  failed tasks:                          $total_fails"
    echo "  metric (decisions + ${FAIL_PENALTY}*fails): $total"
} >&2

# The metric on stdout — single line, single integer, autoresearch-shaped.
echo "$total"
