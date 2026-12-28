# Claude Code backend

Select with `--executor-backend claude-code` (the package default). New actors use
`claude-sonnet-5-6` at `--worker-effort xhigh` unless local config or
`--worker-model` says otherwise.
Claude authentication or gateway setup must already work.

## Launch options

- `--claude-command /absolute/executable` overrides the configured Claude
  executable (default `claude`).
- `--worker-model sonnet` selects the native Claude model with the default
  `claude` command.
- Never fall back silently to another model or provider.

## How it runs

- Serial noninteractive turns in a persistent tmux runner, resuming one exact saved
  Claude session. A resume pulls outstanding inbox work without reissuing the
  handoff.
- The Builder's own inbox is polled locally every 2 seconds while idle, with no
  model call when empty. Manager notifications still use the shared watcher
  interval.
- Every turn uses `bypassPermissions`, sandbox disabled and fast mode disabled.
- Workspace trust must be `trusted`. `configured` is rejected because the runner
  cannot show a trust prompt.
- Inbox helpers validate the saved session and environment within the same-OS-user
  boundary. They do not need `CODEX_THREAD_ID`.

## Inspecting a Builder

`status` shows `executor_backend`, `claude_session_id`, `claude_initialized` and
`runtime_error`. A reserved session ID does not prove the Builder is ready. Watch
the stream with `tmux -L hordebash attach -t '<returned session>'`; the pane is a runner,
not an interactive prompt. A failed turn stops the runner. Stream logs persist in
`<state directory>/claude-runtime/<actor UUID>.jsonl` (private). Session history
stays in the launcher's configured Claude directory. Inspect the transcript and
outstanding claims before repeating `run-start`; do not blindly replay a plan.

## Review loop

When enabled, reviewers are native Claude Code Agent children using the saved
reviewer model (default `sonnet`, two of them) and inheriting executor
permissions. The runner pins `CLAUDE_CODE_SUBAGENT_MODEL`, and the review prompt
names the model. The identical-input, read-only, 500-word rules in the main skill
still apply. Older rows inherit their executor model; `status` shows the effective
reviewer model.

## Repairing a stopped Builder's launcher

A changed machine default does not update saved Builders. If resuming with a new
`--claude-command` fails with “different destination command”, stop the Builder,
then the bound Manager runs:

```bash
python3 /absolute/plugin/hordebash_cli.py set-worker-launcher --worker-id '<saved Worker UUID>' --claude-command '/absolute/path/to/claude'
```

This keeps the model, handoff, inbox and session, and does not launch or message
the Builder. Repeat the saved `run-start` afterward. If the old launcher used a
different Claude configuration directory, make sure the new one can read the saved
session first. Never reset session identity or edit SQLite to get around this
check. It rejects live Builders, active runners, other Managers and non-Claude
Builders.

## Idle recovery

Claude Builders get automatic idle nudges when the runner confirms a completed
turn and no outstanding background work (`defaults.worker_idle_nudge_seconds`,
default 600, 0 disables).
