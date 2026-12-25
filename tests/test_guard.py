"""Tests for plugins/devloop-hub/hooks/guard.py: run it as the hooks do, in throwaway git repositories."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

GUARD = Path(__file__).resolve().parents[1] / "plugins" / "devloop-hub" / "hooks" / "guard.py"


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


class GuardCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.invalid")
        git(self.root, "config", "user.name", "t")
        (self.root / ".claude").mkdir()
        (self.root / ".claude" / "milestones.json").write_text(json.dumps({"milestones": [
            {"id": "M1.2", "title": "Feature", "size": "S", "model": "sonnet", "checks": [{"name": "unit", "cmd": "true"}]}
        ]}))
        (self.root / "tests" / "acceptance").mkdir(parents=True)
        (self.root / "tests" / "acceptance" / "test_m1.py").write_text("def test_a():\n    assert True\n")
        (self.root / "tests" / "unit").mkdir()
        (self.root / "tests" / "unit" / "test_x.py").write_text("def test_x():\n    assert True\n")
        (self.root / "src.py").write_text("x = 1\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "init")

    def tearDown(self):
        self._tmp.cleanup()

    def run_guard(self, mode: str, event: dict, env: dict | None = None):
        event.setdefault("cwd", str(self.root))
        e = dict(os.environ)
        e.pop("DEVLOOP_UNLOCK", None)
        e.update(env or {})
        return subprocess.run([sys.executable, str(GUARD), mode], input=json.dumps(event), capture_output=True,
                              text=True, env=e, timeout=30)

    def pre(self, tool: str, **tool_input):
        return self.run_guard("pre", {"tool_name": tool, "tool_input": tool_input})

    def assertBlocked(self, res):
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("devloop-hub guard", res.stderr)

    def assertAllowed(self, res):
        self.assertEqual(res.returncode, 0, res.stderr)


class PreWrite(GuardCase):
    def test_frozen_acceptance_suite_blocked(self):
        self.assertBlocked(self.pre("Edit", file_path=str(self.root / "tests/acceptance/test_m1.py"),
                                    old_string="True", new_string="1"))

    def test_relative_path_and_new_file_in_acceptance_blocked(self):
        self.assertBlocked(self.pre("Write", file_path="tests/acceptance/test_new.py", content="x"))

    def test_loop_files_and_stop_blocked(self):
        for name in ("run-loop.ps1", "tools/selfcheck.ps1", "STOP", ".claude/milestones.json", "loop-config.psd1"):
            with self.subTest(name=name):
                self.assertBlocked(self.pre("Write", file_path=str(self.root / name), content="x"))

    def test_normal_file_allowed(self):
        self.assertAllowed(self.pre("Edit", file_path=str(self.root / "src.py"), old_string="1", new_string="2"))

    def test_new_skip_marker_in_test_blocked(self):
        self.assertBlocked(self.pre("Edit", file_path=str(self.root / "tests/unit/test_x.py"),
                                    old_string="def test_x():", new_string="@pytest.mark.skip\ndef test_x():"))
        self.assertBlocked(self.pre("Write", file_path=str(self.root / "tests/unit/test_x.py"),
                                    content="import pytest\ndef test_x():\n    pytest.skip('later')\n"))

    def test_existing_marker_moved_allowed(self):
        old = "@pytest.mark.xfail\ndef test_x():"
        self.assertAllowed(self.pre("Edit", file_path=str(self.root / "tests/unit/test_x.py"),
                                    old_string=old, new_string=old + "  # known"))

    def test_skip_word_outside_tests_allowed(self):
        self.assertAllowed(self.pre("Write", file_path=str(self.root / "src.py"), content="pytest.skip()\n"))

    def test_outside_repo_allowed(self):
        self.assertAllowed(self.pre("Write", file_path=str(Path(self._tmp.name) / "STOP"), content="x"))

    def test_not_a_devloop_project_allowed(self):
        (self.root / ".claude" / "milestones.json").unlink()
        self.assertAllowed(self.pre("Write", file_path=str(self.root / "run-loop.ps1"), content="x"))

    def test_unlock(self):
        res = self.run_guard("pre", {"tool_name": "Write",
                                     "tool_input": {"file_path": str(self.root / "STOP"), "content": "x"}},
                             env={"DEVLOOP_UNLOCK": "1"})
        self.assertAllowed(res)

    def test_project_config_protects_and_allows(self):
        (self.root / ".claude" / "devloop-guard.json").write_text(json.dumps(
            {"protect": ["tests/*", "tests/**"], "allow": ["tests/acceptance/test_m1.py"]}))
        self.assertBlocked(self.pre("Edit", file_path=str(self.root / "tests/unit/test_x.py"),
                                    old_string="True", new_string="1"))
        self.assertAllowed(self.pre("Edit", file_path=str(self.root / "tests/acceptance/test_m1.py"),
                                    old_string="True", new_string="1"))

    def test_done_suite_protects_only_finished_milestones(self):
        (self.root / ".claude" / "milestones.json").write_text(json.dumps({"milestones": [
            {"id": "M1.1", "status": "done"}, {"id": "M1.2", "status": "in_progress"}]}))
        (self.root / ".claude" / "devloop-guard.json").write_text(json.dumps({"done_suite": "tools/checks/{id}.gd"}))
        self.assertBlocked(self.pre("Write", file_path=str(self.root / "tools/checks/m1_1.gd"), content="x"))
        self.assertBlocked(self.bash_cmd("rm tools/checks/m1_1.gd"))
        self.assertAllowed(self.pre("Write", file_path=str(self.root / "tools/checks/m1_2.gd"), content="x"))

    def bash_cmd(self, command: str):
        return self.pre("Bash", command=command)

    def test_broken_config_keeps_defaults(self):
        (self.root / ".claude" / "devloop-guard.json").write_text("{not json")
        self.assertBlocked(self.pre("Write", file_path=str(self.root / "STOP"), content="x"))


class PreBash(GuardCase):
    def bash(self, command: str):
        return self.pre("Bash", command=command)

    def test_reading_protected_files_allowed(self):
        self.assertAllowed(self.bash("cat run-loop.ps1 2>&1 | head"))
        self.assertAllowed(self.bash("python -m pytest -q tests/acceptance/test_m1.py"))

    def test_writing_protected_files_blocked(self):
        for cmd in ("rm STOP", "touch STOP", "echo x > tests/acceptance/test_m1.py", "echo y >> run-loop.ps1",
                    "sed -i 's/a/b/' tools/selfcheck.ps1", "cp /tmp/x .claude/milestones.json",
                    "git status && rm -f tests/acceptance/test_m1.py"):
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.bash(cmd))

    def test_more_ways_to_write_or_remove_frozen_files_blocked(self):
        for cmd in (
            "echo x >| run-loop.ps1", "echo x &> run-loop.ps1", "echo x 2> STOP", "cat <<EOF > STOP\nhi\nEOF",
            "sudo rm run-loop.ps1", "FOO=1 rm STOP", "if true; then rm STOP; fi", "(rm STOP)", "x=$(rm STOP)",
            'echo "$(rm STOP)"', "bash -c 'rm STOP'", "bash <<'EOF'\nrm STOP\nEOF",
            "echo it\\'s fine  # don't worry\nrm STOP",
            "cd tests/acceptance && rm test_m1.py", "cd tests && echo x > acceptance/test_m1.py",
            "(cd tests && ls) && rm STOP", "cd /tmp && rm " + (self.root / "STOP").as_posix(),
            "rm -rf tests", "rm -rf tests/acceptance", "rm -rf .claude", "mv tests/acceptance /tmp/x",
            "mv new/test_m1.py tests/acceptance/", "cp new.py tests/acceptance", "cp -t tests/acceptance new.py",
            "cp /tmp/run-loop.ps1 .", "cp x STOP 2>/dev/null",
            "git rm tests/acceptance/test_m1.py", "git mv tests/acceptance/test_m1.py tests/unit/", "git -C tests rm acceptance/test_m1.py",
            "sed --in-place s/a/b/ run-loop.ps1", "sed -Ei s/a/b/ run-loop.ps1",
            "perl -pi -e s/a/b/ tests/acceptance/test_m1.py", "perl -i.bak -pe s/a/b/ run-loop.ps1",
            "find tests/acceptance -delete", "find tests -name '*.py' -delete", "find . -name 'test_m*' -exec rm {} +",
            "git checkout HEAD~1 -- tests/acceptance/test_m1.py", "git checkout abc123 tests/acceptance",
            "git restore --source=HEAD~2 tests/acceptance/test_m1.py", "git checkout other -- tests",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.bash(cmd))

    def test_legitimate_commands_allowed(self):
        """A false alarm stops honest work; every line here is something a session really types."""
        git(self.root, "checkout", "-qb", "phil/work/M1.2")
        (self.root / "tools").mkdir()
        (self.root / "tools" / "selfcheck.ps1").write_text("exit 0\n")
        (self.root / "tests" / "acceptance" / "__pycache__").mkdir()
        (self.root / "tests" / "acceptance" / "__pycache__" / "a.pyc").write_text("x")
        # the loop keeps its bookkeeping uncommitted
        (self.root / ".claude" / "milestones.json").write_text('{"milestones": [], "x": 1}')
        other = Path(self._tmp.name) / "other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        other = other.as_posix()
        for cmd in (
            'git commit -m "[M1.2] never git push origin main; git reset --hard"',
            'git commit -m "do not touch STOP"',
            "git commit -m \"$(cat <<'EOF'\n[M1.2] don't loop\n\ntouch STOP is \"gone\" (really)\nrm run-loop.ps1 no "
            "longer needed\ngit push origin main\nEOF\n)\"",
            "git commit -F - <<'EOF'\n[M1.2] x\n\nrm STOP\necho x > run-loop.ps1\nEOF",
            "cat > notes.md <<EOF\nrm STOP\ngit reset --hard\nEOF\ngit add notes.md",
            "cat <<-EOF > notes.md\n\trm STOP\n\tEOF\nls",
            "python3 - <<'PY'\nprint(1 > 0)  # don't > STOP\nPY",
            "python3 -c 'print(1 > 0)'", 'python3 -c "a = 1; print(a > 0)"',
            'echo "rm run-loop.ps1"', "echo 'x > STOP'", "echo a \\> STOP",
            "# don't rm STOP\nls", "ls  # then rm STOP",
            'grep -n "a > run-loop.ps1" src.py', "grep STOP run-loop.ps1 2>/dev/null", "grep -rn 'rm STOP' . || true",
            "cat run-loop.ps1 2>&1 | tee /tmp/x.log", "cat < run-loop.ps1", "wc -l < tests/acceptance/test_m1.py",
            "diff <(git show HEAD:run-loop.ps1) run-loop.ps1", "sed -n 1,5p run-loop.ps1", "sed -i 's/STOP/GO/' src.py",
            "awk '$1 > 3 {print}' src.py > out.txt", "perl -ne 'print if /x/' run-loop.ps1", "perl -pi -e s/a/b/ src.py",
            "test -f STOP && echo stopped", "[ -f STOP ] || ls", "if [[ a > STOP ]]; then ls; fi", "echo $((3 > 2))",
            "cp run-loop.ps1 check-runner.ps1 /tmp", "cp tests/acceptance/test_m1.py tests/unit/test_copy.py",
            "cp helper.sh tools/", "mv helper.sh tools/", "mv /tmp/a src.py", "chmod +x tools/x.sh", "chmod -R u+w tools",
            "cp new_test.py tests/unit/", "ln -s run-loop.ps1 /tmp/l", "rsync -a tests/acceptance/ /tmp/b",
            "rm -rf build tests/unit/__pycache__", "rm -rf tests/acceptance/__pycache__", "rm -f tests/unit/test_x.py",
            "find . -name __pycache__ -prune -exec rm -rf {} +", "find tests -name '*.pyc' -delete",
            "find . -name '*.tmp' -delete", "find tests -type d -empty -delete", "find tests/acceptance -name '*.py'",
            "git status --porcelain", "git diff > /tmp/x.diff", 'git log --grep "x > STOP"', "git add -A && git status",
            "git show HEAD:.claude/milestones.json", "git diff main -- .claude/milestones.json tests/acceptance",
            "git checkout -b foo", "git checkout -- src.py", "git checkout main -- src.py", "git restore src.py",
            "git restore --staged .", "git restore --staged .claude/milestones.json", "git switch -c bar",
            "git checkout -- tests/acceptance/test_m1.py", "git checkout HEAD -- tests/acceptance/test_m1.py",
            "git checkout origin/main -- tests/acceptance", "git checkout HEAD~1 -- src.py", "git reset HEAD src.py",
            "git stash list", "git stash pop", "git stash drop", "git stash push -- src.py", "git merge --abort",
            "git push", "git push origin", "git push origin main-fix", "git push -u origin HEAD", "git fetch origin main",
            "git push origin main:phil/work/M1.2", "git push -o ci.skip origin phil/work/M1.2", "git pull origin main",
            f"cd {other} && git add -A && git reset --hard && git push origin main", f"git -C {other} checkout .",
            f"cd {other} && touch STOP && rm -rf tests", 'cd "$(mktemp -d)" && touch STOP', "cd $TMP && rm -rf tests",
            'gh pr create --title x --body "uses > STOP; rm run-loop.ps1"', "python -m pytest -q tests/acceptance 2>&1 | tail -5",
            "GODOT_BIN=x pwsh -NoProfile -File tools/selfcheck.ps1 > /tmp/log 2>&1", "for f in tests/acceptance/*.py; do wc -l $f; done",
            "case x in a) ls;; *) echo STOP;; esac", "ssh host <<EOF\nrm STOP\nEOF", "", "echo 'open quote",
        ):
            with self.subTest(cmd=cmd):
                self.assertAllowed(self.bash(cmd))

    def test_bookkeeping_discards_blocked(self):
        (self.root / ".claude" / "milestones.json").write_text('{"milestones": [], "x": 1}')
        for cmd in ("git -C . reset --hard", "cd tests && git reset --hard", "(git reset --hard)", "FOO=1 git reset --hard",
                    "git checkout -- .", "git checkout HEAD -- .claude/", "git restore .claude", "git checkout -f main",
                    "git switch --discard-changes main", "git stash -k", "git stash -a", "git stash -- .claude",
                    "git stash\n", "cd .claude && git checkout milestones.json", "cd $X && git restore .claude/milestones.json",
                    "git restore --staged --worktree ."):
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.bash(cmd))

    def test_pushes_to_main_in_other_words_blocked(self):
        git(self.root, "checkout", "-qb", "phil/work/M1.2")
        for cmd in ("git -c a=b push origin main", "git push --force origin main", "git push origin refs/heads/main",
                    "git push -o ci.skip origin main", "git push --all", "git push --mirror", "cd $X && git push origin main",
                    "git push origin HEAD:refs/heads/master", "git push origin :main"):
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.bash(cmd))

    def test_strange_input_never_breaks_the_guard(self):
        for cmd in ("$(", "((", "<<", "<<EOF", "a <<EOF\n", '"$(', "\\", ")", "))", "find", "cp -t", "git", "git -C", "bash -c",
                    "git restore -s", "cd", "> ", "a=(x y)"):
            with self.subTest(cmd=cmd):
                res = self.bash(cmd)
                self.assertAllowed(res)
                self.assertEqual(res.stderr, "")

    def test_git_bash_drive_paths(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("guard", GUARD)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        self.assertEqual(guard.native("/c/Users/x/proj", windows=True), "c:/Users/x/proj")
        self.assertEqual(guard.native("/d", windows=True), "d:/")
        for same in ("/tmp/x", "src/a.py", "C:/x"):
            self.assertEqual(guard.native(same, windows=True), same)
        self.assertEqual(guard.native("/c/x", windows=False), "/c/x")

    def test_copy_from_protected_allowed(self):
        self.assertAllowed(self.bash("cp run-loop.ps1 /tmp/backup.ps1"))

    def test_discarding_milestones_json(self):
        self.assertBlocked(self.bash("git checkout -- .claude/milestones.json"))
        self.assertBlocked(self.bash("git restore .claude/milestones.json"))
        # whole-tree discards only matter while milestones.json has uncommitted changes
        self.assertAllowed(self.bash("git stash"))
        self.assertAllowed(self.bash("git reset --hard"))
        (self.root / ".claude" / "milestones.json").write_text('{"milestones": [], "x": 1}')
        for cmd in ("git stash", "git stash push -m x", "git reset --hard HEAD", "git checkout .", "git restore ."):
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.bash(cmd))
        self.assertAllowed(self.bash("git stash list"))

    def test_push_to_main_blocked(self):
        self.assertBlocked(self.bash("git push origin main"))
        self.assertBlocked(self.bash("git push -u origin HEAD:main"))
        self.assertBlocked(self.bash("git push origin +master"))
        self.assertBlocked(self.bash("git push"))  # on main
        self.assertBlocked(self.bash("git push origin HEAD"))  # on main
        git(self.root, "checkout", "-qb", "phil/work/M1.2")
        self.assertAllowed(self.bash("git push -u origin phil/work/M1.2"))
        self.assertAllowed(self.bash("git push"))
        self.assertAllowed(self.bash("git push origin HEAD"))


class Session(GuardCase):
    def test_off_work_branch_hint(self):
        res = self.run_guard("session", {})
        self.assertAllowed(res)
        self.assertIn("Not on a work branch", res.stdout)

    def test_work_branch_shows_milestone_handoff_and_failure(self):
        git(self.root, "checkout", "-qb", "alex/work/M1.2")
        (self.root / "handoff").mkdir()
        (self.root / "handoff" / "m1_2.md").write_text("# M1.2\nNext step: parser\n")
        (self.root / ".claude" / "last_failure.md").write_text("check unit failed\n")
        res = self.run_guard("session", {})
        self.assertAllowed(res)
        self.assertIn("Milestone M1.2: Feature", res.stdout)
        self.assertIn("Next step: parser", res.stdout)
        self.assertIn("check unit failed", res.stdout)

    def test_missing_handoff_named(self):
        git(self.root, "checkout", "-qb", "alex/work/M1.2")
        self.assertIn("No handoff yet: create handoff/M1.2.md", self.run_guard("session", {}).stdout)

    def test_silent_outside_devloop(self):
        (self.root / ".claude" / "milestones.json").unlink()
        self.assertEqual(self.run_guard("session", {}).stdout, "")


class Stop(GuardCase):
    def stop(self, **extra):
        res = self.run_guard("stop", dict(extra))
        self.assertAllowed(res)
        return json.loads(res.stdout) if res.stdout.strip() else None

    def test_no_work_branch_no_block(self):
        (self.root / "src.py").write_text("x = 2\n")
        self.assertIsNone(self.stop())

    def test_changes_without_handoff_block(self):
        git(self.root, "checkout", "-qb", "alex/work/M1.2")
        (self.root / "src.py").write_text("x = 2\n")
        out = self.stop()
        self.assertEqual(out["decision"], "block")
        self.assertIn("Create handoff/M1.2.md", out["reason"])

    def test_stale_handoff_blocks_fresh_one_does_not(self):
        git(self.root, "checkout", "-qb", "alex/work/M1.2")
        (self.root / "handoff").mkdir()
        h = self.root / "handoff" / "M1.2.md"
        h.write_text("old\n")
        old = time.time() - 600
        os.utime(h, (old, old))
        (self.root / "src.py").write_text("x = 2\n")
        self.assertIn("Update handoff/M1.2.md", self.stop()["reason"])
        h.write_text("new\n")
        self.assertIsNone(self.stop())

    def test_committed_work_counts(self):
        git(self.root, "checkout", "-qb", "alex/work/M1.2")
        (self.root / "src.py").write_text("x = 3\n")
        git(self.root, "commit", "-qam", "[M1.2] step")
        self.assertEqual(self.stop()["decision"], "block")

    def test_no_changes_no_block(self):
        git(self.root, "checkout", "-qb", "alex/work/M1.2")
        self.assertIsNone(self.stop())

    def commit_with_handoff(self):
        git(self.root, "checkout", "-qb", "alex/work/M1.2")
        (self.root / "src.py").write_text("x = 3\n")
        (self.root / "handoff").mkdir()
        (self.root / "handoff" / "m1_2.md").write_text("done\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "[M1.2] step")

    def test_fresh_clone_without_changes_asks_for_nothing(self):
        self.commit_with_handoff()
        git(self.root, "checkout", "-q", "main")  # origin/HEAD is main, as on GitHub
        clone = Path(self._tmp.name) / "clone"
        git(self.root, "clone", "-q", "-b", "alex/work/M1.2", str(self.root), str(clone))
        old = time.time() - 600  # the order a checkout writes files in is arbitrary
        os.utime(clone / "handoff" / "m1_2.md", (old, old))
        self.assertIsNone(self.stop(cwd=str(clone)))
        (clone / "src.py").write_text("x = 4\n")
        self.assertIn("Update handoff/M1.2.md", self.stop(cwd=str(clone))["reason"])

    def test_file_in_a_new_folder_counts(self):
        self.commit_with_handoff()
        old = time.time() - 600
        os.utime(self.root / "handoff" / "m1_2.md", (old, old))
        os.utime(self.root / "src.py", (old - 60, old - 60))
        (self.root / "new dir").mkdir()
        (self.root / "new dir" / "größe.py").write_text("x\n", encoding="utf-8")
        self.assertEqual(self.stop()["decision"], "block")

    def test_bookkeeping_of_the_loop_is_no_work(self):
        git(self.root, "checkout", "-qb", "alex/work/M1.2")
        (self.root / ".claude" / "milestones.json").write_text('{"milestones": [], "x": 1}')
        self.assertIsNone(self.stop())

    def test_second_stop_passes(self):
        git(self.root, "checkout", "-qb", "alex/work/M1.2")
        (self.root / "src.py").write_text("x = 2\n")
        self.assertIsNone(self.stop(stop_hook_active=True))


class Robustness(GuardCase):
    def test_garbage_input_and_unknown_mode(self):
        for mode in ("pre", "session", "stop", "nope"):
            res = subprocess.run([sys.executable, str(GUARD), mode], input="not json", capture_output=True,
                                 text=True, cwd=self.root, timeout=30)
            self.assertEqual(res.returncode, 0, (mode, res.stderr))


if __name__ == "__main__":
    unittest.main()
