#!/usr/bin/env bash
# Pre-compute a deterministic context bundle for the writer & reviewer agents.
#
# Why this exists: in the original codebase-trio, every agent did its own
# `find`, `git log`, `grep`, `head` calls via LLM-mediated tool use. That
# spent tokens on deterministic plumbing the shell can do for free. This
# script lifts that work out of the agent loops and writes a curated
# bundle ($WS/context.md) that both agents consume as input.
#
# Inputs (env):
#   REPO   project directory to summarise (default: $PWD)
#   WS     workspace dir to write bundle into (default: /tmp/codebase-trio)
#
# Outputs:
#   $WS/context.md          composed bundle, primary consumer-facing file
#   $WS/context/files.txt
#   $WS/context/git_log.txt
#   $WS/context/recent_diffs.txt
#   $WS/context/function_defs.txt
#   $WS/context/patterns.txt
#   $WS/context/loc_summary.txt
#
# Each component file is bounded so the bundle stays in the ~5K-token range.
# Agents reading context.md can `cat` a component file for full detail when
# they want to drill into one section — progressive disclosure, on-demand.

set -euo pipefail

REPO="${REPO:-$PWD}"
WS="${WS:-/tmp/codebase-trio}"
CTX="$WS/context"

[ -d "$REPO" ] || { echo "error: REPO=$REPO is not a directory" >&2; exit 2; }
mkdir -p "$CTX"

cd "$REPO"

# 1. File inventory: source + tests + docs, capped to keep the bundle bounded.
{
    find src tests docs -type f \( -name '*.py' -o -name '*.md' -o -name '*.sh' \) 2>/dev/null \
        | sort | head -120
} > "$CTX/files.txt"

# 2. Recent git history. Headlines first; full diffs for the most recent 3
#    commits cap the diff section at ~200 lines so a long refactor commit
#    doesn't blow the bundle.
{
    git log --oneline -30 2>/dev/null || echo '<not a git repo>'
} > "$CTX/git_log.txt"

{
    git log --stat -5 2>/dev/null \
        | head -200 \
        || echo '<not a git repo>'
} > "$CTX/recent_diffs.txt"

# 3. Function/class definitions — a structural map of the codebase. `grep`
#    over Python source keeps it cheap; we don't try to be a real parser.
{
    grep -rnE '^(async def |def |class )' src/ 2>/dev/null \
        | grep -v '__pycache__' \
        | head -150
} > "$CTX/function_defs.txt"

# 4. Pattern matches: terms that often signal interesting design decisions.
#    Tuned for tmuxllm's domain (concurrency, IPC, caching) — projects in
#    other domains should adjust this list. Cap each pattern to keep the
#    bundle dense rather than exhaustive.
{
    echo '### Concurrency / races / invariants'
    grep -rinE 'race|toctou|epoch|invariant|\bcas\b|deadlock|atomicity' src/ 2>/dev/null \
        | grep -v '__pycache__' | head -30
    echo
    echo '### Caching'
    grep -rinE 'cache_control|prompt.cache|ephemeral|cache_creation' src/ 2>/dev/null \
        | grep -v '__pycache__' | head -20
    echo
    echo '### IPC'
    grep -rinE 'fifo|mkfifo|named.pipe|socat|signal\(|SIGUSR' src/ 2>/dev/null \
        | grep -v '__pycache__' | head -20
    echo
    echo '### TODOs and FIXMEs'
    grep -rnE 'TODO|FIXME|XXX|HACK' src/ 2>/dev/null \
        | grep -v '__pycache__' | head -20
    echo
    echo '### Design doc references'
    grep -rinE 'design.*§|design doc|see §|known risk #' src/ 2>/dev/null \
        | grep -v '__pycache__' | head -25
} > "$CTX/patterns.txt"

# 5. LOC by module — useful for "where the complexity lives" judgements.
{
    find src -name '*.py' -not -path '*/__pycache__/*' -exec wc -l {} \; 2>/dev/null \
        | sort -rn | head -20
} > "$CTX/loc_summary.txt"

# 6. Compose the consumer-facing bundle. Each section is small enough to
#    read in full; component files are referenced for drill-down.
DATE=$(date +%Y-%m-%d)
{
    cat <<HEADER
# Codebase context for $REPO

Generated: $DATE

This bundle was pre-computed deterministically. Use it as your starting
point — you do NOT need to repeat the file enumeration, git log, or
pattern greps below. To drill into one section in full, the component
files are at \$WS/context/*.txt:

- files.txt          — full file inventory
- git_log.txt        — last 30 commit oneliners
- recent_diffs.txt   — last 5 commits with stats (head -200)
- function_defs.txt  — function/class declarations across src/
- patterns.txt       — concurrency / caching / IPC / TODO / design-doc grep
- loc_summary.txt    — LOC per .py file in src/, sorted desc

To read a specific source file in full:  \`cat \$REPO/<path>\`

---

## Source files (capped at 120)

\`\`\`
HEADER
    cat "$CTX/files.txt"
    cat <<MID

\`\`\`

## Recent commits

\`\`\`
MID
    cat "$CTX/git_log.txt"
    cat <<MID2
\`\`\`

## Recent commit diffs (last 5, capped)

\`\`\`
MID2
    cat "$CTX/recent_diffs.txt"
    cat <<MID3
\`\`\`

## Function and class definitions in src/

\`\`\`
MID3
    cat "$CTX/function_defs.txt"
    cat <<MID4
\`\`\`

## Pattern matches

\`\`\`
MID4
    cat "$CTX/patterns.txt"
    cat <<MID5
\`\`\`

## LOC by module

\`\`\`
MID5
    cat "$CTX/loc_summary.txt"
    cat <<FOOT
\`\`\`

---

End of bundle. The agents reading this should use it to identify ONE
non-obvious architectural insight worth writing about, NOT to enumerate
the codebase further.
FOOT
} > "$WS/context.md"

# Quick stats so the orchestrator log shows what got bundled.
WC_BUNDLE=$(wc -c < "$WS/context.md")
WC_LINES=$(wc -l < "$WS/context.md")
echo "[prepare-context] $WS/context.md ($WC_LINES lines, $WC_BUNDLE bytes)" >&2
