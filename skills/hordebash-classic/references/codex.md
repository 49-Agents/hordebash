# Codex backend

Select with `--executor-backend codex`. New actors use the model from
`--worker-model`, private local config (`defaults.codex_model`), or the Codex
user's configured default. Needs a signed-in Codex CLI with `codex queue`.

## Effort and speed

- New GPT actors default to effort `high`; for explicitly selected GPT actors the
  configured effort is kept (minimum `high`). The launcher pins
  `model_reasoning_effort` on launch and resume. Omitting the flag on resume keeps
  the last saved launch effort, including `xhigh` or `max`.
- `worker_launch_effort` records the launcher setting, not proof of the latest
  turn. Check runtime telemetry to confirm it was adopted.
- Normal speed only. The launcher sets `service_tier="default"` on every launch
  and resume. Existing sessions need a controlled resume to pick up changes.

## Permissions and trust

- Every launch and resume passes `--sandbox danger-full-access
  --ask-for-approval never`. Use the launcher; do not build a restricted Codex
  command by hand. These do not widen the handoff's merge, deploy or external-send
  scope.
- `run-start` defaults to `--workspace-trust trusted`, applied as an
  exact-workspace Codex configuration override for that one invocation so project
  configuration and instructions load. It does not change the user's global Codex
  configuration. Use `--workspace-trust configured` to get the user's normal Codex
  trust settings and prompts. Login and hook trust are separate.
- For an actor on old permissions, or stalled at a directory-trust prompt: use the
  updated helper's `stop-actor --worker-id '<ID>'`, then repeat the original
  `run-start` with the same state, identities, model, workspace and handoff. The
  restart applies full access and the trust override and keeps the bound
  conversation. Do not inject keystrokes; if the prompt persists after one
  restart, report the exact blocker.

## Identity and wake-ups

- The actor binds its real `CODEX_THREAD_ID` with `bind-session`.
  `awaiting_actor_binding` means it has not yet registered its Codex conversation.
- Inbox claims are bound to the current Codex thread and home. Replies from another
  Codex task are rejected.
- Wake-ups arrive as coalesced `codex queue` messages on the shared watcher
  interval. Queue acceptance means Codex accepted the message, not that the work
  was implemented or reviewed.
- For an uncertain wake-up, inspect that exact Codex task before
  `resolve-notification --recipient-id ID --delivered` or `--retry`. It works only
  from the recipient's own bound task.

## Review loop

Reviewers are Codex native subagents, using the saved reviewer model (retaining the
executor model unless configured otherwise) and the same full-access,
never-approval configuration. Record any model-specific review limits in private
local config.

## Idle recovery

Not supported yet: launch output reports `idle_nudge_supported=false` until
reliable live-activity detection exists. Do not substitute Manager polling or
manual wake-ups. The no-interim-report and ask-on-blocker instructions work
regardless.
