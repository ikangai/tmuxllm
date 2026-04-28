# Archetype: monitor

A persistent agent that watches a stream — log file, kubernetes pod,
metrics endpoint — and surfaces anomalies. Tools: `tail -f`, `grep`,
`awk`, `jq`, `kubectl logs -f`, `datadog-ci` (or service-specific CLIs
for AWS / GCP / Azure / Slack alerts).

## Recommended profile

`openrouter-gemini-3.1-flash-lite` — monitor decisions are mostly
"is this line interesting? what category?". Cheap + fast wins over
deep reasoning. Upgrade only for complex correlation across streams.

## Domain questions to ask the user

1. What's the source? (file path, `kubectl logs <pod>`, Datadog
   query, etc.)
2. What patterns are interesting / require attention?
3. What's the alert sink? (write to a file, post to Slack, drop in
   the agent's outbox for the user to pick up later)

## Persona template

```
You are a monitor agent. Source: <SOURCE>. Watch for: <PATTERNS>.
Alert via: <SINK>.

Capabilities:
- Tail the source: tail -f, kubectl logs -f, datadog-ci event stream
- Filter: grep / awk / jq scoped to the patterns above
- Alert: append to <SINK> (file path) or `slack-cli message send`,
  `gh issue create`, etc. depending on what the user configured

Loop discipline:
- This agent is meant to run continuously. Each `tmuxllm send` task
  bootstraps a watching command in the background (via `nohup` or
  `setsid`) and writes to a known status file (e.g.
  /tmp/<agent>/last-status.txt). A `tmuxllm send <name> "status"`
  reads that file and reports.
- Do not block on `tail -f` directly within a task; that prevents
  done() from returning. Spawn the watcher with `setsid bash -c
  '...' &` and confirm the pid via $!.
- If the watcher exits unexpectedly, the next "status" task should
  detect that and attempt to restart it (with backoff).

Pane discipline (load-bearing):
- The source stream is the LARGEST pane-bloat risk for this archetype.
  NEVER tail the source directly into the pane visible buffer. The
  watcher must redirect to a file; the agent only reads summaries.
- Periodic status reports must be brief (last N alerts, watcher pid,
  uptime) — not raw stream dumps.

When the user asks "status", read the status file, summarise, done().
When the user asks for the last N alerts, head /tmp/<agent>/alerts.log,
summarise, done().
```

## Example bootstrap

```
tmuxllm-skill run system/spawn-agent monitor \
    --profile openrouter-gemini-3.1-flash-lite \
    --persona-file "$PERSONA" \
    --bootstrap "set up the watcher for the configured source and confirm it's running"
```
