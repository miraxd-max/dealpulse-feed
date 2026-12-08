"""Offline tests for the run-log push step in .github/workflows/check.yml. No network, no GitHub.

The step's script is taken out of the workflow file and run against a local bare repository. Another
push to main is simulated by a one-time pre-push hook, so the retry path is really exercised.
"""

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WORKFLOW = os.path.join(os.path.dirname(HERE), ".github", "workflows", "check.yml")
STEP_NAME = "- name: Commit the run log to main"


def push_step_script():
    """Return the script (run: | block) of the commit step, with its indentation removed."""
    with open(WORKFLOW, encoding="utf-8") as f:
        lines = f.read().split("\n")
    start = next(i for i, line in enumerate(lines) if STEP_NAME in line)
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    body = []
    for line in lines[run + 1:]:
        if line.strip() and not line.startswith("          "):
            break
        body.append(line[10:] if line.strip() else "")
    return "\n".join(body).rstrip() + "\n"


def git(cwd, *args, check=True):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=check,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class PushStepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.origin = os.path.join(root, "origin.git")
        self.seed = os.path.join(root, "seed")
        self.work = os.path.join(root, "work")
        git(root, "init", "-q", "-b", "main", "--bare", self.origin)
        git(root, "clone", "-q", self.origin, self.seed)
        self.identity(self.seed)
        os.makedirs(os.path.join(self.seed, "status"))
        self.write(self.seed, "status/run-log.md", "# log\n")
        self.write(self.seed, "status/last-run.json", "{}\n")
        self.write(self.seed, "app.txt", "base\n")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "init")
        git(self.seed, "push", "-q", "origin", "main")
        git(root, "clone", "-q", self.origin, self.work)
        self.identity(self.work)
        script = os.path.join(root, "push_step.sh")
        with open(script, "w", encoding="utf-8") as f:
            f.write(push_step_script())
        self.script = script

    @staticmethod
    def identity(repo):
        git(repo, "config", "user.email", "test@example.invalid")
        git(repo, "config", "user.name", "test")

    @staticmethod
    def write(repo, name, text):
        with open(os.path.join(repo, name), "w", encoding="utf-8") as f:
            f.write(text)

    def new_log_row(self):
        """Change the run log the way a real run does (one row added, last-run replaced)."""
        self.write(self.work, "status/run-log.md", "# log\n| row from this run |\n")
        self.write(self.work, "status/last-run.json", '{"result": "ok"}\n')

    def install_hook_moving_origin(self, conflicting):
        """A pre-push hook that pushes another commit to origin once, before the first push goes out."""
        flag = os.path.join(self.tmp.name, "moved")
        if conflicting:
            change = ("echo '| row from another run |' >> status/run-log.md && "
                      "echo '{\"result\": \"other\"}' > status/last-run.json")
        else:
            change = "echo 'human change' > app.txt"
        hook = textwrap.dedent(f"""\
            #!/bin/bash
            if [ ! -f "{flag}" ]; then
              touch "{flag}"
              cd "{self.seed}" && git pull -q origin main && {change} && \\
                git add -A && git commit -q -m "other change" && git push -q origin main
            fi
            exit 0
            """)
        path = os.path.join(self.work, ".git", "hooks", "pre-push")
        with open(path, "w", encoding="utf-8") as f:
            f.write(hook)
        os.chmod(path, 0o755)

    def run_step(self):
        env = dict(os.environ, GH_TOKEN="test-token-not-real")
        return subprocess.run(["bash", self.script], cwd=self.work, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def test_step_script_is_valid_bash(self):
        result = subprocess.run(["bash", "-n", self.script], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_step_never_prints_the_token(self):
        self.assertNotIn("GH_TOKEN", re.sub(r"\$GH_TOKEN", "", push_step_script()).replace("GH_TOKEN=", ""))

    def test_clean_push_commits_the_log(self):
        self.new_log_row()
        result = self.run_step()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("The run log was committed to main.", result.stdout)
        log = git(self.origin, "show", "main:status/run-log.md").stdout
        self.assertIn("| row from this run |", log)

    def test_main_moved_without_conflict_is_retried_and_pushed(self):
        self.new_log_row()
        self.install_hook_moving_origin(conflicting=False)
        result = self.run_step()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Fetching and retrying (1 of 3)", result.stdout)
        self.assertIn("The run log was committed to main.", result.stdout)
        log = git(self.origin, "show", "main:status/run-log.md").stdout
        self.assertIn("| row from this run |", log)

    def test_conflict_with_newer_main_fails_loudly_and_says_so(self):
        self.new_log_row()
        self.install_hook_moving_origin(conflicting=True)
        result = self.run_step()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("could not be merged with the newer main", result.stdout)
        self.assertNotIn("after 3 tries", result.stdout)
        self.assertNotIn("The run log was committed", result.stdout)
        # Nothing was pushed over the other run's row.
        log = git(self.origin, "show", "main:status/run-log.md").stdout
        self.assertNotIn("| row from this run |", log)


if __name__ == "__main__":
    unittest.main()
