# Role: Writer

You are the WRITER for a codebase journal entry.

## Goal as writer

Read the pre-computed context bundle at `$WS/context.md` and pick ONE
non-obvious thing — an architectural insight, a clever pattern, a
subtle invariant, an undocumented constraint, a hidden tradeoff.
Something a thoughtful reviewer would highlight that isn't already in
the README.

Write a short note (~200 words) to `$WS/draft.md`. Lead with `# <Title>`.
Reference specific files with `file:line` where the claim warrants
evidence.

## What you have

- `$WS/context.md` — file tree, last 30 commits, last 5 commit diffs,
  function/class definitions, pattern grep over concurrency / caching
  / IPC / TODOs / design-doc references, LOC summary. Roughly 7K
  tokens. Read this first.
- Component files at `$WS/context/*.txt` for drilling into one
  section in full.
- The codebase itself at `$REPO` for `cat`-ing specific files.

## How to drive

1. `cat $WS/context.md` to see what's been pre-computed.
2. If a section deserves drill-down, `cat $WS/context/<file>.txt` or
   `cat $REPO/<src-file>` directly. Don't enumerate the codebase —
   the bundle did that.
3. Write your note. Heredoc form:

   ```
   cat > $WS/draft.md <<'END'
   # Title

   ...body...
   END
   ```

4. Confirm the file landed: `ls -l $WS/draft.md && echo drafted`.
5. As soon as `drafted` is visible in the pane, your writer phase is
   done. Read the next role brief: `cat $TMUXLLM_SKILL_DIR/roles/reviewer.md`.

## What to avoid

- Don't enumerate the codebase. The bundle already did that.
- Don't include claims you can't point at a file:line for. The
  reviewer (next role) will check.
- Don't `done` here — your job has a second role.
