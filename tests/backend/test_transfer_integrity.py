"""File transfer completion over real HTTP with a local pipe in place of ssh."""

import os
from pathlib import Path
import struct
import subprocess
import uuid
from unittest.mock import Mock, patch
from urllib.request import urlopen

from tests.backend._base import LiveServerCase
from tests.backend.test_side_channel import _pipe_stdout
import server


class TestTransferIntegrity(LiveServerCase):
    CONFIG = {}

    def setUp(self):
        self.sid = str(uuid.uuid4())
        self.session = Mock(_host="fixture")
        for mapping, values in ((server.sessions, {self.sid: self.session}),
                                (server._side_channel_rate_limits, {})):
            patcher = patch.dict(mapping, values, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def download(self, size, data, status=0, framed=True):
        proc = Mock(returncode=status)
        proc.wait.return_value = status
        proc.stdout = _pipe_stdout(f"OK\t{size}\n".encode(), data)
        self.addCleanup(proc.stdout.close)
        self.session.download_file.return_value = (proc, None)
        url = self._server_url(f"/api/download?session_id={self.sid}&path=/a.bin")
        with urlopen(url + ("&framed=1" if framed else ""), timeout=5) as response:
            self.assertEqual(response.status, 200)
            if not framed:
                # urlopen requests Connection: close. Read through EOF because
                # response.read() stops at Content-Length while the handler
                # can still be draining stdout. Closing it in cleanup then
                # lets that handler read the next test's reused pipe fd.
                body = response.fp.read()
                self.assertEqual(response.headers["Content-Type"], "application/octet-stream")
                self.assertEqual(response.headers["Content-Length"], str(size))
                self.assertEqual(body, data)
                return
            body = response.read()
            self.assertEqual(response.headers["Content-Type"], "application/x-websh-download-v1")
            self.assertNotIn("Content-Length", response.headers)

        self.assertEqual(body[:8], struct.pack("!Q", size if size >= 0 else (1 << 64) - 1))
        pos = 8
        received = bytearray()
        while pos < len(body):
            self.assertGreaterEqual(len(body) - pos, 4)
            count, = struct.unpack_from("!I", body, pos)
            if count == 0:
                break
            self.assertLessEqual(count, 262144)
            pos += 4
            self.assertGreaterEqual(len(body) - pos, count)
            received += body[pos:pos + count]
            pos += count
        if status == 0 and size in (-1, len(data)):
            self.assertEqual(received, data)
            self.assertEqual(body[pos:], struct.pack("!IQ", 0, len(data)))
            proc.wait.assert_called()
        else:
            self.assertEqual(body[pos:], b"", "failed transfer must have no end record")
            self.assertTrue(data.startswith(received))
            if size >= 0:
                self.assertLessEqual(len(received), size)
            if status:
                proc.wait.assert_called()

    def test_capability(self):
        config, status = self._get("/api/config")
        self.assertEqual(status, 200)
        self.assertIs(config.get("download_framed"), True)

    def test_raw_get_still_returns_only_file_bytes(self):
        self.download(3, b"\x00\xffz", framed=False)

    def test_success_including_empty_and_unknown_size(self):
        data = bytes(range(256)) * 1025
        for size in (0, len(data), -1):
            with self.subTest(size=size):
                self.download(size, data if size else b"")

    def test_remote_failure_even_at_exact_size_or_clean_eof(self):
        for size in (3, -1):
            with self.subTest(size=size):
                self.download(size, b"abc", status=1)

    def test_file_shrank_or_grew_after_stat(self):
        for size in (4, 2):
            with self.subTest(size=size):
                self.download(size, b"abc")

    def test_explicit_home_keeps_original_name_and_existing_files(self):
        # Exercise the actual placement script in an isolated HOME. The
        # collision counter used to be duplicated in the browser's mv.
        home = Path(self.tmpdir) / "home with spaces"
        home.mkdir()
        original = "report(final)"
        for name in (original, original + "(1)"):
            (home / name).write_bytes(b"keep")
        tmp = ".websh-tmp-a"
        (home / tmp).write_bytes(b"new")
        session = server.SSHSession.__new__(server.SSHSession)
        session.persistent = False
        session.slot_id = None
        session._host = "fixture"
        session._mux_ready = lambda: True

        def local(cmd, timeout, message):
            return subprocess.run(["sh", "-c", cmd], cwd=self.tmpdir,
                                  env=dict(os.environ, HOME=str(home)), stdin=subprocess.DEVNULL,
                                  timeout=timeout, capture_output=True), None

        session._mux_run = Mock(side_effect=local)
        with patch.dict(server.sessions, {self.sid: session}):
            body, status = self._post("/api/upload_finalize", {
                "session_id": self.sid, "tmp": tmp, "final": original, "home": True})
        expected = home / (original + "(2)")
        self.assertEqual((status, body), (200, {"ok": True, "path": str(expected)}))
        self.assertEqual(expected.read_bytes(), b"new")
        self.assertFalse((home / tmp).exists())
        for name in (original, original + "(1)"):
            self.assertEqual((home / name).read_bytes(), b"keep")
        cmd = session._mux_run.call_args.args[0]
        self.assertIn('o="$f"', cmd)
        self.assertNotIn('${f%(*)}', cmd)
        self.assertNotIn("pane_current_path", cmd)

    def test_home_requires_boolean_and_no_conflicting_directory(self):
        self.session.finalize_upload.return_value = (True, "/unexpected")
        for extra in ({"home": "true"}, {"home": 1}, {"home": None},
                      {"home": True, "dir": "/srv"}):
            with self.subTest(extra=extra):
                _, status = self._post("/api/upload_finalize", {
                    "session_id": self.sid, "tmp": ".websh-tmp-x", "final": "file", **extra})
                self.assertEqual(status, 400)
        self.session.finalize_upload.assert_not_called()

    @patch.object(server, "SIDE_CHANNEL_RATE_MAX", 240)
    def test_placement_and_cleanup_after_last_upload_token(self):
        for _ in range(240):
            self.assertTrue(server._check_side_channel_rate_limit("127.0.0.1"))
        self.assertFalse(server._check_side_channel_rate_limit("127.0.0.1"))
        self.session.finalize_upload.return_value = (True, "/srv/file")
        self.session.remove_remote_tmp.return_value = (True, None)
        for action in ("upload_finalize", "upload_cancel"):
            with self.subTest(action=action):
                args = {"session_id": self.sid, "tmp": ".websh-tmp-" + action}
                if action == "upload_finalize":
                    args.update(final="file", dir="/srv")
                result, status = self._post("/api/" + action, args)
                self.assertEqual(status, 200)
                self.assertIs(result["ok"], True)
        self.session.finalize_upload.assert_called_once_with(".websh-tmp-upload_finalize", "file", "/srv")
        self.session.remove_remote_tmp.assert_called_once_with(".websh-tmp-upload_cancel")

    @patch.object(server, "SIDE_CHANNEL_RATE_MAX", 1)
    def test_completion_reserves_are_separate_and_bounded(self):
        self.assertTrue(server._check_side_channel_rate_limit("127.0.0.1"))
        for action in ("upload_finalize", "upload_cancel"):
            with self.subTest(action=action):
                # Missing sid: if the request reached validation it returns 404.
                self.assertEqual(self._post("/api/" + action, {})[1], 404)
                self.assertEqual(self._post("/api/" + action, {})[1], 429)
