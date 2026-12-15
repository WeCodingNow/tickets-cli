"""Click-based command line for the tickets library.

Every subcommand is a thin adapter: click parses the arguments, the
library in `core.py` does the work. The `list` command is defined here
rather than in the library because its state flags follow the order they
were given on the command line, which click's typed options do not
preserve.
"""

import json
import sys

import click

from . import core

FLAG_TO_STATE = (("--backlog", "backlog"), ("--in-progress", "inprogress"),
                 ("--blocked", "blocked"), ("--done", "done"))

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}

SESSION_HELP = ("session id (default $CLAUDE_CODE_SESSION_ID; without one "
                "the caller is `manual`, a human)")


def slug_arg(ctx, param, value):
    """Accept a slug as `foo`, `foo.md` or a path such as `blocked/foo.md`."""
    return core.normalize_slug(value)


@click.group(context_settings=CONTEXT_SETTINGS)
def cli():
    """tickets — local ticket system for long-running, ordered work.

    One markdown file per ticket under .tickets/, TODO.md as the ordered
    ledger. The file's directory follows the ticket's state: backlog
    tickets sit in the root, blocked tickets in blocked/, in-progress
    tickets in in-progress/, done tickets in done/.
    """


@cli.command()
@click.option("--nested", is_flag=True, help="store .tickets/ as its own repository")
@click.option("--in-project", "in_project", is_flag=True,
              help="track .tickets/ in the project repository")
def init(nested, in_project):
    """Create .tickets/, TODO.md and the thin rule."""
    core.init(nested, in_project)


@cli.command()
@click.argument("slug")
@click.argument("title", nargs=-1, required=True)
@click.option("--depends", default=None,
              help="comma-separated slugs this ticket depends on")
def new(slug, title, depends):
    """Create a backlog ticket."""
    core.new(core.require_tickets(), slug, " ".join(title), depends)


def json_option(fn):
    """Add `--json`: refusals and the result print as JSON on stdout. The
    flag is stored in `core.JSON_MODE` before the command runs."""
    def set_mode(ctx, param, value):
        core.JSON_MODE = value
        return value

    return click.option("--json", "as_json", is_flag=True, is_eager=True,
                        callback=set_mode,
                        help="print the result, or the refusal, as JSON")(fn)


def emit(as_json, result):
    """Print `result` as one JSON object in JSON mode."""
    if as_json:
        print(json.dumps(result))


@cli.command()
@click.argument("slug", callback=slug_arg)
@click.option("--session", default=None, help=SESSION_HELP)
@click.option("--bind", "bind", flag_value=True, default=None,
              help="bind this worktree to the batch")
@click.option("--no-bind", "bind", flag_value=False,
              help="do not bind this worktree to the batch")
@json_option
def take(slug, session, bind, as_json):
    """Claim the ticket and its dependency batch; binds by default only
    in a linked worktree. A blocked ticket is taken only when every block
    under `## Blocked` carries a `#### RESOLVED:` subsection."""
    order = core.take(require(), slug, core.session_id(session), bind)
    emit(as_json, {"slug": slug, "state": "inprogress", "batch": order})


@cli.command()
@click.argument("slug", callback=slug_arg)
@click.option("--session", default=None, help=SESSION_HELP)
@click.option("--no-git", "no_git", is_flag=True,
              help="rewrite the files only; make no commit and no git checks")
@click.option("--forced", "-f", is_flag=True,
              help="finish although the body has unchecked `- [ ]` tasks")
@json_option
def done(slug, session, no_git, forced, as_json):
    """Finish the ticket.

    Refused while the body holds an unchecked task (`- [ ]`): close each
    one, and mark a task that is closed but not done `CANCELLED: <why>`.
    --forced finishes anyway.

    A backlog ticket is finished directly, without being taken: one
    backlog → done transition.

    A blocked ticket is moved to in-progress first, as its own commit, and
    then finished; every block under `## Blocked` must carry its
    `#### RESOLVED:` subsection. Run by a human (session `manual`) without
    --no-git, each commit holds the ticket's staged changes with the state
    change, as `ai(tickets): manual take <slug>` and
    `ai(tickets): manual done <slug>`.
    """
    result = core.done(require(), slug, core.session_id(session), no_git,
                       forced)
    emit(as_json, result)


@cli.command()
@click.argument("slug", callback=slug_arg)
@click.argument("summary", nargs=-1, required=True)
@click.option("--note", default=None, help="flesh out the block's text")
@click.option("--session", default=None, help=SESSION_HELP)
@json_option
def block(slug, summary, note, session, as_json):
    """Block the ticket. The summary is the short reason, written as the
    heading `### BLOCKED: <reason>` under `## Blocked`."""
    core.block(require(), slug, " ".join(summary), note,
               core.session_id(session))
    emit(as_json, {"slug": slug, "state": "blocked"})


@cli.command()
@click.argument("slug", callback=slug_arg)
@click.option("--session", default=None, help=SESSION_HELP)
def release(slug, session):
    """Give the ticket back to backlog."""
    core.release(require(), slug, core.session_id(session))


@cli.command()
def lint():
    """Check the mechanical invariants."""
    t = require()
    problems = core.lint_problems(t)
    if problems:
        for p in problems:
            print(p)
        sys.exit(1)
    core.out("lint: clean")


@cli.command()
def ledger():
    """Regenerate TODO.md from the frontmatter."""
    core.regenerate_ledger(require())


@cli.command()
def clean():
    """
    Delete every done ticket that no not-done ticket refers to, in one
    commit. A ticket referred to through `depends` frontmatter or a body
    link is kept, with a warning.
    """
    core.clean(require())


@cli.command()
@click.argument("slug", callback=slug_arg)
def where(slug):
    """Find the worktree working the ticket."""
    t = require()
    wt, message = core.where(t, slug)
    if wt:
        print(wt)
        return
    core.out(message)
    sys.exit(1)


@cli.command("list")
@click.option("--backlog", is_flag=True, help="select backlog tickets")
@click.option("--in-progress", "in_progress", is_flag=True,
              help="select in-progress tickets")
@click.option("--blocked", is_flag=True, help="select blocked tickets")
@click.option("--done", is_flag=True, help="select done tickets")
@click.option("--together", is_flag=True,
              help="one flat list instead of a section per state")
@click.option("--json", "as_json", is_flag=True, help="JSON output")
def list_cmd(backlog, in_progress, blocked, done, together, as_json):
    """List tickets, newest-modified first.

    Without a state flag, tickets of every state are listed. Each state
    flag adds its state to the selection; sections render in the order
    the flags were given.
    """
    states = flag_order(backlog, in_progress, blocked, done)
    t = require()
    if as_json:
        print(core.render_list_json(t, states, together))
    else:
        print(core.render_list_markdown(t, states, together))


def flag_order(backlog, in_progress, blocked, done):
    """The selected states in the order their flags appeared on the
    command line; every state when no flag was given. The flags are read
    off sys.argv because click's typed options do not carry the order
    the flags were given in."""
    flag_to_state = dict(FLAG_TO_STATE)
    on = {state for flag, state in flag_to_state.items()
          if {"--backlog": backlog, "--in-progress": in_progress,
              "--blocked": blocked, "--done": done}[flag]}
    if not on:
        return list(core.STATES)
    ordered = []
    for arg in sys.argv[1:]:
        state = flag_to_state.get(arg)
        if state in on and state not in ordered:
            ordered.append(state)
    return ordered


def require():
    return core.require_tickets()


@cli.command()
def version():
    """Print the tool version."""
    core.out(core.tool_version())


@cli.command("stop-check")
def stop_check():
    """Stop hook entry point; reads hook JSON from stdin."""
    core.stop_check()


def main():
    cli()


if __name__ == "__main__":
    main()
