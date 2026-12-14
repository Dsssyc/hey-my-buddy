"""Real private Git fixture shared by workspace lifecycle tests."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from blackboard.tasks.test_workflow import WorkflowTestCase
from hey_my_buddy import workspace
from hey_my_buddy.blackboard.tasks import workflow as workflow_module
from hey_my_buddy.paths import native_path


class WorkspaceGitFixture(WorkflowTestCase):
    """Real Git workspaces under a private board."""

    reuse_repository_template = False
    _repository_template = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not cls.reuse_repository_template:
            return
        # Only immutable initial Git objects/config are shared. Each method gets
        # a new directory inode and board, and captures its own real manifests.
        temporary = tempfile.TemporaryDirectory(prefix="hey-my-buddy-identity-repository-")
        cls.addClassCleanup(temporary.cleanup)
        fixture = cls(methodName="runTest")
        fixture.directory = Path(temporary.name)
        cls._repository_template = None
        cls._repository_template = fixture.repository("template")

    def setUp(self):
        super().setUp()
        self.workspace = workspace
        workflow_module._workspace_module = workspace
        self.repo = self.repository("repo")

    def git(self, path, *args):
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        result = subprocess.run(["git", "-C", str(path), *args], env=environment,
                                capture_output=True, text=True, timeout=30, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def repository(self, name):
        path = self.workdir(name).resolve()
        if self._repository_template is not None:
            shutil.copytree(self._repository_template, path, dirs_exist_ok=True)
            return path
        self.git(path, "init", "-q")
        self.git(path, "config", "user.name", "Workspace Identity Test")
        self.git(path, "config", "user.email", "identity@example.invalid")
        (path / "tracked.txt").write_text("base\n", encoding="utf-8", newline="\n")
        self.git(path, "add", "tracked.txt")
        self.git(path, "commit", "-qm", "base")
        return path

    def fixed_files(self):
        return {str(path.relative_to(native_path(self.directory))): path.read_bytes()
                for path in native_path(self.directory / "workspaces").rglob("*")
                if path.is_file() and path.suffix in {".json", ".patch"}}
