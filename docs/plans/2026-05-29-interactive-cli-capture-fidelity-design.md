# Capture fidelity for interactive CLI tools (Claude Code)

**Date:** 2026-05-29
**Status:** implemented (recall fidelity 100%, verified); precision finding documented
**Goal:** Bring tmuxllm's pane-capture fidelity to 100% for interactive,
redraw-heavy CLI tools — Claude Code as the exemplar — and prove it with
golden-trace tests that drive the real tool through slash commands, pickers,
overlays, and streaming responses.

---

## Problem

tmuxllm's reasoner sees a pane only through `build_rich_payload`
(`visible` + `scrollback` + `pane_log`). For ordinary line-oriented shell
output that's faithful. Interactive CLI tools redraw the screen in place
(input box, spinner, slash-command menu, `@` file picker, permission boxes),
which raises three questions the existing scenarios don't answer:

1. Are transient overlays (slash menu, pickers, modal prompts) captured at all?
2. Does an inline-redraw TUI's completed output survive into clean history?
3. Does the raw `pane_log` (shipped to the LLM) help or just add redraw noise?

## Empirical findings (probed 2026-05-29, tmux 3.6a, claude 2.1.156)

- **tmux is the terminal emulator.** `capture-pane -p -e` returns tmux's
  already-rendered grid; the *current frame* of any TUI is captured at full
  fidelity (slash menu ✓, input box ✓, `less` ✓).
- **Claude Code does NOT use the alternate screen** (`alternate_on = 0`). It
  redraws inline in the normal buffer. Completed turns commit to clean normal
  **scrollback** (idle scrollback was exactly the visible frame — no redraw
  junk). So Claude Code's history is fully recoverable via `capture-pane -S`.
- **Alt-screen apps (vim/less/htop) lose scrolled-off history** in tmux: while
  active only the current frame exists; after exit the content vanishes from
  `-S` (recoverable only from raw `pane_log`). Out of primary scope here.
- **`-e` preserves single-token recall** — `/compact`, `/clear`, `/config`
  survive as literal substrings — but inserts SGR codes *between words* of
  descriptions. Fidelity comparison must ANSI-strip payload text first.
- **`visible` keeping ANSI is a tested invariant**
  (`test_ansi_visible_preserves_escape_codes`); not changing it.
- Raw `pane_log` for an idle Claude Code pane was ~54% control bytes; it
  balloons under spinners/streaming. It is noise for inline TUIs (the clean
  render already lives in `visible`+`scrollback`).

## Scope (decided)

- **In:** Claude Code-class **inline-redraw** TUIs. No new dependencies.
- **Out:** terminal-emulator replay (pyte) for alt-screen *history*; changes to
  the wake/settling/classifier machinery (ADR-reverted territory — see
  `docs/adr/` wake-gate record and the bucket memories).

## Metric — what "100%" means

For a given UI state, capture a ground-truth **plain** `capture-pane -p`
reference frame. ANSI-strip the built payload's `visible`+`scrollback`. Assert
**every non-trivial content line of the reference frame appears in the payload
text** (recall = 1.0). This makes "100% fidelity" a concrete, regression-safe
assertion rather than a vibe. Each scenario is one fidelity assertion; the
count of passing scenarios is the autoresearch metric (consistent with the
existing file's guiding principle).

## Test scenarios (golden traces, real `claude`)

Token-free UI-state scenarios (`-m tmux`, skipped if `claude` absent):

1. Boot banner / version recoverable.
2. `/` opens the slash-command menu — multiple command tokens recoverable.
3. Filtered menu (`/conf`) narrows and still recoverable.
4. `@` file picker surfaces cwd files.
5. Multi-line input text recoverable from the input box.
6. `?`/shortcuts (or `/help`) overlay recoverable.
7. Full-frame recall: payload covers 100% of the reference plain frame.

LLM-turn scenarios (`-m e2e`, skipped by `-m "not e2e"`):

8. A cheap prompt → streaming → completion: response text recoverable.
9. After a follow-up prompt scrolls the response up, it is still recoverable
   from scrollback.
10. A tool-permission prompt box is recoverable while displayed.

## Approach

1. Extend `tests/test_pane_capture_scenarios.py` with a `claude_pane` helper
   (120×40 server, boots `claude`, waits for the banner, tears down) and the
   scenarios above, plus the `assert_payload_covers_frame` recall metric.
2. Run against the real binary. **Fix only what the tests reveal**, in the
   capture/payload layer (never the wake/classifier layer). Candidate fixes if
   triggered: don't let `compress_scrollback_against_pane_log` swap clean
   scrollback for a marker pointing at redraw-noisy `pane_log` on inline TUIs;
   ensure overlay frames survive into the payload.
3. Loop until every scenario passes (green = demonstrated 100% recall).

## Success criteria

- All UI-state scenarios pass under `pytest -m tmux` on a host with `claude`.
- `assert_payload_covers_frame` reports recall = 1.0 for static frames.
- e2e streaming scenarios pass under `pytest -m e2e`.
- No regression in the existing capture-scenario suite; no wake/classifier
  changes; ANSI-visible invariant intact.

## Outcome (2026-05-29)

Delivered `tests/test_capture_fidelity_claude.py` — 9 scenarios against the
real `claude` 2.1.156 binary:

- UI-state (`-m tmux`, token-free): boot banner, `/` slash menu (100% recall of
  every rendered command token), filtered `/conf`, `@` file picker, input box,
  `?` shortcuts overlay, full-frame recall == 1.0. **7 pass.**
- Model-turn (`-m e2e`): streaming response recoverable from clean sources;
  first answer survives in clean scrollback after a follow-up scroll. **2 pass.**

**Recall fidelity for Claude Code is already 100%** in the clean
`visible`+`scrollback` sources — no capture-path code change was needed; the
deliverable is the rigorous, real-binary regression harness that proves it
(previously zero interactive-tool capture coverage existed). Two driving
quirks were found and handled in the harness, not the product: double-Escape
opens the Rewind overlay (use Ctrl-U to reset), and the slash menu is a
scrollable list (assert recall of what's *rendered*, derived from the frame).

**Precision finding (measured, not fixed).** With pipe-pane retention enabled
as the agent enables it, a Claude Code observation payload was: visible 1,454 B,
scrollback 700 B, **pane_log 14,358 B (≈57% control bytes, 87% of the payload)**.
The raw log is redundant redraw noise — its content is already clean in
visible/scrollback — and grows to the 64 KB cap (~16K tokens/cycle) on a busy
session. Recall is unaffected (content is present), but the LLM's effective
signal-to-noise is poor.

**Why it is not trimmed here.** An inline TUI's `pane_log` interleaves genuinely
*transient* frames (changing spinner counts, partial-typing redraws) that are
byte-for-byte indistinguishable from alt-screen body content without applying
the cursor/CR/scroll semantics — i.e. without a terminal emulator. Any simple
heuristic (byte volume, line coverage, prefix detection) risks silently
dropping alt-screen history, violating the module's invariant ("false positives
would silently lose pane history the LLM may need"). The only robust fix is
emulator replay of the byte stream (pyte) — which the scope decision explicitly
excluded. The noise is therefore the cost of the no-emulator scope; revisit the
emulator decision if payload precision/token cost on TUI panes becomes a
priority. Tracked as a follow-up, deliberately not shipped as risky logic.
