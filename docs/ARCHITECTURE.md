# How Hordebash is built

Hordebash runs on one Linux machine. It has three small local services and the AI clients you already use.

```
 you ── chat ──> Manager (Claude Code or Codex)
                    │  hordebash fleet manager open / call / wait
                    ▼
            fleet MCP server  127.0.0.1:2151  ── SQLite store ~/.hordebash/fleet/fleet.sqlite3
              │  starts sessions in tmux, supervises them, delivers mail
              ├── Planner P01 (repo)          ── forwarder (stdio MCP) ──┐
              ├── Worker  W01 (git worktree)  ── forwarder (stdio MCP) ──┤ to the server
              └── Worker  W02 (git worktree)  ── forwarder (stdio MCP) ──┘
                    │
            publisher ── safe snapshot.json ── read-only page 127.0.0.1:2150
```

## The parts

- **Fleet server** (`hordebash fleet serve`, `hordebash/fleet/server.py`). An MCP server over Streamable HTTP on loopback.
  It holds runs, sessions, plans, mail and reviews in one SQLite file. It refuses any host other than loopback,
  checks the Host and Origin headers, and binds every session to its own secret.
- **Supervisor** (`supervisor.py`, `launcher.py`, `tmuxctl.py`). Starts each session in its own tmux window, workers
  in their own git worktree next to the repository (`<repo>-fleet/R03-W01`, branch `fleet/R03/W01`), and wakes idle
  sessions when they have mail (`waker.py`).
- **Forwarder** (`forwarder.py`). Each session talks to the server through a small stdio MCP process that carries its
  binding.
- **Roles and rules** (`sessions.py`, `plans.py`, `review.py`, `mail.py`, `briefs/`). Planners publish plans whose
  versions never change; only the Manager releases a version; workers report; the planner that owns the plan
  approves or asks for changes. A start switch decides who may start further sessions.
- **Models and accounts** (`models.py`, `accounts.py`, `availability.py`). A fixed catalogue of models per client.
  An unknown model is refused rather than replaced by a similar one. Before a start, the account's client is asked
  whether the model is available.
- **Usage limits** (`usage.py`, `rotation.py`). The supervisor notices when a session hits its usage limit. With one
  account per provider (the default) the session waits for the reset. Switching to another login of the same
  provider is off unless `account_switching` is true in the settings.
- **Publisher and page** (`publisher.py`, `snapshot.py`, `viewer.py`, `web/`). The publisher reads the store
  read-only and writes a validated snapshot with labels and counts only: no prompts, briefs, messages, file paths or
  keys. The page is static HTML and JavaScript that polls that snapshot. `hordebash fleet demo` serves the bundled made-up
  snapshots in `fixtures/`.
- **Owner commands** (`owner.py`). `hordebash fleet manager open | join | attach | launch | call | wait | list`.

## The classic loop

`hordebash/cli.py`, `hordebash/store.py` and the `hordebash-classic` skill are the older loop: one Manager and one Builder with a
local SQLite inbox and no server. See [CLASSIC.md](CLASSIC.md).

## Tests

`tests/` has about 400 unit tests, run with the standard library's `unittest` (see the README). They use temporary
folders, a private tmux socket and fake clients; they start no AI session and make no network call.
