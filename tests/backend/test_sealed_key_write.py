"""The fingerprint advertised at creation must survive a restart."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.backend._base import server


@unittest.skipUnless(server.HAS_SEALED_CRYPTO, 'requires cryptography')
class TestSealedKeyWrite(unittest.TestCase):
    def test_short_write_persists_complete_identity(self):
        write = os.write
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(server, '_sealed_id_path', None), \
                patch.object(server, '_sealed_id', None), \
                patch.object(server, '_sealed_id_error', None):
            path = Path(directory) / 'identity'
            with patch.object(server, '_sealed_key_path', return_value=str(path)):
                with patch.object(os, 'write', lambda fd, data: write(fd, data[:9])):
                    identity = server._sealed_identity(create=True)
                self.assertIsNotNone(identity)
                server._sealed_id_path = None
                loaded = server._sealed_identity()
                self.assertIsNotNone(loaded, 'persisted key is unreadable')
                self.assertEqual(loaded[2], identity[2])
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_disk_error_never_publishes_partial_identity(self):
        write = os.write
        calls = []
        def interrupted(fd, data):
            if calls:
                raise OSError('simulated disk failure')
            calls.append(True)
            return write(fd, data[:4])

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(server, '_sealed_id_path', None), \
                patch.object(server, '_sealed_id', None), \
                patch.object(server, '_sealed_id_error', None):
            path = Path(directory) / 'identity'
            with patch.object(server, '_sealed_key_path', return_value=str(path)), \
                    patch.object(os, 'write', interrupted):
                self.assertIsNone(server._sealed_identity(create=True))
            self.assertEqual(list(path.parent.iterdir()), [], 'left a truncated or staging key')
