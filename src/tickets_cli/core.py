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
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from importlib.metadata import version as package_version
from importlib.resources import files as package_files

PROG = "tickets"
STATES = ("backlog", "inprogress", "blocked", "done")
# The legal state changes. `set_state` refuses any other pair, so a blocked
# ticket reaches `done` only by way of `inprogress`.
TRANSITIONS = {("backlog", "inprogress"), ("backlog", "done"),
               ("blocked", "inprogress"), ("inprogress", "blocked"),
               ("inprogress", "done"), ("inprogress", "backlog")}
# The directory a ticket file lives in follows its state; backlog is the
# only state whose file sits in the root.
STATE_DIR = {"backlog": "", "inprogress": "in-progress",
             "blocked": "blocked", "done": "done"}
SUBDIRS = ("", "in-progress", "blocked", "done")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
PROTECTED_BRANCHES = ("main", "master")
# The longest reason `block` accepts for the `### BLOCKED: <reason>` heading.
MAX_REASON = 120

# The human-facing section title of each state, and the key naming the
# state in `list --json` output.
STATE_TITLE = {"backlog": "Backlog", "inprogress": "In progress",
               "blocked": "Blocked", "done": "Done"}


# Set by commands run with `--json`: refusals print one JSON object on
# stdout instead of a message on stderr, and `out` stays silent so stdout
# carries that object (or the command's result) alone.
JSON_MODE = False


def die(msg, code=1, kind="error", **detail) -> NoReturn:
    """Refuse and exit. Plain mode prints `msg` on stderr; JSON mode prints
    `{"error": kind, "message": msg, **detail}` on stdout."""
    if JSON_MODE:
        print(json.dumps({"error": kind, "message": msg, **detail}))
    else:
        print(f"{PROG}: {msg}", file=sys.stderr)
    sys.exit(code)


def out(msg):
    if not JSON_MODE:
        print(msg)


# ---------------------------------------------------------------- paths

def tool_version():
    return package_version("tickets-cli")


def template(name):
    return (package_files("tickets_cli") / "templates" / name).read_text()


def run(args, cwd=None, env=None, text_in=None):
    r = subprocess.run(args, cwd=cwd, env=env, input=text_in,
                       capture_output=True, text=True)
    if r.returncode != 0:
        die(f"`{' '.join(args)}` failed: {r.stderr.strip()}")
    return r.stdout


def try_run(args, cwd=None, env=None):
    r = subprocess.run(args, cwd=cwd, env=env, capture_output=True,
                       text=True)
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


def ticket_files(t, subdirs=SUBDIRS):
    """(subdir, file name) of every ticket file in the given subdirectories,
    one subdirectory after another; the ledger is not a ticket file."""
    for sub in subdirs:
        d = os.path.join(t, sub)
        if os.path.isdir(d):
            for n in os.listdir(d):
                if n.endswith(".md") and n != "TODO.md":
                    yield sub, n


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


def head_text(repo, rel):
    """The text of `rel` at HEAD, or None when HEAD has no such file."""
    r = subprocess.run(["git", "-C", repo, "show", f"HEAD:{rel}"],
                       capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def merged_ledger(repo, todo, slugs):
    """`TODO.md` as `commit` records it for a change to the tickets `slugs`:
    the text HEAD has, with only the entry lines of `slugs` taken from the
    worktree file. The whole worktree file when HEAD has none. Returns the
    path relative to `repo` and the text."""
    rel = os.path.relpath(todo, repo)
    with open(todo) as f:
        work = f.read()
    base = head_text(repo, rel)
    return rel, work if base is None else merge_ledger(base, work, set(slugs))


def stage_path(repo, env, rel):
    """Set `rel` in the index `env` names to the worktree file, or remove it
    from there when the file is gone."""
    gone = not os.path.exists(os.path.join(repo, rel))
    run(["git", "-C", repo, "update-index",
         "--force-remove" if gone else "--add", "--", rel], env=env)


def commit_selection(repo, message, rels, ledger):
    """Commit the files `rels` as the worktree holds them (deletions
    included) and `ledger`, a (path, text) pair or None, through a scratch
    index seeded from HEAD. Whatever else is modified, untracked or staged
    in the repository stays out of the commit and stays as it is. Returns
    False when the selection equals HEAD. The real index entries of the
    committed paths are then set to the new HEAD."""
    scratch = tempfile.mkdtemp()
    env = {**os.environ, "GIT_INDEX_FILE": os.path.join(scratch, "index")}
    git = ["git", "-C", repo]
    try:
        if try_run(git + ["rev-parse", "--verify", "-q", "HEAD"])[0] == 0:
            run(git + ["read-tree", "HEAD"], env=env)
        for rel in rels:
            stage_path(repo, env, rel)
        if ledger:
            blob = run(git + ["hash-object", "-w", "--stdin"], env=env,
                       text_in=ledger[1]).strip()
            run(git + ["update-index", "--add", "--cacheinfo",
                       f"100644,{blob},{ledger[0]}"], env=env)
        if try_run(git + ["diff", "--cached", "--quiet"], env=env)[0] == 0:
            return False
        run(git + ["commit", "-q", "-m", message], env=env)
    finally:
        shutil.rmtree(scratch)
    run(git + ["reset", "-q", "--"] + rels + ([ledger[0]] if ledger else []))
    return True


def commit(t, message, paths, ledger_slugs=()):
    """Commit exactly the files `paths` and, for `ledger_slugs`, the entry
    lines of those tickets in `TODO.md`, under the lock; nothing else the
    repository has modified, untracked or staged goes in. A no-op when the
    selection matches HEAD already. The message carries the `ai(tickets):`
    prefix so ticket commits stand out in any repository's log."""
    message = "ai(tickets): " + message
    repo = project_root(t)
    if not is_nested(t):
        refuse_protected_branch(repo)
    rels = sorted({os.path.relpath(p, repo) for p in paths})
    with Lock(t):
        ledger = merged_ledger(repo, os.path.join(t, "TODO.md"),
                               ledger_slugs) if ledger_slugs else None
        made = commit_selection(repo, message, rels, ledger)
    out(f"committed: {message}" if made
        else f"no changes to commit for: {message}")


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


def refuse_guarded_edits(slug, rel, head_fm, fm):
    """Refuse a hand edit of a field that moves only through `tickets`
    commands, comparing the ticket's frontmatter `fm` with the HEAD one."""
    changed = [f for f in GUARDED_FIELDS
               if guarded_value(head_fm, f) != guarded_value(fm, f)]
    if changed:
        die(f"{slug}: {', '.join(changed)} changed by hand; these fields "
            f"move only through `tickets` commands. Restore them in "
            f"{rel}.")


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
    refuse_guarded_edits(slug, rel, head_fm, fm)
    entries = uncommitted(repo, t)
    status = entries.get(path)
    if status and status[1] != " ":
        die(f"{slug} has unstaged changes; stage them with "
            f"`git -C {repo} add {rel}` so they go into the commit "
            f"(--no-git skips git)")
    return repo, entries


def tracked_among(repo, paths):
    """The members of `paths` that the repository tracks."""
    if not paths:
        return set()
    rels = [os.path.relpath(p, repo) for p in paths]
    listed = run(["git", "-C", repo, "ls-files", "-z", "--"] + rels)
    return {os.path.join(repo, r) for r in listed.split("\0") if r}


def commit_transition(t, message, paths, rewritten, slugs, dirty):
    """Commit a transition: its ticket files `paths`, and the `TODO.md`
    entry lines of the tickets `slugs`. Files whose links the move
    `rewritten` ride along only when the repository tracks them and they
    carried no other uncommitted change before the move (`dirty`, from
    `uncommitted`); the rest keep the rewrite in the worktree, uncommitted,
    and are listed."""
    repo = project_root(t)
    others = set(rewritten) - set(paths) - {os.path.join(t, "TODO.md")}
    ride = others & tracked_among(repo, others) - set(dirty)
    left = sorted(others - ride)
    if left:
        out("links rewritten in files that are untracked or have uncommitted "
            "changes, left uncommitted: "
            + ", ".join(os.path.relpath(p, t) for p in left))
    commit(t, message, set(paths) | ride, slugs)


# ------------------------------------------------------------ frontmatter

def parse_ticket(path):
    try:
        with open(path) as f:
            text = f.read()
    except OSError as e:
        die(f"cannot read {path}: {e}")
    return parse_ticket_text(text, path)


# The frontmatter fields the CLI reads and writes. Any other top-level field
# is kept as the raw lines it has in the file.
KNOWN_FIELDS = ("title", "state", "session", "taken-at", "done-at",
                "depends", "tickets-version")
# A top-level frontmatter line that opens a field: a key, a colon, then a
# space or the end of the line. Indented lines, comments and `- item` lines
# belong to the field above them.
KEY_LINE = re.compile(r"^([^\s#-][^:]*?):(?:\s|$)")
# Entries of the dict `parse_ticket_text` returns whose names no field can
# have, since a field name never starts with `#`: the raw lines of the
# unknown fields, in file order (one list of lines per field), and the
# clashes found in the frontmatter (messages that start with the field).
RAW_FIELDS = "#raw"
CLASHES = "#clashes"


def field_blocks(lines):
    """Group frontmatter `lines` into (line number, key, lines) blocks, one
    per top-level field, trailing blank lines dropped. Also returns the
    non-blank lines before the first field."""
    blocks, stray = [], []
    for n, line in enumerate(lines, start=2):
        m = KEY_LINE.match(line)
        if m:
            blocks.append((n, m.group(1), [line]))
        elif blocks:
            blocks[-1][2].append(line)
        elif line.strip():
            stray.append(n)
    for _, _, block in blocks:
        while not block[-1].strip():
            block.pop()
    return blocks, stray


def scalar_value(val):
    """A one-line frontmatter value: a `[a, b]` flow list becomes a list,
    a double-quoted string loses its quotes."""
    flow = re.fullmatch(r"\[(.*)\]", val)
    if flow:
        return [x.strip().strip("\"'") for x in flow.group(1).split(",")
                if x.strip()]
    return re.sub(r'^"(.*)"$', r"\1", val)


def block_items(rest):
    """The leading `- item` lines of `rest` as stripped strings, and the
    lines after them."""
    items = []
    while rest and re.match(r"^\s*-\s+", rest[0]):
        items.append(re.sub(r"^\s*-\s+", "", rest[0]).strip())
        rest = rest[1:]
    return items, rest


def known_value(block):
    """The value of a known field's `block` of lines, and the lines of the
    block that value does not use. Comments and blank lines are not counted
    as unused."""
    val = re.match(r"^[^:]*:\s*(.*)$", block[0]).group(1).strip()
    if val == "":
        value, rest = block_items(block[1:])
    else:
        value, rest = scalar_value(val), block[1:]
    return value, [l for l in rest
                   if l.strip() and not l.lstrip().startswith("#")]


def sort_fields(blocks, stray):
    """The frontmatter dict of the field `blocks` (see parse_ticket_text),
    given the line numbers `stray` of lines before the first field."""
    fm, clashes = {RAW_FIELDS: []}, []
    if stray:
        clashes.append(f"line {stray[0]} is before the first field")
    first_line = {}
    for n, key, block in blocks:
        if key in first_line:
            clashes.append(f"field `{key}` appears twice, on lines "
                           f"{first_line[key]} and {n}")
            continue
        first_line[key] = n
        if key not in KNOWN_FIELDS:
            fm[RAW_FIELDS].append(block)
            continue
        fm[key], unused = known_value(block)
        if unused:
            clashes.append(f"field `{key}` has content the CLI cannot read "
                           f"(line {n + block.index(unused[0])})")
    fm[CLASHES] = clashes
    return fm


def parse_ticket_text(text, path):
    """Split ticket text into its frontmatter dict and body lines; `path`
    names the source in errors. The dict holds the known fields by name;
    the other fields stay as raw lines under RAW_FIELDS. A frontmatter the
    CLI cannot rewrite faithfully lists its clashes under CLASHES: a field
    that appears twice, lines the CLI cannot read in a known field, and
    lines before the first field."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        die(f"{path}: missing frontmatter")
    try:
        end = lines[1:].index("---") + 1
    except ValueError:
        die(f"{path}: unterminated frontmatter")
    return sort_fields(*field_blocks(lines[1:end])), lines[end + 1:]


def clash_problems(slug, fm):
    """One lint line per frontmatter clash of the parsed ticket."""
    return [f"{slug}: {c}" for c in fm[CLASHES]]


def refuse_clashes(slug, fm):
    """Refuse to rewrite a ticket whose frontmatter has a clash: the CLI
    would have to guess which line to keep."""
    if fm[CLASHES]:
        die(f"{slug}: frontmatter clash: {'; '.join(fm[CLASHES])}; fix the "
            f"ticket file by hand (see `tickets lint`)")


def session_lines(fm):
    """The `session` frontmatter lines: none without a session, a scalar for
    one, a block list for several."""
    ids = sessions(fm)
    if len(ids) == 1:
        return [f"session: {ids[0]}"]
    if ids:
        return ["session:"] + [f"  - {s}" for s in ids]
    return []


def render_ticket(fm, body):
    body = list(body)
    while body and not body[0].strip():
        body.pop(0)
    out_lines = ["---",
                 f'title: "{fm["title"]}"',
                 f"state: {fm['state']}"] + session_lines(fm)
    if fm.get("taken-at"):
        out_lines.append(f"taken-at: {fm['taken-at']}")
    if fm.get("done-at"):
        out_lines.append(f"done-at: {fm['done-at']}")
    if fm.get("depends"):
        out_lines.append("depends: [" + ", ".join(fm["depends"]) + "]")
    out_lines += sum(fm.get(RAW_FIELDS, []), [])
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
    refuse_clashes(slug, fm)
    if fm.get("state") not in STATES:
        die(f"{slug}: bad state {fm.get('state')!r}")
    return fm, body


BLOCK_HEAD = re.compile(r"^### BLOCKED: \S.*$")
RESOLVED_HEAD = re.compile(r"^#### RESOLVED: \S.*$")
TASK_OPEN = re.compile(r"^\s*[-*+]\s+\[ \]\s*(.*)$")
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


def blocked_section(body):
    """The lines under the `## Blocked` heading, up to the next `## `."""
    in_sec = False
    for line in body:
        if line.startswith("## "):
            in_sec = line.rstrip() == "## Blocked"
        elif in_sec:
            yield line.rstrip()


def blocks(body):
    """The blocks under `## Blocked`, in order. Each is a dict: `heading`
    (the `###` line), `valid` (it reads `### BLOCKED: <reason>`) and
    `resolved` (a `#### RESOLVED: <explanation>` heading follows it before
    the next block)."""
    found = []
    for line in blocked_section(body):
        if line.startswith("### "):
            found.append({"heading": line, "resolved": False,
                          "valid": bool(BLOCK_HEAD.match(line))})
        elif found and RESOLVED_HEAD.match(line):
            found[-1]["resolved"] = True
    return found


def unresolved_blocks_message(slug, body):
    """Why a blocked ticket cannot move out of `blocked`, or None when every
    block carries its resolution."""
    found = blocks(body)
    form = ("Under `## Blocked`, give every `### BLOCKED: <short reason>` "
            "block a `#### RESOLVED: <short explanation of the resolution>` "
            "subsection and keep the block's text, then try again.")
    if not found:
        return (f"{slug} is blocked but its body has no `### BLOCKED: "
                f"<short reason>` block to show as resolved. {form}")
    open_ = [b["heading"] for b in found
             if not (b["valid"] and b["resolved"])]
    if not open_:
        return None
    return (f"{slug} has blocks without a resolution: "
            f"{'; '.join(open_)}. {form}")


def outside_fences(body):
    """The lines of `body` that are not inside a fenced code block, fence
    lines excluded. A fence closes on a marker of the same character that
    is at least as long as the opening one."""
    fence = None
    for line in body:
        m = FENCE.match(line)
        if fence is None:
            if m:
                fence = m.group(1)
            else:
                yield line
        elif m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
            fence = None


def unchecked_tasks(body):
    """The text of every unchecked markdown task (`- [ ]`) outside fenced
    code blocks."""
    return [m.group(1).strip()
            for m in map(TASK_OPEN.match, outside_fences(body)) if m]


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


def line_index(body, prefix, start=0, default=None):
    """Index of the first line at or after `start` beginning with `prefix`,
    else `default`."""
    return next((i for i in range(start, len(body))
                 if body[i].startswith(prefix)), default)


def blank_before(lines):
    """A blank line to separate `lines` from what follows, when they do not
    already end in one."""
    return [""] if lines and lines[-1].strip() else []


def insert_blocked(body, summary, note):
    """Add a `### BLOCKED: <summary>` block to the `## Blocked` section,
    creating the section (before `## Artifacts`, else at the end) when the
    ticket has none. Blocks resolved earlier stay where they are."""
    sub = [f"### BLOCKED: {summary}", "",
           note or "Describe what is needed, from whom, and how to tell it "
                   "is resolved.", ""]
    start = line_index(body, "## Blocked")
    if start is not None:
        end = line_index(body, "## ", start + 1, len(body))
        head = body[:end]
        return head + blank_before(head) + sub + body[end:]
    sec = ["## Blocked", ""] + sub
    at = line_index(body, "## Artifacts", 0, len(body))
    head = body[:at]
    return head + blank_before(head) + sec + body[at:]


# ---------------------------------------------------------------- ledger

LEDGER_ENTRY = re.compile(r"^- \[([^\]]+)\]\(([^)]+)\)(?:\s*·\s*\S+)?\s*$")
# Markdown inline links: group 1 is the path, group 2 the `#anchor` and
# group 3 the ` "title"`, both empty when absent. fix_links carries them
# over unchanged.
LINK_RE = re.compile(r'\]\(([\w./-]+\.md)((?:#[^)\s]*)?)((?:\s+"[^"]*")?)\)')
EXT_LINK_RE = re.compile(
    r'\]\((\.\./[^)#\s]*)((?:#[^)\s]*)?)((?:\s+"[^"]*")?)\)')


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


def entry_slug(line):
    """The slug a ledger entry line names, None for any other line."""
    m = LEDGER_ENTRY.match(line)
    return m.group(1) if m else None


def entry_lines(text, slugs):
    """The entry lines of `text` that name a ticket of `slugs`, by slug, in
    the order `text` has them."""
    return {entry_slug(l): l for l in text.splitlines()
            if entry_slug(l) in slugs}


def merge_ledger(base, work, slugs):
    """`base` with the entry lines of the tickets `slugs` taken from `work`:
    an entry present in both is replaced in place, one only in `base` is
    dropped, one only in `work` is added after the last entry of `base`
    (at the end when `base` has none). Every other line of `base` stays."""
    mine = entry_lines(work, slugs)
    merged, last = [], 0
    for line in base.splitlines():
        slug = entry_slug(line)
        if slug in slugs:
            if slug not in mine:
                continue
            line = mine.pop(slug)
        merged.append(line)
        if slug:
            last = len(merged)
    at = last or len(merged)
    merged[at:at] = list(mine.values())
    return "\n".join(merged) + "\n"


def set_ledger_entry(t, slug, present):
    """Add the ledger entry of ticket `slug` to `TODO.md` (after the last
    entry) or remove it, leaving every other line as it is."""
    _, lines, _ = read_ledger(t)
    want = ledger_entry(t, slug) if present else ""
    new = merge_ledger("\n".join(lines) + "\n", want + "\n", {slug})
    with open(os.path.join(t, "TODO.md"), "w") as f:
        f.write(new)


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
    with Lock(t):
        path, _ = write_ticket(t, slug, fm, body)
        set_ledger_entry(t, slug, True)
        fix_links(t)
    commit(t, f"new {slug}", [path], {slug})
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


def refuse_unresolved(slug, s, body):
    """Refuse taking `slug` when its batch member `s`, blocked, still has
    blocks without a resolution."""
    msg = unresolved_blocks_message(s, body)
    if msg:
        die(f"cannot take {slug}: {msg}", kind="unresolved-blocks", ticket=s)


def refuse_waits(slug, waits):
    """Refuse taking `slug` while batch members are held by other sessions;
    `waits` pairs each with its owner."""
    if waits:
        w = ", ".join(f"{s} (session {sess or '?'})" for s, sess in waits)
        die(f"cannot take {slug}: unfinished dependencies held by other "
            f"sessions — {w}; wait for them or ask the human if they look "
            f"dead")


def refuse_empty_batch(t, slug, order):
    """Refuse taking `slug` when `order`, the batch, is empty: the ticket is
    done, or already inprogress under this session."""
    if order:
        return
    fm, _ = load_ticket(t, slug)
    if fm["state"] == "done":
        die(f"{slug} is done; follow-up work becomes a new ticket")
    die(f"{slug} is already inprogress under this session")


def require_dependency(t, slug, dep):
    """Refuse when `slug` depends on a ticket that has no file."""
    if find_ticket(t, dep) is None:
        die(f"{slug} depends on a missing ticket: {dep}")


def batch(t, slug, sid):
    """Collect the ticket and its unfinished dependencies, transitively."""
    seen, order, waits = set(), [], []

    def visit(s):
        if s in seen:
            return
        seen.add(s)
        fm, body = load_ticket(t, s)
        st = fm["state"]
        if st == "inprogress":
            if owner(fm) != sid:
                waits.append((s, owner(fm)))
            return
        if st == "done":
            return
        if st == "blocked":
            refuse_unresolved(slug, s, body)
        order.append(s)
        for d in fm.get("depends", []):
            require_dependency(t, s, d)
            visit(d)

    visit(slug)
    refuse_waits(slug, waits)
    refuse_empty_batch(t, slug, order)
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
    dirty = uncommitted(project_root(t), t)
    paths, moved = set(), {}
    with Lock(t):
        for s in order:
            fm, body = load_ticket(t, s)
            set_state(fm, body, "inprogress", session=sid, ref=ref)
            old, new = write_ticket(t, s, fm, body)
            paths |= {old, new}
            note_move(moved, old, new)
    rewritten = fix_links(t, moved)
    commit_transition(t, f"take {slug}", paths, rewritten, set(order), dirty)
    if bind:
        write_context_rule(t, order)
    if len(order) > 1:
        out(f"took {slug} with batch: {', '.join(s for s in order if s != slug)}")
    else:
        out(f"took {slug}")
    return order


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
    """The loaded ticket that `done` finishes. A `backlog` ticket closes
    directly: nobody claims it, so there is no owner to match. Any other
    state but `inprogress` refuses; `manual` finishes an `inprogress`
    ticket owned by any session."""
    fm, body = load_ticket(t, slug)
    if fm["state"] == "backlog":
        return fm, body
    if fm["state"] != "inprogress":
        die(f"{slug} is {fm['state']}, not inprogress")
    if sid != MANUAL and owner(fm) != sid:
        die(f"{slug} is claimed by session {owner(fm)}, not yours")
    return fm, body


def write_transition(t, slug, fm, body, drop_from_ledger):
    """Write the ticket file in its new state and, for `drop_from_ledger`,
    remove its ledger entry. Returns the touched paths and the `moved` map
    `fix_links` takes."""
    paths, moved = set(), {}
    with Lock(t):
        old, new = write_ticket(t, slug, fm, body)
        paths |= {old, new}
        note_move(moved, old, new)
        if drop_from_ledger:
            set_ledger_entry(t, slug, False)
    return paths, moved


def move(t, slug, fm, body, state, sid, no_git, verb, ref=None,
         drop_from_ledger=False):
    """Carry out one transition of the loaded ticket: write the files,
    rewrite the links, commit as `<verb> <slug>`. The commit holds the
    ticket's files, the ticket's line of the ledger and the clean files
    whose links changed. A human's commit (`manual <verb> <slug>`) carries
    the ticket's staged edits with the state change; `no_git` rewrites the
    files and commits nothing."""
    manual = sid == MANUAL
    repo = project_root(t)
    if no_git:
        dirty = {}
    elif manual:
        dirty = check_manual_edits(t, slug, fm)[1]
    else:
        dirty = uncommitted(repo, t)
    set_state(fm, body, state, sid, ref=ref)
    paths, moved = write_transition(t, slug, fm, body, drop_from_ledger)
    rewritten = fix_links(t, moved)
    if not no_git:
        message = f"manual {verb} {slug}" if manual else f"{verb} {slug}"
        commit_transition(t, message, paths, rewritten, {slug}, dirty)


def unblock(t, slug, sid, no_git):
    """blocked → inprogress for this ticket alone, without its dependency
    batch. Every block under `## Blocked` must carry its `#### RESOLVED:`
    subsection; the section stays in the body as the ticket's history."""
    fm, body = load_ticket(t, slug)
    msg = unresolved_blocks_message(slug, body)
    if msg:
        die(msg, kind="unresolved-blocks", ticket=slug)
    move(t, slug, fm, body, "inprogress", sid, no_git,
         "take", ref=work_ref(t))


UNRESOLVED_TASKS_HINT = (
    "Seems like the following tickets have unresolved TODOs. Make sure to "
    "close them all (`- [x]`) and give every task that is closed but not "
    "done a `CANCELLED: ` explanation (`- [x] CANCELLED: <why>`); to finish "
    "anyway, pass --forced/-f.")


def refuse_unchecked_tasks(slug, tasks):
    """Refuse finishing `slug` while its body holds unchecked tasks."""
    listing = "\n".join([f"- {slug}"] + [f"    - [ ] {x}" for x in tasks])
    die(f"cannot finish {slug}: {UNRESOLVED_TASKS_HINT}\n{listing}",
        kind="unresolved-tasks",
        tickets=[{"slug": slug, "tasks": tasks}])


def done(t, slug, sid, no_git=False, forced=False):
    """Finish the ticket. Unchecked tasks (`- [ ]`) in the body refuse the
    finish unless `forced`. A backlog ticket is finished directly, as the
    one transition backlog → done. A blocked ticket is first moved to
    inprogress, so finishing it is the transitions blocked → inprogress →
    done, each with its own commit. Returns what the command reports."""
    fm, body = load_ticket(t, slug)
    tasks = unchecked_tasks(body)
    if tasks and not forced:
        refuse_unchecked_tasks(slug, tasks)
    if fm["state"] == "blocked":
        unblock(t, slug, sid, no_git)
    fm, body = finish_target(t, slug, sid)
    move(t, slug, fm, body, "done", sid, no_git, "done", ref=work_ref(t),
         drop_from_ledger=True)
    out(f"done {slug} to done/{slug}.md; removed it from the ledger")
    return {"slug": slug, "state": "done", "file": f"done/{slug}.md",
            "forced": forced, "unchecked": len(tasks)}


def block_reason(summary):
    """The reason as one short line, or a refusal: it becomes the heading
    `### BLOCKED: <reason>`."""
    reason = " ".join(summary.split())
    if not reason:
        die("a block needs a reason: give a short one, what the ticket is "
            "waiting on", kind="missing-reason")
    if len(reason) > MAX_REASON:
        die(f"the reason is {len(reason)} characters; keep it under "
            f"{MAX_REASON} as the `### BLOCKED: <short reason>` heading and "
            f"put the detail in --note", kind="reason-too-long")
    return reason


def block(t, slug, summary, note, sid):
    reason = block_reason(summary)
    fm, body = finish_target(t, slug, sid)
    dirty = uncommitted(project_root(t), t)
    set_state(fm, body, "blocked", sid)
    body = insert_blocked(body, reason, note)
    moved = {}
    with Lock(t):
        old, new = write_ticket(t, slug, fm, body)
        note_move(moved, old, new)
    rewritten = fix_links(t, moved)
    commit_transition(t, f"block {slug} on {reason}", {old, new}, rewritten,
                      {slug}, dirty)


def release(t, slug, sid):
    fm, body = finish_target(t, slug, sid)
    dirty = uncommitted(project_root(t), t)
    set_state(fm, body, "backlog", sid)
    moved = {}
    with Lock(t):
        old, new = write_ticket(t, slug, fm, body)
        note_move(moved, old, new)
    rewritten = fix_links(t, moved)
    commit_transition(t, f"release {slug}", {old, new}, rewritten, {slug},
                      dirty)
    out(f"released {slug} to backlog; record in its body what is already "
        f"done")


def relink(m, dst, src):
    """The link `m` matched, pointed at `dst` as seen from directory `src`;
    the anchor and the title stay."""
    return f"]({os.path.relpath(dst, src)}{m.group(2)}{m.group(3)})"


def rewrite_links(t, loc, text, path, old_dir):
    """`text` of the file at `path` with its links resolving from where the
    file sits now: `../` links are re-expressed from `old_dir`, the
    directory the file lived in before it moved (None when it did not), and
    ticket links follow `loc`, slug → the subdirectory of its file."""
    src = os.path.dirname(path)
    if old_dir:
        text = EXT_LINK_RE.sub(
            lambda m: relink(
                m, os.path.normpath(os.path.join(old_dir, m.group(1))), src),
            text)

    def ticket_repl(m):
        slug = m.group(1).split("/")[-1][:-3]
        if slug not in loc:
            return m.group(0)
        return relink(m, os.path.join(t, loc[slug], slug + ".md"), src)

    return LINK_RE.sub(ticket_repl, text)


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
    loc = {n[:-3]: sub for sub, n in ticket_files(t)}
    todo = os.path.join(t, "TODO.md")
    paths = [todo] if os.path.exists(todo) else []
    paths += [os.path.join(t, sub, n) for sub, n in ticket_files(t)]
    changed = []
    for path in paths:
        with open(path) as f:
            text = f.read()
        new = rewrite_links(t, loc, text, path, moved.get(path))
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


def malformed_block_problems(slug, found):
    """One lint line per block heading that is not `### BLOCKED: <reason>`."""
    return [f"{slug}: block heading `{b['heading']}` is not "
            f"`### BLOCKED: <reason>`" for b in found if not b["valid"]]


def block_problems(slug, st, body):
    """The lint violations of the blocks in a ticket of state `st`: a
    blocked ticket has an unresolved block, any other ticket has none, and
    every block heading reads `### BLOCKED: <reason>`."""
    found = blocks(body)
    open_ = [b["heading"] for b in found if not b["resolved"]]
    problems = malformed_block_problems(slug, found)
    if st == "blocked" and not open_:
        problems.append(f"{slug}: blocked, but `## Blocked` has no "
                        f"unresolved `### BLOCKED: <reason>` block")
    if st != "blocked" and open_:
        problems.append(f"{slug}: {st}, but `## Blocked` has unresolved "
                        f"blocks: {'; '.join(open_)}")
    return problems


def placement_problems(slug, sub, st):
    """The ticket file sits in the directory its state maps to."""
    if state_dir(st) == sub:
        return []
    return [f"{slug}: state {st} but the file sits in {sub or 'the root'}"]


def session_problems(slug, st, fm):
    """Tickets worked on carry a session list without repeated ids."""
    ids = sessions(fm)
    problems = []
    if st in ("inprogress", "blocked", "done") and not ids:
        problems.append(f"{slug}: {st} requires a session")
    problems += [f"{slug}: session lists {dup} more than once"
                 for dup in sorted({s for s in ids if ids.count(s) > 1})]
    return problems


def stamp_problems(slug, fm, v):
    """`taken-at` and `done-at` are commit hashes; the version stamp is
    present and has the tool's major version `v`."""
    problems = [f"{slug}: {field} is not a commit hash: {fm[field]}"
                for field in ("taken-at", "done-at")
                if fm.get(field) and
                not re.fullmatch(r"[0-9a-f]{7,40}", fm[field])]
    ver = fm.get("tickets-version")
    if not ver:
        problems.append(f"{slug}: no tickets-version stamp")
    elif ver.split(".")[0] != v.split(".")[0]:
        problems.append(f"{slug}: stamped {ver}, tool is {v}; migration "
                        f"needed")
    return problems


def depends_problems(t, slug, fm):
    """Every dependency has a ticket file and is not the ticket itself."""
    problems = []
    for d in fm.get("depends", []):
        if find_ticket(t, d) is None:
            problems.append(f"{slug}: depends on a missing ticket: {d}")
        if d == slug:
            problems.append(f"{slug}: depends on itself")
    return problems


def ticket_problems(t, slug, sub, fm, body, v):
    """The lint violations of one parsed ticket of valid state."""
    st = fm["state"]
    problems = placement_problems(slug, sub, st)
    problems += session_problems(slug, st, fm)
    problems += block_problems(slug, st, body)
    if fm.get("title") != title_of(body):
        problems.append(f"{slug}: the H1 does not equal the title")
    return problems + stamp_problems(slug, fm, v) + \
        depends_problems(t, slug, fm)


def cycle_problems(fms, slugs):
    """One line per dependency cycle found walking `depends`."""
    problems, visited = [], set()

    def visit(slug, stack):
        if slug in stack:
            problems.append("dependency cycle: " +
                            " -> ".join(stack + [slug]))
            return
        if slug in visited:
            return
        visited.add(slug)
        for d in state_fm(fms, slug).get("depends", []):
            if d in slugs:
                visit(d, stack + [slug])

    for slug in sorted(slugs):
        visit(slug, [])
    return problems


def state_fm(fms, slug):
    """The frontmatter of `slug` among the parsed tickets `fms`, empty for a
    ticket that did not parse."""
    return fms.get(slug, ({}, []))[0]


def todo_stamp_problems(todo_text, v):
    """TODO.md carries the version stamp with the tool's major version."""
    m = re.search(r"^tickets-version:\s*(\S+)", todo_text, re.M)
    if not m:
        return ["TODO.md: no tickets-version stamp"]
    if m.group(1).split(".")[0] != v.split(".")[0]:
        return [f"TODO.md: stamped {m.group(1)}, tool is {v}; migration "
                f"needed"]
    return []


def entry_problems(t, fms, e):
    """The lint violations of one ledger entry `e`: it names a ticket that
    exists, links to the file where it sits, and is not done."""
    slug = e["slug"]
    p = find_ticket(t, slug)
    if p is None:
        return [f"TODO.md: entry {slug} has no ticket file"]
    if e["file"] != os.path.relpath(p, t):
        return [f"TODO.md: entry {slug} links to {e['file']}, the file sits "
                f"at {os.path.relpath(p, t)}"]
    if state_fm(fms, slug).get("state") == "done":
        return [f"TODO.md: {slug} is done; done tickets leave the ledger"]
    return []


def missing_entry_problems(fms, slugs, seen):
    """Every ticket that is not done appears in the ledger; `seen` lists the
    slugs of its entries."""
    return [f"TODO.md: {slug} is missing from the ledger" for slug in slugs
            if state_fm(fms, slug).get("state") != "done"
            and slug not in seen]


def ledger_problems(t, fms, slugs, v):
    """The lint violations of TODO.md."""
    with open(os.path.join(t, "TODO.md")) as f:
        todo_text = f.read()
    entries, _, stray = read_ledger(t)
    seen = [e["slug"] for e in entries]
    problems = todo_stamp_problems(todo_text, v)
    if stray:
        problems.append(f"TODO.md: stray content outside ## Open: {stray}")
    for e in entries:
        problems += entry_problems(t, fms, e)
    problems += missing_entry_problems(fms, slugs, seen)
    if len(seen) != len(set(seen)):
        problems.append("TODO.md: a ticket appears more than once")
    if "## Open" not in todo_text:
        problems.append("TODO.md: missing the ## Open section")
    return problems


def try_parse(path):
    """`parse_ticket`, or None when the file does not parse."""
    try:
        return parse_ticket(path)
    except SystemExit:
        return None


def lint_problems(t):
    """The lint violations of the store, as human-readable strings; an
    empty list means clean."""
    v = tool_version()
    names = sorted(ticket_files(t))
    slugs = {n[:-3] for _, n in names}
    problems, fms = [], {}
    for sub, name in names:
        slug = name[:-3]
        parsed = try_parse(os.path.join(t, sub, name))
        if parsed is None:
            problems.append(f"{slug}: unreadable frontmatter")
            continue
        fms[slug] = parsed
        fm, body = parsed
        problems += clash_problems(slug, fm)
        if fm.get("state") not in STATES:
            problems.append(f"{slug}: bad state {fm.get('state')!r}")
            continue
        problems += ticket_problems(t, slug, sub, fm, body, v)
    return (problems + cycle_problems(fms, slugs)
            + ledger_problems(t, fms, slugs, v))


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


# ---------------------------------------------------------------- clean

def referenced_slugs(fm, body):
    """The slugs a ticket names through its `depends` frontmatter or a
    markdown link in its body."""
    deps = fm.get("depends", [])
    named = set([deps] if isinstance(deps, str) else deps)
    return named | {m.group(1).split("/")[-1][:-3]
                    for line in body for m in LINK_RE.finditer(line)}


def done_referrers(t: str) -> dict[str, list[str]]:
    """
    Each done ticket slug mapped to the not-done tickets that refer to it,
    through `depends` frontmatter or a markdown link in the body.
    """
    done_slugs = {n[:-3] for _, n in ticket_files(t, ("done",))}
    active = [s for s in SUBDIRS if s != "done"]
    refs: dict[str, list[str]] = {}
    for sub, n in sorted(ticket_files(t, active),
                         key=lambda sn: (SUBDIRS.index(sn[0]), sn[1])):
        fm, body = parse_ticket(os.path.join(t, sub, n))
        for s in referenced_slugs(fm, body) & done_slugs:
            refs.setdefault(s, []).append(n[:-3])
    return refs


def delete_done(t, slugs):
    """Delete the done tickets `slugs` in one commit that lists them."""
    paths = [os.path.join(t, "done", s + ".md") for s in slugs]
    for p in paths:
        os.remove(p)
    commit(t, "clean done\n\n" + "\n".join(f"- {s}" for s in slugs), paths)


def warn_kept(refs, kept):
    """Warn on stderr about each kept done ticket and the tickets that still
    refer to it, per `refs`."""
    for slug in kept:
        print(f"{PROG}: warning: kept done ticket {slug}, still referred "
              f"to by: {', '.join(refs[slug])}", file=sys.stderr)


def clean(t: str) -> None:
    """
    Delete every done ticket that no not-done ticket refers to, in one
    commit whose body lists the slugs. A done ticket referred to through
    `depends` frontmatter or a body link is kept, and each kept ticket
    gets a warning on stderr after the commit.
    """
    slugs = sorted(n[:-3] for _, n in ticket_files(t, ("done",)))
    if not slugs:
        out("nothing to clean: done/ holds no tickets")
        return
    refs = done_referrers(t)
    kept = [s for s in slugs if s in refs]
    doomed = sorted(set(slugs) - set(kept))
    if doomed:
        delete_done(t, doomed)
    elif kept:
        out("nothing to clean: every done ticket is still referred to")
    warn_kept(refs, kept)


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

def inprogress_owned(t, sid):
    """The slugs of the `inprogress` tickets whose owner is session `sid`."""
    parsed = [(n[:-3], try_parse(os.path.join(t, sub, n)))
              for sub, n in ticket_files(t)]
    return [slug for slug, p in parsed
            if p and p[0].get("state") == "inprogress" and owner(p[0]) == sid]


def running_subagents(data):
    """The background subagents the Stop hook input `data` lists as still
    running, as `<agent_type> <id>` strings. Background shell tasks are not
    counted."""
    tasks = data.get("background_tasks") or []
    return [f"{x.get('agent_type', 'subagent')} {x.get('id')}"
            for x in tasks
            if x.get("type") == "subagent" and x.get("status") == "running"]


def hook_input():
    """The JSON object a hook receives on stdin, empty when there is none
    or it does not parse."""
    try:
        return json.load(sys.stdin) if not sys.stdin.isatty() else {}
    except Exception:
        return {}


def hooked_session_tickets(data):
    """The `inprogress` tickets owned by the session a hook input `data`
    names (else `$CLAUDE_CODE_SESSION_ID`); none without a session or a
    `.tickets/`."""
    sid = data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    t = find_tickets_dir()
    return inprogress_owned(t, sid) if sid and t else []


def stop_check():
    """Stop hook: block the end of a turn that would leave tickets of this
    session inprogress, unless background subagents are still running: the
    turn that follows the last one's completion makes the decision."""
    data = hook_input()
    mine = hooked_session_tickets(data)
    if not mine:
        sys.exit(0)
    waiting = running_subagents(data)
    if waiting:
        print(f"{PROG}: tickets inprogress ({', '.join(mine)}) while "
              f"background subagents run: {', '.join(waiting)}; the turn may "
              f"end, the next one after they finish must finish, block or "
              f"release each ticket.", file=sys.stderr)
        sys.exit(0)
    print(f"{PROG}: session ends with tickets still inprogress: "
          f"{', '.join(mine)}. Finish, block or release each one first "
          f"(the Stop hook blocks until then).", file=sys.stderr)
    sys.exit(2)
