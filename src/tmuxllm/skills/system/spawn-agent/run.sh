#!/usr/bin/env bash
# system/spawn-agent — spawn a persistent named tmuxllm agent.
#
# Thin wrapper around `tmuxllm spawn`. The skill exists primarily for
# discoverability via `tmuxllm-skill list` and to crystallize the
# recursion pattern "skills create agents" (Phase 5 piece 1).
#
# Usage:
#   tmuxllm-skill run system/spawn-agent <name> \
#       [--profile <profile>] \
#       [--persona-file <path>] \
#       [--bootstrap "<goal>"]
#
# Or programmatically:
#   tmuxllm spawn <name> [--profile P] [--persona-file F] [--bootstrap G]
#
# These two forms are equivalent. The skill route is for humans /
# `tmuxllm-skill list` discovery; the direct CLI verb is for scripts
# and other skills.

set -euo pipefail

usage() {
    cat <<EOF >&2
Usage: tmuxllm-skill run system/spawn-agent <name> \
        [--profile P] [--persona-file F] [--bootstrap "<goal>"]

  name            agent identity ([a-zA-Z0-9][a-zA-Z0-9_-]{0,62})
  --profile       provider profile (default: \$TMUXLLM_PROFILE or system default)
  --persona-file  path to a markdown file installed as <agent-dir>/AGENTS.md
  --bootstrap     first task to queue at spawn time
EOF
    exit 2
}

NAME=""
PROFILE=""
PERSONA_FILE=""
BOOTSTRAP=""

while [ $# -gt 0 ]; do
    case "$1" in
        --profile)
            [ $# -ge 2 ] || usage
            PROFILE="$2"; shift 2 ;;
        --persona-file)
            [ $# -ge 2 ] || usage
            PERSONA_FILE="$2"; shift 2 ;;
        --bootstrap)
            [ $# -ge 2 ] || usage
            BOOTSTRAP="$2"; shift 2 ;;
        -h|--help)
            usage ;;
        --*)
            echo "unknown flag: $1" >&2; usage ;;
        *)
            if [ -z "$NAME" ]; then
                NAME="$1"; shift
            else
                echo "unexpected positional arg: $1" >&2; usage
            fi ;;
    esac
done

[ -n "$NAME" ] || { echo "error: name is required" >&2; usage; }

CMD=(tmuxllm spawn "$NAME")
[ -n "$PROFILE" ]      && CMD+=(--profile "$PROFILE")
[ -n "$PERSONA_FILE" ] && CMD+=(--persona-file "$PERSONA_FILE")
[ -n "$BOOTSTRAP" ]    && CMD+=(--bootstrap "$BOOTSTRAP")

exec "${CMD[@]}"
