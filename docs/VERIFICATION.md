# Verification notes

## Release checks for 0.1.0 (December 2026)

- Unit tests: 415 tests (`unittest`, standard library) pass on Linux with Python 3.12, run with a clean
  environment as described in the README. They use temporary folders, a private tmux socket and stand-in client
  commands; no AI session is started and no network call is made.
- Clean install: in a fresh `python:3.12-slim` container with a new user and an empty home, `pipx install` of the
  wheel, `hordebash fleet demo` (page and snapshot served), `hordebash fleet serve` (MCP endpoint answers on 127.0.0.1:2151),
  `hordebash fleet publish --once` and the full test suite.
- Secret scan: gitleaks over the files and the git history of the release; no findings.

Not tested yet: a full fleet run with a real AI client on a clean machine. The fleet has been used daily with real
Claude Code and Codex sessions on its author's own machine, but not from a fresh install. macOS and Windows are
untested.

## Classic loop: earlier checks

The notes below are from the classic Manager and Builder loop, before the fleet existed. Runtime then: Linux,
Python 3, tmux, Codex CLI 0.155.1.

## Live model acceptance

Two CLI actors ran concurrently in disposable Git workspaces. Manager remained in
the existing desktop task. Run, actor, and native thread identifiers are omitted.

1. The launcher supplied each full handoff as the initial CLI prompt.
2. Each actor bound its actual CODEX_THREAD_ID, wrote a small requested fixture,
   read it back, and used the bound send-reply command.
3. Both full reports were accepted by `codex queue` for Manager's exact task UUID.
   While its current turn remained active, Manager inspected those reports in the
   inbox history and checked both actual fixture files. A read-only query of
   Codex's own queue, filtered to this exact task, confirmed all four reports
   persisted there. All four subsequently arrived as full user inputs in the
   active desktop conversation. Their arrival order differed from creation order;
   the Manager reconciled them against the already approved current state.
4. Manager sent corrections through the plugin. Both actors received the complete
   envelope and changed their own fixture from version 1 to version 2.
5. Before receiving its correction, alpha's owned tmux session was stopped. Its
   correction stayed pending. Repeating run-start resumed the same native Codex
   conversation, which then received the pending correction and reported back.
6. Both version 2 results were read and verified. Manager sent approval through
   the plugin. All eight messages were accepted, the run became approved, and
   both actors stopped work without sending another report.

Both actors retained their native conversations across restart. The visible
runtime showed the selected model for both. Actors were stopped using their saved
ownership identities. A watcher source upgrade was also exercised.

## Limits

These scratch workspaces initially showed Codex's directory-trust prompt. The
reviewer accepted it only after checking that each was the newly created empty
fixture. This evidence predates the automatic workspace trust update: the current
launcher passes a workspace-specific trust override at startup. A later
update makes every launch/resume use danger-full-access with
approval policy never; login and hook trust remain separate. The earlier acceptance run does not validate
the new trust override; no new runtime checks were requested for that update.

Queue success proves Codex accepted the message, not that the model completed
its turn. Delivery timing for an active Manager is controlled by the Codex host;
message arrival order is not treated as revision order. This is a local-host CLI
integration, not evidence of cross-machine support or an exactly-once transport.
