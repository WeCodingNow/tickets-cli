# tickets-cli

A local ticket system for long-running, ordered work: one markdown file
per ticket under `.tickets/`, `TODO.md` as the ordered ledger. A ticket
file's directory follows its state — backlog tickets sit in the root,
blocked tickets in `blocked/`, in-progress tickets in `in-progress/`,
done tickets in `done/`.

This is the uv-packaged implementation of the `tickets` skill's script
(`~/.claude/skills/tickets/scripts/tickets`), split into a library
(`tickets_cli.core`) and a click-based CLI (`tickets_cli.cli`); the skill's
script is a shim that runs the installed `tickets` binary. same format, same commands, plus
the `list` command below. The full format and procedures are specified in
`~/.claude/skills/tickets/ARCHITECTURE.md`.

## Install

```sh
uv tool install ~/Code/tickets-cli
```

Reinstall after changing the sources: `uv tool install --force
~/Code/tickets-cli` (or `uv tool upgrade tickets-cli`).

## Commands

Run `tickets --help` for the full list; highlights:

- `tickets list [--backlog] [--in-progress] [--blocked] [--done]
  [--together] [--json]` — list tickets, newest-modified first. Without a
  state flag every state is listed; each state flag adds its state to the
  selection, sections render in flag order. `--together` merges the
  selection into one flat list without headings; `--json` emits a JSON
  object keyed by state (or one array with `--together`).
- `tickets lint` — check the mechanical invariants, among them frontmatter
  clashes (a field that appears twice, lines the CLI cannot read in a known
  field). Frontmatter fields the CLI does not know are kept verbatim by every
  rewrite and are not linted.
- `tickets clean` — delete every done ticket that no not-done ticket
  refers to, in one commit. A done ticket referred to through `depends`
  frontmatter or a body link is kept, with a warning.
- `tickets new/take/done/block/release` — the state transitions; the
  agent-facing details live in the skill, and the full format and
  procedures are specified in `~/.claude/skills/tickets/ARCHITECTURE.md`.
  `done` refuses while the body has an unchecked `- [ ]` task (`--forced`/`-f`
  overrides); a `backlog` ticket is finished directly, without `take`;
  `block` needs a short reason, written as
  `### BLOCKED: <reason>`, and a blocked ticket moves on only once each block
  has a `#### RESOLVED: <explanation>` subsection. `take`, `done` and `block`
  take `--json`.
