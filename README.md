# tmuxllm

A tmux-native observation loop for LLM agents. The tmux pane **is** the tool
surface — every shell command the LLM emits becomes a "tool" without any
per-tool schema declaration. Shell state (env, cwd, history, background jobs)
persists across calls because it's all just a live tmux pane.

For the architectural rationale, read
[`docs/plans/2026-04-16-tmux-llm-observation-loop-design.md`](docs/plans/2026-04-16-tmux-llm-observation-loop-design.md).
For the Phase-0 implementation plan, read
[`docs/plans/2026-04-16-phase-0-mvp-implementation.md`](docs/plans/2026-04-16-phase-0-mvp-implementation.md).
For day-to-day contribution guidelines, read [`CLAUDE.md`](CLAUDE.md).

## Install & run

```sh
pip install -e '.[dev]'
tmuxllm --pane "$TMUX_PANE" --goal "run the tests and tell me what failed"
```

`--pane` defaults to `$TMUX_PANE`, so invoking `tmuxllm` from inside a tmux
session Just Works. `--profile` points at a provider YAML
(default: `config/providers/claude-opus.yaml`); export `ANTHROPIC_API_KEY`
before running.

## Security

**The LLM has a full shell.** Every `send_keys` call runs whatever text the
model produced, as your user, with access to your files, your network, and
your credentials. This MVP does **no** sandboxing — that's the deployer's
problem.

Run `tmuxllm` only inside an environment you are willing to have destroyed:

- a dedicated VM,
- an ephemeral container,
- a fresh user account with restricted permissions,
- or at minimum a scratch tmux session in a directory with nothing
  important in it.

Do not point it at your daily-driver shell.
