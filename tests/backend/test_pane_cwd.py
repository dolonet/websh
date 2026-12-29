"""tmux display -p appends one newline to the literal pane path."""
import tempfile
import unittest
from pathlib import Path

from tests.backend.test_upload_text import _local_session


class TestPaneDirectory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.neighbour = self.home / "project"
        self.pane = self.home / "project\n\n"
        self.neighbour.mkdir()
        self.pane.mkdir()
        (self.neighbour / "wrong").touch()
        (self.pane / "right").touch()
        # Run the real remote snippets, including command substitution.
        # Supply only the bytes that tmux prints so this also runs in CI
        # without tmux or a controlling terminal.
        (self.home / "display").write_text('printf "%s\\n" "$HOME/project\n\n"\n')
        self.session = _local_session(tmp.name)
        self.session.tmux_cmd = 'sh "$HOME/display"'
        self.session.persistent = True
        self.session.slot_id = "private"

    def test_listing_opens_exact_pane_directory(self):
        rows, path, err = self.session.list_dir("~", pane_cwd=True)
        self.assertIsNone(err)
        self.assertEqual(path, str(self.pane))
        self.assertEqual([row["name"] for row in rows], ["right"])

    def test_upload_lands_in_exact_pane_directory(self):
        staged = self.home / ".websh-tmp-example"
        staged.write_bytes(b"content")
        ok, path = self.session.finalize_upload(staged.name, "uploaded")
        self.assertTrue(ok, path)
        self.assertFalse((self.neighbour / "uploaded").exists(), repr(path))
        self.assertEqual(path, str(self.pane / "uploaded"))
        self.assertEqual(Path(path).read_bytes(), b"content")
        self.assertFalse(staged.exists())
