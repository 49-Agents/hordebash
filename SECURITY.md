# Security

## What you should know before running Hordebash

- **Sessions run without permission checks.** Claude Code sessions run with `bypassPermissions`. Codex sessions run
  with `danger-full-access` and approval policy `never`. A session can read, change and delete any file your user
  can, run any command and use the network. Prompt injection in a repository, an issue or a web page a session reads
  can make it do harmful things. Run Hordebash only on code and machines you trust. A separate Linux user or a virtual
  machine is a good idea.
- **Worktrees are not a sandbox.** Workers build in separate git worktrees to keep their changes apart, not to
  contain them.
- **Local only.** The fleet server (port 2151) and the page (port 2150) bind to loopback and refuse other addresses.
  Never forward the server port. If you share the page with your own devices (for example with Tailscale Serve, see
  `deploy/README-fleet.md`), share only the page.
- **What the page shows.** A validated snapshot of labels, states, counts and usage fractions. It never contains
  prompts, briefs, messages, file paths, keys or tokens. Login email addresses appear only if you start the publisher
  with `--show-emails`.
- **Local state.** Plans, briefs and messages live in `~/.hordebash/` with owner-only file permissions. Other programs
  running as your user can still read them.
- **No credentials in Hordebash.** Hordebash uses the AI clients' own sign-in. The settings file holds only folder paths and
  refuses values that look like keys, tokens or passwords.
- **Usage and terms.** A fleet runs several sessions at once on your accounts. Switching between several logins of
  one provider is off by default; check your provider's terms before you turn it on.
- **Nothing is merged or pushed by Hordebash.** Review the worktrees before you merge anything.

## Reporting a problem

Please report security problems privately through GitHub's "Report a vulnerability" button on this repository
(Security tab), not in a public issue. We will reply as soon as we can.
