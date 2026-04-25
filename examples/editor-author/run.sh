#!/usr/bin/env bash
# Editor / author scenario — two tmuxllm agents coordinating via Unix IPC.
#
# Author drafts a paragraph; editor critiques; they iterate until the editor
# writes APPROVED. Demonstrates the multi-agent pattern documented in
# CLAUDE.md §"Multi-agent IPC patterns": shared files for the artifact, two
# named pipes for turn signals, no tmuxllm code changes required.
#
# Usage:
#   examples/editor-author/run.sh
#
# Env overrides:
#   TMUXLLM_PROFILE   provider profile (default: claude-opus)
#   TOPIC             topic to draft about
#   WS                workspace dir (default: /tmp/editor-author-scenario)
#   ROUNDS            max rounds before forced exit (default: 4)
#
# API key for the chosen profile must be set (e.g. ANTHROPIC_API_KEY).

set -euo pipefail

WS="${WS:-/tmp/editor-author-scenario}"
PROFILE="${TMUXLLM_PROFILE:-claude-opus}"
TOPIC="${TOPIC:-the benefits of named pipes for inter-process communication}"
ROUNDS="${ROUNDS:-4}"

command -v tmuxllm >/dev/null 2>&1 || {
    echo "error: tmuxllm not on PATH. Install with: pipx install ." >&2
    exit 2
}

# Fresh workspace each run. /tmp is fine for a demo; multi-user hosts should
# prefer a private dir per CLAUDE.md §Security.
rm -rf "$WS"
mkdir -p "$WS"
mkfifo "$WS/au2ed" "$WS/ed2au"
: > "$WS/manuscript.md"
: > "$WS/feedback.md"

cat <<INFO
[orchestrator] workspace : $WS
[orchestrator] profile   : $PROFILE
[orchestrator] topic     : $TOPIC
[orchestrator] max rounds: $ROUNDS

INFO

AUTHOR_GOAL=$(cat <<EOF
You are an AUTHOR drafting a short paragraph (3-4 sentences) about: $TOPIC.

Workspace: $WS
- $WS/manuscript.md  — you write your draft here (overwrite each round)
- $WS/feedback.md    — editor writes critique here; you read it
- $WS/au2ed          — FIFO. You write a short signal line to it.
- $WS/ed2au          — FIFO. You read one line from it; the read blocks
                       until the editor writes.

Protocol per round:
1. Write your current draft to $WS/manuscript.md (replace contents — a
   heredoc such as "cat > $WS/manuscript.md <<'END'\\n...\\nEND" works).
2. Signal the editor: echo ready > $WS/au2ed
3. Block on the editor's response: read RESPONSE < $WS/ed2au
4. If RESPONSE is exactly "APPROVED", call done(exit_status="success",
   summary="manuscript approved after N rounds").
5. Otherwise read $WS/feedback.md, revise the manuscript, go to step 1.

Stop after at most $ROUNDS rounds even if not approved (call done with
exit_status="failure" and a summary explaining why).

Keep tool calls to the minimum needed — this is also a demo of multi-agent
IPC, so prefer concise shell commands.
EOF
)

EDITOR_GOAL=$(cat <<EOF
You are an EDITOR critiquing a short paragraph (3-4 sentences) about: $TOPIC.
Be tough on round 1; generous from round 3 onward.

Workspace: $WS
- $WS/manuscript.md  — author writes their draft here; you read it
- $WS/feedback.md    — you write a short critique here (1-3 bullet lines)
- $WS/au2ed          — FIFO. You read one line; the read blocks until
                       the author writes.
- $WS/ed2au          — FIFO. You write a short signal line to it.

Protocol per round:
1. Block on the author's signal: read SIGNAL < $WS/au2ed
2. Read the current draft: cat $WS/manuscript.md
3. Evaluate clarity, accuracy, brevity.
4. If acceptable: write the literal word APPROVED to $WS/ed2au
   (echo APPROVED > $WS/ed2au), then call done(exit_status="success",
   summary="approved after N rounds").
5. Otherwise: write 1-3 bullet lines of critique to $WS/feedback.md
   (overwrite, not append), then signal: echo feedback > $WS/ed2au,
   then go to step 1.

Stop after at most $ROUNDS rounds (call done with exit_status="failure"
if not converged). Approve aggressively from round 3 onward unless the
draft is clearly broken.

Keep tool calls to the minimum needed.
EOF
)

# Spawn both agents. tmuxllm prints the structured JSON result to stdout and
# progress (decisions, tmux socket, attach hint, token summary) to stderr.
# Capture each stream separately per agent so they don't interleave.
( tmuxllm --json --profile "$PROFILE" "$AUTHOR_GOAL" \
    > "$WS/author.json" 2> "$WS/author.stderr" ) &
PID_A=$!
( tmuxllm --json --profile "$PROFILE" "$EDITOR_GOAL" \
    > "$WS/editor.json" 2> "$WS/editor.stderr" ) &
PID_E=$!

echo "[orchestrator] author pid: $PID_A"
echo "[orchestrator] editor pid: $PID_E"
echo "[orchestrator] waiting for both agents to finish..."
echo "  (per-agent stderr: $WS/author.stderr, $WS/editor.stderr)"
echo

# `wait $PID` updates $? to that child's exit code. Disable -e around the
# waits so a non-success agent doesn't kill the orchestrator before we print
# both outcomes.
set +e
wait "$PID_A"; AUTHOR_RC=$?
wait "$PID_E"; EDITOR_RC=$?
set -e

echo "[orchestrator] author exit: $AUTHOR_RC  result: $(cat "$WS/author.json")"
echo "[orchestrator] editor exit: $EDITOR_RC  result: $(cat "$WS/editor.json")"
echo
echo "─── final manuscript ($WS/manuscript.md) ───"
cat "$WS/manuscript.md"
echo "─── last feedback ($WS/feedback.md) ───"
cat "$WS/feedback.md" 2>/dev/null || echo "(no feedback file written)"
echo "────────────────────────────────────────────"

# Non-zero exit if either agent failed, so CI/script callers can branch.
[[ $AUTHOR_RC -eq 0 && $EDITOR_RC -eq 0 ]] || exit 1
