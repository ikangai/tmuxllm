# Editor / Author — multi-agent coordination demo

Two `tmuxllm --json` processes coordinating via Unix IPC. Author drafts a
paragraph; editor critiques; they iterate until the editor writes
`APPROVED`. No tmuxllm code changes required — the orchestration is just
shell.

This is the canonical demonstration of the pattern documented in
[CLAUDE.md §Multi-agent IPC patterns](../../CLAUDE.md#multi-agent-ipc-patterns):
**FIFO for the turn signal, plain files for the artifact.**

## Run it

```sh
export ANTHROPIC_API_KEY=...        # whatever the profile needs
./run.sh
```

Override defaults with env vars:

```sh
TMUXLLM_PROFILE=openrouter-sonnet \
  TOPIC="why cast iron pans outlast nonstick" \
  ROUNDS=3 \
  ./run.sh
```

The orchestrator prints the round-by-round outcome and the final
manuscript on exit. Per-agent decision streams land in
`$WS/author.stderr` and `$WS/editor.stderr` — `tail -f` either to watch
live, or `tmux -L <socket> attach -t t` (socket name is in the stderr
file's first line) to watch the actual pane being driven.

## What's the channel?

```
$WS/manuscript.md   ← author writes, editor reads (artifact)
$WS/feedback.md     ← editor writes, author reads (artifact)
$WS/au2ed (FIFO)    ← author signals "draft ready"
$WS/ed2au (FIFO)    ← editor signals "feedback ready" or "APPROVED"
```

Why this combination?

- **Files for the artifact.** The manuscript IS the shared state.
  Inspectable, persistent across runs, diffable.
- **FIFOs for turn signals.** Blocking `cat <fifo>` gives natural
  backpressure — each agent waits without polling, and tmuxllm's
  settling gates wake the reasoner the moment a line lands.
- **Termination via sentinel.** Editor writes the literal word
  `APPROVED` to `ed2au`; author reads it, calls `done(success)`. No
  out-of-band coordination needed.

The pattern generalises: 2 peers + conversational interaction → FIFO +
files. For the full partition (when to switch to message queues,
SQLite, TCP), see CLAUDE.md.

## What this exercises in tmuxllm

Each agent's tmuxllm invocation runs its own LLM reasoner. The reasoner
encounters several situations a raw `bash -c` tool would mishandle:

- **`cat <fifo>` blocks indefinitely** — the pane goes quiet. tmuxllm's
  settling gates fire, the reasoner picks `wait`, returns when output
  arrives.
- **`echo ready > <fifo>` blocks until a reader connects** — same
  observation handling.
- **Multi-line file writes** — the LLM picks heredoc / `printf` /
  chained `echo`. The pane handles each as a normal command.
- **Stateful workflow across many turns** — `cd`, env state, command
  history all persist for the duration of the agent loop.

## Pitfalls

- **The demo can hang if an agent goes off-script.** If the LLM doesn't
  follow the protocol — e.g. forgets to write `APPROVED` and just
  exits — the other agent's blocking FIFO read waits forever. Ctrl-C
  the orchestrator; it'll kill both children.
- **Each run burns real LLM tokens** on the chosen profile (twice over,
  one bill per agent). Cheap profiles (`openrouter-gemini-3-flash`,
  `lmstudio`) are friendlier for iterating.
- **`/tmp` is shared on multi-user hosts.** Override `WS=/path/to/private/dir`
  if that's a concern.
- **Timeouts** are per-agent (the inner reasoner) rather than
  per-conversation. The `ROUNDS` cap in each goal is the protocol-level
  termination guard.

## Variations to try

- **Bigger draft, more rounds.** Switch to a longer-form topic and
  bump `ROUNDS=8`. Editor's "approve aggressively from round 3" hint
  in the prompt keeps it from looping forever.
- **Different personas.** Edit the goal heredocs in `run.sh` —
  e.g. "be a copyeditor focused on grammar" vs "be a developmental
  editor focused on argument structure" produces visibly different
  feedback.
- **Different protocols.** Swap the FIFO signal for a sentinel file
  (`touch ready`), or add a third agent (a researcher who answers
  factual questions on a third FIFO). The shell + Unix substrate
  scales naturally up to a few peers.
