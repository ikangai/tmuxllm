# Codebase-trio — three-agent codebase journal

Three `tmuxllm --json` processes (writer / technical critic / editor)
producing one daily journal entry about a codebase. Writer drafts a
finding, critic validates the claims against the actual code, editor
synthesizes the final note. Single round; orchestration is just shell.

This is the three-agent generalisation of
[editor-author](../editor-author/) and the same pattern documented in
[CLAUDE.md §Multi-agent IPC patterns](../../CLAUDE.md#multi-agent-ipc-patterns):
**FIFO for turn signals, plain files for artifacts.**

## Run it

```sh
export OPENROUTER_API_KEY=...    # or ANTHROPIC_API_KEY for claude-opus
TMUXLLM_PROFILE=openrouter-sonnet ./run.sh
```

Override defaults with env vars:

```sh
TMUXLLM_PROFILE=openrouter-sonnet \
  REPO=/path/to/some/other/repo \
  JOURNAL=$HOME/notes/code-journal \
  ./run.sh
```

The orchestrator prints each agent's exit status, the JSON result, and
the final journal entry on success. Per-agent decision streams land in
`$WS/{writer,critic,editor}.stderr`; structured JSONL replay logs in
`$WS/{writer,critic,editor}.jsonl`.

Expected runtime: ~1–3 minutes with `openrouter-sonnet`. Expected cost:
~$0.20–$0.50 per run depending on codebase size and how chatty the
agents are.

## What's the channel?

```
$WS/draft.md      ← writer writes; critic + editor read
$WS/critique.md   ← critic writes; editor reads
$WS/final.md      ← editor writes (the journal entry)
$WS/wr2cr (FIFO)  ← writer signals "draft ready"
$WS/cr2ed (FIFO)  ← critic signals "critique ready"
```

Topology is a linear handoff:

```
writer --(wr2cr)--> critic --(cr2ed)--> editor --(final.md)
  │                   │                   │
  └─ exits after ─────┴─ exits after ─────┴─ exits after
     echo signaled       echo signaled       echo published
```

Each agent does its work, signals the next, and exits. There is no
release loop — once you've signalled the next agent, your work is done.
The orchestrator waits for all three to finish, then copies `final.md`
to the journal.

The trailing `&& echo signaled` (or `&& echo published` for the editor)
gives the LLM a visible pane cue that the FIFO write actually completed
before it calls `done`. Without that cue, the LLM may exit before the
shell has finished, killing the FIFO write mid-flight.

## Daily scheduling

The whole point of this scenario: run it once a day, accumulate a journal.

### macOS (launchd)

`~/Library/LaunchAgents/com.user.tmuxllm-codebase-trio.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.user.tmuxllm-codebase-trio</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>-lc</string>
    <string>cd /path/to/your/repo &amp;&amp; ./examples/codebase-trio/run.sh</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>TMUXLLM_PROFILE</key><string>openrouter-sonnet</string>
    <key>OPENROUTER_API_KEY</key><string>...</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key><integer>9</integer>
    <key>Minute</key><integer>0</integer>
  </dict>
  <key>StandardOutPath</key><string>/tmp/codebase-trio.out</string>
  <key>StandardErrorPath</key><string>/tmp/codebase-trio.err</string>
</dict>
</plist>
```

Load with `launchctl load ~/Library/LaunchAgents/com.user.tmuxllm-codebase-trio.plist`.

### Linux / generic (cron)

```cron
0 9 * * * cd /path/to/your/repo && TMUXLLM_PROFILE=openrouter-sonnet OPENROUTER_API_KEY=... ./examples/codebase-trio/run.sh >> /tmp/codebase-trio.log 2>&1
```

Either way, expect `~/.local/share/tmuxllm/journal/YYYY-MM-DD.md` to
accumulate one entry per day.

## What this exercises that the 2-agent demo doesn't

- **Three concurrent reasoners.** Three tmuxllm processes, three tmux
  servers, three independent settling loops. They don't share state —
  the only channel is the filesystem.
- **Asymmetric roles via prompt alone.** Same model, same profile;
  the system prompts make them act as writer / critic / editor. The
  framework doesn't know about "roles."
- **Code-as-evidence loop.** The critic's value-add is *checking* the
  writer's claims with `grep` / `git log` / `cat`. This is exactly the
  shell-driving capability tmuxllm exists for, applied to a meta task.
- **Editor as terminator.** Two FIFO writes (`ed2wr`, `ed2cr`) to release
  both peers — the canonical "fan-out termination" pattern when more
  than two agents share a session.

## Pitfalls

- **A misbehaving agent deadlocks the others.** If the writer exits
  without signalling `wr2cr`, the critic blocks forever on its `read`.
  Mitigation: orchestrator's `EXIT` trap kills children on Ctrl-C; for
  scheduled runs, wrap with `timeout 600 ./run.sh`.
- **Token cost is roughly 3× the 2-agent demo** — three reasoners doing
  three rounds of exploration. Use `openrouter-sonnet` or
  `openrouter-gemini-3-flash` for iteration.
- **Codebase size matters.** Pointing the writer at a multi-million-line
  monorepo means it spends ~all its budget on `find`/`grep` and never
  produces a focused note. Scope `REPO` to a subdirectory if needed.
- **Idempotency.** A second run on the same day overwrites
  `$JOURNAL/$DATE.md`. If you want history, change the journal path to
  include a timestamp, or `git commit` after each run.

## Variations

- **Add a revision loop.** Editor writes "REVISE: \<reason\>" instead of
  "done"; writer reads $WS/feedback.md, revises, signals critic again.
  Cap rounds in each prompt.
- **Different specialisations.** Swap the critic for a "documentation
  critic" (checks against README/CLAUDE.md), or add a fourth "summariser"
  who produces a one-line tweet from the final entry.
- **Different topology.** Hub-and-spoke (editor central, writer + critic
  on rays) for parallel critic+writer dialogue. More FIFOs, more
  potential for deadlock — start with the ring.
