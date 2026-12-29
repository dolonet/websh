"""A directory listed under a replacement character cannot identify a target."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from urllib.parse import urlencode
import uuid

from tests.backend._base import server


class TestDirectoryIdentity(unittest.TestCase):
    def test_pane_cwd_cannot_be_returned_as_lossy_path(self):
        session = server.SSHSession.__new__(server.SSHSession)
        session._mux_ready = lambda: True
        session.pane_cwd_expr = lambda: ''
        for name in (b'/data/\xff', '/data/\ufffd'.encode()):
            with self.subTest(name=name):
                session._mux_run = Mock(return_value=(SimpleNamespace(
                    returncode=0, stdout=b'PWD:' + name + b'\0f\t1\t0\tchild\0'), None))
                entries, path, err = session.list_dir('~', pane_cwd=True)
                self.assertTrue(err)
                self.assertIsNone(path)
                self.assertFalse(entries)

    def test_ambiguous_legacy_target_never_dispatched(self):
        path = '/data/bad-\ufffd'
        sid = str(uuid.uuid4())
        for action, extra in [('ls', {'path': path}), ('mkdir', {'path': path + '/child'}),
                              ('upload_finalize', {'tmp': '.websh-tmp-a', 'final': 'a', 'dir': path})]:
            with self.subTest(action=action):
                body = dict(extra, session_id=sid)
                h = server.Handler.__new__(server.Handler)
                h.path = '/api/' + action + '?' + urlencode(body)
                h._side_channel_throttled = lambda reserve=None: False
                h._json_body = Mock(return_value=body)
                h._json = Mock()
                session = Mock()
                for operation in (session.list_dir, session.make_dir, session.finalize_upload):
                    operation.side_effect = AssertionError(action + " dispatched an ambiguous path")
                h._require_session = Mock(return_value=session)
                getattr(h, '_' + action)()
                reply, code = h._json.call_args.args
                self.assertEqual(code, 400)
                self.assertEqual(reply['code'], 'undecodable_name')
                self.assertFalse(h._require_session.return_value.method_calls)
