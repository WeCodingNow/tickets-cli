"""Mechanical core of the tickets system.

Library over a `.tickets/` store: locating it, reading and writing ticket
files and the ledger, the state transitions (take, done, block, release),
link fixing between moved files, the git commits that record transitions,
and the invariants `lint` checks. The CLI in `cli.py` parses arguments and
drives these functions; nothing here touches sys.argv.
"""

from typing import NoReturn

import fcntl
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from importlib.metadata import version as package_version
from importlib.resources import files as package_files

PROG = "tickets"
STATES = ("backlog", "inprogress", "blocked", "done")
# The legal state changes. `set_state` refuses any other pair, so a blocked
# ticket reaches `done` only by way of `inprogress`.
TRANSITIONS = {("backlog", "inprogress"), ("blocked", "inprogress"),
               ("inprogress", "blocked"), ("inprogress", "done"),
               ("inprogress", "backlog")}
# The directory a ticket file lives in follows its state; backlog is the
# only state whose file sits in the root.
STATE_DIR = {"backlog": "", "inprogress": "in-progress",
             "blocked": "blocked", "done": "done"}
SUBDIRS = ("", "in-progress", "blocked", "done")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
PROTECTED_BRANCHES = ("main", "master")

# The human-facing section title of each state, and the key naming the
# state in `list --json` output.
STATE_TITLE = {"backlog": "Backlog", "inprogress": "In progress",
               "blocked": "Blocked", "done": "Done"}


def die(msg, code=1) -> NoReturn:
    print(f"{PROG}: {msg}", file=sys.stderr)
    sys.exit(code)


def out(msg):
    print(msg)


# ---------------------------------------------------------------- paths

def tool_version():
    return package_version("tickets-cli")


def template(name):
    return (package_files("tickets_cli") / "templates" / name).read_text()


def run(args, cwd=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        die(f"`{' '.join(args)}` failed: {r.stderr.strip()}")
    return r.stdout


def try_run(args, cwd=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    return r.returncode, r.stdout.strip()


def find_tickets_dir():
    """Locate the working .tickets/.

    Nested storage: .tickets/ is untracked, so it exists only in the main
    checkout; the search walks up from the cwd and then follows the git
    common dir to it. In-project storage: ticket state rides the branch, so
    the current worktree's checkout is the state; the walk-up finds it.
    """
    d = os.getcwd()
    while True:
        c = os.path.join(d, ".tickets")
        if os.path.isdir(c):
            return os.path.realpath(c)
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    _, common = try_run(["git", "rev-parse", "--git-common-dir"])
    if common:
        c = os.path.join(os.path.dirname(os.path.abspath(common)), ".tickets")
        if os.path.isdir(c):
            return os.path.realpath(c)
    return None


def require_tickets():
    t = find_tickets_dir()
    if t is None:
        die("no .tickets/ found; run `tickets init` first")
    return t


def state_dir(state):
    return STATE_DIR.get(state, "")


def ticket_path(t, slug, state="backlog"):
    d = state_dir(state)
    if d:
        return os.path.join(t, d, slug + ".md")
    return os.path.join(t, slug + ".md")


def normalize_slug(arg):
    """The slug named by a command-line argument: the file name without its
    `.md` suffix, so `foo`, `foo.md` and `blocked/foo.md` all name `foo`."""
    name = os.path.basename(arg.rstrip("/"))
    return name[:-3] if name.endswith(".md") else name


def find_ticket(t, slug):
    """Path of a ticket file, in the directory its location implies; None
    if absent."""
    for sub in SUBDIRS:
        p = ticket_path(t, slug) if sub == "" else os.path.join(t, sub, slug + ".md")
        if os.path.exists(p):
            return p
    return None


def is_nested(t):
    return os.path.exists(os.path.join(t, ".git"))


def project_root(t):
    """The repository root that should hold ticket commits."""
    if is_nested(t):
        return t
    code, root = try_run(["git", "-C", t, "rev-parse", "--show-toplevel"])
    if code != 0:
        die(f".tickets/ is not inside a git repository and is not a "
            f"repository itself; cannot commit")
    return os.path.realpath(root)


def work_ref(t):
    """Short hash of the checkout the work happens in, or None outside a
    git repository. With in-project storage, ticket commits sit on that
    same branch, so the walk skips back over `ai(tickets):` commits to the
    commit that carries the work: a commit cannot name itself, and the
    ticket commit that follows is the one that records this hash."""
    code, head = try_run(["git", "rev-parse", "--short", "HEAD"])
    if code != 0:
        return None
    if is_nested(t):
        return head
    code, subjects = try_run(["git", "log", "--format=%h %s", "-n", "50"])
    if code != 0:
        return head
    for line in subjects.splitlines():
        h, _, subject = line.partition(" ")
        if not subject.startswith("ai(tickets): "):
            return h
    return head


def current_branch(root):
    code, branch = try_run(["git", "-C", root, "branch", "--show-current"])
    return branch if code == 0 and branch else None


# ---------------------------------------------------------------- commit

class Lock:
    """Serialize ticket mutations: all sessions share one working copy."""

    def __init__(self, t):
        self.path = os.path.join(t, ".lock")

    def __enter__(self):
        self.f = open(self.path, "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def refuse_protected_branch(root):
    branch = current_branch(root)
    if branch in PROTECTED_BRANCHES:
        die(f"the project repository is on the protected branch "
            f"`{branch}`; the human's rules forbid commits there. "
            f"Ask the human where ticket commits should go.")


def commit(t, message, paths):
    """Commit exactly the given paths, under the lock. A no-op when the
    paths match HEAD already. The message carries the `ai(tickets):` prefix
    so ticket commits stand out in any repository's log."""
    message = "ai(tickets): " + message
    root = project_root(t)
    with Lock(t):
        if is_nested(t):
            repo = t
            run(["git", "-C", t, "add", "-A"])
        else:
            refuse_protected_branch(root)
            repo = root
            rels = [os.path.relpath(p, root) for p in paths]
            run(["git", "-C", root, "add", "--"] + rels)
        code, _ = try_run(["git", "-C", repo, "diff", "--cached", "--quiet"])
        if code == 0:
            out(f"no changes to commit for: {message}")
            return
        run(["git", "-C", repo, "commit", "-m", message])
    out(f"committed: {message}")


def uncommitted(repo, t):
    """Tracked files under `t` that differ from HEAD, as absolute path to
    the two-letter porcelain status (index, worktree)."""
    raw = run(["git", "-C", repo, "status", "--porcelain=v1", "-z",
               "--untracked-files=no", "--", os.path.relpath(t, repo)])
    entries, parts, i = {}, raw.split("\0"), 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        if entry[0] in "RC":
            i += 1  # a rename or copy entry is followed by the original path
        entries[os.path.join(repo, entry[3:])] = entry[:2]
    return entries


# Frontmatter fields that move only through `tickets` commands; a human
# who changes them by hand is refused.
GUARDED_FIELDS = ("state", "session", "taken-at", "done-at")


def guarded_value(fm, field):
    return sessions(fm) if field == "session" else fm.get(field)


def check_manual_edits(t, slug, fm):
    """Validate a human's uncommitted work on the ticket before the CLI
    commits the state change on top of it. Returns the repository that
    holds the ticket and the uncommitted entries under `.tickets/`."""
    repo = project_root(t)
    if not is_nested(t):
        refuse_protected_branch(repo)
    path = find_ticket(t, slug)
    assert path is not None  # the caller loaded the ticket
    rel = os.path.relpath(path, repo)
    code, head_text = try_run(["git", "-C", repo, "show", f"HEAD:{rel}"])
    if code != 0:
        die(f"{rel} is not tracked in {repo}: .tickets/ is neither its own "
            f"repository nor tracked by the project repository (--no-git "
            f"skips git)")
    head_fm, _ = parse_ticket_text(head_text, f"HEAD:{rel}")
    changed = [f for f in GUARDED_FIELDS
               if guarded_value(head_fm, f) != guarded_value(fm, f)]
    if changed:
        die(f"{slug}: {', '.join(changed)} changed by hand; these fields "
            f"move only through `tickets` commands. Restore them in "
            f"{rel}.")
    entries = uncommitted(repo, t)
    status = entries.get(path)
    if status and status[1] != " ":
        die(f"{slug} has unstaged changes; stage them with "
            f"`git -C {repo} add {rel}` so they go into the commit "
            f"(--no-git skips git)")
    if os.path.join(t, "TODO.md") in entries:
        die("TODO.md has uncommitted changes; the ledger is committed with "
            "the ticket, so commit or stash them first (--no-git skips git)")
    return repo, entries


def commit_paths(t, repo, message, paths):
    """Commit only `paths` as the worktree holds them, whatever else is
    staged; other staged changes stay staged. The message carries the
    `ai(tickets):` prefix."""
    message = "ai(tickets): " + message
    rels = [os.path.relpath(p, repo) for p in paths]
    with Lock(t):
        run(["git", "-C", repo, "add", "-A", "--"] + rels)
        run(["git", "-C", repo, "commit", "-m", message, "--"] + rels)
    out(f"committed: {message}")


# ------------------------------------------------------------ frontmatter

def parse_ticket(path):
    try:
        with open(path) as f:
            text = f.read()
    except OSError as e:
        die(f"cannot read {path}: {e}")
    return parse_ticket_text(text, path)


def parse_ticket_text(text, path):
    """Split ticket text into its frontmatter dict and body lines; `path`
    names the source in errors."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        die(f"{path}: missing frontmatter")
    try:
        end = lines[1:].index("---") + 1
    except ValueError:
        die(f"{path}: unterminated frontmatter")
    fm, i = {}, 1
    while i < end:
        m = re.match(r"^([\w-]+):\s*(.*)$", lines[i])
        if not m:
            i += 1
            continue
        key, val = m.group(1), m.group(2).strip()
        if val == "":
            items = []
            while i + 1 < end and re.match(r"^\s*-\s+", lines[i + 1]):
                i += 1
                items.append(re.sub(r"^\s*-\s+", "", lines[i]).strip())
            fm[key] = items
        elif val.startswith("[") and val.endswith("]"):
            fm[key] = [x.strip().strip("\"'") for x in val[1:-1].split(",")
                       if x.strip()]
        else:
            if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                val = val[1:-1]
            fm[key] = val
        i += 1
    return fm, lines[end + 1:]


def render_ticket(fm, body):
    body = list(body)
    while body and not body[0].strip():
        body.pop(0)
    out_lines = ["---",
                 f'title: "{fm["title"]}"',
                 f"state: {fm['state']}"]
    ids = sessions(fm)
    if len(ids) == 1:
        out_lines.append(f"session: {ids[0]}")
    elif ids:
        out_lines.append("session:")
        out_lines += [f"  - {s}" for s in ids]
    if fm.get("taken-at"):
        out_lines.append(f"taken-at: {fm['taken-at']}")
    if fm.get("done-at"):
        out_lines.append(f"done-at: {fm['done-at']}")
    if fm.get("depends"):
        out_lines.append("depends: [" + ", ".join(fm["depends"]) + "]")
    out_lines += [f"tickets-version: {fm.get('tickets-version', tool_version())}",
                  "---", ""]
    return "\n".join(out_lines + body).rstrip("\n") + "\n"


def write_ticket(t, slug, fm, body):
    """Render and write the ticket into the directory its state maps to;
    remove the previous file when the state change moved it. Returns the
    old and new paths for the commit."""
    fm["tickets-version"] = tool_version()
    text = render_ticket(fm, body)
    old = find_ticket(t, slug)
    new = ticket_path(t, slug, fm["state"])
    d = os.path.dirname(new)
    if not os.path.isdir(d):
        os.makedirs(d)
    with open(new, "w") as f:
        f.write(text)
    if old and os.path.realpath(old) != os.path.realpath(new):
        os.remove(old)
        return old, new
    return new, new


def load_ticket(t, slug):
    p = find_ticket(t, slug)
    if p is None or not os.path.exists(p):
        die(f"no such ticket: {slug}")
    fm, body = parse_ticket(p)
    if fm.get("state") not in STATES:
        die(f"{slug}: bad state {fm.get('state')!r}")
    return fm, body


def blocked_sections(body):
    """Count ### subsections under ## Blocked."""
    in_sec, n = False, 0
    for line in body:
        if line.startswith("## "):
            in_sec = line.strip() == "## Blocked"
        elif in_sec and line.startswith("### "):
            n += 1
    return n


def set_state(fm, body, state, session, ref=None):
    """Change the ticket's state; every state change passes through here and
    only the pairs in TRANSITIONS are accepted. `session` joins the ticket's
    session list as its last entry. `ref` is the work ref: recorded as
    `taken-at` when taking (kept if the ticket already has one, as a blocked
    ticket does) and as `done-at` when finishing. Returning to backlog drops
    both."""
    if (fm["state"], state) not in TRANSITIONS:
        die(f"{fm['state']} → {state} is not a transition")
    fm["state"] = state
    fm["session"] = [s for s in sessions(fm) if s != session] + [session]
    if state == "backlog":
        fm.pop("taken-at", None)
        fm.pop("done-at", None)
    if ref and state == "inprogress":
        fm.setdefault("taken-at", ref)
    elif ref and state == "done":
        fm["done-at"] = ref
    return fm, body


def insert_blocked(body, summary, note):
    sec = ["## Blocked", "", f"### {summary}", "",
           note or "Describe what is needed, from whom, and how to tell it "
                   "is resolved.", ""]
    for i, line in enumerate(body):
        if line.startswith("## Artifacts"):
            return body[:i] + sec + body[i:]
    padded = body + ([""] if body and body[-1].strip() else [])
    return padded + sec


# ---------------------------------------------------------------- ledger

LEDGER_ENTRY = re.compile(r"^- \[([^\]]+)\]\(([^)]+)\)(?:\s*·\s*\S+)?\s*$")
LINK_RE = re.compile(r"\]\(([\w./-]+\.md)(#[^)\s]*)?\)")
EXT_LINK_RE = re.compile(r"\]\((\.\./[^)#\s]*)(#[^)\s]*)?\)")


def read_ledger(t):
    """The ledger lists only tickets that are not done; a done ticket
    persists solely as its file in done/."""
    path = os.path.join(t, "TODO.md")
    if not os.path.exists(path):
        die(f"{path} is missing; the ticket state may live on another "
            f"branch (in-project storage) — run tickets from the checkout "
            f"that has it, or re-init")
    with open(path) as f:
        lines = f.read().splitlines()
    entries, other = [], []
    for line in lines:
        m = LEDGER_ENTRY.match(line)
        if m:
            entries.append({"slug": m.group(1), "file": m.group(2)})
        elif line.strip() and not line.startswith("#") \
                and line.strip() != "---" \
                and not re.match(r"^tickets-version:", line):
            other.append(line)
    return entries, lines, other


def ledger_entry(t, slug):
    p = find_ticket(t, slug)
    rel = os.path.relpath(p, t) if p else slug + ".md"
    return f"- [{slug}]({rel})"


def ledger_text(t, entries):
    body = ["---", f"tickets-version: {tool_version()}", "---", "",
            "# Ledger", "", "## Open", ""]
    body += [ledger_entry(t, e["slug"]) for e in entries]
    return "\n".join(body).rstrip("\n") + "\n"


def write_ledger(t, entries):
    with open(os.path.join(t, "TODO.md"), "w") as f:
        f.write(ledger_text(t, entries))


# ---------------------------------------------------------------- session

MANUAL = "manual"


def session_id(given):
    """The calling session: `--session`, else $CLAUDE_CODE_SESSION_ID, else
    `manual` — a human running the CLI from a plain shell."""
    return given or os.environ.get("CLAUDE_CODE_SESSION_ID") or MANUAL


def sessions(fm):
    """The ticket's `session` as a list, oldest first. The frontmatter holds
    a single id as a scalar and several as a list."""
    s = fm.get("session")
    if not s:
        return []
    return list(s) if isinstance(s, list) else [s]


def owner(fm):
    """The session that last worked on the ticket, or None."""
    ids = sessions(fm)
    return ids[-1] if ids else None


# ---------------------------------------------------------------- commands

def init(nested, inproj):
    if nested == inproj:
        die("init needs exactly one of --nested / --in-project")
    root = os.getcwd()
    t = os.path.join(root, ".tickets")
    if os.path.exists(t):
        die(f"{t} already exists; there is no re-init")
    os.mkdir(t)
    v = tool_version()
    with open(os.path.join(t, "TODO.md"), "w") as f:
        f.write(template("todo.md").replace("{{version}}", v))
    rules_dir = os.path.join(root, ".claude", "rules")
    os.makedirs(rules_dir, exist_ok=True)
    rule = os.path.join(rules_dir, "tickets.md")
    if os.path.exists(rule):
        die(f"{rule} already exists; refusing to overwrite")
    with open(rule, "w") as f:
        f.write(template("rule.md").replace("{{version}}", v))
    lockf = os.path.join(t, ".lock")
    open(lockf, "a").close()
    if nested:
        run(["git", "init", "-q"], cwd=t)
        with open(os.path.join(t, ".git", "info", "exclude"), "a") as f:
            f.write(".lock\n")
        exclude_parent(root, ".tickets")
        commit(t, "init tickets", [os.path.join(t, "TODO.md")])
    else:
        exclude_parent(root, ".tickets/.lock")
        exclude_parent(root, ".claude/rules/ticket.md")
        branch = current_branch(root)
        if branch in PROTECTED_BRANCHES:
            out(f"wrote .tickets/ and the rule; no commit made because the "
                f"project repository is on the protected branch `{branch}`")
        else:
            commit(t, "init tickets", [os.path.join(t, "TODO.md")])
    out("initialized: .tickets/TODO.md, .claude/rules/tickets.md")


def exclude_parent(root, pattern):
    info = os.path.join(root, ".git", "info")
    if not os.path.isdir(info):
        return
    path = os.path.join(info, "exclude")
    with open(path) as f:
        existing = f.read()
    if pattern in existing.splitlines():
        return
    with open(path, "a") as f:
        f.write(pattern + "\n")


def new(t, slug, title, depends):
    if not SLUG_RE.match(slug):
        die(f"bad slug {slug!r}: lowercase letters, digits, hyphens")
    if find_ticket(t, slug):
        die(f"ticket already exists: {slug}")
    fm, body = parse_new(t, slug, title, depends)
    entries, _, _ = read_ledger(t)
    entries.append({"slug": slug, "file": ""})
    with Lock(t):
        path, _ = write_ticket(t, slug, fm, body)
        write_ledger(t, entries)
        fix_links(t)
    commit(t, f"new {slug}", [path, os.path.join(t, "TODO.md")])
    out(f"created {slug} in backlog (appended to the end of Open; move the "
        f"line to repriorize)")


def parse_new(t, slug, title, depends):
    v = tool_version()
    fm = {"title": title, "state": "backlog", "tickets-version": v}
    body = ["", f"# {title}", "",
            "What the ticket is for and what counts as finished.", ""]
    if depends:
        deps = [d.strip() for d in depends.split(",") if d.strip()]
        for d in deps:
            if find_ticket(t, d) is None:
                die(f"--depends names a missing ticket: {d}")
        fm["depends"] = deps
        body += ["# Dependencies", ""]
        body += [f"- [{d}]({d}.md) — (say why this ticket needs that one)"
                 for d in deps]
        body += [""]
    return fm, body


def batch(t, slug, sid):
    """Collect the ticket and its unfinished dependencies, transitively."""
    seen, order, waits, chain = set(), [], [], [slug]

    def visit(s):
        if s in seen:
            return
        seen.add(s)
        fm, body = load_ticket(t, s)
        st = fm["state"]
        if st == "done":
            return
        if st == "inprogress":
            if owner(fm) == sid:
                return
            waits.append((s, owner(fm)))
            return
        if st == "blocked" and blocked_sections(body):
            die(f"cannot take {slug}: {s} is blocked with unresolved "
                f"blocks; resolve them first (remove their sections from "
                f"the body), or wait")
        order.append(s)
        chain.append(s)
        for d in fm.get("depends", []):
            if find_ticket(t, d) is None:
                die(f"{s} depends on a missing ticket: {d}")
            visit(d)
        chain.pop()

    visit(slug)
    if waits:
        w = ", ".join(f"{s} (session {sess or '?'})" for s, sess in waits)
        die(f"cannot take {slug}: unfinished dependencies held by other "
            f"sessions — {w}; wait for them or ask the human if they look "
            f"dead")
    if not order:
        fm, _ = load_ticket(t, slug)
        if fm["state"] == "done":
            die(f"{slug} is done; follow-up work becomes a new ticket")
        die(f"{slug} is already inprogress under this session")
    return order


def note_move(moved, old, new):
    """Record a file move for fix_links: the new path and the directory the
    file lived in before."""
    if os.path.realpath(old) != os.path.realpath(new):
        moved[new] = os.path.dirname(old)


def in_linked_worktree():
    """True when the cwd is a linked worktree rather than the main checkout."""
    code, git_dir = try_run(["git", "rev-parse", "--git-dir"])
    code2, common = try_run(["git", "rev-parse", "--git-common-dir"])
    if code != 0 or code2 != 0:
        return False
    return os.path.realpath(git_dir) != os.path.realpath(common)


def take(t, slug, sid, bind):
    if bind is None:
        bind = in_linked_worktree()
    order = batch(t, slug, sid)
    ref = work_ref(t)
    paths, moved = set(), {}
    with Lock(t):
        for s in order:
            fm, body = load_ticket(t, s)
            set_state(fm, body, "inprogress", session=sid, ref=ref)
            old, new = write_ticket(t, s, fm, body)
            paths |= {old, new}
            note_move(moved, old, new)
    fix_links(t, moved)
    paths.add(os.path.join(t, "TODO.md"))
    commit(t, f"take {slug}", sorted(paths))
    if bind:
        write_context_rule(t, order)
    if len(order) > 1:
        out(f"took {slug} with batch: {', '.join(s for s in order if s != slug)}")
    else:
        out(f"took {slug}")


def write_context_rule(t, order):
    """Bind the current worktree to the batch via .claude/rules/ticket.md."""
    root = os.getcwd()
    if is_nested(t) and os.path.realpath(root) == os.path.dirname(t):
        root = os.path.dirname(t)  # the main checkout of a nested project
    else:
        code, r = try_run(["git", "rev-parse", "--show-toplevel"])
        if code != 0:
            return
        root = os.path.realpath(r)
    dir_ = os.path.join(root, ".claude", "rules")
    os.makedirs(dir_, exist_ok=True)
    lines = []
    for s in order:
        fm, _ = load_ticket(t, s)
        lines.append(f"- {s} — {fm['title']} ({fm['state']})")
    plural = "" if len(order) == 1 else "s"
    text = (template("ticket-context.md")
            .replace("{{plural}}", plural)
            .replace("{{entries}}", "\n".join(lines)))
    with open(os.path.join(dir_, "ticket.md"), "w") as f:
        f.write(text)


def finish_target(t, slug, sid):
    fm, body = load_ticket(t, slug)
    if fm["state"] != "inprogress":
        die(f"{slug} is {fm['state']}, not inprogress")
    if sid != MANUAL and owner(fm) != sid:
        die(f"{slug} is claimed by session {owner(fm)}, not yours")
    return fm, body


def drop_blocked(body):
    """The body without its `## Blocked` section."""
    kept, skipping = [], False
    for line in body:
        if line.startswith("## "):
            skipping = line.strip() == "## Blocked"
        if not skipping:
            kept.append(line)
    return kept


def move(t, slug, fm, body, state, sid, no_git, verb, ref=None,
         drop_from_ledger=False):
    """Carry out one transition of the loaded ticket: write the files,
    rewrite the links, commit as `<verb> <slug>`. A human's commit
    (`manual <verb> <slug>`) carries the ticket's staged edits with the
    state change and nothing else that is staged; `no_git` rewrites the files
    and commits nothing."""
    manual = sid == MANUAL
    repo, dirty = check_manual_edits(t, slug, fm) \
        if manual and not no_git else (None, {})
    set_state(fm, body, state, sid, ref=ref)
    todo = os.path.join(t, "TODO.md")
    paths, moved = {todo}, {}
    with Lock(t):
        old, new = write_ticket(t, slug, fm, body)
        paths |= {old, new}
        note_move(moved, old, new)
        if drop_from_ledger:
            entries, _, _ = read_ledger(t)
            entries = [e for e in entries if e["slug"] != slug]
            write_ledger(t, entries)
    rewritten = [p for p in fix_links(t, moved) if p not in paths]
    if no_git:
        return
    if not manual:
        commit(t, f"{verb} {slug}", sorted(paths))
        return
    # Links rewritten in a file that already had uncommitted changes stay in
    # the worktree: committing the file would commit those changes too.
    left = [p for p in rewritten if p in dirty]
    if left:
        out("links rewritten in files with uncommitted changes, left "
            "uncommitted: " + ", ".join(os.path.relpath(p, t) for p in left))
    paths |= {p for p in rewritten if p not in dirty}
    commit_paths(t, repo, f"manual {verb} {slug}", sorted(paths))


def unblock(t, slug, sid, no_git):
    """blocked → inprogress for this ticket alone, without its dependency
    batch. A human decides that the blocks are resolved; any other session
    must have removed the `## Blocked` subsections already."""
    fm, body = load_ticket(t, slug)
    if blocked_sections(body) and sid != MANUAL:
        die(f"{slug} is blocked with unresolved blocks; resolve them first "
            f"(remove their sections from the body), or wait")
    move(t, slug, fm, drop_blocked(body), "inprogress", sid, no_git,
         "take", ref=work_ref(t))


def done(t, slug, sid, no_git=False):
    """Finish the ticket. A blocked ticket is first moved to inprogress, so
    finishing it is the transitions blocked → inprogress → done, each with
    its own commit."""
    fm, _ = load_ticket(t, slug)
    if fm["state"] == "blocked":
        unblock(t, slug, sid, no_git)
    fm, body = finish_target(t, slug, sid)
    move(t, slug, fm, body, "done", sid, no_git, "done", ref=work_ref(t),
         drop_from_ledger=True)
    out(f"done {slug} to done/{slug}.md; removed it from the ledger")


def block(t, slug, summary, note, sid):
    fm, body = finish_target(t, slug, sid)
    set_state(fm, body, "blocked", sid)
    body = insert_blocked(body, summary, note)
    moved = {}
    with Lock(t):
        old, new = write_ticket(t, slug, fm, body)
        note_move(moved, old, new)
    fix_links(t, moved)
    commit(t, f"block {slug} on {summary}", sorted({old, new}))


def release(t, slug, sid):
    fm, body = finish_target(t, slug, sid)
    set_state(fm, body, "backlog", sid)
    moved = {}
    with Lock(t):
        old, new = write_ticket(t, slug, fm, body)
        note_move(moved, old, new)
    fix_links(t, moved)
    commit(t, f"release {slug}", sorted({old, new}))
    out(f"released {slug} to backlog; record in its body what is already "
        f"done")


def fix_links(t, moved=None):
    """Rewrite links in every active ticket file and the ledger so they
    resolve from the file's current directory. `../` links in a file that
    just moved are re-expressed from the directory the file lived in
    before; ticket links (a bare slug or a slug path) then follow the
    target file's current location. Idempotent; run after every transition
    that moves files. `moved` maps a ticket file's new path to its previous
    directory. Returns the files it rewrote.
    """
    moved = moved or {}
    loc = {}  # slug -> the subdir the file sits in ('' is the root)
    for sub in SUBDIRS:
        d = os.path.join(t, sub) if sub else t
        if os.path.isdir(d):
            for n in os.listdir(d):
                if n.endswith(".md") and n != "TODO.md":
                    loc[n[:-3]] = sub
    todo = os.path.join(t, "TODO.md")
    files = [(todo, "")] if os.path.exists(todo) else []
    for sub in SUBDIRS:
        d = os.path.join(t, sub) if sub else t
        if not os.path.isdir(d):
            continue
        files += [(os.path.join(d, n), sub) for n in os.listdir(d)
                  if n.endswith(".md") and n != "TODO.md"]

    def rewrite(text, path):
        src = os.path.dirname(path)
        old_dir = moved.get(path)
        if old_dir:
            def ext_repl(m):
                dst = os.path.normpath(os.path.join(old_dir, m.group(1)))
                return f"]({os.path.relpath(dst, src)}{m.group(2) or ''})"

            text = EXT_LINK_RE.sub(ext_repl, text)

        def ticket_repl(m):
            slug = m.group(1).split("/")[-1][:-3]
            if slug not in loc:
                return m.group(0)
            dst = ticket_path(t, slug) if loc[slug] == "" \
                else os.path.join(t, loc[slug], slug + ".md")
            return f"]({os.path.relpath(dst, src)}{m.group(2) or ''})"

        return LINK_RE.sub(ticket_repl, text)

    changed = []
    for path, _ in files:
        with open(path) as f:
            text = f.read()
        new = rewrite(text, path)
        if new != text:
            with open(path, "w") as f:
                f.write(new)
            changed.append(path)
    return changed


# ------------------------------------------------------------------ lint

def title_of(body):
    for line in body:
        if line.startswith("# "):
            return line[2:].strip()
    return None


def lint_problems(t):
    """The lint violations of the store, as human-readable strings; an
    empty list means clean."""
    v = tool_version()
    major = v.split(".")[0]
    problems = []

    names = []
    for sub in SUBDIRS:
        d = os.path.join(t, sub) if sub else t
        if not os.path.isdir(d):
            continue
        for n in os.listdir(d):
            if n.endswith(".md") and n != "TODO.md":
                names.append((sub, n))
    names.sort()
    slugs = {n[:-3] for _, n in names}
    fms = {}
    for sub, name in names:
        slug = name[:-3]
        p = os.path.join(t, sub, name) if sub else os.path.join(t, name)
        try:
            fm, body = parse_ticket(p)
        except SystemExit:
            problems.append(f"{slug}: unreadable frontmatter")
            continue
        fms[slug] = (fm, body)
        if fm.get("state") not in STATES:
            problems.append(f"{slug}: bad state {fm.get('state')!r}")
            continue
        st = fm["state"]
        if state_dir(st) != sub:
            where = sub or "the root"
            problems.append(f"{slug}: state {st} but the file sits in {where}")
        ids = sessions(fm)
        if st in ("inprogress", "blocked", "done") and not ids:
            problems.append(f"{slug}: {st} requires a session")
        for dup in sorted({s for s in ids if ids.count(s) > 1}):
            problems.append(f"{slug}: session lists {dup} more than once")
        if st == "blocked" and blocked_sections(body) == 0:
            problems.append(f"{slug}: blocked but the body has no ## Blocked "
                            f"section")
        if st != "blocked" and blocked_sections(body):
            problems.append(f"{slug}: carries a ## Blocked section while {st}")
        if fm.get("title") != title_of(body):
            problems.append(f"{slug}: the H1 does not equal the title")
        for field in ("taken-at", "done-at"):
            ref = fm.get(field)
            if ref and not re.fullmatch(r"[0-9a-f]{7,40}", ref):
                problems.append(f"{slug}: {field} is not a commit hash: {ref}")
        ver = fm.get("tickets-version")
        if not ver:
            problems.append(f"{slug}: no tickets-version stamp")
        elif ver.split(".")[0] != major:
            problems.append(f"{slug}: stamped {ver}, tool is {v}; migration "
                            f"needed")
        for d in fm.get("depends", []):
            if find_ticket(t, d) is None:
                problems.append(f"{slug}: depends on a missing ticket: {d}")
            if d == slug:
                problems.append(f"{slug}: depends on itself")

    def visit(slug, stack):
        if slug in stack:
            problems.append("dependency cycle: " +
                            " -> ".join(stack + [slug]))
            return
        if slug in visited:
            return
        visited.add(slug)
        fm = fms.get(slug, ({}, []))[0]
        for d in fm.get("depends", []):
            if d in slugs:
                visit(d, stack + [slug])

    visited = set()
    for slug in slugs:
        visit(slug, [])

    todo = os.path.join(t, "TODO.md")
    with open(todo) as f:
        todo_text = f.read()
    m = re.search(r"^tickets-version:\s*(\S+)", todo_text, re.M)
    if not m:
        problems.append("TODO.md: no tickets-version stamp")
    elif m.group(1).split(".")[0] != major:
        problems.append(f"TODO.md: stamped {m.group(1)}, tool is {v}; "
                        f"migration needed")
    entries, lines, stray = read_ledger(t)
    if stray:
        problems.append(f"TODO.md: stray content outside ## Open: {stray}")
    seen_slugs = []
    for e in entries:
        seen_slugs.append(e["slug"])
        p = find_ticket(t, e["slug"])
        if p is None:
            problems.append(f"TODO.md: entry {e['slug']} has no ticket file")
        elif e["file"] != os.path.relpath(p, t):
            problems.append(f"TODO.md: entry {e['slug']} links to "
                            f"{e['file']}, the file sits at "
                            f"{os.path.relpath(p, t)}")
        elif fms.get(e["slug"], ({}, []))[0].get("state") == "done":
            problems.append(f"TODO.md: {e['slug']} is done; done tickets "
                            f"leave the ledger")
    for slug in slugs:
        if fms.get(slug, ({}, []))[0].get("state") != "done" \
                and slug not in seen_slugs:
            problems.append(f"TODO.md: {slug} is missing from the ledger")
    if len(seen_slugs) != len(set(seen_slugs)):
        problems.append("TODO.md: a ticket appears more than once")
    if "## Open" not in todo_text:
        problems.append("TODO.md: missing the ## Open section")
    return problems


# --------------------------------------------------------------- ledger

def regenerate_ledger(t):
    entries, _, _ = read_ledger(t)
    names = []
    for sub in SUBDIRS:
        d = os.path.join(t, sub) if sub else t
        if not os.path.isdir(d):
            continue
        names += [n[:-3] for n in os.listdir(d)
                  if n.endswith(".md") and n != "TODO.md"]
    names.sort()
    known = {e["slug"] for e in entries}
    for slug in names:
        if slug not in known:
            entries.append({"slug": slug, "file": ""})
            out(f"ledger: appended missing ticket {slug}")
    dropped, done_out = [], []
    keep = []
    for e in entries:
        p = find_ticket(t, e["slug"])
        if p is None:
            dropped.append(e["slug"])
        elif os.path.basename(os.path.dirname(p)) == "done":
            done_out.append(e["slug"])
        else:
            keep.append(e)
    entries = keep
    if dropped:
        out(f"ledger: dropped entries with no ticket file: "
            f"{', '.join(dropped)}")
    if done_out:
        out(f"ledger: dropped done tickets: {', '.join(done_out)}")
    with Lock(t):
        todo = os.path.join(t, "TODO.md")
        with open(todo) as f:
            old = f.read()
        new = ledger_text(t, entries)
        if old == new:
            out("ledger: already in sync")
            return
        with open(todo, "w") as f:
            f.write(new)
    commit(t, "regenerate ledger", [os.path.join(t, "TODO.md")])


# ---------------------------------------------------------------- where

def where(t, slug):
    """The worktree working the ticket, as (path, message); exactly one of
    the two is set."""
    if is_nested(t):
        root = os.path.dirname(t)
    else:
        code, root = try_run(["git", "-C", t, "rev-parse", "--show-toplevel"])
        if code != 0:
            die("cannot locate the project repository")
        root = os.path.realpath(root)
    listing = run(["git", "-C", root, "worktree", "list", "--porcelain"])
    for line in listing.splitlines():
        if not line.startswith("worktree "):
            continue
        wt = line[len("worktree "):]
        p = os.path.join(wt, ".claude", "rules", "ticket.md")
        if not os.path.exists(p):
            continue
        with open(p) as f:
            text = f.read()
        if re.search(rf"^- {re.escape(slug)}\b", text, re.M):
            return wt, None
    fm, _ = load_ticket(t, slug)
    if fm["state"] == "inprogress":
        return None, (f"no worktree binds {slug}; it is claimed by session "
                      f"{owner(fm)}")
    return None, f"{slug} is {fm['state']}; no worktree binds it"


# ------------------------------------------------------------ list

def list_state(t, state):
    """Tickets in one state's directory, newest-modified first."""
    sub = state_dir(state)
    d = os.path.join(t, sub) if sub else t
    if not os.path.isdir(d):
        return []
    items = []
    for name in filter(_is_ticket_file, os.listdir(d)):
        entry = _list_entry(t, state, os.path.join(d, name))
        if entry is not None:
            items.append(entry)
    items.sort(key=lambda e: (-e["_mtime"], e["slug"]))
    for e in items:
        del e["_mtime"]
    return items


def _is_ticket_file(name):
    """A .tickets entry that is a ticket markdown file, not the ledger."""
    return name.endswith(".md") and name != "TODO.md"


def _list_entry(t, state, p):
    """One list entry for the ticket at `p`, or None when it does not
    parse."""
    name = os.path.basename(p)
    try:
        fm, _ = parse_ticket(p)
    except SystemExit:
        return None
    st = os.stat(p)
    return {
        "slug": name[:-3],
        "title": fm.get("title", name[:-3]),
        "state": state,
        "path": os.path.relpath(p, t),
        "modified": datetime.fromtimestamp(st.st_mtime)
            .isoformat(timespec="seconds"),
        "_mtime": st.st_mtime,
    }


def list_all(t, states):
    """Tickets across `states`, one flat list, newest-modified first; slug
    order breaks modification-time ties."""
    items = []
    for state in states:
        items += list_state(t, state)
    items.sort(key=lambda e: e["slug"])
    items.sort(key=lambda e: e["modified"], reverse=True)  # stable: keeps slug order on ties
    return items


def list_entry_line(e):
    return f"- [{e['slug']}]({e['path']}) — {e['title']}"


def render_list_markdown(t, states, together):
    if together:
        return "\n".join(list_entry_line(e) for e in list_all(t, states))
    sections = []
    for state in states:
        items = list_state(t, state)
        lines = [STATE_TITLE[state], ""]
        lines += [list_entry_line(e) for e in items] or ["(none)"]
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def render_list_json(t, states, together):
    if together:
        return json.dumps(list_all(t, states), indent=2)
    return json.dumps({s: list_state(t, s) for s in states}, indent=2)


# ----------------------------------------------------------- stop-check

def stop_check():
    """Stop hook: warn when this session would leave tickets inprogress."""
    try:
        data = json.load(sys.stdin) if not sys.stdin.isatty() else {}
    except Exception:
        data = {}
    sid = data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not sid:
        sys.exit(0)
    t = find_tickets_dir()
    if t is None:
        sys.exit(0)
    mine = []
    for sub in SUBDIRS:
        d = os.path.join(t, sub) if sub else t
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            if not name.endswith(".md") or name == "TODO.md":
                continue
            try:
                fm, _ = parse_ticket(os.path.join(d, name))
            except SystemExit:
                continue
            if fm.get("state") == "inprogress" and owner(fm) == sid:
                mine.append(name[:-3])
    if not mine:
        sys.exit(0)
    print(f"{PROG}: session ends with tickets still inprogress: "
          f"{', '.join(mine)}. Finish, block or release each one first "
          f"(the Stop hook blocks until then).", file=sys.stderr)
    sys.exit(2)
