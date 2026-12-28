<p align="center">
  <img src="docs/images/hero.png" width="100%"
       alt="The name hordebash with a small red square, the line &quot;One chat runs a fleet of AI coding sessions.&quot;, and below it a map of a made-up fleet: You at the top, two runs, their planners and their workers.">
</p>

# Hordebash

If you already keep several Claude Code or Codex windows open, Hordebash lets one chat run them for you. You ask one chat
for a change. That chat becomes the Manager: it has a planner session write a plan, worker sessions build it side by
side in separate git worktrees, and the planner review each result. A local page shows every session at work. It all
runs on your own machine, with the AI clients and subscriptions you already have.

[![License: MIT](https://img.shields.io/badge/license-MIT-ece9e3?labelColor=121212)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-ece9e3?labelColor=121212)
![Linux](https://img.shields.io/badge/platform-Linux-ece9e3?labelColor=121212)
![Claude Code and Codex](https://img.shields.io/badge/runs%20on-Claude%20Code%20%7C%20Codex-ece9e3?labelColor=121212)

**Every session runs with permission checks switched off.** Read [Safety](#safety-read-this-before-you-start) before
you start.

<a href="https://49agents.com/hordebash/"><img src="docs/images/film-poster.png" width="100%"
   alt="Poster of the Hordebash film: the fleet map of a made-up fleet, with a play button."></a>

<p align="center"><a href="https://49agents.com/hordebash/">Watch the film (1 min)</a></p>

## See it in two commands

No account and no AI client needed: the demo shows a made-up fleet.

```sh
pipx install git+https://github.com/49-Agents/hordebash
hordebash fleet demo
```

Open http://127.0.0.1:2150/. If port 2150 is taken, use `hordebash fleet demo --port 8080`.

<img src="docs/images/demo.gif" width="100%"
     alt="Short loop of the demo page: the fleet map with workers at work, a click on Worker W02 opens its details, then the fleet list, run R07 and the accounts page.">

## How it works

<p align="center">
  <img src="docs/images/how-it-works.png" width="600"
       alt="Diagram. You ask in a normal chat. That chat is Manager M01: it starts the planner, releases the plan and reports back to you. Planner P01 writes the plan and reviews every result. Workers W01, W02 and W03 build the released plan, each in its own git worktree, and report to the planner for review. The result goes back up to the Manager and to you.">
</p>

One request and the sessions working on it make a **run** (R07 here). The sessions of all your runs are the **fleet**.

- **You** give the Manager a goal in a normal Claude Code or Codex chat.
- **Planners** write the plan. Only the Manager can release a plan version for building, and a released version
  never changes, so every worker builds against the same plan.
- **Workers** build the released plan, each in its own tmux window and git worktree, so they never step on each other.
- **The planner reviews** each worker's result and approves it or sends it back. The Manager reports to you.
- **Sessions talk** through a local mailbox, a small MCP server on your machine. The Manager waits with a plain
  shell command (`hordebash fleet manager wait`) that uses no tokens and ends when mail arrives.
- **The Manager starts** the planner and the workers. It can let a planner or a worker start further sessions.
- **The fleet page** is read-only, on `127.0.0.1`. It shows runs, planners, workers, their state and how much of each
  account's usage window is left.

Hordebash never merges, pushes or deploys. You decide what happens to the work in the worktrees.

## One request, step by step

<img src="docs/images/step-by-step.png" width="100%"
     alt="Five panels. 1 Ask: you say &quot;Use Hordebash to add rate limiting to the API.&quot; and your chat becomes Manager M01. 2 Plan: Planner P01 writes the plan. 3 Release: the Manager releases the plan, which is then fixed. 4 Build: workers W01, W02 and W03 build in three worktrees. 5 Review: P01 approves W01 and sends W02 back.">

1. **Ask.** In Claude Code or Codex, inside your repository, you say "Use Hordebash to add rate limiting to the API." That
   chat becomes Manager M01 of a new run, R07.
2. **Plan.** The Manager starts Planner P01, which writes a plan.
3. **Release.** The Manager releases one version of the plan for building. That version never changes.
4. **Build.** Workers W01, W02 and W03 build it, each in its own git worktree next to your repository
   (`<repo>-fleet/R07-W01` on branch `fleet/R07/W01`, and so on).
5. **Review.** Each worker reports to P01, which approves the work or sends it back with changes. When it is done, the
   Manager tells you, and the work waits in the worktrees for you.

## What you see

All data in these pictures is made up; it comes from `hordebash fleet demo`.

The map: who started whom, who reviews whom, and what each session is doing now.

<img src="docs/images/map.png" width="100%"
     alt="The fleet map: You at the top, runs R07 and R08 with their managers, planners P01 and P02, and workers W01, W02 and W03 with their model and state.">

The fleet: every session of every run, with its client, model, account and state.

<img src="docs/images/fleet.png" width="100%"
     alt="The fleet page: 7 sessions across 2 runs, 4 working now. A table lists manager M01, planner P01 and workers W01 to W03 of run R07, and manager M02 and planner P02 of run R08.">

One run: its phase and plan, the team, one session in detail and the latest events.

<img src="docs/images/run.png" width="100%"
     alt="The page of run R07: phase review, plan 1 version 3 released, reviewer P01. Worker W02 shown in detail: Claude Code, Sonnet 5.6, working. Below, the team tree and recent events.">

The accounts: how much of each usage window is left, and which sessions use each account.

<img src="docs/images/accounts.png" width="100%"
     alt="The accounts page: two accounts, C02 on Claude Code and X01 on Codex, each with the share of its five-hour and weekly window used and the sessions using it.">

## Requirements

- Linux. macOS and Windows have not been tested. A full fleet run with a real AI client has not yet been tested on
  a clean machine; install, the demo page and the server have (see [docs/VERIFICATION.md](docs/VERIFICATION.md)).
  The fleet is used every day with real Claude Code and Codex sessions on its author's own machine.
- Python 3.11 or newer, `pipx` (or a virtual environment), `git` and `tmux`.
- At least one AI coding client, installed and signed in:
  - [Claude Code](https://docs.anthropic.com/en/docs/claude-code), or
  - [Codex CLI](https://github.com/openai/codex).
  - Gemini through Google's Antigravity client (`agy`) is optional and less tested.

**What it costs.** Hordebash is free and open source (MIT). The sessions run on your own Claude or ChatGPT plan or API
account, and a fleet runs several sessions at once, so it uses your usage limits several times faster than one chat.
The page shows how much of each window is left.

## Install

```sh
pipx install git+https://github.com/49-Agents/hordebash
mkdir -p ~/.hordebash/fleet
curl -fsSL https://raw.githubusercontent.com/49-Agents/hordebash/main/examples/settings.example.json \
  -o ~/.hordebash/fleet/settings.json        # then edit it: keep only the clients you have
```

The settings file lists the accounts the fleet may use. `home` is the client's own config folder: `~/.claude` for
Claude Code (or your `CLAUDE_CONFIG_DIR`) and `~/.codex` for Codex (or your `CODEX_HOME`). Hordebash never reads or stores
passwords or keys; the settings file refuses anything that looks like one. See
[examples/settings.example.json](examples/settings.example.json) and [docs/INSTALL.md](docs/INSTALL.md).

Start the fleet server and the page, and keep them running while you work (two terminals, or see [deploy/README-fleet.md](deploy/README-fleet.md) to run
them as user services):

```sh
# terminal 1: the fleet server (MCP) on 127.0.0.1:2151
hordebash fleet serve

# terminal 2: write snapshots of the fleet, and serve the page on http://127.0.0.1:2150/
hordebash fleet publish --out ~/.hordebash/fleet/web &
hordebash fleet view --snapshot-dir ~/.hordebash/fleet/web
```

Install the Hordebash plugin in your client. It teaches the chat to be a Manager:

```sh
# Claude Code
claude plugin marketplace add 49-Agents/hordebash
claude plugin install hordebash@hordebash
```

For Codex, see [docs/INSTALL.md](docs/INSTALL.md#codex-plugin).

## Use it

In Claude Code or Codex, inside the repository you want to work on, say:

> Use Hordebash to add rate limiting to the API.

The chat becomes the Manager of a new run. It opens the run, starts a planner, releases its plan, and waits. Workers
appear on the page as they start. Ask the Manager for status at any time, or watch the page.

Default models: planners on Claude Opus 5.6, workers on Claude Sonnet 5.6. To use other models by default, set
exact model IDs before starting the server, for example:

```sh
export HORDEBASH_PLANNER_MODEL=gpt-6.3-astra HORDEBASH_WORKER_MODEL=gpt-6.1-terra
```

You can also name a model for one session in your request ("start the worker on gpt-6.1-terra").

**Stop and finish.** To stop a session, ask the Manager: it can stop any session of its run. When the run is done, the
work is on the workers' branches (`fleet/R07/W01` and so on) in worktrees next to your repository. Review them and
merge what you want yourself.

## Safety: read this before you start

- **Every session runs with permission checks switched off.** Claude Code runs with `bypassPermissions`; Codex runs
  with `danger-full-access` and approval policy `never`. Sessions can read, change and delete files, run any command
  and use the network as your user. Use Hordebash only on repositories and machines you trust, ideally a separate user or
  a virtual machine.
- Workers build in separate git worktrees, but that is for order, not protection: nothing stops a session from
  touching other folders.
- The servers listen on loopback only (`127.0.0.1`) and refuse other addresses. The page is read-only and publishes
  a sanitised snapshot: no prompts, file paths, messages or keys. Login email addresses are left out unless you start
  the publisher with `--show-emails`.
- The fleet's state (plans, briefs, messages) is in `~/.hordebash/` and readable by any program running as your user.
- Switching to another login of the same provider when one hits its usage limit is **off**. The settings refuse
  more than one account per provider unless you set `"account_switching": true`. Check your provider's terms before
  you turn it on.

More in [SECURITY.md](SECURITY.md).

## More

- [How the parts fit together](docs/ARCHITECTURE.md), and [install details](docs/INSTALL.md).
- **The classic loop**: one Manager and one Builder, without the fleet server. See [docs/CLASSIC.md](docs/CLASSIC.md).
- **DeepSeek**: the code contains a DeepSeek route that needs a separate DeepSeek harness that is not part of Hordebash.
  It is unsupported; selecting it without the harness gives a clear error.

## Develop

```sh
git clone https://github.com/49-Agents/hordebash && cd hordebash
python3 -m venv .venv && .venv/bin/pip install -e .
env -i PATH="$PATH" HOME="$(mktemp -d)" PYTHONPATH=. .venv/bin/python -m unittest discover -s tests
```

Run the tests with a clean environment as above: some read client variables such as `CLAUDE_CONFIG_DIR`.

## License

MIT, copyright 49agents LLC. The page and the README images use the Zen Kaku Gothic New font under the SIL Open Font
License (`hordebash/fleet/web/OFL-ZenKakuGothicNew.txt`).

Not affiliated with Anthropic, OpenAI, Google or DeepSeek. Made by [49Agents](https://49agents.com).
