# Gemini (Antigravity): explicit alternate executor

The owner's words “run Gemini”, “use Gemini”, “Gemini worker” and “run agy” select
the Google Antigravity CLI, `agy`, run as `agy acp` (ACP over stdio). It is opt-in
and does not change the defaults of other backends.

## Config

Read private Hordebash `local.json` (or `HORDEBASH_LOCAL_CONFIG`) `defaults`:

| Key | Default | Meaning |
|---|---|---|
| `gemini_command` | `agy acp` | Executable and arguments; resolved to an absolute path at launch |
| `gemini_home` | none (required) | `HOME` for `agy`: its sign-in and config live here. Missing: `Configure defaults.gemini_home` |
| `gemini_model` | `gemini-4-neon` | ACP `model` option; `--worker-model` overrides |
| `gemini_effort` | `high` | ACP `thought_level` option; `--worker-effort` overrides |

`--gemini-command` selects the command explicitly (error with another backend).
The runner sets `HOME=<gemini_home>` and `AGY_CLI_DISABLE_AUTO_UPDATE=true` for
`agy`, and removes inherited Manager/Hordebash identity variables.

## Sign in

Once, as the owner: `HOME=<gemini_home> agy acp --login`. Before every fresh launch
Hordebash runs `agy models` with that home (60 s limit). A non-zero exit or timeout stops
the launch with `Gemini harness is not signed in or unavailable; no Worker was
dispatched`. Its output is never copied into errors or logs. Without sign-in ACP
itself answers `Authentication required`.

## Launch

```text
--executor-backend gemini --worker-model gemini-4-neon --worker-effort high --reviewLoop false
```

Also required: `--workspace-trust trusted` (the default). Models offered by agy
1.5.26: `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-hydrogen`,
`gemini-pro-orchestrator-neon`, `gemini-pro-orchestrator`,
`gemini-pro-orchestrator-argon`, `claude-opus-5-5`, `claude-sonnet-5-5`. Effort is
`low`, `medium`, `high` or `xhigh`. They are stored in the model/effort columns with
`reasoning_mode=gemini-thought-level`.

## Limits

- No review loop: `--reviewLoop true` fails with `Gemini requires --reviewLoop false`.
- Effort is per model. `gemini-4-neon` offers `low`..`xhigh`; `gemini-4-carbon`
  rejects `xhigh`. The runner selects the model, then the level, and fails with an
  error naming the model and the levels it offers if the level is refused or not
  confirmed. It never falls back to another model or level.
- The system prompt (reporting and review policy) is appended once, on the fresh
  `session/new`. Resumes use `session/resume` with the saved session ID and do not
  send it again.
- Permission requests are answered with the allow-once option.

## Persistence and recovery

Same as [DeepSeek](deepseek.md): the runner keeps its state in the shared ACP
columns (`deepseek_session_id`, `deepseek_turn_state`, ...), polls the inbox locally
while idle, never replays a possibly accepted prompt, and an interrupted turn is
reconciled with `resolve-deepseek-turn --worker-id <id> --delivered|--retry` after
inspecting the native session. Private metadata logs are in `gemini-runtime` beside
the Hordebash state.
