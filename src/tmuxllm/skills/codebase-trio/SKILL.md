---
name: codebase-trio
description: Three-agent codebase journal (writer/critic/editor) producing one entry per invocation
---

# Codebase Trio

Three `tmuxllm --json` agents — writer, technical critic, editor — coordinating
via FIFOs and shared files to produce one journal entry about a codebase.
Linear handoff: writer drafts a finding, critic validates claims with
`grep` / `git log`, editor synthesizes the final note.

## Run

```sh
tmuxllm-skill run codebase-trio
```

Env vars (override defaults):

- `TMUXLLM_PROFILE` — provider profile (default: `claude-opus`)
- `REPO` — codebase to analyse (default: `$PWD`)
- `WS` — workspace dir (default: `/tmp/codebase-trio`)
- `JOURNAL` — journal output dir (default: `$HOME/.local/share/tmuxllm/journal`)

## What this skill encapsulates

- The 2-FIFO linear handoff topology (writer → critic → editor)
- Per-agent goal prompts with the "echo signaled" / "echo published"
  visible-completion cue (avoids the editor-exits-too-eagerly deadlock)
- Per-agent session logs at `$WS/{writer,critic,editor}.jsonl`
- Idempotent journal output to `$JOURNAL/$(date +%Y-%m-%d).md`

## Pitfalls

- Cost: ~$0.20–0.50 per run with `openrouter-sonnet`; multiply by 3 for opus.
- Codebase scope: pointing at a multi-million-line monorepo will burn budget
  on `find` / `grep` without producing a focused note. Scope `REPO` to a
  subdirectory if needed.
- Idempotency: a second run on the same day overwrites today's journal entry.
  Bump the journal-path template if you want history.

## Daily scheduling

Use launchd (macOS) or cron (Linux). Example launchd plist that runs at 09:00:

```xml
<plist version="1.0">
<dict>
  <key>Label</key><string>com.user.tmuxllm-codebase-trio</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>-lc</string>
    <string>cd /path/to/repo && tmuxllm-skill run codebase-trio</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>TMUXLLM_PROFILE</key><string>openrouter-sonnet</string>
    <key>OPENROUTER_API_KEY</key><string>...</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>
</dict>
</plist>
```
