# Install Hordebash

The short version is in the [README](../README.md#install). This page has the details.

## Requirements

Linux with Python 3.11 or newer, Git and tmux. macOS and Windows have not been
tested. Either Claude Code or Codex can be the Manager; workers and planners can run
on Claude Code or Codex (Gemini through Antigravity is optional). Sign in to each
client you plan to use before you start. Model availability depends on your account.
Every session runs with full filesystem and network access and without approval
prompts. Only give Hordebash work in directories and repositories you trust.

## Package

```sh
pipx install git+https://github.com/49-Agents/hordebash
hordebash fleet demo        # check: a made-up fleet on http://127.0.0.1:2150/
```

Or from a checkout:

```sh
git clone https://github.com/49-Agents/hordebash.git
cd hordebash
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/hordebash --help
```

Installing the package does not sign in to any client or start any session.

## Fleet settings

Copy [the example](../examples/settings.example.json) to `~/.hordebash/fleet/settings.json`
(or point `HORDEBASH_FLEET_SETTINGS` at another file) and keep only the clients you have.
Each account has:

- `ref`: your own name for it, used in commands.
- `alias`: a short label for the page: one capital letter and two or more digits, such as `C01`.
- `provider`: `claude-code` or `codex` (`gemini` optional; `deepseek` unsupported).
- `home`: the client's config folder (`~/.claude` or your `CLAUDE_CONFIG_DIR`;
  `~/.codex` or your `CODEX_HOME`).

Optional keys: `mcp_port` (default 2151), `web_port` (2150), `fleet_dir`, `db_path`,
`clients` (the command for each client, for example `{"codex": "/opt/codex/bin/codex"}`)
and `account_switching` (default `false`; see the README's safety section).

Start the services by hand (`hordebash fleet serve`, then `hordebash fleet publish` and
`hordebash fleet view`) or as user services with [deploy/README-fleet.md](../deploy/README-fleet.md).

## Codex plugin

Register the checkout in your personal marketplace at
`~/.agents/plugins/marketplace.json`. Preserve existing entries. For a new
marketplace the complete file is:

```json
{
  "name": "personal",
  "interface": {"displayName": "Personal"},
  "plugins": [{
    "name": "hordebash",
    "source": {"source": "local", "path": "./plugins/hordebash"},
    "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
    "category": "Productivity"
  }]
}
```

For the personal marketplace, this source path resolves under your home directory.
From your checkout, create the source link (if one already exists, inspect it
instead of overwriting it):

```sh
mkdir -p ~/plugins
ln -s "$PWD" ~/plugins/hordebash
codex plugin add hordebash@personal
```

If your marketplace already has another name, use that name instead of
`personal`. If Hordebash already exists there, reuse its configured source location.
Start a new Codex task in your repository and say `Use Hordebash to <goal>`. Do not
close the sessions' tmux windows while they work.

## Claude Code plugin

The repository is also a Claude Code marketplace (`.claude-plugin/marketplace.json`):

```sh
claude plugin marketplace add 49-Agents/hordebash      # or "$PWD" from a checkout
claude plugin install hordebash@hordebash
```

Then, in a Claude Code conversation in your repository, say `Use Hordebash to <goal>`.
That conversation is the Manager: it starts `hordebash fleet manager wait` in the
background and ends its turn; the command's exit wakes it when mail arrives.

With the plugin installed, every Claude Code session also appears on the fleet page
as its own run (a start hook adds it, an end hook marks it ended). The hook does
nothing when the `hordebash` command is not installed.

## Classic loop defaults

Store classic-loop settings in `~/.hordebash/local.json` or point
`HORDEBASH_LOCAL_CONFIG` at a JSON file. For example, use your normal Codex model
with no internal self-review:

```json
{"defaults": {"executor_backend": "codex", "review_loop": false}}
```

Without local overrides, the package selects Claude Code Sonnet 5.6 at xhigh
for the Builder with self-review disabled; Manager still reviews the result. Override the model with `--worker-model`
if your provider uses a different identifier; there is no silent fallback.
Existing Workers preserve their saved settings. See [the classic loop](CLASSIC.md) for explicit
backend/model overrides, watching terminals, stopping Workers and recovery.

## Upgrade

Run `pipx upgrade hordebash` (or update your checkout and reinstall), then update the plugin
with the same marketplace selector.
For a development reinstall, give `.codex-plugin/plugin.json` a fresh build suffix
(e.g. `0.1.0+local.2`) so the installed cache is refreshed. Start a new Manager task.
Already-running Workers/watchers retain old code until their documented controlled
restart. Preserve their state directory and native conversations.

## Privacy and limits

SQLite inboxes, handoffs, local settings and raw telemetry stay on your machine.
Never commit them. Same-user programs can access this state; it is not a security
boundary. Review prompts are instructions, not proof of correct implementation.
The project does not claim exactly-once execution, measured cost savings or
quality parity. See [verification](VERIFICATION.md) for the scope of earlier
runtime checks; those are historical evidence, not validation of every release.
