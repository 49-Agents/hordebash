---
name: hordebash-classic
description: "Classic Hordebash loop. Invoke only when the user asks for the classic Hordebash loop (one Manager, one Builder); for any other Hordebash request use the hordebash fleet skill. A Manager plans and reviews; a Builder implements in its own tmux session and worktree; both exchange full inbox messages until the Manager approves. Works with any supported executor backend."
---

> **For most work, use the fleet.** Read and follow [Hordebash fleet](../hordebash/SKILL.md)
> instead. Use the old workflow below only when the owner asks for the classic loop.

# Hordebash: Manager and Builder

Hordebash splits one piece of work between two roles. This file defines the roles, the
contract between them, and the lifecycle. It does not depend on which AI product
fills either role. Product-specific launch flags, permissions and limits live in
[backends](references/backends.md) and the per-backend files it links.

## The two roles

**Manager** owns decisions.
- Reads the code and instructions, then writes the plan: scope, design, ordered
  steps, acceptance criteria, and tradeoffs.
- Writes the handoff, dispatches the Builder, and then ends its turn.
- Answers the Builder's blocker questions with explicit direction.
- Reviews the completed work against the plan, sends numbered corrections, and
  gives final approval. Escalates owner-level decisions to the user.

**Builder** owns execution.
- Works only in its own worktree, on the Manager's already-decided plan.
- Implements, checks its own work with the checks the handoff names, and commits
  if asked.
- Sends one completion report when the whole assignment is finished, then waits.
- Asks a question (`ask-question`) instead of deciding anything the plan leaves
  open. It never plans, redesigns, changes scope, or makes tradeoffs itself.

A Builder may also be given an exploration or review assignment (see the role
boundary below). Whatever the assignment, the Builder returns facts and evidence;
the Manager decides.

**Names in the tooling.** The CLI, saved state and wire messages predate this
wording: the Builder appears as a *Worker* (`--worker-name`, `--worker-id`,
`stop-actor`), roles as *actors*, and approval as the `ASTRA_APPROVED` marker.
These names are stable; keep using them in commands.

## Manager execution boundary — mandatory

- After dispatch, send one brief handoff confirmation and **END YOUR TURN**.
- Waiting is asynchronous. The Manager is notified when the Builder reports
  completion or asks a question: pushed by the watcher on a Codex host, or by the
  background `wait` command on a Claude Code host (see `manager_wakeup` in the
  `run-start` output and [Manager hosts](references/backends.md#manager-hosts)).
  Start that background command once, then end the turn. Do not stay active to wait,
  repeatedly call `inbox next` or `status`, sleep in a loop, narrate unchanged
  progress, or speculate about why work is slow.
- After sending review feedback or answering a question, end the turn again while
  the Builder continues. Resume on an inbox notification or an explicit user
  request. A user-requested status check permits one bounded check, not a
  monitoring loop.
- “Handoff and stop” means end immediately without another tool call. Leave the
  Builder running unless the user asks to stop it.
- Do not implement the same assignment alongside the Builder, edit its worktree,
  or review its unfinished changes. Unrelated work that does not overlap the
  assignment is fine.
- When the Builder reports completion, review the result against the plan, send
  feedback, let the Builder finish the revisions, and review its next report.
  Repeat until approved. Do not replace this loop with manual parallel work.
- Honor an explicit owner instruction to skip Manager review.

## Role boundary — mandatory

**Subagents and Builders may explore, implement, and review. They must never plan
or design.** This covers Builders and any other subagent in this workflow,
including nested delegation when separately authorized.

- **Exploration:** inspect code, trace behavior, reproduce problems, and return
  facts, evidence, constraints, and unanswered questions.
- **Implementation:** execute the Manager's decided plan within the supplied scope
  and acceptance criteria.
- **Review:** inspect an existing implementation or a Manager-authored plan
  against supplied requirements; report defects, risks, and evidence. Reviewing a
  plan does not authorize writing or redesigning one.
- **Manager only:** plans, designs, architecture, task breakdowns, implementation
  sequences, scope, acceptance criteria, tradeoff decisions, and final approval.

Never assign “create an implementation plan”, “design the solution”, “choose an
architecture”, or equivalent work to a subagent, even under an exploration or
review label. If exploration or review exposes a planning gap, the subagent
returns the finding or asks the Manager and pauses the affected work. Include the
allowed role, expected output, and this boundary in every handoff.

## Builder rules (put these in every handoff)

- No interim reports, progress updates, milestone summaries, acknowledgements, or
  periodic check-ins. Send one completion report only after the entire assignment
  is finished. Each revision round ends with one updated report.
- When blocked or needing a decision, use `ask-question` and wait for the answer
  before doing the affected work. Supply facts and the question; do not pick a
  plan, resolve ambiguity, or change scope, design or requirements. A blocker is a
  question, not an interim report.
- Approval ends the exchange without a reply. Stop working on approval.
- The launcher supplies this policy on new launches and resumes. An already running
  Builder needs an inbox instruction to adopt a change.

## Locate the installed helper

Resolve this loaded SKILL.md's path. The plugin root is **two directories above
its containing skill directory** and contains `hordebash_cli.py` and `hordebash/`. Use that
absolute root for every command, including after compaction. In the examples,
replace `/absolute/plugin` with it, and quote paths. Do not assume another install
(for example `~/hordebash`) is the same version.

The helper binds the Manager to its own conversation (provider, session ID and
home) and never guesses one by name. Codex and Claude Code both supply this
automatically; see [Manager hosts](references/backends.md#manager-hosts). If it is
missing, pass `--manager-provider` and an exact `--manager-thread` session UUID; do
not invent one.

## Start the work

For an exact, reversible line, text or icon edit, keep the handoff short: target,
replacement, scope, diff inspection, and a local commit if requested. Group related
tiny edits in one Builder. Add tests, builds, screenshots, fixtures or setup only
when the owner asked or the changed behavior needs them. Name any required check;
otherwise say “inspect the diff only.” A stale unrelated test is a reported
limitation, not a new assignment.

1. **Plan.** The Manager reads the code and writes the plan, scaled to the task. For
   larger work the handoff names: the Builder's role (exploration, implementation
   or review), the outcome, repo and base commit, the dedicated worktree and
   branch, constraints, ordered steps, acceptance criteria, meaningful checks, and
   risks. Use one worktree per independent Builder so edits never collide. Save
   each handoff as a file.
2. **Identify.** Pick a descriptive Builder name per workstream. Generate a run
   UUID **before launch**, save it with the handoff paths, and reuse it for retries
   and for every Builder on this goal.
3. **Launch** each Builder:

   ```bash
   python3 /absolute/plugin/hordebash_cli.py run-start \
     --run-id '<saved UUID>' --goal '<shared goal>' \
     --workspace '/absolute/builder/worktree' --worker-name 'implement-parser' \
     --handoff-file '/absolute/handoff.md' --interval 300
   ```

   The launcher starts the Builder in tmux with the complete handoff, starts one
   watcher, and returns the run, actor, review-thread and tmux identities. Save
   them. `awaiting_actor_binding` means the process started but has not yet
   registered its native session. At most one immediate status check may clarify
   launch state; do not poll until it binds. Login, trust or model errors may need
   the returned terminal. Do not claim the Builder is ready before it binds: report
   “launched; binding pending” and end the turn. Investigate concrete launch errors
   only. On a Claude Code Manager, also start the `manager_wakeup.command` in the
   background before ending the turn.
4. **More workstreams.** Use the same run ID and goal with a different name,
   worktree and handoff file. `--interval` sets the shared polling interval
   (default five minutes); empty polls do not invoke a model.

Handoffs larger than about 10 KB can break the tmux launch. Pass a short start file
that points to the full handoff on disk.

### Choose the executor backend

`--executor-backend <name>` selects which tool runs the Builder, independently of
`--worker-model`. Supported names are `codex` and `claude-code` (`deepseek` is unsupported). The
package default is `claude-code`; the private local config can change it. Rules
that hold for every backend:

- **Saved identity is retained.** An existing Builder keeps its backend, model,
  executable and native session on resume. Switching backends requires a new
  Builder and a reconciled handoff, never an in-place conversion.
- **No silent fallback.** If the requested backend, model or provider is missing
  or fails its readiness check, report the blocker. Never swap in a different
  model or provider.
- **Fixed effort.** The configured effort stays fixed. Neither role changes it
  based on task size, plan length or judgment; only an explicit owner request
  does. For models whose provider does not map effort, omit it and report the
  provider default.
- **Normal speed.** Never use a fast or priority mode.
- **Full access, scoped by the handoff.** The owner requires Builders to run with
  full access and no approval prompts. This does not widen the handoff's merge,
  deployment or external-send scope.
- **Workspace trust.** `run-start` defaults to `--workspace-trust trusted` for the
  selected workspace so project instructions load. Do not ask again for each
  launch, and do not inject keystrokes into interactive prompts. If a trust prompt
  survives one controlled restart, report the exact blocker.
- **Private configuration.** Provider-specific model names, router URLs, launcher
  paths and capability exceptions belong in `~/.hordebash/local.json`
  or the file named by `HORDEBASH_LOCAL_CONFIG`. Never copy machine-specific routing
  into this public repository. Missing provider configuration is a blocker.

Backend details: [Claude Code](references/claude-code.md),
[Codex](references/codex.md). Read the one you are launching before the first
`run-start`. The `deepseek` backend is unsupported: it needs a separate DeepSeek
harness that Hordebash does not ship. Use it only if the owner installed that harness
and asks for it.

An existing terminal does not change configuration when `run-start` reuses it.
`effort_restart_required: true` means a controlled stop and resume is needed at a
safe boundary: `stop-actor --worker-id '<ID>'`, then repeat the original
`run-start` with the same state, identities, model, workspace and handoff. This
keeps the bound conversation and applies new launch settings.

## Optional review loop

`run-start --reviewLoop true --n_reviewers 2` turns on the Builder's own review
step. `reviewLoop` is a boolean (new-actor default **false**); `n_reviewers` is a
positive integer (fallback **2**). Both are saved per actor, shown by `run-start`
and `status`, and kept on resume. The kebab-case forms are `--review-loop` and
`--n-reviewers`. Stop and resume the actor before changing them on a live
terminal. `--reviewLoop false` opts out, which is what “without review” or
“without self-review” means. It never requires the Manager to monitor. Local
config can change the default (`defaults.review_loop`).

When enabled, after implementing and before reporting, the Builder starts exactly
`n_reviewers` **native subagents of its own backend** (never tmux or Hordebash actors),
in one concurrent batch where the backend allows it, using the saved reviewer
model and the default agent role. If native delegation or permission inheritance
is unavailable, the Builder asks the Manager instead of skipping review. A limited
slot count allows sequential batches, not fewer reviewers.

- **Identical input:** give every reviewer the same self-contained input: the full
  current Manager-authored plan with amendments and the absolute worktree path. Do
  not fork the Builder's conversation, split areas, assign security or performance
  roles, lead with conclusions, or share other reviewers' findings.
- **One question:** does the code execute the plan exactly? Look for missing
  requirements, discrepancies, and behavior outside the plan. No style or
  efficiency review, alternative designs, edits, tests, builds, file writes or
  further subagents. Keep the worktree unchanged while they run.
- **Reply format:** each reviewer replies only to the Builder, in **at most 500
  words**, with plan requirements and file/line evidence. “No findings” is valid;
  label uncertainty. Read-only is a task constraint, not an OS sandbox.
- **Builder judgment:** reviewers are interns, not peers. After every reply, the
  Builder confirms each finding against the plan and code, fixes only valid
  in-plan mismatches, rejects unsupported feedback, and takes no votes. New plans
  or scope choices stay with the Manager: ask. Inspect the final diff, then send
  the one ordinary completion report, listing reviewer IDs, accepted and rejected
  findings with reasons, fixes and open questions. No interim reviews.
- **Limits:** one batch per completed implementation or revision round; no
  repeating until consensus, and no loop on exploration-only or review-only
  Builders or on the reviewers. A failed or missing reply is not a clean review.
  The Manager checks the reported evidence; this is not a separate review service.

## Review the inbox

Queue notifications carry no full body: they say to read `inbox next`. Several
messages for one recipient coalesce into one wake-up. `inbox next` returns full
messages and an expiring claim token bound to the recipient's native session.

- Process only returned IDs, then acknowledge exactly those with
  `inbox acknowledge --token TOKEN --message-id ID`. Save the token and IDs before
  lengthy work.
- After each acknowledged batch, call `inbox next` again until it is empty. This
  is a bounded drain of mail already available in a notified turn, not polling for
  future work. Once empty, end the turn; do not sleep and pull again.
- An empty inbox or a delayed duplicate wake-up needs no chat reply and no message
  to the other role. Default batch is 20 (max 100); claims expire after 15
  minutes.
- Do not act on a delayed full envelope from an older workflow until its message ID
  is reconciled with `inbox next --message-id ID`. Thread history is read-only.
- `--reply-to ID` on `send`, `ask-question` or `approve` consumes exactly that
  incoming message. Approval marks no other history handled.
- Before acting, read the run status and latest thread history; messages can
  arrive out of order. Ignore reports for already approved Builders and superseded
  earlier reports. Never reopen work because a delayed message arrives.

When a Builder reports, inspect the actual diff and meaningful verification
evidence. Send concrete numbered corrections on that Builder's review thread:

```bash
python3 /absolute/plugin/hordebash_cli.py send --thread-id '<review-thread UUID>' \
  --body-file '/absolute/review.md' --idempotency-key '<saved unique key>' [--reply-to ID]
```

Start requested revisions with `MANAGER_REVIEW`. Answer questions on the same
thread. Do not ask the human to relay anything. Your final chat message does not
reach the Builder: use the helper for every response.

Approve each completed Builder explicitly, with the review evidence in the body:

```bash
python3 /absolute/plugin/hordebash_cli.py approve --thread-id '<review-thread UUID>' \
  --body-file '/absolute/approval.md' --idempotency-key '<saved unique key>'
```

This queues the `ASTRA_APPROVED` marker, closes that Builder's workstream, and
marks the run approved once every Builder is approved. Tell the owner what
changed, what passed, and what remains. Approval does not merge or deploy.

## Recovery and status

```bash
python3 /absolute/plugin/hordebash_cli.py status --run-id '<saved UUID>'
python3 /absolute/plugin/hordebash_cli.py messages --thread-id '<review-thread UUID>'
```

Repeat the **same** `run-start` command to reuse a Builder or resume its saved
conversation after its tmux process exits. An existing Builder keeps its full
conversation; a fresh unbound one gets the full bootstrap. Never use
`resume --last`, switch a recipient ID, or create a replacement run because a
launch timed out. Retry sends with the same key and identical text.

Pending messages wait for unavailable actors. Queue acceptance is not proof the
work was done or reviewed. A timeout, ambiguous failure or interrupted dispatch is
marked `uncertain` and is not blindly resent. Inspect the exact recipient
conversation, then reconcile:

```bash
python3 /absolute/plugin/hordebash_cli.py resolve-delivery --message-id 123 --delivered
# Only when inspection shows a retry is appropriate:
python3 /absolute/plugin/hordebash_cli.py resolve-delivery --message-id 123 --retry
```

For an uncertain coalesced wake-up, inspect that exact task before running
`resolve-notification --recipient-id ID --delivered` or `--retry`; it works only
from the recipient's own bound task. After an upgrade, pending or safely claimed
legacy messages are eligible for coalesced wake-ups; legacy delivered history is
not replayed, and legacy uncertain deliveries stay quarantined until
`resolve-delivery --retry`.

For an owner-requested stop or controlled restart, `stop-actor --worker-id '<ID>'`
checks saved tmux ownership and keeps the conversation and messages. The helper
commands `bind-session`, `send-reply` and `ask-question` bind to the actor's saved
backend identity; the bootstrap tells the Builder exactly how to use them.

## Private Builder additions and idle recovery

`defaults.worker_extra_instructions` in local config is appended to the Builder's
bootstrap and resume prompts. Use it for machine-specific instructions such as
focused tests only; do not commit personal prompt text. Explicit owner
instructions still govern.

`defaults.worker_idle_nudge_seconds` defaults to 600; 0 disables it. Whether a
backend supports idle nudges is reported at launch (`idle_nudge_supported`); see
its backend file. Nudges respect disabled review and reports or questions already
sent, and never request interim reports. Do not substitute Manager polling or
manual wake-ups. The Manager still ends its turn on handoff.
