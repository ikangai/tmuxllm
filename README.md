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

Recommended install (isolated, globally callable, no venv to activate):

```sh
pipx install .
```

(Install pipx first with `brew install pipx && pipx ensurepath` if you don't
have it.) Then from any directory:

```sh
export OPENROUTER_API_KEY=...                       # whichever provider you pick
export TMUXLLM_PROFILE=openrouter-gemini-3-flash    # see the Providers table below
tmuxllm "install deps with npm install and run npm test"
```

`tmuxllm <goal>` auto-spawns an isolated tmux session (dedicated socket,
session name `t`), drives it toward the goal, and prints `success: ...` or
`failure: ...` on exit. Tool decisions stream to stderr so you can watch
progress. The command prints an `attach to watch` hint — run that in a
second terminal if you want to see the shell get driven live.

Power-user flags:
- `--pane %N` — drive an existing pane instead of spawning one. Useful when
  you're already inside tmux.
- `--profile <short-name|path.yaml>` — pick a bundled profile (see below) or
  pass a YAML path. Also honours `$TMUXLLM_PROFILE`.
- `--keep` — leave the spawned session alive after exit for inspection.

For local development, `pip install -e '.[dev]'` inside a venv works too.

## Providers

| Profile | Model | API key env |
| --- | --- | --- |
| `claude-opus` | `anthropic/claude-opus-4-7` | `ANTHROPIC_API_KEY` |
| `openrouter-gemini-3-flash` | `openrouter/google/gemini-3-flash-preview` | `OPENROUTER_API_KEY` |
| `openrouter-sonnet` | `openrouter/anthropic/claude-sonnet-4.5` | `OPENROUTER_API_KEY` |
| `openai-gpt4o-mini` | `openai/gpt-4o-mini` | `OPENAI_API_KEY` |
| `lmstudio` | `lm_studio/qwen2.5-7b-instruct` | (none, local) |
| `ollama-qwen` | `ollama_chat/qwen2.5:7b` | (none, local) |

`openrouter-gemini-3-flash` is the cheap default for OpenRouter (1M context,
~$0.50/$3 per Mtok in/out, fast). Sonnet is shipped for the higher-quality
runs.

Provider routing is done by LiteLLM via the `model:` prefix. A profile for any
OpenAI-compatible endpoint (OpenRouter, OpenAI, LM Studio, Ollama, …) needs
`tool_dialect: openai`; without it, tool schemas are sent in Anthropic-native
shape and the model sees tools with no argument definitions. Anthropic direct
uses `tool_dialect: anthropic` (the default).

For local model profiles (LM Studio, Ollama), adjust the `model:` to match
whatever you have loaded. Small local models may need the other budgets
tightened — see the comments in the design doc §7.

## Tests

```sh
pytest                  # full suite
pytest -m "not e2e"     # skip e2e (real LLM + real tmux)
pytest -m e2e           # e2e only; requires the profile's API key + npm
```

If `import tmuxllm` fails under pytest on Python 3.14 + macOS even though
`pip install -e` succeeded, `site.py` is skipping a `.pth` file whose
`UF_HIDDEN` flag got set (happens in some sandboxed filesystem layers):

```sh
chflags nohidden .venv/lib/python*/site-packages/*.pth
# or run tests with an explicit sys.path override:
PYTHONPATH=src pytest
```

If the e2e hits `Duplicate encoding name gpt2 in tiktoken plugin
tiktoken_ext.openai_public`, macOS copy-on-write left a `openai_public 2.py`
dupe in the venv. Remove it:

```sh
find .venv -name "* 2.py" -delete
find .venv -type d -name "* 2" -exec rm -rf {} +
```

## Security

**The LLM has a full shell.** Every `send_text` / `send_key` call runs whatever text the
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
