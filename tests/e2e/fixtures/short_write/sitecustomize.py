"""Only the release-failure scenario's private server imports this module."""
import os


_write = os.write
_prefix = b"printf WS_PARTIAL_TEST"


def _short_pty_write(fd, data):
    if bytes(data[:len(_prefix)]) == _prefix and os.isatty(fd):
        return _write(fd, data[:7])
    return _write(fd, data)


os.write = _short_pty_write
