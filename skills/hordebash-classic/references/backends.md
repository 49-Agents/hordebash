# Backends and Manager hosts

The workflow in [SKILL.md](../SKILL.md) defines two roles, Manager and Builder, and
does not care which tool fills them. This page lists what is tool-specific.

## Executor backends (who runs the Builder)

| `--executor-backend` | Runs the Builder with | Details |
|---|---|---|
| `claude-code` (package default) | Claude Code, one serial headless turn at a time in a tmux runner | [claude-code.md](claude-code.md) |
| `codex` | Codex CLI in an interactive tmux session | [codex.md](codex.md) |
| `deepseek` | Unsupported: needs a separate DeepSeek harness (`deep --hordebash`) not shipped with Hordebash | none |
| `gemini` | Google Antigravity (`agy acp`) over ACP (opt-in) | [gemini.md](gemini.md) |

The default can be changed in `~/.hordebash/local.json` (or the file
named by `HORDEBASH_LOCAL_CONFIG`) with `defaults.executor_backend`. “The default Hordebash
loop” means: launch a Builder on the configured default backend and model, review
loop off, effort as configured, and the Manager reviews the result. Add internal
reviewers or a self-review pass only when asked.

What every backend must provide (the contract the workflow relies on):

1. Launch a Builder in tmux from a handoff file, in a dedicated worktree.
2. Resume the same native session after the tmux process exits, without replaying
   the handoff.
3. Bind the Builder's native session identity so `bind-session`, `send-reply` and
   `ask-question` work, and so inbox claims are bound to that session.
4. Receive inbox wake-ups for the Builder.
5. Optionally, start native review subagents and support idle nudges. A backend
   that cannot says so (`idle_nudge_supported=false`), and the Manager asks rather
   than skipping a requested review.

## Manager hosts

The Manager is a conversation, and any supported host can be it, with any Builder
backend. The helper binds the Manager by **(provider, native session ID, home)**:

| Host | Session ID | Home | How the Manager is woken |
|---|---|---|---|
| Codex | `CODEX_THREAD_ID` | `CODEX_HOME` (default `~/.codex`) | The watcher pushes a coalesced `codex queue` message. Needs the Codex CLI. |
| Claude Code | `CLAUDE_CODE_SESSION_ID` | `CLAUDE_CONFIG_DIR` (default `~/.claude`) | Nothing can push into a live Claude conversation, so the Manager runs `hordebash_cli.py wait` as a **background command**. It blocks (no model call) until a Builder reports or asks a question, prints the wake-up, and exits; the host then re-invokes the conversation. |

- **Detection:** `run-start` reads the environment. If both sets of variables are
  present, Codex wins, which keeps existing Codex Managers unchanged. Override with
  `--manager-provider codex|claude-code` or `HORDEBASH_MANAGER_PROVIDER`. With neither
  variable available, pass `--manager-provider` and `--manager-thread <session UUID>`.
  Never invent an ID.
- **After `run-start`:** its output has `manager_provider` and `manager_wakeup`.
  For `background-wait`, start the printed `wait` command in the background and end
  your turn. When it exits, run `inbox next`, act, and start `wait` again while
  Builders are still active. `wait` exits with status 3 after its timeout (default
  6900 s) if nothing arrived; restart it only if Builders are still working. It is a
  blocking command, not polling by the model.
- **Limits:** a Claude Manager is only woken while its conversation exists. If you
  close it, wake-ups wait in the inbox and are delivered when a conversation bound to
  the same session runs `wait` or `inbox next`. A run keeps the Manager it started
  with; another session or host cannot take it over.
- **Builders** never inherit a Manager identity: the launcher clears
  `CODEX_THREAD_ID`, `CLAUDE_CODE_SESSION_ID` and `HORDEBASH_MANAGER_PROVIDER` for them.
  Builders on `claude-code`, `deepseek` and `gemini` poll their own inbox locally every
  2 seconds while idle (no model call when empty) and do not need a Manager host
  variable.
- A Codex Manager needs `codex` on `PATH`; a Claude Manager does not (only a Codex
  Builder does).
