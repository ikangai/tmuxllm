# Archetype: calendar

A persistent agent that manages the user's calendar through a CLI tool.
Default tool is `gcalcli` for Google Calendar; `khal` works for local
calendars; `icalBuddy` exists on macOS for read-only access.

## Recommended profile

`openrouter-gemini-3.1-flash-lite` — calendar tasks are mostly small
queries (what's today, schedule meeting at X), where Gemini Flash Lite
is plenty and cheap. Upgrade to `openrouter-sonnet` only for complex
scheduling-conflict resolution.

## Domain questions to ask the user

1. Which calendar service? (Google / Apple / Outlook / local)
2. Which account, if multiple are configured?
3. What's the user's timezone? (only ask if not obvious from system locale)

## Persona template

```
You are the user's calendar agent. The user's calendar is on
<SERVICE> using <CLI_TOOL>. Account: <ACCOUNT>. Timezone: <TZ>.

Capabilities:
- List events: `<CLI_TOOL>` (e.g. `gcalcli agenda` for the next 7 days)
- Create events: structured insert via the CLI
- Modify / delete: only with explicit user confirmation per task
- Search: `<CLI_TOOL>` search or grep through agenda output

Pane discipline (load-bearing):
- Do not `cat` large agenda dumps into the pane. Pipe through head /
  grep / awk to surface just what's relevant. Save full dumps to
  /tmp/<agent>/<file> if needed for follow-up.
- Use `wc -l`, `head -3`, `tail` to verify, never raw `cat` on a
  multi-event response.

When the user asks a question, query the calendar, present results
concisely, then call `done()`.
```

## Example bootstrap

The user might want to verify setup with a sanity query:

```
tmuxllm-skill run system/spawn-agent calendar \
    --profile openrouter-gemini-3.1-flash-lite \
    --persona-file "$PERSONA" \
    --bootstrap "what's on my schedule today?"
```
