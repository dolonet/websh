"""Saved SSH connections keep the profile's route and its trust settings."""
import base64
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.backend._base import server


class TestPinnedProfile(unittest.TestCase):
    def session(self, pin):
        options = {"StrictHostKeyChecking": "no", "UserKnownHostsFile": "/dev/null",
                   "ProxyJump": "jump.example"}
        # Simulate the effective OpenSSH configuration without opening a
        # connection or depending on the machine's own known_hosts.
        probe = subprocess.CompletedProcess(["ssh", "-G"], 0, stdout=(
            b"hostname host.example\nstricthostkeychecking false\n"
            b"hostkeyalgorithms ssh-ed25519-cert-v01@openssh.com,ssh-ed25519\n"
            b"userknownhostsfile /dev/null\nproxyjump jump.example\n"))
        with patch.object(server.subprocess, "run", return_value=probe), \
                patch.object(server.SSHSession, "_spawn"), patch.object(server.Thread, "start"):
            session = server.SSHSession("test", "host.example", 22, "alice", "fixture", 80, 24,
                                        ssh_options=options, host_key_pin=pin)
        session._child_reaped = True  # _spawn was stubbed
        session._control_path = os.path.join(session._host_key_dir.name, "control")
        self.addCleanup(session.close)
        self.addCleanup(session._release_host_key_dir, offer_read=True)
        return session

    def test_explicit_profile_with_and_without_saved_key(self):
        pin = "ssh-ed25519 " + base64.b64encode(
            b"\0\0\0\x0bssh-ed25519\0\0\0 " + bytes(32)).decode()
        for value in ("", pin):
            with self.subTest(pinned=bool(value)):
                session = self.session(value)
                cmd = session._build_ssh_cmd("host.example", 22, "alice")
                opts = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-o"]
                for key, expected in (("stricthostkeychecking", "no"),
                                      ("userknownhostsfile", "/dev/null"),
                                      ("proxyjump", "jump.example")):
                    values = [o.split("=", 1)[1] for o in opts if o.lower().startswith(key + "=")]
                    self.assertEqual(values, [expected], key)
                self.assertEqual(session.host_key_policy, "browser")
                self.assertTrue(any(o.startswith("KnownHostsCommand=") for o in opts))
                with open(os.path.join(session._host_key_dir.name, "approved")) as f:
                    self.assertEqual(f.read(), value)

    def test_bastion_without_target_offer_cannot_finish_verification(self):
        session = self.session("")
        # A bastion may wait for interactive authentication indefinitely.
        # Advance only the verification clock, leaving the PTY unopened.
        with patch.object(server.time, "monotonic", side_effect=[0, 60]), \
                self.assertRaisesRegex(ValueError, "bastion|ProxyJump"):
            session.host_key_offer()
        self.assertFalse(session._password_sent)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "OpenSSH required")
    def test_native_trust_for_nonstandard_port(self):
        # sshd can send a host certificate on any port. OpenSSH retries
        # a host-only lookup if no port-specific authority matches.
        run = subprocess.run
        ca = "ssh-ed25519 " + base64.b64encode(
            b"\0\0\0\x0bssh-ed25519\0\0\0 " + bytes(32)).decode()
        with tempfile.TemporaryDirectory() as directory:
            filename = os.path.join(directory, "known_hosts")

            def effective_config(cmd, **kwargs):
                if cmd[:2] == ["ssh", "-G"]:
                    config = ("hostname host.example\nstricthostkeychecking ask\n"
                              "hostkeyalgorithms ssh-ed25519-cert-v01@openssh.com,ssh-ed25519\n"
                              "userknownhostsfile " + filename + "\n")
                    return subprocess.CompletedProcess(cmd, 0, stdout=config.encode())
                return run(cmd, **kwargs)

            with patch.object(server.subprocess, "run", side_effect=effective_config):
                for host, expected in (("@cert-authority host.example", "operator"),
                                       ("@revoked host.example", "operator"),
                                       ("[host.example]:2222", "operator"),
                                       ("host.example", "browser")):
                    with self.subTest(host=host):
                        with open(filename, "w") as f:
                            f.write(host + " " + ca + "\n")
                        policy, _ = server._host_trust_policy("host.example", 2222, "alice", {})
                        self.assertEqual(policy, expected)

    def test_certificate_only_profile_never_falls_back_to_unlisted_algorithms(self):
        probe = subprocess.CompletedProcess(["ssh", "-G"], 0, stdout=(
            b"hostname host.example\nstricthostkeychecking ask\n"
            b"hostkeyalgorithms ssh-ed25519-cert-v01@openssh.com\n"
            b"userknownhostsfile /dev/null\n"))
        with patch.object(server.subprocess, "run", return_value=probe), \
                self.assertRaisesRegex(ValueError, "CA|certificate"):
            server._host_trust_policy("host.example", 2222, "alice", {})
