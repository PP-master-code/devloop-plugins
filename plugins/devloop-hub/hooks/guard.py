#!/usr/bin/env python3
"""Hooks of the devloop-hub plugin: guard rails for dev_loop projects.

Usage (from hooks.json): guard.py pre | session | stop, with the hook's JSON on stdin.

- pre:     PreToolUse. Blocks writes to frozen files (acceptance suites, loop scripts, STOP, milestones.json),
           new skip/xfail markers in tests, git commands that discard milestones.json, and pushes to main/master.
           Exit 2 + reason on stderr = blocked (Claude sees the reason).
- session: SessionStart. On a work branch `<worker>/work/<id>`: prints the milestone, its handoff and
           .claude/last_failure.md so the session starts with them.
- stop:    Stop. On a work branch: blocks once when uncommitted files changed after the handoff was last written, or
           when the branch has commits but none of them touches the handoff.

Active only in dev_loop projects (repo root has .claude/milestones.json). DEVLOOP_UNLOCK=1 turns pre and stop off.
Project overrides in .claude/devloop-guard.json: {"protect": [globs], "allow": [globs], "done_suite": pattern}.
done_suite (e.g. "tools/checks/{id}.gd", like FrozenSuitePath in loop-config.psd1; {id} = id in lower case, dots
as underscores) protects the suites of milestones with status done, so the current milestone can still write its own.
Only the standard library; must run on Linux, macOS and Windows (Git Bash).
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path

PROTECT = [
    "tests/acceptance/*",
    "tests/acceptance/**",
    "run-loop.ps1",
    "check-runner.ps1",
    "loop-supervisor.ps1",
    "install-autostart.ps1",
    "loop-config.psd1",
    "tools/selfcheck.ps1",
    "STOP",
    ".claude/milestones.json",
    ".claude/devloop-guard.json",
]

SKIP_MARKERS = re.compile(
    r"pytest\.skip\s*\(|pytest\.mark\.skip|pytest\.mark\.xfail|pytest\.xfail\s*\(|"
    r"@unittest\.skip|unittest\.expectedFailure|\.skipTest\s*\(|@skip\b|pending\s*\(\s*\)"
)
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
WORK_BRANCH = re.compile(r"^(?P<worker>[^/]+)/work/(?P<id>.+)$")
ALL_ARGS_VERBS = {"rm", "touch", "truncate", "chmod", "tee", "unlink", "shred"}
TO_LAST_ARG_VERBS = {"cp", "mv", "install", "ln", "rsync"}
PREFIX_WORDS = {"sudo", "env", "command", "nohup", "time", "exec", "if", "then", "elif", "else", "while", "until", "do",
                "!", "{"}
SHELLS = {"sh", "bash", "zsh", "dash"}
# The frozen state itself: taking a protected file back from here undoes an accident.
FROZEN_REVS = {"HEAD", "@", "main", "master", "origin/HEAD", "origin/main", "origin/master"}
MAX_CONTEXT = 12000


# ---------------------------------------------------------------- helpers

def repo_root(start: Path) -> Path | None:
    p = start.resolve()
    for cand in [p, *p.parents]:
        if (cand / ".git").exists():
            return cand
    return None


def is_devloop(root: Path | None) -> bool:
    return root is not None and (root / ".claude" / "milestones.json").is_file()


def load_rules(root: Path) -> tuple[list[str], list[str]]:
    protect, allow = list(PROTECT), []
    cfg = root / ".claude" / "devloop-guard.json"
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            protect += [str(g) for g in data.get("protect", [])]
            allow += [str(g) for g in data.get("allow", [])]
            pattern = data.get("done_suite")
            if isinstance(pattern, str) and "{id}" in pattern:
                protect += [pattern.replace("{id}", suite_id(m.get("id", ""))) for m in milestones(root)
                            if m.get("status") == "done" and m.get("id")]
        except (OSError, ValueError):
            pass  # a broken override never unlocks anything
    return protect, allow


def native(path: str, windows: bool = os.name == "nt") -> str:
    """Git Bash on Windows writes C:/x as /c/x."""
    drive = re.match(r"^/([a-zA-Z])(?:/|$)", path) if windows else None
    return f"{drive.group(1)}:/{path[3:]}" if drive else path


def rel(root: Path, path: str, cwd: Path) -> str | None:
    p = Path(native(path))
    if not p.is_absolute():
        p = cwd / p
    try:
        return p.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None  # outside the repo: not ours to guard


def protected(relpath: str, protect: list[str], allow: list[str]) -> bool:
    if "__pycache__" in relpath.split("/") or relpath.endswith(".pyc"):
        return False
    match = lambda globs: any(fnmatch.fnmatchcase(relpath, g) for g in globs)
    return match(protect) and not match(allow)


def git(root: Path, *args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=10)
        return out.stdout.rstrip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def branch(root: Path) -> str:
    return git(root, "rev-parse", "--abbrev-ref", "HEAD")


def handoff_candidates(mid: str) -> list[str]:
    return [f"handoff/{mid}.md", f"handoff/{mid.lower().replace('.', '_')}.md"]


def count_markers(text: str) -> int:
    return len(SKIP_MARKERS.findall(text or ""))


def is_test_file(relpath: str) -> bool:
    name = relpath.rsplit("/", 1)[-1]
    return relpath.startswith("tests/") or "/tests/" in relpath or name.startswith("test_") or "_test." in name


def block(reason: str) -> int:
    print(f"devloop-hub guard: {reason} (CLAUDE.md, Forbidden). If a person really wants this, they do it "
          f"themselves or start the session with DEVLOOP_UNLOCK=1.", file=sys.stderr)
    return 2


# ---------------------------------------------------------------- pre

def check_write(event: dict, root: Path, cwd: Path) -> int:
    ti = event.get("tool_input") or {}
    path = ti.get("file_path") or ti.get("notebook_path") or ""
    relpath = rel(root, path, cwd) if path else None
    if relpath is None:
        return 0
    protect, allow = load_rules(root)
    if protected(relpath, protect, allow):
        return block(f"{relpath} is frozen")
    if is_test_file(relpath):
        tool = event.get("tool_name")
        if tool == "Edit":
            old, new = ti.get("old_string", ""), ti.get("new_string", "")
        elif tool == "MultiEdit":
            edits = ti.get("edits") or []
            old = "\n".join(e.get("old_string", "") for e in edits)
            new = "\n".join(e.get("new_string", "") for e in edits)
        elif tool == "Write":
            target = root / relpath
            try:
                old = target.read_text(encoding="utf-8") if target.is_file() else ""
            except OSError:
                old = ""
            new = ti.get("content", "")
        else:
            old, new = "", ti.get("new_source", "")
        if count_markers(new) > count_markers(old):
            return block(f"new skip/xfail marker in {relpath}")
    return 0


class Command:
    """One simple command: its words, the files its output goes to, the directory it runs in (None = unknown)."""

    def __init__(self, here: Path | None):
        self.words: list[str] = []
        self.writes: list[str] = []
        self.heredocs: list[str] = []
        self.here = here


class ShellReader:
    """Splits a shell command line into simple commands. Quoted text, comments and heredoc bodies stay data; command
    substitutions are commands. Not a full shell: what it does not understand it lets pass."""

    def __init__(self, text: str, here: Path | None):
        self.text = text.replace("\\\r\n", " ").replace("\\\n", " ").replace("\r\n", "\n")
        self.pos = 0
        self.commands: list[Command] = []
        self.pending: list[tuple[str, bool, Command]] = []  # heredocs whose body starts at the next newline
        self.read(here, nested=False)

    def read(self, here: Path | None, nested: bool) -> None:
        text, outer = self.text, []
        cmd, word, expect = Command(here), None, ""  # expect: what the next word is ("write", "skip", "heredoc", "heredoc-")

        def end_word() -> None:
            nonlocal word, expect
            if word is None:
                return
            if expect == "write":
                if plain(cmd.words)[:1] != ["[["]:
                    cmd.writes.append(word)
            elif expect.startswith("heredoc"):
                self.pending.append((word, expect.endswith("-"), cmd))
            elif expect != "skip":
                cmd.words.append(word)
            word, expect = None, ""

        def end_command() -> None:
            nonlocal cmd, here, expect
            end_word()
            expect = ""
            if cmd.words or cmd.writes:
                self.commands.append(cmd)
                here = after_cd(cmd)
            cmd = Command(here)

        while self.pos < len(text):
            c, two = text[self.pos], text[self.pos:self.pos + 2]
            if c == "\\":
                word = (word or "") + text[self.pos + 1:self.pos + 2]
                self.pos += 2
            elif c == "'":
                end = text.find("'", self.pos + 1)
                end = len(text) if end < 0 else end
                word = (word or "") + text[self.pos + 1:end]
                self.pos = end + 1
            elif c == '"':
                self.pos += 1
                word = (word or "") + self.double_quoted(here)
            elif two == "$(":
                word = (word or "") + self.substitution(here)
            elif c == "#" and word is None:
                end = text.find("\n", self.pos)
                self.pos = len(text) if end < 0 else end
            elif c in " \t\r":
                end_word()
                self.pos += 1
            elif c == "\n":
                end_command()
                self.pos += 1
                self.heredoc_bodies()
            elif c in "<>" or two == "&>":
                if word is not None and word.isdigit():
                    word = None  # a file descriptor
                end_word()
                op = re.compile(r"&>>?|<<<|<<-?|<[&>(]?|>[>&|(]?").match(text, self.pos).group()
                self.pos += len(op)
                if op.endswith("("):
                    self.read(here, nested=True)
                elif op == ">&" and re.compile(r"\s*[\d-]").match(text, self.pos):
                    expect = "skip"
                elif op in ("<<", "<<-"):
                    expect = "heredoc-" if op == "<<-" else "heredoc"
                else:
                    expect = "write" if ">" in op else "skip"
            elif c in ";&|":
                end_command()
                self.pos += 1
            elif c == "(":
                if text.startswith("((", self.pos):
                    self.arithmetic()
                    continue
                end_command()
                outer.append(here)
                self.pos += 1
            elif c == ")":
                end_command()
                self.pos += 1
                if outer:
                    here = outer.pop()
                    cmd = Command(here)
                elif nested:
                    return
            else:
                word = (word or "") + c
                self.pos += 1
        end_command()

    def double_quoted(self, here: Path | None) -> str:
        out = ""
        while self.pos < len(self.text):
            c = self.text[self.pos]
            if c == '"':
                self.pos += 1
                break
            if c == "\\":
                nxt = self.text[self.pos + 1:self.pos + 2]
                out += nxt if nxt in '"\\$`' else c + nxt
                self.pos += 2
            elif self.text.startswith("$(", self.pos):
                out += self.substitution(here)
            else:
                out += c
                self.pos += 1
        return out

    def substitution(self, here: Path | None) -> str:
        self.pos += 1
        if self.text.startswith("((", self.pos):
            self.arithmetic()
        else:
            self.pos += 1
            self.read(here, nested=True)
        return "$()"  # an unknown value

    def arithmetic(self) -> None:
        depth = 0
        while self.pos < len(self.text):
            depth += {"(": 1, ")": -1}.get(self.text[self.pos], 0)
            self.pos += 1
            if depth == 0:
                return

    def heredoc_bodies(self) -> None:
        for mark, tabs, cmd in self.pending:
            body = []
            while self.pos < len(self.text):
                end = self.text.find("\n", self.pos)
                end = len(self.text) if end < 0 else end
                line = self.text[self.pos:end]
                self.pos = end + 1
                if (line.lstrip("\t") if tabs else line) == mark:
                    break
                body.append(line)
            cmd.heredocs.append("\n".join(body))
        self.pending = []


def plain(words: list[str]) -> list[str]:
    """The command without sudo, env, VAR=x and shell keywords in front."""
    while words and (words[0] in PREFIX_WORDS or re.match(r"^\w+=", words[0])):
        words = words[1:]
    return words


def after_cd(cmd: Command) -> Path | None:
    words = plain(cmd.words)
    if not words or words[0] not in ("cd", "pushd"):
        return cmd.here
    return move(cmd.here, next((w for w in words[1:] if w != "--"), "~"))


def move(here: Path | None, target: str) -> Path | None:
    if target == "-" or re.search(r"[$*?`]", target):
        return None
    p = Path(native(target)).expanduser()
    return p if p.is_absolute() else here / p if here else None


def shell_commands(text: str, here: Path | None, depth: int = 0) -> list[Command]:
    """Every simple command, also those in `bash -c "..."` and `bash <<EOF`."""
    out = []
    for cmd in ShellReader(text, here).commands:
        out.append(cmd)
        words = plain(cmd.words)
        if depth < 3 and words and words[0].rsplit("/", 1)[-1] in SHELLS:
            inner = list(cmd.heredocs) if len(words) == 1 or words[1:] in (["-s"], ["-e"], ["-ex"]) else []
            for i, w in enumerate(words[1:-1], 1):
                if re.match(r"^-[a-z]*c$", w):
                    inner.append(words[i + 1])
                    break
            for script in inner:
                out += shell_commands(script, cmd.here, depth + 1)
    return out


def frozen_files(root: Path, protect: list[str], allow: list[str], folder: str) -> list[str]:
    """The existing protected files below a folder ("" = the whole repo)."""
    found = set()
    for g in protect:
        if folder and not g.startswith(folder + "/"):
            continue
        try:
            found.update(p.relative_to(root).as_posix() for p in root.glob(g) if p.is_file())
        except (ValueError, NotImplementedError, OSError):
            continue  # a pattern of the project that is no path
    return sorted(f for f in found if protected(f, protect, allow))


def git_command(args: list[str], here: Path | None) -> tuple[list[str], Path | None]:
    """The words after "git" without its global options, and the directory it works in."""
    while args and args[0].startswith("-"):
        if args[0] == "-C" and len(args) > 1:
            here = move(here, args[1])
        args = args[2:] if args[0] in ("-C", "-c", "--git-dir", "--work-tree") else args[1:]
    return args, here


def check_git(args: list[str], here: Path | None, session_root: Path) -> str | None:
    """Why a git command is refused, None = fine."""
    if not args:
        return None
    root = repo_root(here) if here else session_root
    if not is_devloop(root):
        return None  # another repository, e.g. a throwaway one of a test
    protect, allow = load_rules(root)
    base = here or root
    sub, rest = args[0], args[1:]
    flags = {w for w in rest if w.startswith("-")}
    cut = rest.index("--") if "--" in rest else None
    paths = rest[cut + 1:] if cut is not None else [w for w in rest if not w.startswith("-")]
    rels = [rel(root, p, base) for p in paths]
    whole_tree = sub == "reset" and "--hard" in flags

    if sub in ("checkout", "restore", "switch"):
        if sub == "restore" and flags & {"--staged", "-S"} and not flags & {"--worktree", "-W"}:
            return None  # only takes files out of the index
        if sub != "switch" and (".claude/milestones.json" in rels or
                                (here is None and any(p.endswith("milestones.json") for p in paths))):
            return "git would discard .claude/milestones.json"
        whole_tree = sub != "switch" and any(r in (".", ".claude") or p == ":/" for r, p in zip(rels, paths)) \
            or (sub != "restore" and bool(flags & {"-f", "--force", "--discard-changes"}))
        rev = None
        if sub == "restore":
            for i, w in enumerate(rest):
                if w in ("-s", "--source"):
                    rev = rest[i + 1] if i + 1 < len(rest) else None
                elif w.startswith("--source="):
                    rev = w.split("=", 1)[1]
        elif sub == "checkout" and not flags & {"-b", "-B", "--orphan"}:
            if cut is not None:
                rev = next((w for w in rest[:cut] if not w.startswith("-")), None)
            elif len(paths) > 1 and not (base / paths[0]).exists():
                rev, rels = paths[0], rels[1:]
        if rev and rev not in FROZEN_REVS:
            for r in rels:
                if r and r != "." and (protected(r, protect, allow) or frozen_files(root, protect, allow, r)):
                    return f"git {sub} would replace {r} with its state in {rev}"
    elif sub == "stash":
        whole_tree = not rest or rest[0].startswith("-") or rest[0] in ("push", "save")
        if whole_tree and cut is not None:
            whole_tree = any(r in (".", ".claude", ".claude/milestones.json") for r in rels)
    elif sub == "push":
        if flags & {"--all", "--branches", "--mirror"}:
            return "push of every branch, main included; workers push their own branch"
        words, skip = [], False
        for w in rest:
            if not skip and not w.startswith("-"):
                words.append(w)
            skip = w in ("-o", "--push-option", "--receive-pack", "--exec", "--repo")
        targets = words[1:]  # after the remote
        refs = [t.split(":")[-1].replace("refs/heads/", "").lstrip("+") for t in targets]
        if {"HEAD", "@"} & set(refs):
            refs.append(branch(root))
        if any(r in ("main", "master") for r in refs):
            return "push to main/master; the hub merges, workers push their own branch"
        if not targets and branch(root) in ("main", "master"):
            return "push from main/master; the hub merges, workers push their own branch"

    if whole_tree and git(root, "status", "--porcelain", "--", ".claude/milestones.json"):
        return (f"git {sub} would discard the uncommitted .claude/milestones.json (the loop keeps "
                f"status and work_base there)")
    return None


def find_deletes(words: list[str], root: Path, here: Path, protect: list[str], allow: list[str]) -> str | None:
    """`find ... -delete` / `-exec rm`: the first protected file it would hit. Filters it cannot judge: let it pass."""
    start = next((i for i, w in enumerate(words) if i and w[:1] in ("-", "!", "(")), len(words))
    tests, names, i = words[start:], [], 0
    if "-delete" not in tests and not any(a in ("-exec", "-execdir") and b.rsplit("/", 1)[-1] == "rm"
                                          for a, b in zip(tests, tests[1:])):
        return None
    while i < len(tests) and tests[i] not in ("-delete", "-exec", "-execdir"):
        if tests[i] in ("-name", "-iname", "-type") and i + 1 < len(tests):
            if tests[i] == "-type" and tests[i + 1] != "f":
                return None
            if tests[i] != "-type":
                names.append(tests[i + 1])
            i += 2
        elif tests[i] in ("-o", "-or", "-print"):
            i += 1
        else:
            return None
    for path in words[1:start] or ["."]:
        folder = rel(root, path, here)
        if folder is None:
            continue
        for f in frozen_files(root, protect, allow, ""):
            if (folder == "." or f == folder or f.startswith(folder + "/")) and \
                    (not names or any(fnmatch.fnmatch(f.rsplit("/", 1)[-1], n) for n in names)):
                return f
    return None


def check_bash(event: dict, root: Path, cwd: Path) -> int:
    text = (event.get("tool_input") or {}).get("command", "")
    protect, allow = load_rules(root)
    for cmd in shell_commands(text, cwd):
        words = plain(cmd.words)
        verb = words[0].replace("\\", "/").rsplit("/", 1)[-1] if words else ""
        verb = verb[:-4] if verb.endswith(".exe") else verb
        if verb == "git":
            args, cmd.here = git_command(words[1:], cmd.here)
            reason = check_git(args, cmd.here, root)
            if reason:
                return block(reason)
            if args[:1] in (["rm"], ["mv"]):
                verb, words = args[0], args
        args = [w for w in words[1:] if not w.startswith("-")]
        flags = [w for w in words[1:] if w.startswith("-")]
        here = cmd.here or root.parent / ".unknown"  # unknown directory: only absolute paths can be judged
        files, gone = list(cmd.writes), []  # gone: removed with everything below
        if verb in ALL_ARGS_VERBS or (verb == "sed" and any(re.match(r"^(-[nErsuz]*i|--in-place)", w) for w in flags)) \
                or (verb == "perl" and any(re.match(r"^-[pnlaw0-9]*i", w) for w in flags)):
            files += args
            if verb == "rm":
                gone += args
        elif verb in TO_LAST_ARG_VERBS:
            into = next((w.split("=", 1)[1] for w in flags if w.startswith("--target-directory=")), None)
            for i, w in enumerate(words[:-1]):
                if w in ("-t", "--target-directory") and verb != "rsync":
                    into = words[i + 1]
                    args.remove(into)
            if into is None and len(args) > 1:
                into = args.pop()
            if into is not None:
                files.append(into)
                target = rel(root, into, here)
                if target and (root / target).is_dir():
                    files += [into.rstrip("/") + "/" + a.rstrip("/").rsplit("/", 1)[-1] for a in args]
            if verb == "mv":
                files += args
                gone += args
        elif verb == "find":
            hit = find_deletes(words, root, here, protect, allow)
            if hit:
                return block(f"find would remove {hit}")
        for token in files:
            relpath = rel(root, token.replace("\\", "/"), here)
            if relpath and protected(relpath, protect, allow):
                return block(f"command writes or removes {relpath}")
        for token in gone:
            relpath = rel(root, token, here)
            held = frozen_files(root, protect, allow, relpath) if relpath and relpath != "." else []
            if held:
                return block(f"command removes {relpath} with {held[0]}")
    return 0


def cmd_pre(event: dict) -> int:
    if os.environ.get("DEVLOOP_UNLOCK") == "1":
        return 0
    cwd = Path(event.get("cwd") or os.getcwd())
    root = repo_root(cwd)
    if not is_devloop(root):
        return 0
    tool = event.get("tool_name")
    if tool in WRITE_TOOLS:
        return check_write(event, root, cwd)
    if tool == "Bash":
        return check_bash(event, root, cwd)
    return 0


# ---------------------------------------------------------------- session

def milestones(root: Path) -> list[dict]:
    try:
        data = json.loads((root / ".claude" / "milestones.json").read_text(encoding="utf-8"))
        return [m for m in data.get("milestones", []) if isinstance(m, dict)]
    except (OSError, ValueError, AttributeError):
        return []


def suite_id(mid: object) -> str:
    return str(mid).lower().replace(".", "_")


def milestone_entry(root: Path, mid: str) -> dict | None:
    for m in milestones(root):
        if str(m.get("id", "")).lower() == mid.lower():
            return m
    return None


def cmd_session(event: dict) -> int:
    cwd = Path(event.get("cwd") or os.getcwd())
    root = repo_root(cwd)
    if not is_devloop(root):
        return 0
    br = branch(root)
    found = WORK_BRANCH.match(br)
    lines = [f"[devloop-hub] dev_loop project, branch {br or '?'}."]
    if not found:
        lines.append("Not on a work branch. Hub flow: /hub-next, /hub-start <project> <id>; the hub tool guide "
                     "explains the rest.")
        print("\n".join(lines))
        return 0
    mid = found.group("id")
    m = milestone_entry(root, mid)
    if m:
        checks = ", ".join(c.get("name", "?") for c in m.get("checks", []))
        lines.append(f"Milestone {mid}: {m.get('title', '')} (size {m.get('size', '?')}, "
                     f"model {m.get('model', '?')}, checks: {checks or 'none'}).")
    for name in handoff_candidates(mid):
        f = root / name
        if f.is_file():
            lines.append(f"\n--- {name} ---\n" + f.read_text(encoding="utf-8", errors="replace"))
            break
    else:
        lines.append(f"No handoff yet: create handoff/{mid}.md (submit and release need it).")
    failure = root / ".claude" / "last_failure.md"
    if failure.is_file():
        lines.append("\n--- .claude/last_failure.md ---\n" + failure.read_text(encoding="utf-8", errors="replace"))
    text = "\n".join(lines)
    print(text[:MAX_CONTEXT] + ("\n[cut]" if len(text) > MAX_CONTEXT else ""))
    return 0


# ---------------------------------------------------------------- stop

def uncommitted_files(root: Path) -> list[str]:
    names, entries = [], git(root, "status", "--porcelain", "-uall", "-z").split("\0")
    while entries:
        entry = entries.pop(0)
        if len(entry) > 3:
            names.append(entry[3:])
            if entry[0] in "RC" and entries:
                entries.pop(0)  # the old name
    return names


def committed_files(root: Path) -> list[str]:
    """What the branch changed since it left the default branch."""
    for ref in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        base = git(root, "merge-base", "HEAD", ref)
        if base:
            return [n for n in git(root, "diff", "--name-only", "-z", f"{base}..HEAD").split("\0") if n]
    return []


def cmd_stop(event: dict) -> int:
    if os.environ.get("DEVLOOP_UNLOCK") == "1" or event.get("stop_hook_active"):
        return 0
    cwd = Path(event.get("cwd") or os.getcwd())
    root = repo_root(cwd)
    if not is_devloop(root):
        return 0
    found = WORK_BRANCH.match(branch(root))
    if not found:
        return 0
    mid = found.group("id")
    handoffs = handoff_candidates(mid)
    skip = {*handoffs, ".claude/milestones.json"}  # the loop's own bookkeeping is no work
    existing = [root / h for h in handoffs if (root / h).is_file()]
    work = [root / n for n in uncommitted_files(root) if n not in skip and (root / n).is_file()]
    if work:
        if existing and max(f.stat().st_mtime for f in existing) >= max(f.stat().st_mtime for f in work):
            return 0
    else:
        # A clean tree: file times say nothing (a fresh clone), only the commits count.
        done = set(committed_files(root))
        if not done - skip or (existing and done & set(handoffs)):
            return 0
    reason = (f"Update handoff/{mid}.md before you stop (done, half done, next step, check results, open "
              f"decisions) and commit it. A run can be cut off at any time; only committed work and the handoff "
              f"survive.") if existing else (f"Create handoff/{mid}.md before you stop and commit it; submit and "
              f"release refuse a branch without it.")
    print(json.dumps({"decision": "block", "reason": reason}))
    return 0


def main(argv: list[str]) -> int:
    mode = argv[1] if len(argv) > 1 else ""
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        event = {}
    try:
        return {"pre": cmd_pre, "session": cmd_session, "stop": cmd_stop}.get(mode, lambda e: 0)(event)
    except Exception as exc:  # a broken guard must never wedge a session
        print(f"devloop-hub guard error ({mode}): {exc}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
