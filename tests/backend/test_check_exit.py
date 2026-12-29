"""A frontend process can fail after printing the summary."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tests.backend._base import REPO_ROOT


class TestCheckExit(unittest.TestCase):
    def test_nonzero_after_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'scripts'
            scripts.mkdir()
            shutil.copy(Path(REPO_ROOT) / 'scripts/check.sh', scripts)
            frontend = root / 'tests/frontend'
            (frontend / 'node_modules').mkdir(parents=True)
            # Stub the unrelated checks; the real shell script is the subject.
            for name in ('ruff', 'python3'):
                command = scripts / name
                command.write_text('#!/bin/sh\nexit 0\n')
                command.chmod(0o755)
            command = scripts / 'node'
            command.write_text('#!/bin/sh\necho "passed: 1 failed: 0"\n'
                               '[ "$1" != "$FAIL_SUITE" ]\n')
            command.chmod(0o755)
            names = ('test_connect.js', 'test_extra.js')
            for name in names:
                (frontend / name).touch()
            for name in names:
                with self.subTest(name=name):
                    env = dict(os.environ, PATH=str(scripts) + ':' + os.environ['PATH'],
                               FAIL_SUITE=name)
                    result = subprocess.run(['bash', scripts / 'check.sh', '--quick'],
                                            env=env, capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
