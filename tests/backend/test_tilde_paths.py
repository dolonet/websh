"""Run listing and download snippets against actual POSIX-family shells."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.backend._base import server


class TestTildePaths(unittest.TestCase):
    def test_home_relative_listing_and_download(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ):
            os.environ['HOME'] = directory
            folder = Path(directory) / 'space ü'
            folder.mkdir()
            (folder / 'file').write_bytes(b'content')
            for shell in ('bash', 'dash', 'busybox'):
                if not shutil.which(shell):
                    continue
                argv = [shell, 'sh', '-c'] if shell == 'busybox' else [shell, '-c']
                session = server.SSHSession.__new__(server.SSHSession)
                session._mux_ready = lambda: True
                session._mux_argv = lambda cmd, argv=argv: argv + [cmd]
                session._mux_run = lambda cmd, timeout, *args, argv=argv, **kw: (
                    subprocess.run(argv + [cmd], capture_output=True, timeout=timeout), None)
                with self.subTest(shell=shell, action='ls'):
                    entries, path, err = session.list_dir('~/space ü')
                    self.assertIsNone(err)
                    self.assertEqual(path, str(folder))
                    self.assertEqual([e['name'] for e in entries], ['file'])
                with self.subTest(shell=shell, action='download'):
                    proc, err = session.download_file('~/space ü/file')
                    self.assertIsNone(err)
                    self.assertEqual(proc.communicate(timeout=5)[0], b'OK\t7\ncontent')
