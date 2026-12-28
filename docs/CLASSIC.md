# The classic Hordebash loop

This is the older, simpler part of Hordebash: one Manager and one Builder, with no fleet server and no page. For the fleet, see the [README](../README.md).

Hordebash splits one piece of work between two roles:

- **Manager** plans, writes the handoff, dispatches, answers blocker questions,
  reviews the result against the plan, and approves. Manager owns every decision.
- **Builder** implements the plan in its own tmux session and worktree, runs the
  checks the handoff names, sends one completion report, and asks instead of
  deciding when the plan leaves something open.

Neither role is tied to a particular AI product. Claude Code and Codex are
interchangeable executors for the Builder, chosen with
`--executor-backend`. Role rules live in the skill
([workflow](../skills/hordebash-classic/SKILL.md)); backend specifics are in
[references](../skills/hordebash-classic/references/backends.md).

Invoke the skill by saying **run the classic Hordebash loop for this task** after discussing
your issue with Manager. Manager prepares the handoff, launches Builders in tmux,
reviews reports, and sends corrections until approving the work. The default loop
uses the configured default backend (package default: Claude Code, Sonnet 5.6,
xhigh effort) with self-review off; Manager still reviews the result. Existing
Builders retain their saved backend, model and effort on resume.

In the CLI and saved state the Builder still appears as a *Worker* (`--worker-name`,
`--worker-id`, `stop-actor`); those names are stable.

**Subagents and Builders may explore, implement, and review; never plan or
design.** Manager authors all plans/designs and decides architecture, scope, task
breakdowns, sequencing, tradeoffs, and acceptance criteria. Exploration returns
evidence; implementation follows Manager's decisions; review returns findings
against the requirements, including when reviewing a Manager-authored plan. Missing
decisions go back to Manager through `ask-question`. This applies to nested
subagents too; renaming planning as exploration or review does not authorize it.

Builders use tmux on the same host. Full messages live in SQLite with sender, run,
review-thread and message IDs. No external business platform service or credentials
are needed, and there is no terminal-paste delivery. **Claude Code and Codex can
both be the Manager**, with any Builder backend. A Codex Manager is woken by a
pushed `codex queue` message; a Claude Code Manager runs `hordebash_cli.py wait` as a
background command whose exit wakes the conversation. Claude Code and DeepSeek
Builders pull the same inbox with a local runner. See
[Manager hosts](../skills/hordebash-classic/references/backends.md#manager-hosts).

## Requirements

- Python 3.10+ and tmux.
- For the Manager host: Codex (with `codex queue` support, developed against CLI
  0.155.1) or Claude Code. Manager and Builders must run on the same machine; this
  version is not a cross-machine inbox service.
- For each Builder backend you use: Codex configured with a model, an
  authenticated `claude` executable (or a provider-specific one selected in local
  configuration), or the local `deep` harness.
- A model chosen by `--worker-model`, the backend's configured default, or a private
  local configuration file.

New Claude Code Builders default to Sonnet 5.6 with xhigh effort. Codex Builders use
Codex's configured default model unless overridden by `--worker-model` or private
local configuration. Inbox and review behavior is shared across backends. Existing
Builders retain saved models on resume. There is no silent model or provider
fallback.

Optional machine-specific model aliases, launchers, and capability overrides belong
in the private local config, not this repository. Set `HORDEBASH_LOCAL_CONFIG` to a JSON
file, or use `~/.hordebash/local.json`. Example:

```json
{
  "defaults": {
    "executor_backend": "claude-code",
    "claude_model": "claude-sonnet-5-6",
    "claude_effort": "xhigh",
    "reviewer_model": "sonnet",
    "review_loop": false,
    "n_reviewers": 2,
    "codex_model": "your-local-model"
  },
  "models": {
    "your-local-model": {
      "reasoning_effort_supported": false,
      "reasoning_mode": "provider-default",
      "reasoning_effort": "none",
      "reviewer_model": "your-local-model",
      "claude_command": "/path/to/local-launcher"
    }
  }
}
```

Model option entries are optional. Omit a model-specific capability entry when
normal Codex effort behavior applies. Keep local config and raw telemetry outside
Git; the repository ignores common local config filenames.

Every Codex actor launch and resume explicitly uses `service_tier="default"` (normal
speed, not fast/priority), overriding inherited speed preferences.

For explicitly selected GPT actors, reasoning effort defaults to **high**, pinned with `model_reasoning_effort` on
launch and resume. Preserve the configured effort; only change it on an explicit
owner request, never based on task complexity or plan length. Only high,
xhigh and max are accepted. Omitting the flag preserves an actor's saved effort
on resume; older actors without a saved effort default to high.
Already-running terminals require controlled stop/resume to adopt a change:
`effort_restart_required` reports that need without interrupting their work.
The returned/status `worker_launch_effort` records the last launch setting, not
the observed effort of subsequent turns. Confirm actual effort in telemetry.

Every Codex actor launch and resume uses `danger-full-access` with approval policy
`never`, by design. This gives Worker filesystem and network access
without command approval prompts, including access to shared Git metadata.
Actor launches disable the interactive CLI update check so unattended startup
does not stop at an update menu. Hordebash trusts the selected actor workspace for each launch
and resume by default, using a Codex CLI configuration override. This applies to
Hordebash launches in any directory, including newly created worktrees. Trust allows
Codex to load that workspace's project configuration and instructions.

The override is scoped to the actor invocation; it does not edit your Codex
configuration or trust other directories for unrelated Codex sessions. Use
`--workspace-trust configured` to use your existing Codex trust settings and
interactive prompts instead. Login and hook trust remain separate and can
require owner attention. Full access does not authorize merges, deployments, or
other actions outside the assigned task.

## Executor backend

New Claude Code actors default to `claude-sonnet-5-6` with xhigh effort.
Codex uses its configured model. Explicit model/effort flags override these defaults;
resumes preserve saved settings.

Choose the CLI independently of the model:

```bash
# Add to run-start; the remaining required arguments stay the same:
--executor-backend codex       # Codex configured model
--executor-backend claude-code # default; defaults to Sonnet 5.6, xhigh effort
# Native Claude instead, with existing authentication:
--executor-backend claude-code --worker-model sonnet
```

`--claude-command /absolute/executable` overrides the Claude launcher (a single
executable, not a shell command). Backend, executable, model and session are saved;
resumes retain them. Existing actors stay Codex. Backend changes require a new
actor, with outstanding work reconciled by Manager.

To repair a saved launcher, the bound Manager first stops the Worker, then runs:

```sh
python3 hordebash_cli.py set-worker-launcher --worker-id WORKER_ID --claude-command /absolute/path/to/claude
```

Then repeat the original `run-start` command to resume. This changes only the saved
executable; it preserves the model, arguments, plan, inbox, and native session ID.
It rejects live Workers, active runners, other Managers, and non-Claude Workers.
Normal `run-start` identity checks remain strict. Updating defaults only affects new
Workers. If the old launcher used a separate Claude configuration directory, ensure
the replacement can access the existing native session before resuming. This command
does not copy transcripts, reset conversation state, launch a Worker, or send messages.

Claude turns run serially inside tmux using `claude -p --session-id UUID`, then
`--resume UUID`. The runner polls SQLite every two seconds when idle, without
model calls for empty polls. Manager receives replies through the existing shared
watcher. Both use the same claim/ack/reply-to semantics. Claude helpers bind to the
saved actor/session environment, within the existing same-OS-user trust boundary.

Every Claude turn sets `bypassPermissions`, disables sandboxing and fast mode,
and inherits the configured provider authentication. Native reviewers use Claude's
Agent tool and use the saved reviewer model when self-review is explicitly enabled.
The optional gate uses `--reviewLoop true --n_reviewers 2`, identical plan input
and read/comment-only assignments. The gate
is an instruction policy, not proof that the reviews occurred. Custom routed
models may not map Hordebash effort settings to provider-specific reasoning controls;
native Claude defaults to xhigh and accepts medium/high/xhigh/max effort subject
to its model support. No provider/model fallback is performed.

Claude requires the default `--workspace-trust trusted`; noninteractive Claude
loads the selected workspace's configuration and cannot offer trust prompts.
Managed policy still applies. The runner stops on failed turns/permission denials;
`status` exposes `runtime_error`, `claude_initialized` and `claude_session_id`.
Inspect tmux output and the native transcript before explicitly resuming. Resumes
request outstanding inbox work, without reissuing a completed initial handoff.
The private `<state directory>/claude-runtime/<actor UUID>.jsonl` log retains
stdout/stderr even if the tmux pane exits. History remains in Claude's configured directory.
Use the returned `tmux_session` with `tmux -L hordebash attach -t SESSION` to watch JSON
stream output; this pane is a runner, not an interactive Claude prompt.

CLI details: [Claude headless mode](https://code.claude.com/docs/en/headless),
[fast-mode controls](https://code.claude.com/docs/en/fast-mode).

## CLI example

Run from the Manager conversation. `CODEX_THREAD_ID` (Codex) or
`CLAUDE_CODE_SESSION_ID` (Claude Code) supplies its real identity; if both are set,
Codex wins unless you pass `--manager-provider claude-code`. Use
`--manager-thread UUID` only when you already know the exact Manager session ID.
On a Claude Code Manager, start the `wait` command from the `manager_wakeup` field
of the output in the background, then end your turn.

```bash
# Generate and save this once before launch; keep it for retries.
python3 -c 'import uuid; print(uuid.uuid4())'
python3 /absolute/plugin/hordebash_cli.py run-start \
  --run-id '<saved UUID>' --goal 'Implement the parser change' \
  --workspace '/absolute/actor/worktree' --worker-name 'parser' \
  --handoff-file '/absolute/handoff.md' --interval 300
```

The handoff is part of the initial CLI prompt. The actor registers its own native
Codex thread using `bind-session`, then works and uses `send-reply` or
`ask-question` to contact only its bound Manager. A process being launched is not
proof of readiness: inspect `status` and the returned tmux session if binding
has not completed.

Worker sends no interim progress reports or periodic updates. It sends one complete
report at the end of the assignment, and one at the end of each requested revision
round, then waits for Manager's review. Blockers, planning input, ambiguity, and
decisions go to Manager through `ask-question`; Worker waits for direction before
doing the affected work and does not decide independently. Final approval needs
no acknowledgement. The launcher includes this policy on initial launch and resume.

The launcher starts one watcher per SQLite store. The default interval is 300
seconds; a later run-start updates the shared interval. Multiple independent
actors use the same run UUID and goal, different names and worktrees. Their
session names contain complete run and actor UUIDs.

```bash
python3 /absolute/plugin/hordebash_cli.py send --thread-id '<review thread>' \
  --body-file /absolute/review.md --idempotency-key '<saved key>' [--reply-to ID]
python3 /absolute/plugin/hordebash_cli.py approve --thread-id '<review thread>' \
  --body-file /absolute/approval.md --idempotency-key '<saved key>'
python3 /absolute/plugin/hordebash_cli.py status --run-id '<saved UUID>'
python3 /absolute/plugin/hordebash_cli.py messages --thread-id '<review thread>'
```

Approval queues the established `ASTRA_APPROVED` wire marker for compatibility.
The run becomes approved after every Worker's
workstream is approved. Nothing is automatically merged or deployed.

## Optional native review loop

Add `--reviewLoop true --n_reviewers 2` to `run-start` to enable review after
implementation and before the executor reports to Manager. Defaults for new actors
are `reviewLoop=false` and `n_reviewers=2` unless overridden in local configuration; both persist per actor and are reported
by status. Omitted options retain saved settings on resume. Changing settings for
a live actor requires stop/resume; the helper does not silently interrupt it.

The executor creates exactly that many native subagents of its selected backend, inheriting its
model and full-access settings. Claude Code actors use Sonnet reviewers by default.
Launch the reviewers concurrently as one batch where the backend allows it. Use
`--reviewLoop false` to opt out. Every reviewer gets the same complete current
Manager plan and worktree, with no conversation fork or specialized review areas.
They only inspect whether the implementation matches the plan: omissions,
discrepancies and unplanned additions. No code edits, file writes, tests/builds,
planning/design, or nested reviewers. Each replies only to the executor with
at most 500 words of evidence-backed findings. Full access remains enabled;
the no-edit restriction is an instruction, not a filesystem sandbox.

The executor treats the reports as fallible intern feedback: independently
confirms findings, fixes only those it judges valid within the plan, and sends
one final report to Manager after fixes. Design/scope ambiguities still go to Manager.
It runs one batch per implementation/revision round, using batches if native
concurrency is limited. No recursive review loop or requirement for consensus.
Missing native tools or failed reviewers must be reported, not counted as success.
The gate is delivered in the actor's bootstrap/resume policy; it is not a new
tmux service or a machine-enforced certification of review completion.

## Persistence and recovery

State defaults to `~/.hordebash/state.sqlite3`, configurable through
`--state` or `HORDEBASH_STATE`. The store is private local coordination, not a security
boundary between programs running as the same OS user. It includes full handoffs
and message bodies; keep it out of Git and shared folders.

Repeat the same run-start arguments to reuse the saved identities, restart the
watcher if absent, and resume the actor's **exact saved Codex conversation**.
Changed handoffs, models, or destinations under the same actor are rejected.
The original unbound actor receives bootstrap again if its process disappeared.
`stop-actor --worker-id ID` stops only that actor's owned tmux session and retains
its conversation. The optional `HORDEBASH_TMUX_SOCKET` selects the isolated tmux server
(default `hordebash`).

An already running actor keeps its original permissions and trust settings.
After upgrading, the bound Manager can use `stop-actor --worker-id ID`, then repeat
the original `run-start` command using the updated helper. The launcher applies
full access and workspace trust before starting Codex; no terminal keystrokes are needed. Keep
the same state path, run ID, actor name, workspace, model, and handoff. A bound
actor resumes its saved conversation; an unbound actor receives bootstrap again.

Messages remain in read-only thread history. Delivery queues one small wake-up per
recipient across review threads; it directs the bound task to `inbox next`, where
full bodies are returned. Several pending messages coalesce into one wake-up.
Claims are recipient-bound to the current Codex thread and home, limited to 1–100
messages (default 20), and expire after 15 minutes. Acknowledge only processed IDs
with the returned token. A reply can use `--reply-to ID` to mark that incoming
message handled in the same transaction as sending; approval never consumes other
messages implicitly. Save claim tokens and IDs before lengthy work, acknowledge each
processed batch, then keep calling `inbox next` until empty. Empty or delayed wake-ups
must be silent. `status` reports unhandled, available, claimed, and uncertain message
counts plus notification state/error for each run recipient; its compatibility
`pending_messages` value now means unhandled messages in that stream.

Delivery claims are transactional, and the delivery worker is locked per store.
A successful queue call records transport acceptance, not model completion.
Ambiguous queue failures and interrupted dispatches become `uncertain`. Inspect
the exact destination before `resolve-notification --recipient-id ID --delivered`
or `--retry`, or `resolve-delivery --message-id ID --delivered` / `--retry` for
legacy message deliveries; automatic retries could duplicate work. Messages carry stable IDs so
agents can also recognize a repeated message. Offline/unbound actors keep their
messages pending. Legacy messages already in existing stores are marked legacy
during migration and are not automatically renotified, so migration cannot flood
old history. Reconcile an old queued envelope by ID with `inbox next --message-id ID`,
then acknowledge it normally. Legacy pending or safely claimed-but-not-dispatched
transport rows become eligible for coalesced wake-ups. Legacy uncertain rows remain
quarantined; `resolve-delivery --message-id ID --retry` explicitly makes one eligible.
No history or Codex queue rows are deleted.
Watcher diagnostics are visible in its tmux session.

```bash
python3 /absolute/plugin/hordebash_cli.py inbox next --limit 20
python3 /absolute/plugin/hordebash_cli.py inbox acknowledge --token '<claim token>' --message-id 123
```

## Installation and checks

See [Installation](INSTALL.md) for standalone CLI and Codex plugin setup.
The plugin contains two skills: the short `/Hordebash` entrypoint and the full workflow.
Start a new task after installation. Helpers resolve from the installed plugin
directory, independently of the source checkout.

Package defaults are fallbacks, not settings imposed on your machine. Local
configuration can disable self-review or select another supported executor.

```bash
PYTHONPATH=tests python3 -m unittest test_cleanup test_worker_policy -v
```

See `docs/VERIFICATION.md` for the evidence and remaining runtime limits from the
latest end-to-end check.

### Reviewer model default

When self-review is explicitly enabled, native Claude Code actors use two parallel **Sonnet** reviewers (`reviewer_model=sonnet`)
in one review batch per completed implementation/revision round. Execution stays
on Sonnet 5.6 with xhigh effort. The runner pins `CLAUDE_CODE_SUBAGENT_MODEL` and the
review prompt names the saved reviewer model. All reviewers still receive identical
plan/worktree input and may only read and comment. `reviewLoop=false` disables it.
Existing actors keep their saved policy (older rows inherit their executor model).
Codex actors inherit their selected executor model for reviews. Status reports the
effective reviewer model.

## Local Worker instructions and idle recovery

Private `local.json` may add instructions without rebuilding the plugin:

```json
{
  "defaults": {
    "worker_extra_instructions": "Run only focused tests covering changed behavior and directly affected integrations. Do not run full test suites unless the owner explicitly requests them.",
    "worker_idle_nudge_seconds": 600
  }
}
```

These instructions are appended to Worker bootstrap and resume prompts on both
backends, and every subsequent Claude runner turn. They do not grant permissions
or override explicit owner requests. Codex sessions already running need a normal
resume to adopt prompt changes. Keep personal instructions out of the public repo.

Claude idle recovery defaults to 600 seconds; `0` disables it. The serial runner
waits until a successful process has exited with an end-turn result, no queued
turns, and all reported native subagents completed. Missing/uncertain activity
metadata disables nudging. It never interrupts a running process or infers idle
from quiet terminal output. The nudge continues the existing assignment: complete
an outstanding configured review only if enabled, send the final report, ask a
blocker question, or continue work. No progress messages are requested.

Reports, questions awaiting Manager, pending/uncertain inbox work, runtime errors,
inactive and approved Workers suppress nudges. One durable nudge is allowed per
assignment generation (initial handoff or latest Manager input), including across
restarts. A failed nudge is not automatically retried. Restarting the runner resets
the idle timer conservatively. This is recovery, not a progress monitor.

Codex idle nudging is currently **unsupported**: launch output explicitly reports
`idle_nudge_supported=false`. No reliable live turn-state signal is available in
this integration; a silent transcript is not proof of inactivity. Local prompt
instructions work for Codex independently of that limitation.

## Approved Worker cleanup

The watcher closes owned Worker tmux sessions after approval and at least 24 hours
without inbox activity in either direction. The clock uses the latest message
creation, delivery, read or acknowledgement timestamp, so late handling restarts
the grace period. Pending, leased or uncertain messages prevent cleanup. Missing
history and malformed timestamps are not treated as idle. Both backends are
covered; this uses inbox silence plus approval, not inferred model/CPU inactivity.

Cleanup rechecks approval and messages under the startup lock and a database
write lock, verifies tmux ownership, and closes only that Worker session. It keeps
native conversations, inbox records and Git worktrees. It runs on the next watcher
poll after 24 hours (normally within five minutes). Workers that exit normally
earlier remain closed. Updating the watcher is required to activate this policy.

## Explicit Gemini (Antigravity) workers

`--executor-backend gemini` runs Google's Antigravity CLI (`agy acp`) as the Builder
over ACP. It needs `defaults.gemini_home` in the private local config (the home that
holds the `agy` sign-in), takes `--worker-model` and `--worker-effort`
(`low/medium/high/xhigh`), and requires self-review off. See
[launch and limits](../skills/hordebash-classic/references/gemini.md).

## DeepSeek

The code has a DeepSeek route (`--executor-backend deepseek`). It needs a separate
DeepSeek harness (the `deep` command) that is not part of Hordebash, and it is
unsupported. Without the harness, selecting it stops with a clear error.
