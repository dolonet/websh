#!/usr/bin/env python3
"""
websh — lightweight SSH terminal backend.

REST API server that manages SSH sessions via PTY.
Designed to run on shared hosting with Python 3.5+, zero dependencies.
Listens on 127.0.0.1 only — meant to be proxied through Apache/nginx via PHP.

Environment variables:
    PORT                  — listen port (default: 8765)
    HOST                  — bind address (default: 127.0.0.1)
    WEBSH_SOCKET          — listen on this Unix socket path instead of
                            HOST:PORT (the PHP proxy always sets it)
    SESSION_TIMEOUT       — seconds of inactivity before cleanup (default: 300)
    MAX_SESSIONS          — max concurrent SSH sessions (default: 50)
    WEBSH_CONFIG          — path to websh.json config file (optional)
    TRUSTED_PROXIES       — comma-separated IPs to trust X-Forwarded-For from (default: 127.0.0.1)
    MAX_BG_SESSIONS       — max background SSH sessions for file transfer (default: 50)
    WEBSH_MAX_THREADS     — max concurrent HTTP worker threads; new requests
                            past this get 503 immediately (default:
                            4*(MAX_SESSIONS+MAX_BG_SESSIONS)+64 = 464)
    RATE_LIMIT_MAX        — max /api/connect attempts per IP per window (default: 50)
    RATE_LIMIT_WINDOW     — rate-limit window in seconds (default: 60)
    WEBSH_TMUX_IDLE_TTL   — seconds a detached persistent tmux session may idle
                            on the target before a watchdog kills it
                            (default: 259200 = 72h, 0 disables)
    WEBSH_TMUX_WATCHDOG_POLL
                          — seconds between watchdog checks on the target
                            (default: 300; the effective kill window is
                            TTL + POLL in the worst case, so lower this
                            when testing with a short TTL)

API endpoints:
    POST /api/connect     — start SSH session
    POST /api/input       — send keystrokes
    GET  /api/output      — long-poll for terminal output
    GET  /api/stream      — Server-Sent Events stream of terminal output
                            (low-latency alternative to /api/output; falls
                            back to long-poll if the proxy buffers it)
    POST /api/resize      — resize terminal
    POST /api/disconnect  — close session
    POST /api/upload      — stream a file body to $HOME/<path> on remote
    POST /api/upload_finalize — place a staged upload in a directory, $HOME or tmux cwd
    POST /api/upload_cancel — remove a partial/staged upload tmp
    POST /api/tmux_options — push tmux options live into a persistent session
    GET  /api/tmux_capture — capture full tmux pane buffer (persistent only)
    GET  /api/config      — return server-side config (without secrets)
    GET  /api/ping        — health check
"""

import base64
import binascii
import datetime
import errno
import fcntl
import gzip
import hashlib
import http.client
import io
import ipaddress
import json
import os
import pty
import re
import select
import selectors
import shlex
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
import urllib.parse
import uuid
from collections import OrderedDict
from http.server import HTTPServer, BaseHTTPRequestHandler
from threading import Thread, Lock, RLock, Event, BoundedSemaphore


def _host_key_callback(directory, policy, reason, algorithm, public_key):
    """OpenSSH invokes this locally, before user authentication."""
    with open(os.path.join(directory, "approved"), encoding="ascii") as f:
        approved = f.read()
    if reason == "ORDER":
        if approved and policy == "browser":
            print("* " + approved)  # prefer the algorithm already pinned
        return 0
    if reason not in ("HOSTNAME", "ADDRESS"):
        return 1
    offered = algorithm + " " + public_key
    # Publish complete bytes in one step for the HTTP worker.
    with open(os.path.join(directory, "next"), "w", encoding="ascii") as f:
        f.write(offered)
    matched = bool(approved and approved == offered)
    os.replace(os.path.join(directory, "next"),
               os.path.join(directory, "accepted" if matched else "offered"))
    if not matched:
        return 1
    if policy == "browser":
        print("* " + approved)
    return 0


# Keep this helper in the normal four-file installation. Its arguments
# are produced by OpenSSH and contain only the peer's PUBLIC host key.
if __name__ == "__main__" and sys.argv[1:2] == ["--ssh-host-key"]:
    sys.exit(_host_key_callback(*sys.argv[2:]))

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.exceptions import InvalidTag
    HAS_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover - exercised by the no-deps CI job
    AESGCM = None
    InvalidTag = Exception
    HAS_CRYPTOGRAPHY = False

# The sealed channel (see "Sealed channel" below) needs the EC half of
# the same optional module: ECDH + ECDSA on P-256, HKDF-SHA256.
try:
    from cryptography.hazmat.primitives import hashes as _c_hashes
    from cryptography.hazmat.primitives import serialization as _c_ser
    from cryptography.hazmat.primitives.asymmetric import ec as _c_ec
    from cryptography.hazmat.primitives.asymmetric.utils import \
        decode_dss_signature as _c_decode_dss
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF as _c_HKDF
    HAS_SEALED_CRYPTO = HAS_CRYPTOGRAPHY
except ImportError:  # pragma: no cover - exercised by the no-deps CI job
    HAS_SEALED_CRYPTO = False

# ─── Knob resolution ─────────────────────────────────────────────────
#
# Every tunable resolves through _knob():
#   1. env WEBSH_<NAME>  — the unambiguous alias wins: bare generic
#      names (PORT, HOST, MAX_SESSIONS, ...) can be set by unrelated
#      software in a shared environment, which is exactly the collision
#      the prefix defends against;
#   2. env <NAME>        — the historically documented name;
#   3. websh.json "server" object — the only plane a shared-hosting
#      deployment can reliably write to (api.php's auto-start
#      guarantees only WEBSH_CONFIG and PORT in the environment);
#      HOST and TRUSTED_PROXIES are env-only (_ENV_ONLY_KNOBS);
#   4. the built-in default.
#
# The JSON plane is read ONCE at import: knobs are process-lifetime
# constants and mid-flight changes to most of them would be unsound.
# WEBSH_CONFIG itself is env-only — it locates the JSON.
# Full table: docs/configuration.md.

def _server_knobs():
    """The websh.json "server" object, or {} when absent/broken."""
    path = os.environ.get("WEBSH_CONFIG", "")
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r") as f:
            section = json.load(f).get("server")
        return section if isinstance(section, dict) else {}
    except Exception:
        # load_config() re-reads the file later and WARNs properly;
        # knob resolution just falls back to env/defaults.
        return {}


_SERVER_KNOBS = _server_knobs()


# Knobs that must NOT be settable from websh.json: a config-file write
# primitive should not be able to rebind the loopback-only server to a
# public interface or take over X-Forwarded-For trust (rate-limit /
# per-IP-cap spoofing), nor redirect the filesystem paths the server
# writes to — WEBSH_ACCESS_LOG (arbitrary-path O_APPEND|O_CREAT) and
# WEBSH_CREDS_PATH (where the vault's _save_creds_atomic os.replace()
# lands, i.e. arbitrary-path file overwrite). All env only. The same
# goes for WEBSH_SEALED_KEY_FILE (the sealed channel's identity key is
# created there).
# WEBSH_AUTH_HEADER flips authentication semantics and WEBSH_RECORD_DIR
# is another filesystem write path, so both are env-only as well.
_ENV_ONLY_KNOBS = frozenset({
    "WEBSH_CONFIG_REQUIRED",
    "HOST", "TRUSTED_PROXIES", "WEBSH_ACCESS_LOG", "WEBSH_CREDS_PATH",
    "WEBSH_AUTH_HEADER", "WEBSH_RECORD_DIR", "WEBSH_RECORD_INPUT",
    "WEBSH_SEALED_KEY_FILE", "WEBSH_SOCKET"})

# Every name that went through _knob() at import: lets main() warn about
# "server" keys that can never take effect (env-only, or a typo) instead
# of ignoring them silently - an operator who put WEBSH_AUTH_HEADER in
# websh.json would otherwise run unauthenticated without a hint.
_KNOWN_KNOBS = set()


def _knob(name, default):
    """Resolve one tunable (raw value; callers cast). See the
    precedence comment above."""
    _KNOWN_KNOBS.add(name)
    if not name.startswith("WEBSH_"):
        v = os.environ.get("WEBSH_" + name)
        if v is not None:
            return v
    v = os.environ.get(name)
    if v is not None:
        return v
    if name in _SERVER_KNOBS and name not in _ENV_ONLY_KNOBS:
        return _SERVER_KNOBS[name]
    return default


def _bool_knob(name):
    """True for 1/true (any case, str or JSON literal)."""
    return str(_knob(name, "")).lower() in ("1", "true")


# PHP supplies a default path even on installations without websh.json.
# Operators relying on the file for access control can require it.
WEBSH_CONFIG_REQUIRED = _bool_knob("WEBSH_CONFIG_REQUIRED")


# Operator opt-in until the client-side PR (PR-C) lands. Default off
# so a server upgrade does not advertise endpoints the bundled client
# does not know how to call. Will become the default once PR-C ships.
WEBSH_VAULT_ENABLE = _bool_knob("WEBSH_VAULT_ENABLE")

# Operator opt-in to the future v1.0.0 default. With this set, any
# plaintext credential in websh.json blocks startup with an actionable
# message. Without it, plaintext still works and emits a WARN once.
WEBSH_REQUIRE_VAULT = _bool_knob("WEBSH_REQUIRE_VAULT")

# Runtime trap: flipped True when the on-disk creds file is unreadable
# (unsupported schema version, etc) to refuse-to-write rather than
# silently overwrite. Cleared only by process restart.
_vault_disabled = False
# Why the creds file on disk cannot be used right now, or None. Unlike
# _vault_disabled (an unsupported schema: latched until restart) this is
# re-evaluated on every load, so fixing the file needs no restart. While
# it is set every WRITE is refused: rewriting "the store" from an empty
# stand-in would permanently delete every other user's vault.
_creds_unreadable = None

__version__ = "0.2.0"
# Wire-protocol version, shipped in /api/config and /api/ping and
# checked by the bundled client at page load. Bump it on any breaking
# change to an endpoint's request/response shape, semantics or status
# codes (see docs/protocol.md) so a browser that boots with a STALE
# CACHED websh.js after a server upgrade gets a "reload the page"
# prompt instead of failing obscurely. Additive fields do NOT bump it.
PROTO_VERSION = 1

# ─── Configuration ───────────────────────────────────────────────────

def _int_env(name, default):
    try:
        return int(_knob(name, default))
    except (TypeError, ValueError):
        return int(default)

PORT = _int_env("PORT", "8765")
HOST = str(_knob("HOST", "127.0.0.1"))
# Listen on a Unix socket at this path instead of HOST:PORT. The PHP
# proxy always sets it: on shared hosting 127.0.0.1 is common to every
# account, so a TCP port is reachable by any co-tenant. Env-only (read
# directly, not via _knob): a websh.json write must not pick a path the
# server unlinks and binds.
WEBSH_SOCKET = os.environ.get("WEBSH_SOCKET", "").strip()
# Optional header-trust authentication. When set to a header name (e.g.
# "Remote-User" from oauth2-proxy / Authelia / authentik), every request
# except /api/ping requires that header, its value becomes the request's
# identity, sessions are stamped with their creator's identity at
# connect, and every session endpoint enforces ownership (403 across
# users). The header is only read when the TCP peer is in
# TRUSTED_PROXIES — exactly the X-Forwarded-For trust rule — so a
# client talking to the backend directly cannot mint identities; with
# the feature on, an untrusted peer is simply unauthenticated (401).
WEBSH_AUTH_HEADER = str(_knob("WEBSH_AUTH_HEADER", "")).strip()
# Opt-in session recording (asciicast v2, one .cast file per session,
# created 0600). OFF unless WEBSH_RECORD_DIR names a directory the
# server user can write. Recording is OUTPUT-ONLY; keystroke/input
# recording is hard-disabled (see WEBSH_RECORD_INPUT below). Recording is
# best-effort: a write failure disables it for that session, never the PTY.
WEBSH_RECORD_DIR = str(_knob("WEBSH_RECORD_DIR", "")).strip()
# Input recording (keystrokes — which include any password typed at a
# sudo/login prompt INSIDE the session) is HARD-DISABLED. Capturing
# keystrokes to disk on a public-facing deployment is a liability we do
# not accept, so recording is always output-only regardless of the
# environment. The env var is read ONLY to warn an operator who sets it
# (see main()). The browser-form ssh password was never recorded either
# way (it is auto-typed below the input tee).
_WEBSH_RECORD_INPUT_REQUESTED = _bool_knob("WEBSH_RECORD_INPUT")
WEBSH_RECORD_INPUT = False
# Per-file ceiling. A `cat /dev/urandom` session would otherwise write
# unbounded (and invalid UTF-8 inflates ~3-5x through replacement +
# JSON escaping). Hitting the cap stops the recording with one WARN;
# the session itself is never touched. 0 disables the cap.
WEBSH_RECORD_MAX_BYTES = max(0, _int_env("WEBSH_RECORD_MAX_BYTES",
                                         str(64 * 1024 * 1024)))
SESSION_TIMEOUT = _int_env("SESSION_TIMEOUT", "300")
MAX_SESSIONS = _int_env("MAX_SESSIONS", "50")
# Per-source-IP active session cap. 0 disables the check (preserve legacy
# behaviour). Counts foreground and background sessions together, since
# an abuser holding N sessions does not care about the classification.
MAX_SESSIONS_PER_IP = _int_env("MAX_SESSIONS_PER_IP", "0")
MAX_BG_SESSIONS = _int_env("MAX_BG_SESSIONS", "50")
# Bound on concurrent HTTP worker threads. ThreadingMixIn would spawn a
# thread per request without limit — a glitchy client that reconnects
# /api/stream in a tight loop could explode the thread count before any
# session-cap triggers. Default leaves room for every active session's
# SSE worker (and a long-poll fallback worker on each) plus headroom
# for short requests. When the bound is hit the new request gets a
# 503 immediately instead of queuing.
def _clamp_max_threads(value):
    """Clamp WEBSH_MAX_THREADS to >=1 with a startup WARN on out-of-range
    input. Factored out so tests can drive the same clamp logic the
    module uses at import time, instead of re-implementing the
    arithmetic inside the test body.

    BoundedSemaphore(0) raises ValueError at startup, and an operator
    who sets WEBSH_MAX_THREADS=0 thinking "unlimited" (the way some
    other knobs work) would kill the process before serving anything.
    Clamp loudly so the misconfiguration surfaces instead of crashing.
    There is no "unlimited" mode by design — use a large explicit value.
    """
    if value < 1:
        sys.stderr.write(
            "WARN: WEBSH_MAX_THREADS={} is below the minimum of 1; "
            "clamping. There is no 'unlimited' mode — set a large "
            "value if you want effectively no cap.\n".format(value))
        return 1
    return value


MAX_THREADS = _clamp_max_threads(_int_env(
    "WEBSH_MAX_THREADS", str(4 * (MAX_SESSIONS + MAX_BG_SESSIONS) + 64)))
# Hard cap on a single binary upload via /api/upload (bytes).
MAX_UPLOAD_SIZE = _int_env("MAX_UPLOAD_SIZE", str(2 * 1024 * 1024 * 1024))
# Hard cap on a single binary download via /api/download (bytes). The
# browser accumulates the whole stream into a Blob before saving, so a
# multi-GB file would OOM the tab. The old base64 download path had a
# 37 MB cap; 2 GB matches the upload limit and modern browsers' Blob
# ceilings without eating the tab on typical hardware.
MAX_DOWNLOAD_SIZE = _int_env("MAX_DOWNLOAD_SIZE", str(2 * 1024 * 1024 * 1024))
# How long a single upload may take before we kill the side-channel ssh.
UPLOAD_TIMEOUT = _int_env("UPLOAD_TIMEOUT", "1800")
# Idle bound on the side-channel pipe during a transfer: how long we
# wait for the remote to produce the download header / the next chunk,
# or to accept the next upload chunk, before killing the helper ssh.
# The side channel returns a raw Popen, so nothing else bounds these
# reads - a wedged ControlMaster pinned a worker thread (and a
# MAX_THREADS permit) until the master session itself died.
TRANSFER_IDLE_TIMEOUT = _int_env("TRANSFER_IDLE_TIMEOUT", "60")


def _wait_fd(fd, timeout, write=False):
    """Block until `fd` is readable (or writable), at most `timeout`
    seconds. poll handles fd numbers beyond select's FD_SETSIZE and
    uses no extra descriptor. A hangup also wakes us so read can drain
    the remaining bytes before it sees EOF/EIO."""
    poller = select.poll()
    poller.register(fd, select.POLLOUT if write else select.POLLIN)
    return bool(poller.poll(max(0.0, timeout) * 1000))


# Cap on the in-memory request body for control/JSON endpoints (connect,
# input, resize, save, tmux_options, upload_finalize/cancel, ...). Stops a
# bogus/huge Content-Length from making the single-process server buffer
# gigabytes into RAM (OOM DoS). 8 MB covers a large terminal paste on
# /api/input (the client refuses anything bigger and surfaces an error)
# while staying ~1000x a real connect body. The binary upload path streams
# separately and is bounded by MAX_UPLOAD_SIZE instead.
MAX_BODY_SIZE = _int_env("MAX_BODY_SIZE", str(8 * 1024 * 1024))

# Bound the history requested from tmux and the bytes retained while
# reading it. A line limit alone cannot bound the output of capture-pane
# -J, which joins wrapped lines. Both limits must be strictly positive:
# -S -0 / -S --5 are not useful, and data[-0:] keeps the entire input.
MAX_TMUX_CAPTURE_LINES = max(1, _int_env("WEBSH_TMUX_CAPTURE_LINES", "100000"))
MAX_TMUX_CAPTURE_BYTES = max(1, _int_env("WEBSH_TMUX_CAPTURE_BYTES",
                                         str(16 * 1024 * 1024)))

# Trusted proxies (comma-separated IPs) whose X-Forwarded-For header is trusted.
# Only requests from these IPs will have their X-Forwarded-For used for rate limiting.
_TRUSTED_PROXIES = set(
    p.strip() for p in str(_knob("TRUSTED_PROXIES", "127.0.0.1")).split(",")
    if p.strip()
)

# Limits
MAX_PORT = 65535
MIN_PORT = 1
MAX_COLS = 500
MAX_ROWS = 200
MIN_COLS = 10
MIN_ROWS = 2

# Timing
CONNECT_SETTLE_TIME = 0.5     # seconds to wait after spawning SSH
POLL_TIMEOUT = 10             # seconds to long-poll for output
STREAM_TAKEOVER_MIN_GAP = 15  # seconds between takeovers of one session's stream
POLL_INTERVAL = 0.01          # seconds between buffer checks
PTY_DRAIN_ROUNDS = 50         # max iterations to drain PTY on exit
PTY_DRAIN_INTERVAL = 0.01    # seconds per drain round
PTY_READ_SIZE = 65536         # bytes per read
PTY_WRITE_TIMEOUT = 5.0       # less than the browser's 10 s input timeout
OUTPUT_BUF_MAX = 1048576      # 1 MB — truncate if exceeded
OUTPUT_BUF_KEEP = 524288      # keep last 512 KB on truncation
# Replay window for cursor readers (lossless reconnect). Every byte the
# PTY produced gets an absolute offset; the last OUTPUT_REPLAY_BYTES are
# retained, so a client that reconnects with ?since=<its cursor> (or the
# SSE Last-Event-ID) gets exactly what it missed - including bytes the
# server had already "written" into a socket that never delivered them.
OUTPUT_REPLAY_BYTES = max(4096, _int_env("OUTPUT_REPLAY_BYTES", str(512 * 1024)))

# Restore the normal buffer, show the cursor and reset text attributes.
# RIS would erase the final output. Use 1047l here because 1049l can
# restore an old saved cursor even on a normal screen, making the
# disconnect notice overwrite text printed after leaving an application.
TERM_RESET = b"\x1b[?1047l\x1b[?25h\x1b[0m"

# Password prompt patterns (lowercase, checked against lowered PTY output)
PASSWORD_PROMPTS = ("password:", "password for", "passcode:", "passphrase")
# The auto-typer stays armed only while ssh can plausibly still be
# authenticating: this much PTY output or this many seconds without a
# prompt, or ANY real keystroke from the user, disarms it and drops the
# password. Without a bound the password stayed armed for the whole
# session whenever auth completed without prompting (agent/default key
# on the websh host, key + stray passphrase) - and the first later
# "password:" on screen (sudo, `ssh other`, `cat` of a file containing
# the word) got the stored password typed into the shell: echoed, in
# history, in the recording.
PASSWORD_ARM_MAX_BYTES = 16 * 1024
PASSWORD_ARM_MAX_SECONDS = 60.0
# How long after the auto-typed password a "permission denied" or a
# second prompt still means "ssh rejected it". Past this - or as soon as
# the user types anything - output belongs to the logged-in shell, where
# `sudo -i` or `ls /root` saying the same words is ordinary life.
AUTH_FAIL_WINDOW_SECONDS = 10.0
# A real login prompt is the LAST thing on the terminal and then nothing
# comes: ssh is waiting for input. This long a silence after a prompt-
# shaped line is what makes it one (a banner line keeps printing).
PASSWORD_PROMPT_QUIET_SECONDS = 0.15


def _is_login_prompt(text):
    """True when `text` (lowercased recent PTY output) ENDS in a
    password prompt: its last non-blank line contains a prompt word and
    ends with a colon. A match anywhere in the output is not enough - an
    sshd banner saying "Forgot your password: call IT" used to get the
    password typed into it, echoed on screen, before the real prompt."""
    tail = text.rstrip(" \t\r\n")
    if not tail.endswith(":"):
        return False
    last = tail.rsplit("\n", 1)[-1].rsplit("\r", 1)[-1]
    return any(p.rstrip(":") in last for p in PASSWORD_PROMPTS)

# Auth-failure patterns — if we see any of these AFTER we auto-typed the
# password, ssh rejected our attempt and we should not keep the session
# limping in an endless retry loop.
AUTH_FAIL_PATTERNS = ("permission denied", "authentication failed",
                      "access denied", "too many authentication failures")

# Rate limiting for /api/connect
RATE_LIMIT_WINDOW = _int_env("RATE_LIMIT_WINDOW", "60")    # seconds
RATE_LIMIT_MAX = _int_env("RATE_LIMIT_MAX", "50")          # max connect attempts per IP per window

# Rate limiting for the side-channel endpoints (ls / download / upload /
# tmux_capture). Each of these spawns a fresh ssh subprocess and pins a
# worker thread, but unlike /api/connect they were unthrottled — so one
# session could fire them in an unbounded loop as a thread/process
# amplification lever against the hard-capped worker pool. The limit is
# far more generous than the connect limit because interactive file
# browsing legitimately makes many ls calls in quick succession.
SIDE_CHANNEL_RATE_WINDOW = _int_env("SIDE_CHANNEL_RATE_WINDOW", "60")   # seconds
SIDE_CHANNEL_RATE_MAX = _int_env("SIDE_CHANNEL_RATE_MAX", "240")        # max side-channel calls per IP per window

# Scan-pattern detection: an IP that has hit the deny-list on at least
# SCAN_PATTERN_THRESHOLD distinct target hosts inside SCAN_PATTERN_WINDOW
# seconds is plainly probing — log result=scan_pattern so fail2ban can
# ban. Default 0 disables the check (preserve legacy behaviour); operators
# opt in by setting a positive threshold. ANY successful connect from the
# same IP clears the IP's accumulated state — a power user with 50
# legitimate servers never accumulates anything because their connects
# succeed; only a credential-less prober keeps tripping deny_blocked.
SCAN_PATTERN_THRESHOLD = _int_env("SCAN_PATTERN_THRESHOLD", "0")
SCAN_PATTERN_WINDOW = _int_env("SCAN_PATTERN_WINDOW", "300")

# Session ID format
_UUID_PATTERN = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
_UUID_RE = re.compile('^' + _UUID_PATTERN + '$')

# Persistent-session slot id (used as remote tmux session name `websh-<slot>`).
# Restricted to characters that are safe both as tmux session names and as
# shell tokens without quoting.
#
# Why this is not a security boundary: tmux's server socket lives in
# `/tmp/tmux-$UID` on the target, so two different OS users on the same
# host cannot see each other's sessions even if they pick the same
# slot_id. The authentication boundary is ssh (username + key/password);
# slot_id is a *label* attached to already-authenticated sessions, used
# only to let the same browser resume the same target on reload. The
# regex's job is to keep the label safe to interpolate into the remote
# command ("tmux new-session -A -D -s websh-<slot>") — not to stop an
# attacker from guessing it.
_SLOT_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')

# tmux invocation path / command. Covers "tmux", "/usr/local/bin/tmux",
# "~/.local/bin/tmux". Rejects shell metacharacters so it's safe to
# interpolate into the remote-command string without escaping.
_TMUX_CMD_RE = re.compile(r'^[A-Za-z0-9_./~-]{1,128}$')

# Vault and connection IDs are 26-character base32 strings (e.g. ulid-style).
# Named separately so the format can diverge independently in the future.
_VAULT_ID_RE = re.compile(r"^[A-Z2-7]{26}$")
_CONN_ID_RE  = re.compile(r"^[A-Z2-7]{26}$")

# ─── Persistent-session TTL watchdog ─────────────────────────────────
#
# Problem: if a browser closes without clicking [x], the remote tmux
# session survives detach (that's the whole point of persistent mode)
# but nothing ever reaps it. Abandoned sessions accumulate and consume
# RAM on the target host. We don't store SSH credentials on the websh
# server, so we can't reach back to clean up autonomously.
#
# Fix: at session creation, the remote command spawns a detached
# watchdog alongside the tmux session. The watchdog polls tmux and
# calls `kill-session` once the session has been unattached for longer
# than TMUX_IDLE_TTL seconds. The TTL clock is reset in two ways:
#
#   1. On every /api/connect: the orchestration shell stamps a
#      per-slot "seen" file before spawning. So any reconnect — even
#      one that predates the watchdog's next poll — resets the clock.
#   2. On every watchdog poll where a client is currently attached:
#      the watchdog refreshes the same "seen" file. Handles the case
#      where a user stays attached for longer than TTL and then
#      detaches briefly — without this, tmux's session_last_attached
#      would be stale and the session would die seconds after detach.
#
# Idempotency across reconnects is via a pidfile (`kill -0 "$PID"`).
# Stale pidfiles (dead PID) are silently overwritten by the new
# watchdog.

# How often the watchdog polls (seconds). Resolution of the TTL kill
# is therefore TTL + WATCHDOG_POLL_SECONDS in the worst case. Clamped
# to >=5 so a misconfigured 0 can't busy-loop the target.
WATCHDOG_POLL_SECONDS = max(5, _int_env("WEBSH_TMUX_WATCHDOG_POLL", "300"))

# Idle TTL for detached tmux sessions on the target (seconds).
# 0 disables the watchdog — sessions live forever as before.
TMUX_IDLE_TTL = max(0, _int_env("WEBSH_TMUX_IDLE_TTL", "259200"))


def _build_remote_command(slot_id, tmux_cmd, ttl_seconds,
                          tmux_options=None,
                          poll_seconds=WATCHDOG_POLL_SECONDS, tmux_attach=None):
    """Shell command sent via ssh to create-or-attach the websh-<slot>
    tmux session on the target.

    When ttl_seconds > 0 the command also spawns a detached POSIX-sh
    watchdog that kills the session once it has been unattached for
    ttl_seconds. The watchdog is idempotent across reconnects via a
    pidfile in $HOME.

    slot_id and tmux_cmd MUST be pre-validated against _SLOT_ID_RE /
    _TMUX_CMD_RE — they're interpolated directly into the shell
    command without further escaping. The `tmux` format string below
    uses double quotes and references tmux's own `#{...}` syntax, so
    no user-controlled data is ever evaluated as shell.
    """
    tname = "websh-" + slot_id
    # Two baseline tmux options are baked in (no user-facing toggle):
    #   - `set -g mouse on`  — wheel-scroll-history + click-in-vim/htop
    #     work out of the box.
    #   - `set -g status off` — hides tmux's bottom status bar. websh
    #     handles multi-pane on the frontend (split panes are independent
    #     SSH connections, not tmux windows), so the default bar —
    #     slot-id session name + empty window list + clock — is visual
    #     noise that just steals a row of terminal real estate.
    # `\;` chains the options in the same tmux invocation, applying
    # them regardless of whether the session was newly created or
    # re-attached via -A.
    # Per-connect tmux options go BEFORE new-session. Tuples are
    # pre-validated against an allow-list (see _validate_tmux_options) so
    # direct interpolation is shell- and tmux-injection-safe. The order
    # matters for history-limit: tmux reads it only when a pane is
    # CREATED, so `new-session ... \; set -g history-limit N` left the new
    # pane with the old limit and the Scrollback setting did nothing
    # (verified on tmux 3.4). `start-server` first, because `set -g`
    # needs a server and on first use there is none yet.
    #
    # `hyperlinks`: tmux re-draws each pane for the outer terminal and
    # drops OSC 8 hyperlinks (Claude Code, `ls --hyperlink`, gcc) unless
    # that terminal has the feature; xterm.js has it but no terminfo says
    # so. It is a server-wide option, so it goes into one fixed array
    # slot - `set -as` would append another copy on every connect to a
    # long-lived server. Slot 90 is far above tmux's defaults (0-2 in
    # 3.4) and a user's own `set -as` (which appends after the highest
    # index, i.e. 91+). It is set before new-session, because a client
    # takes its features when it attaches; this covers a re-attach and a
    # tmux server started without websh too. `-q` because tmux < 3.2 has
    # no such option: the error would abort the whole `\;` chain,
    # new-session included, and the pane would never come up.
    pre = ' \\; set -sq "terminal-features[90]" "xterm*:hyperlinks"'
    for opt, val in (tmux_options or ()):
        pre += " \\; set -g " + opt + " " + val
    attach = (tmux_cmd + " start-server" + pre + " \\; new-session -A -D -s " + tname
              + ' -- "$SHELL" -l \\; set -g mouse on'
              + ' \\; set -g status off')
    if tmux_attach:
        # Keep only the last two attaches in this exact session. Each
        # records the login process as well as the active pane. An old
        # slot name alone proves nothing after new-session -A creates a
        # replacement, even if a new tmux server reuses $0 and %0.
        # The value comes from uuid4 here on the server, never the wire.
        if not re.fullmatch(r"[0-9a-f]{32}", tmux_attach):
            raise ValueError("invalid tmux attachment marker")
        target = " \\; set -qF -t =" + tname + ": "
        attach += (target + "@websh_previous '#{@websh_current}'"
                   + target + "@websh_current '" + tmux_attach
                   + " #{session_id} #{pane_id} #{pane_pid}'")
    if ttl_seconds <= 0:
        return "exec " + attach

    pidfile = "$HOME/.websh-ttl-" + slot_id + ".pid"
    seenfile = "$HOME/.websh-ttl-" + slot_id + ".seen"

    # Watchdog loop body. Wrapped in `nohup sh -c '...'` below — must
    # therefore contain NO single quotes (we use double quotes for the
    # trap and the tmux format string, both safe inside outer '...').
    body = (
        "echo $$ > " + pidfile + "; "
        'trap "rm -f ' + pidfile + " " + seenfile + '" EXIT; '
        "while sleep " + str(poll_seconds) + "; do "
          + tmux_cmd + " has-session -t " + tname + " 2>/dev/null || exit; "
          "info=$(" + tmux_cmd + " display -p -t " + tname
              + ' "#{session_attached} #{session_last_attached}" '
              "2>/dev/null) || exit; "
          "att=${info%% *}; last=${info##* }; "
          'if [ "$att" != 0 ]; then date +%s > ' + seenfile + "; continue; fi; "
          "seen=$(cat " + seenfile + " 2>/dev/null || echo 0); "
          '[ "$seen" -gt "$last" ] && last=$seen; '
          "now=$(date +%s); "
          "[ $((now - last)) -ge " + str(ttl_seconds) + " ] && { "
            + tmux_cmd + " kill-session -t " + tname + "; exit; "
          "}; "
        "done"
    )

    # Stamp the seen-file on every connect (resets the TTL clock even
    # if a watchdog is already running from an earlier connect), then
    # spawn the watchdog only if one isn't already alive for this slot.
    # Parsing note: `a || b &` is `(a || b) &` in POSIX — the whole
    # subshell is backgrounded, so the exec on the next line runs
    # immediately regardless of which branch fires.
    return (
        "date +%s > " + seenfile + "\n"
        "{ [ -f " + pidfile + " ] && "
          'kill -0 "$(cat ' + pidfile + ' 2>/dev/null)" 2>/dev/null; } || '
        "nohup sh -c '" + body + "' >/dev/null 2>&1 </dev/null &\n"
        "exec " + attach
    )


# tmux options the client may request per session. Strict allow-list:
# any value not listed here is rejected, so the strings end up
# interpolated into the tmux command line without escaping risk.
_TMUX_BOOL_OPTS = ("set-clipboard",)
_TMUX_INT_OPTS = (("history-limit", 100, 10_000_000),)


def _validate_tmux_options(body):
    """Build a list of (opt, val) tuples from a /api/connect body, dropping
    anything that doesn't match the allow-list. Each value comes back as a
    pre-formatted string ready for `tmux set -g <opt> <val>`."""
    out = []
    for opt in _TMUX_BOOL_OPTS:
        key = "tmux_" + opt.replace("-", "_")
        if key not in body:
            continue
        v = body.get(key)
        if v is True or v == "on" or v == 1:
            out.append((opt, "on"))
        elif v is False or v == "off" or v == 0:
            out.append((opt, "off"))
    for opt, lo, hi in _TMUX_INT_OPTS:
        key = "tmux_" + opt.replace("-", "_")
        if key not in body:
            continue
        try:
            iv = int(body.get(key))
        except (TypeError, ValueError, OverflowError):
            continue
        if lo <= iv <= hi:
            out.append((opt, str(iv)))
    return out


# ─── ssh_options allow-list ─────────────────────────────────────────
#
# Default-deny for `ssh -o KEY=VALUE` pairs sourced from websh.json.
# Anything not on this list is dropped at session construction time
# with an operator-visible WARN.
#
# Why this is restrictive: websh.json is a broader trust surface than
# it looks — on shared hosting it lives next to the site files (FTP'able,
# sometimes restored from backups, occasionally edited by CI bots) — and
# a few ssh-config directives turn that surface directly into RCE on the
# websh host:
#
#   ProxyCommand / KnownHostsCommand — exec at connect time
#   LocalCommand + PermitLocalCommand — exec after auth
#   Include / Match exec — pull in / dispatch on arbitrary commands
#   IdentityAgent — point ssh at an attacker-controlled agent socket
#
# The allow-list covers the connection-shape options people actually
# put in websh.json (host-key policy, jump host, timeouts, algorithm
# preferences). Anything more exotic should go in the system ssh_config
# on the websh host, which has tighter access controls than websh.json.
# Matching is case-insensitive to mirror ssh_config(5).
_SSH_OPTIONS_ALLOWED = frozenset({
    # Host-key policy (TOFU / strict / known-hosts paths).
    "stricthostkeychecking",
    "userknownhostsfile",
    "globalknownhostsfile",
    "checkhostip",
    "verifyhostkeydns",
    # Jump host / connection routing.
    "proxyjump",
    # Connection timeouts and keepalive.
    "connecttimeout",
    "connectionattempts",
    "serveraliveinterval",
    "serveralivecountmax",
    "tcpkeepalive",
    "compression",
    # Algorithm preferences — bytes-in / bytes-out only, ssh parses
    # them and rejects unknowns; no command-eval surface.
    "preferredauthentications",
    "pubkeyacceptedalgorithms",
    "pubkeyacceptedkeytypes",
    "hostkeyalgorithms",
    "kexalgorithms",
    "ciphers",
    "macs",
    # Port and bind address (alt-port targets, source-IP pinning).
    "port",
    "bindaddress",
    "addressfamily",
    # Auth-method toggles. Pure booleans / integer caps — operator may
    # want to force key-only auth on prod, password-only on legacy
    # boxes, etc. None of these have an exec surface.
    "batchmode",
    "passwordauthentication",
    "pubkeyauthentication",
    "kbdinteractiveauthentication",
    "numberofpasswordprompts",
    # Identity (private-key path). ssh opens the file and parses it
    # as a key; an attacker-controlled path can at worst point at a
    # non-key file (read fails → auth fails). Not RCE.
    "identitiesonly",
    "identityfile",
    # Misc.
    "exitonforwardfailure",
    "loglevel",
    "requesttty",
})


def _filter_ssh_options(opts):
    """Apply the ssh_options allow-list. Returns (filtered_dict, dropped_keys).

    Keys are matched case-insensitively. Non-string keys are also dropped
    (they would crash the f"{}={}" interpolation anyway and have no
    legitimate source — only a malformed JSON config could produce them).
    """
    if not opts:
        return {}, []
    filtered = {}
    dropped = []
    for k, v in opts.items():
        if not isinstance(k, str) or k.lower() not in _SSH_OPTIONS_ALLOWED:
            dropped.append(k if isinstance(k, str) else repr(k))
            continue
        filtered[k] = v
    return filtered, dropped


# Static file serving (Python-only mode, without PHP proxy)
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/websh.js": ("websh.js", "application/javascript; charset=utf-8"),
    "/assets/websh-logo.svg": ("assets/websh-logo.svg", "image/svg+xml"),
}


# Static bytes, their gzip and a content ETag, recomputed only when the
# file's (mtime, size) changes - so a deploy that replaces websh.js is
# served (and re-tagged) on the next request without a restart.
_static_cache = {}
_static_cache_lock = Lock()


def _static_blob(filepath):
    st = os.stat(filepath)
    key = (st.st_mtime_ns, st.st_size)
    with _static_cache_lock:
        hit = _static_cache.get(filepath)
        if hit and hit[0] == key:
            return hit[1]
    with open(filepath, "rb") as f:
        data = f.read()
    gz = gzip.compress(data, 6) if len(data) > 1024 else None
    etag = '"' + hashlib.sha256(data).hexdigest()[:20] + '"'
    blob = (data, gz, etag)
    with _static_cache_lock:
        _static_cache[filepath] = (key, blob)
    return blob


def _accepts_gzip(header):
    """True when Accept-Encoding lists gzip (or *) without q=0."""
    for part in header.lower().split(","):
        bits = [b.strip() for b in part.split(";")]
        if bits[0] not in ("gzip", "*"):
            continue
        q = [b for b in bits[1:] if b.startswith("q=")]
        try:
            if q and float(q[0][2:]) == 0:
                continue
        except ValueError:
            continue
        return True
    return False


# A session id authorizes API calls. Give logs and recordings a stable
# per-process label that cannot be used as a session id. No registry is
# needed, even for early auth failures or teardown after registry removal.
_AUDIT_KEY = os.urandom(16)
_LOG_UUID_RE = re.compile(_UUID_PATTERN)


def _audit_id(sid):
    return hashlib.blake2s(str(sid).encode(), key=_AUDIT_KEY, digest_size=8).hexdigest()


def _redact_log_ids(text):
    # Also cover a UUID embedded in free text such as an exception or
    # a diagnostic containing a request URL.
    return _LOG_UUID_RE.sub(lambda m: _audit_id(m.group()), text)


def _log(level, msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    sys.stderr.write("{} [{}] {}\n".format(ts, level, _redact_log_ids(msg)))


# ─── Access log ─────────────────────────────────────────────────────
#
# When WEBSH_ACCESS_LOG points at a file, every abuse-relevant connect/
# disconnect event is appended as a single JSON line. The format is
# stable so fail2ban filters and ad-hoc jq pipelines can rely on it.
# When unset (default), the helper is a no-op and the request flow is
# unaffected.
#
# Each record is emitted with a single os.write(2) on an O_APPEND fd
# opened-and-closed per call. logrotate(8) survives without any signal-
# based reopen plumbing — `copytruncate` is fine. On Linux, O_APPEND
# adjusts the file offset and writes the buffer atomically with respect
# to other O_APPEND writers, so concurrent threads cannot interleave
# bytes. To keep that guarantee real (rather than depending on PIPE_BUF
# or per-syscall partial-write quirks), every attacker-controlled string
# field is hard-capped before serialisation, which keeps the final JSON
# line safely under any reasonable single-write limit.

def _resolve_log_path(raw):
    """Normalise the WEBSH_ACCESS_LOG value at module load.

    Empty/whitespace → "" (logging disabled). Otherwise expand ~ and
    resolve to an absolute path. Relative paths therefore land under
    the server's cwd at startup time, not against whatever cwd a
    request handler may briefly inherit.
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    return os.path.abspath(os.path.expanduser(raw))


_v = _knob("WEBSH_ACCESS_LOG", None)
ACCESS_LOG_PATH = _resolve_log_path(None if _v is None else str(_v))
del _v

# Per-field caps (in Unicode codepoints) for known fields. Anything not
# listed here gets _DEFAULT_FIELD_CAP. Values are server- or attacker-
# controlled strings; we cap aggressively so that ① a single record
# always fits in one os.write(2), and ② operators who `cat` the log
# don't get hosed by a megabyte of attacker payload.
_LOG_FIELD_CAPS = {
    "target_host": 253,    # DNS hostname max
    "target_user": 64,     # POSIX login name typical
    "sid": 16,             # audit label
    "error": 200,
    "result": 32,
    "event": 32,
    "classification": 32,
    "auth_user": 64,       # header-trust identity (matches target_user)
}
_DEFAULT_FIELD_CAP = 256

# Codepoints we replace with "?" before serialisation. ASCII C0 control,
# DEL + C1 control (0x7F–0x9F), and Unicode bidi/format mischief
# (LRE/RLE/PDF/LRO/RLO + LRI/RLI/FSI/PDI). JSON's ensure_ascii=False
# does not escape any of these, so without this filter a hostile host=
# value could land raw escape sequences into a log an operator may
# later view in a terminal.
_LOG_BAD_CODEPOINTS = (
    set(range(0x00, 0x20)) |
    set(range(0x7F, 0xA0)) |
    {0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
     0x2066, 0x2067, 0x2068, 0x2069}
)


def _sanitize_for_log(value, max_len):
    """Coerce to str, truncate to max_len codepoints, scrub control chars.

    Used for any string field that may carry attacker-supplied bytes
    (target_host, target_user, error, …). The output is safe to emit
    inside a JSON line and to view in a terminal.
    """
    if not isinstance(value, str):
        value = str(value)
    if len(value) > max_len:
        value = value[:max_len]
    value = _redact_log_ids(value)
    if not any(ord(ch) in _LOG_BAD_CODEPOINTS for ch in value):
        return value
    return "".join("?" if ord(ch) in _LOG_BAD_CODEPOINTS else ch
                   for ch in value)


def _access_log_emit(event, ip, **fields):
    """Append one JSON record to the access log if WEBSH_ACCESS_LOG is set.

    Failures are reported via _log and swallowed — access logging must
    never break a live request.
    """
    if not ACCESS_LOG_PATH:
        return
    record = {
        "ts": datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"),
        "event": _sanitize_for_log(event, _LOG_FIELD_CAPS["event"]),
        "ip": _sanitize_for_log(ip or "", _DEFAULT_FIELD_CAP),
    }
    for k, v in fields.items():
        if k == "sid":
            v = _audit_id(v)
        if isinstance(v, str):
            cap = _LOG_FIELD_CAPS.get(k, _DEFAULT_FIELD_CAP)
            record[k] = _sanitize_for_log(v, cap)
        else:
            record[k] = v
    try:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        # Single os.write on an O_APPEND fd: the kernel adjusts the
        # offset and commits the buffer atomically against other
        # O_APPEND writers on Linux, so concurrent emits cannot
        # interleave bytes within one record.
        fd = os.open(ACCESS_LOG_PATH,
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except OSError as e:
        _log("WARN", "access log write failed: {}".format(e))


# ─── Client diagnostics (/api/client_diag) ───────────────────────────
# A page that goes away with a pane that looked stuck sends one beacon;
# it becomes one log line. Small, rate-limited per IP, numbers and short
# words only (see Handler._client_diag).
CLIENT_DIAG_MAX_BODY = 16384
CLIENT_DIAG_MAX = 10              # beacons per IP per window
CLIENT_DIAG_WINDOW = 600
CLIENT_DIAG_MAX_PANES = 16
_client_diag_limits = {}
_client_diag_lock = Lock()
_DIAG_WORD_RE = re.compile(r"[A-Za-z0-9_.-]{0,16}")


def _diag_int(v):
    """An integer field of a diagnostics beacon, clamped; -1 if absent."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)) and v == v:
        return int(max(-1, min(v, 10 ** 15)))
    return -1


def _diag_word(v):
    """A short word field of a diagnostics beacon; '?' if it is not one."""
    if isinstance(v, str) and _DIAG_WORD_RE.fullmatch(v):
        return v or "-"
    return "?"


def _diag_text(v):
    """A free-text field of a diagnostics beacon (an error message): at
    most 80 characters, anything outside a plain set replaced by '_'."""
    if not isinstance(v, str):
        return "-"
    v = re.sub(r"[^A-Za-z0-9 _.,:;'()\[\]/-]", "_", v[:80]).strip()
    return v or "-"


def format_client_diag(body):
    """(level, text) for a diagnostics beacon body (a dict). WARN when a
    pane had output written but not rendered, xterm's parse queue was
    stuck, or it was behind the server's output offset; INFO otherwise."""
    panes = body.get("panes")
    if not isinstance(panes, list):
        panes = []
    parts = []
    warn = False
    for d in panes[:CLIENT_DIAG_MAX_PANES]:
        if not isinstance(d, dict):
            continue
        flags = [k for k in ("unpainted", "wedged", "behind", "tab_hidden")
                 if d.get(k) is True]
        warn = warn or any(k in flags for k in ("unpainted", "wedged", "behind"))
        parts.append(
            "[sid={} got={} srv={} write_ago={}ms parse_ago={}ms "
            "render_ago={}ms unrendered={}ms pend={} pend_ms={} paused={} "
            "frame={} term={}x{} box={}x{} mode={} recoveries={} resumes={} "
            "hidden_skips={}{}]".format(
                _diag_word(d.get("sid")), _diag_int(d.get("got")),
                _diag_int(d.get("srv")), _diag_int(d.get("write_ago")),
                _diag_int(d.get("parse_ago")), _diag_int(d.get("render_ago")),
                _diag_int(d.get("unrendered")), _diag_int(d.get("pend")),
                _diag_int(d.get("pend_ms")), _diag_int(d.get("paused")),
                _diag_int(d.get("frame")), _diag_int(d.get("cols")),
                _diag_int(d.get("rows")), _diag_int(d.get("w")),
                _diag_int(d.get("h")), _diag_word(d.get("mode")),
                _diag_int(d.get("recoveries")), _diag_int(d.get("resumes")),
                _diag_int(d.get("hidden_skips")),
                (" " + ",".join(flags)) if flags else ""))
    text = ("vis={} focus={} vis_ago={}ms paint_recoveries={} err_ago={}ms "
            "err={!r} panes={} {}").format(
        _diag_word(body.get("vis")), _diag_int(body.get("focus")),
        _diag_int(body.get("vis_ago")), _diag_int(body.get("recoveries")),
        _diag_int(body.get("err_ago")), _diag_text(body.get("err")),
        len(parts), " ".join(parts)).rstrip()
    return ("WARN" if warn else "INFO"), text


# ─── Input latency (/api/client_lat, input_lat) ──────────────────────
# "What I type shows up late" needs numbers from real use, split by
# stage. The page measures queue / rtt / echo / paint / total per input
# batch and reports a summary every 5 minutes (websh.js "Input latency");
# Handler._client_lat turns it into ONE log line. The server measures its
# own part per session - handler → PTY write (`srv`) and PTY write → the
# next PTY output (`pty`: target + ssh + tmux + the application, no
# browser, no network) - and logs an `input_lat` line per session that
# had input in the window. All of it is timestamps and a few bounded
# sample lists: nothing on the input path allocates per keystroke beyond
# one float in a list, and nothing here can delay or reorder a write.
CLIENT_LAT_MAX = 30               # reports per IP per window
CLIENT_LAT_WINDOW = 600
CLIENT_LAT_KEYS = ("queue", "rtt", "echo", "paint", "total")
LAT_ECHO_WINDOW = 2.0             # output later than this is not an echo
LAT_SAMPLES_MAX = 2000            # samples kept per stage per window
_client_lat_limits = {}
_client_lat_lock = Lock()


def _lat_interval():
    """Seconds between input_lat summaries (WEBSH_INPUT_LAT_INTERVAL;
    tests set it short). Default 300."""
    try:
        v = float(_knob("WEBSH_INPUT_LAT_INTERVAL", 300))
    except (TypeError, ValueError):
        v = 300.0
    return v if v > 0 else 300.0


INPUT_LAT_WINDOW = _lat_interval()
_input_lat_last = time.monotonic()     # when the current window began
_lat_create_lock = Lock()


def _lat_word(v):
    """A word field of a latency report: -1 when absent, else as
    _diag_word."""
    return "-1" if v is None else _diag_word(v)


def _lat_triplet(d):
    """'p50/p90/max' from a report's stage dict; -1 for what is missing."""
    if not isinstance(d, dict):
        d = {}
    return "{}/{}/{}".format(_diag_int(d.get("p50")), _diag_int(d.get("p90")),
                             _diag_int(d.get("max")))


def format_client_lat(body):
    """(level, text) for a client_lat report body (a dict). WARN when a
    pane's total p90 is over 300 ms or its slowest batch over 1 s."""
    panes = body.get("panes")
    if not isinstance(panes, list):
        panes = []
    parts = []
    warn = False
    for d in panes[:CLIENT_DIAG_MAX_PANES]:
        if not isinstance(d, dict):
            continue
        worst = d.get("worst")
        if not isinstance(worst, dict):
            worst = {}
        total = d.get("total")
        if not isinstance(total, dict):
            total = {}
        if (_diag_int(total.get("p90")) > 300
                or _diag_int(worst.get("total")) > 1000):
            warn = True
        sealed = d.get("sealed")
        parts.append(
            "[sid={} mode={} sealed={} n={} n_echo={} slow={} {} "
            "worst queue/rtt/echo/paint/total={} inflight_max={}]".format(
                _lat_word(d.get("sid")), _lat_word(d.get("mode")),
                _diag_int(sealed) if isinstance(sealed, bool) else -1,
                _diag_int(d.get("n")), _diag_int(d.get("n_echo")),
                _diag_int(d.get("slow")),
                " ".join("{} p50/p90/max={}".format(k, _lat_triplet(d.get(k)))
                         for k in CLIENT_LAT_KEYS),
                "/".join(str(_diag_int(worst.get(k))) for k in CLIENT_LAT_KEYS),
                _diag_int(d.get("inflight_max"))))
    text = "window_ms={} vis={} panes={} {}".format(
        _diag_int(body.get("window_ms")), _lat_word(body.get("vis")),
        len(parts), " ".join(parts)).rstrip()
    return ("WARN" if warn else "INFO"), text


def _lat_add(samples, seen, v):
    """Keep at most LAT_SAMPLES_MAX of `seen` values: a reservoir, so a
    long burst of typing still gives a fair p50/p90 (max is kept apart)."""
    if len(samples) < LAT_SAMPLES_MAX:
        samples.append(v)
    else:
        j = int.from_bytes(os.urandom(4), "little") % seen
        if j < LAT_SAMPLES_MAX:
            samples[j] = v


def _lat_pcts(samples, mx):
    """'p50/p90/max' in integer ms; -1/-1/-1 for no samples."""
    if not samples:
        return "-1/-1/-1"
    s = sorted(samples)
    n = len(s)
    pick = lambda q: int(round(s[min(n - 1, max(0, -(-n * q // 100) - 1))]))
    return "{}/{}/{}".format(pick(50), pick(90), int(round(mx)))


class _LatWindow(object):
    """One session's input-latency samples since the last summary."""
    __slots__ = ("lock", "n", "srv", "srv_max", "pty", "pty_n", "pty_max")

    def __init__(self):
        self.lock = Lock()
        self.reset()

    def reset(self):
        self.n = 0
        self.srv = []
        self.srv_max = 0.0
        self.pty = []
        self.pty_n = 0
        self.pty_max = 0.0


def input_lat_flush():
    """Log one input_lat line per session that had input since the last
    flush, and start a new window. cleanup() calls it once
    INPUT_LAT_WINDOW seconds have passed (so a line comes at most one
    cleanup tick, 30 s, after the window ends)."""
    global _input_lat_last
    _input_lat_last = time.monotonic()
    with sessions_lock:
        current = list(sessions.values())
    for s in current:
        w = getattr(s, "_lat", None)
        if w is None:
            continue
        with w.lock:
            if not w.n:
                continue
            n, srv, srv_max = w.n, w.srv, w.srv_max
            pty, pty_n, pty_max = w.pty, w.pty_n, w.pty_max
            w.reset()
        _log("INFO", "input_lat sid={} n={} srv p50/p90/max={} "
             "pty p50/p90/max={} pty_n={}".format(
                 str(getattr(s, "id", ""))[:8], n, _lat_pcts(srv, srv_max),
                 _lat_pcts(pty, pty_max), pty_n))


# ─── Rate limiting ──────────────────────────────────────────────────

_rate_limits = {}  # IP -> list of timestamps
_rate_lock = Lock()

_side_channel_rate_limits = {}  # IP or (IP, reserve name) -> timestamps
_side_channel_rate_lock = Lock()


def _rate_limit_take(store, lock, ip, max_n, window):
    """Sliding-window token check. Returns True if the request is allowed
    (and records it), False if the IP has hit max_n within the window."""
    now = time.time()
    cutoff = now - window
    with lock:
        times = [t for t in store.get(ip, []) if t > cutoff]
        if len(times) >= max_n:
            store[ip] = times
            return False
        times.append(now)
        store[ip] = times
        return True


def _check_rate_limit(ip):
    """Return True if a /api/connect request is allowed, False if rate-limited."""
    return _rate_limit_take(_rate_limits, _rate_lock, ip,
                            RATE_LIMIT_MAX, RATE_LIMIT_WINDOW)


def _check_side_channel_rate_limit(ip):
    """Return True if a side-channel (ls/download/upload/tmux_capture)
    request is allowed, False if the IP has exceeded the higher
    side-channel limit."""
    return _rate_limit_take(_side_channel_rate_limits, _side_channel_rate_lock,
                            ip, SIDE_CHANNEL_RATE_MAX, SIDE_CHANNEL_RATE_WINDOW)


def _prune_stale(store, lock, cutoff, ts_of=lambda e: e):
    """Drop every IP from a per-IP event store whose newest event is older
    than `cutoff`. `ts_of` extracts the timestamp from one stored entry
    (the scan-pattern store keeps (ts, host) tuples). Shared by cleanup()
    for the two rate-limit stores and the scan-pattern store."""
    with lock:
        stale = [ip for ip, entries in store.items()
                 if not any(ts_of(e) > cutoff for e in entries)]
        for ip in stale:
            del store[ip]


# ─── Scan-pattern detection ─────────────────────────────────────────
#
# Per-IP record of recent connects so we can spot one IP probing many
# distinct deny-listed target hosts. Two design choices keep this from
# burning a legitimate user:
#
#   1. The signal is *deny-list hits*, not all failed connects. A
#      legitimate user typing the wrong password just has auth fail
#      against ONE target — no scan pattern. A power user pinging 50
#      real servers gets through the deny-list (those hosts are
#      public) so nothing accumulates. Only an attacker probing
#      RFC1918 / loopback / our own infra keeps tripping deny_blocked.
#   2. *Any* successful connect from the same IP clears the IP's
#      accumulated state. So even if a power user's session crashes
#      and they retry against a typoed-into-RFC1918 hostname once or
#      twice, their next successful login forgives them. A scanner
#      never has any successful connects to forgive itself with.

_scan_pattern = {}  # ip -> list of (ts, target_host)
_scan_pattern_lock = Lock()


def _record_deny_for_scan(ip, target_host):
    """Record a deny_blocked event for scan-pattern detection.

    Returns True iff this attempt brings the IP to at least
    SCAN_PATTERN_THRESHOLD distinct target hosts inside
    SCAN_PATTERN_WINDOW seconds. The caller emits an extra
    `result=scan_pattern` access-log record so fail2ban can pick the
    pattern up; the original deny_blocked record is still emitted.

    Convention matches `_check_rate_limit`: `>=` means
    `SCAN_PATTERN_THRESHOLD=10` fires on the 10th distinct host (not
    the 11th) — the operator-set value IS the ban threshold, not one
    below it.
    """
    if SCAN_PATTERN_THRESHOLD <= 0 or not ip:
        return False
    # Normalise the host so the same target written different ways
    # (case differences, trailing dot from a FQDN) collapses to one
    # bucket — otherwise an attacker could probe one host with 10
    # case variants and stay under the distinct-host threshold.
    # Cap the stored string before it lands in the per-IP buffer so a
    # 100KB payload from the request body cannot inflate memory: the
    # access-log layer already caps target_host to _DEFAULT_FIELD_CAP
    # (256) on emit, mirror that bound here on the in-memory state.
    normalised = (target_host or "").strip().rstrip(".").lower()
    if len(normalised) > _DEFAULT_FIELD_CAP:
        normalised = normalised[:_DEFAULT_FIELD_CAP]
    now = time.time()
    cutoff = now - SCAN_PATTERN_WINDOW
    with _scan_pattern_lock:
        events = _scan_pattern.get(ip, [])
        events = [(t, h) for t, h in events if t > cutoff]
        events.append((now, normalised))
        _scan_pattern[ip] = events
        unique_hosts = set(h for _, h in events)
        return len(unique_hosts) >= SCAN_PATTERN_THRESHOLD


def _forgive_scan_for_ip(ip):
    """A session from `ip` that is being USED clears its scan-pattern
    state. Called from /api/input on the first keystroke into a session
    whose auth did not fail. The asymmetry — only deny_blocked
    accumulates, only real use forgives — is what makes the heuristic
    safe: real users always type; pure scanners never get a shell.
    (It used to fire on spawn, before auth even ran.)
    """
    if not ip:
        return
    with _scan_pattern_lock:
        _scan_pattern.pop(ip, None)


def _trim_finished_sessions():
    """Keep at most one full set of completed sessions for replay.
    Called under sessions_lock, only after the reader released its
    resources. Requests already reading a tail keep their reference."""
    limit = max(1, MAX_SESSIONS + MAX_BG_SESSIONS)
    if len(sessions) <= limit:
        return
    finished = sorted((s._finished_at, sid) for sid, s in sessions.items()
                      if getattr(s, "_finished_at", None) is not None)
    for _, sid in finished[:-limit]:
        sessions.pop(sid)


def _occupies_session_slot(session):
    # A placeholder counts too. A write error can clear alive before
    # the PTY reader has drained and reaped the child.
    return getattr(session, "_finished_at", None) is None


def _per_ip_session_count(ip):
    """Count active sessions opened from `ip`. Caller MUST hold sessions_lock.

    Counts both foreground and background sessions together — for the
    purposes of the MAX_SESSIONS_PER_IP gate, an abuser holding N total
    sessions is the threat we're guarding against, regardless of how
    they're tagged internally. Placeholders (slots reserved for an
    in-flight `_connect` whose ssh has not yet been spawned) are counted
    too — the whole point of the placeholder is to make the gate
    race-free against concurrent connects from the same IP.
    """
    if not ip:
        return 0
    return sum(1 for s in sessions.values()
               if getattr(s, "client_ip", None) == ip and _occupies_session_slot(s))


class _SessionPlaceholder(object):
    """Reserved slot in the `sessions` registry while `_connect` spawns ssh.

    `_connect` runs the per-IP / global session-count gates inside
    sessions_lock, then releases the lock to spawn ssh (pty.fork is
    wall-clock-slow), then re-acquires the lock to insert the real
    Session. Without a placeholder, N concurrent connects from the same
    IP all see `count == cap-1`, all pass the gate, and all spawn ssh —
    blowing past the cap by N-1. Inserting a placeholder under the gate
    lock gives later connects a count that includes the in-flight ones.

    Stubs `is_expired()` / `close()` so the cleanup loop and shutdown
    handler can iterate `sessions.values()` without special-casing
    placeholders. They live for at most a connect's worth of time —
    longer-lived consumers will only ever see real Sessions.
    """

    __slots__ = ("client_ip", "is_background", "persistent")

    def __init__(self, client_ip, is_background):
        self.client_ip = client_ip
        self.is_background = is_background
        # cleanup() and other paths may inspect `.persistent`; placeholders
        # are never persistent regardless of the caller's intent — the
        # real Session takes over before the user sees the slot_id.
        self.persistent = False

    def is_expired(self):
        # A placeholder never expires on its own — _connect's swap-or-pop
        # is what removes it. SESSION_TIMEOUT is in the minute range
        # while a connect lasts at most a few seconds, so this is moot in
        # practice but lets cleanup() iterate without an isinstance check.
        return False

    def close(self):
        # Shutdown handler iterates and calls close() on every session.
        # A placeholder owns no fds or subprocesses — nothing to release.
        pass


# ─── Config file ────────────────────────────────────────────────────

_config_lock = Lock()
_config_cache = None
_config_mtime = None
# Set by load_config() when WEBSH_REQUIRE_VAULT rejects a websh.json that
# still carries plaintext credentials. main() turns it into a refusal to
# start; a rejection that happens LATER (the file was edited while the
# server runs) leaves the last good policy in force.
_config_rejected = None


class _PlaintextCredsRejected(Exception):
    pass


_proxy_host_warned = False


def _warn_proxy_host_once(host_hdr, origin_host):
    """The one misconfiguration that looks exactly like CSRF: a reverse
    proxy that does not forward Host, so every browser request arrives as
    "Host: 127.0.0.1:8765" with the public Origin. Say so once, with the
    fix, instead of leaving the operator with a wall of 403s."""
    global _proxy_host_warned
    h = host_hdr.strip().lower().split(":")[0].strip("[]")
    if _proxy_host_warned or h not in ("127.0.0.1", "localhost", "::1"):
        return
    _proxy_host_warned = True
    _log("WARN", "browser requests from {} arrive with Host: {} - the "
         "reverse proxy is not forwarding the Host header, so they are "
         "refused as cross-site. nginx: add `proxy_set_header Host $host;` "
         "(see docs/deployment.md).".format(origin_host, host_hdr))


_CONFIG_EMPTY = {"connections": [], "restrict_hosts": False,
                 "isolate_storage": False,
                 "denied_host_set": frozenset(),
                 "denied_net_list": ()}
# What an unusable websh.json means when there is no earlier good version
# to keep: nothing may be reached. restrict_hosts with no connections
# refuses every connect. The file the operator named carries their
# policy (restrict_hosts, denied_hosts); losing it must not quietly mean
# "anyone may go anywhere".
_CONFIG_LOCKED = dict(_CONFIG_EMPTY, restrict_hosts=True)
# Why the named websh.json can't be used right now, or None.
_config_unusable = None


def _policy_list(value, field):
    """Reject the entire policy on a malformed list, including one bad
    member. Log only the field name, never the supplied value."""
    if not isinstance(value, list) or any(
            not isinstance(v, str) or not v.strip() for v in value):
        raise ValueError("{} must be an array of nonempty strings".format(field))
    return [v.strip() for v in value]


def _normalize_user_list(value, field):
    clean = _policy_list(value, field)
    if not all(_valid_username(u) for u in clean):
        raise ValueError("invalid login in {}".format(field))
    return clean or None


def _parse_denied_hosts(entries):
    """Parse denied_hosts list into (hostname set, ip_network list).

    Each entry is treated as IP/CIDR when it parses cleanly via
    ipaddress.ip_network (so "127.0.0.1" becomes /32, "10.0.0.0/8"
    stays /8); otherwise it is stored as a lowercase hostname for
    exact-match comparison. Reject malformed networks instead of treating
    them as hostnames that will never match.
    """
    host_set = set()
    net_list = []
    for s in _policy_list(entries, "denied_hosts"):
        s = _normalize_host(s)
        try:
            net_list.append(ipaddress.ip_network(s, strict=False))
        except ValueError:
            if (not _valid_host(s) or not _host_key(s)
                    or re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", s)):
                raise ValueError("invalid address in denied_hosts") from None
            host_set.add(_host_key(s))
    return frozenset(host_set), tuple(net_list)


def _host_key(host):
    """The form a hostname is compared in: lowercase, without the
    trailing root dot. "bastion.corp." is the same host as "bastion.corp"
    to ssh and to DNS; compared raw, it walked past a deny-list entry."""
    return host.strip().lower().rstrip(".")


# What a client may name as an ssh destination / login. The deny-list
# resolves the host with getaddrinfo() and FALLS OPEN when resolution
# fails, so any syntax getaddrinfo rejects but ssh accepts - `user@host`,
# `ssh://user@host:port` - used to slip straight past `denied_hosts`.
# Hostnames: letters, digits, dot, dash, underscore (ssh_config aliases
# included); IP literals (bare or [bracketed]) via the ipaddress module,
# which also covers the IPv6 forms with a %scope. No `@ : / \` or
# whitespace anywhere - those are exactly the characters that turn a
# hostname into something ssh parses differently than we validated.
_HOSTNAME_RE = re.compile(r'^[A-Za-z0-9._-]{1,253}$')
_SCOPE_ID_RE = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')
_USERNAME_RE = re.compile(r'^[A-Za-z0-9._@-]{1,64}$')


def _valid_host(host):
    """True when `host` is a plain hostname/alias or an IP literal."""
    if not isinstance(host, str) or not host or host.startswith("-"):
        return False
    h = host[1:-1] if (host.startswith("[") and host.endswith("]")
                       and len(host) > 2) else host
    try:
        ipaddress.ip_address(h)
    except ValueError:
        return bool(_HOSTNAME_RE.match(host))
    # Python accepts nearly anything as an IPv6 %scope-id - "@", spaces,
    # newlines. "::%@10.1.2.3" parsed as an address, failed resolution
    # (so the deny-list fell open), and ssh read it as user "::%" at
    # host 10.1.2.3. A scope id is an interface name or index; allow
    # exactly that.
    if "%" in h:
        return bool(_SCOPE_ID_RE.match(h.split("%", 1)[1]))
    return True


def _valid_username(username):
    """True when `username` is a plain login name (no whitespace, no
    shell/ssh-significant punctuation). `-l` takes it verbatim."""
    return (isinstance(username, str) and not username.startswith("-")
            and bool(_USERNAME_RE.match(username)))


def _normalize_host(host):
    """Return host without RFC 3986 [...] wrapping.

    The bracket-strip must happen on every path that compares a target
    host against the deny-list, not just the IP-resolution one —
    otherwise a deny-list that lists hostnames only (no CIDR) can be
    bypassed with `[name]` (the hostname-exact-match step misses,
    `net_list` is empty, and the function falls open without ever
    resolving).

    Predicate is `len(h) > 2`, not `>= 2`, so the literal input `"[]"`
    is left unmodified. Otherwise it would strip to the empty string
    and `getaddrinfo("")` (gaierror) makes the deny-list fall open.
    """
    h = host
    if h.startswith("[") and h.endswith("]") and len(h) > 2:
        h = h[1:-1]
    return h


def _resolve_host_ips(host):
    """Resolve hostname to a list of ipaddress.ip_address objects.

    Returns [] when resolution fails — caller treats that as "no IPs to
    check" and falls open. ssh will then run its own resolution and fail
    naturally if the host doesn't exist.

    Strips the RFC 3986 IPv6 `[address]` wrapping before resolution
    because `getaddrinfo("[::1]")` raises gaierror on glibc — without
    the strip, an attacker could write `[::1]` and slip past the
    deny-list (resolution fails → no IPs to check → fall-open).

    For each IPv6 address that is an IPv4-mapped form (`::ffff:a.b.c.d`),
    also returns the equivalent IPv4 address. RFC 4291 section 2.5.5.2
    says the lower 32 bits of these addresses ARE the corresponding
    IPv4 address — without this, an operator's `denied_hosts: ["10.0.0.0/8"]`
    would not block `::ffff:10.5.6.7`.
    """
    h = _normalize_host(host)
    try:
        infos = socket.getaddrinfo(h, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, socket.herror, UnicodeError):
        return []
    ips = []
    seen = set()
    for info in infos:
        addr = info[4][0]
        if "%" in addr:           # strip scope id from link-local IPv6
            addr = addr.split("%", 1)[0]
        if addr in seen:
            continue
        seen.add(addr)
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        ips.append(ip)
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None and str(mapped) not in seen:
            seen.add(str(mapped))
            ips.append(mapped)
    return ips


def _is_denied_host(host, cfg=None):
    """Check `host` against the deny-list. Returns (denied, reason).

    `host` may be a hostname or an IP literal. We do an exact hostname
    match first, then resolve to IPs and test each against configured
    CIDR ranges (covers both "1.2.3.4" /32 entries and "10.0.0.0/8"
    block ranges). Defends against attempts to reach RFC1918 / our own
    infra by passing a hostname whose A record resolves into a denied
    range.
    """
    if cfg is None:
        cfg = load_config()
    host_set = cfg.get("denied_host_set") or frozenset()
    net_list = cfg.get("denied_net_list") or ()
    if not host_set and not net_list:
        return False, None
    h = _normalize_host(host)
    if _host_key(h) in host_set:
        return True, "hostname on deny-list"
    if not net_list:
        return False, None
    # h already stripped of [...]; _resolve_host_ips re-normalises but is
    # idempotent so this is fine.
    for ip in _resolve_host_ips(h):
        for probe in _deny_probes(ip):
            for net in net_list:
                if probe in net:
                    return True, "{} resolves to {} which is in denied range {}".format(
                        host, ip, net)
    return False, None


_LOOPBACKS = (ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1"))


def _deny_probes(ip):
    """The addresses to test `ip` as. A connect to 0.0.0.0 / :: lands
    on the local host, as does ::1 - but a deny-list that names only
    127.0.0.0/8 (as the documented example does) matched none of them,
    so "0", "0.0.0.0" or "::" reached loopback-only services on the
    websh host. Unspecified and loopback addresses are therefore also
    tested as the loopback of either family."""
    if ip.is_unspecified or ip.is_loopback:
        return (ip,) + _LOOPBACKS
    return (ip,)


def load_config():
    """Serialize reloads so an earlier reader cannot publish an older
    snapshot after a newer policy has already gone into effect."""
    with _config_lock:
        return _load_config_locked()


def _load_config_locked():
    """Load websh.json config with mtime-based caching.

    Each connection entry is classified into one of two kinds:

      - "ready":  password or key is stored server-side. Clicking the card
                  connects immediately — no user input required.
      - "prompt": no password and no key are stored. The user must supply
                  credentials at connect time. Optional allowed_users /
                  denied_users lists constrain which usernames may connect,
                  but only when no fixed username is set on the entry.
    """
    global _config_cache, _config_mtime, _config_rejected, _config_unusable
    path = os.environ.get("WEBSH_CONFIG", "")
    if not path:
        if WEBSH_CONFIG_REQUIRED:
            return _config_fallback("(unset)", "WEBSH_CONFIG_REQUIRED needs WEBSH_CONFIG")
        return _CONFIG_EMPTY
    try:
        # isfile() also returns False for permission errors. Only a
        # genuinely missing optional file permits an unconfigured start.
        try:
            st = os.stat(path)
        except FileNotFoundError:
            if os.path.islink(path):
                return _config_fallback(path, "dangling symlink")
            return _config_fallback(path, "file not found")
        if not stat.S_ISREG(st.st_mode):
            return _config_fallback(path, "not a regular file")
        # An atomic replacement can have the same size and timestamp.
        mtime = (path, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        if (_config_cache is not None and _config_unusable is None
                and mtime == _config_mtime):
            return _config_cache
        with open(path, "r") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("config must be an object")
        for field in ("restrict_hosts", "isolate_storage"):
            if field in cfg and not isinstance(cfg[field], bool):
                raise ValueError("{} must be a boolean".format(field))
        denied_host_set, denied_net_list = _parse_denied_hosts(
            cfg.get("denied_hosts", []))
        conns = cfg.get("connections", [])
        if not isinstance(conns, list):
            raise ValueError("connections must be an array")
        for i, c in enumerate(conns):
            if not isinstance(c, dict):
                raise ValueError("connections[{}] must be an object".format(i))
            c.setdefault("name", "")
            c.setdefault("host", "")
            c.setdefault("port", 22)
            c.setdefault("username", "")
            if not isinstance(c["name"], str):
                raise ValueError("invalid name in connections[{}]".format(i))
            if not _valid_host(c["host"]) or not _host_key(c["host"]):
                raise ValueError("invalid host in connections[{}]".format(i))
            if type(c["port"]) is not int or not MIN_PORT <= c["port"] <= MAX_PORT:
                raise ValueError("invalid port in connections[{}]".format(i))
            if c["username"] != "" and not _valid_username(c["username"]):
                raise ValueError("invalid username in connections[{}]".format(i))
            if not isinstance(c.get("ssh_options", {}), dict):
                raise ValueError("invalid ssh_options in connections[{}]".format(i))
            has_creds = bool(c.get("password")) or bool(c.get("key"))
            c["kind"] = "ready" if has_creds else "prompt"
            for field in ("allowed_users", "denied_users"):
                c[field] = _normalize_user_list(
                    c.get(field, []), "connections[{}].{}".format(i, field))

        flagged = []
        for c in conns:
            if c.get("password") or c.get("key") or c.get("key_pass"):
                flagged.append(c.get("name") or c.get("host") or "?")
        if flagged:
            msg = ("websh.json contains plaintext credentials on "
                   "{} entr{}: {} — see docs/encryption.md to "
                   "migrate").format(
                       len(flagged),
                       "ies" if len(flagged) > 1 else "y",
                       ", ".join(flagged))
            if WEBSH_REQUIRE_VAULT:
                raise _PlaintextCredsRejected(msg)
            _log("WARN", msg)

        result = {
            "connections": conns,
            "restrict_hosts": cfg.get("restrict_hosts", False),
            "isolate_storage": cfg.get("isolate_storage", False),
            "denied_host_set": denied_host_set,
            "denied_net_list": denied_net_list,
            # Raw passthrough; validated field-by-field in config_public.
            "form_defaults": cfg.get("form_defaults"),
        }
        if _config_unusable is not None:
            _log("INFO", "websh.json at {} loaded again".format(path))
        _config_unusable = None
        _config_cache = result
        _config_mtime = mtime
        _config_rejected = None
        return result
    except _PlaintextCredsRejected as e:
        # Logged once per edit, not once per request (the fallback only
        # logs when the reason changes).
        _config_rejected = str(e)
        return _config_fallback(path, "rejected (WEBSH_REQUIRE_VAULT=1): " + str(e))
    except Exception as e:
        # Not cached under this mtime: a half-written file (non-atomic
        # save) is re-read on the next request and recovers by itself.
        return _config_fallback(path, str(e) or type(e).__name__)


def _config_fallback(path, reason):
    """websh.json is named but unusable (missing, unreadable, malformed,
    rejected). Keep enforcing the last version that loaded - the policy
    in force a moment ago is the operator's actual intent - or, with none
    to keep, lock everything. Returning the empty config instead silently
    turned restrict_hosts off and emptied denied_hosts: a trailing comma
    in an edit opened the proxy to every host."""
    global _config_unusable
    kept = _config_cache if (_config_cache is not None
                             and _config_cache is not _CONFIG_LOCKED) else None
    if kept is None and reason == "file not found" and not WEBSH_CONFIG_REQUIRED:
        # Never loaded and not there: an install without a config (the
        # PHP shim always passes a default WEBSH_CONFIG path, whether or
        # not the operator created the file). That is "no config", as it
        # always was - not a broken one. Only a file that was loaded and
        # then vanished keeps its last version, below.
        if _config_unusable != reason:
            _log("INFO", "WEBSH_CONFIG={} does not exist - running without "
                 "a websh.json".format(path))
        _config_unusable = reason
        return _CONFIG_EMPTY
    if _config_unusable != reason:
        _log("ERROR", "websh.json at {} unusable ({}) - {}".format(
            path, reason,
            "keeping the last good configuration" if kept is not None else
            "refusing all connections until it is fixed"))
    _config_unusable = reason
    return kept if kept is not None else _CONFIG_LOCKED


# ── Credential vault (websh.creds.json) ─────────────────────────────

_creds_cache = None
_creds_cache_key = (0, 0)   # (mtime, size); bare mtime is 1s on some FS
_CREDS_EMPTY = {"version": 1, "vaults": {}}
_CREDS_SCHEMA_VERSION = 1

# Cap incoming bodies for vault endpoints. Legitimate payloads are well
# under 4 KB (small JSON + 12-byte iv + ~200-byte ct, base64'd). 16 KB
# leaves headroom for ssh_options/host strings and stops a misuser from
# filling the on-disk store via repeated multi-MB ct fields.
_MAX_VAULT_REQUEST_BYTES = 16 * 1024
# Keys that are ALLOW-listed for connections from websh.json but
# REJECTED inside vault-stored ssh_options. websh.json is operator-owned
# and trusted; vault entries are written by the browser and are NOT, so
# the connection-shape options that are safe in operator config become
# attack surface when they come from a saved card:
#
#   identityfile                          — point ssh at an arbitrary file
#       path and use ssh's parse-error timing as a read-oracle for files
#       readable by the websh uid.
#   userknownhostsfile / globalknownhostsfile — with the default
#       StrictHostKeyChecking=no, ssh APPENDS the target's host key to
#       this path, so a browser-chosen path is an arbitrary file
#       create/append primitive on the websh host.
#   proxyjump                             — the host deny-list only
#       resolves and checks the final target; a jump host named here is
#       never checked, so a saved card can reach (or pivot through) a
#       deny-listed bastion. Operator-config jump hosts still work.
#
# Operator-managed websh.json remains the trusted source for all of these.
_VAULT_DENY_SSH_OPTIONS = frozenset({
    "identityfile",
    "userknownhostsfile",
    "globalknownhostsfile",
    "proxyjump",
})


def _creds_path():
    """Path to websh.creds.json.

    Honors WEBSH_CREDS_PATH explicitly; otherwise sits next to
    WEBSH_CONFIG when set, else cwd.
    """
    env = str(_knob("WEBSH_CREDS_PATH", "")).strip()
    if env:
        return env
    cfg = os.environ.get("WEBSH_CONFIG", "").strip()
    if cfg:
        return os.path.join(os.path.dirname(os.path.abspath(cfg)),
                            "websh.creds.json")
    return os.path.abspath("websh.creds.json")


def _load_creds():
    """Load websh.creds.json with (mtime, size) caching.

    Returns a fresh empty store dict when the file is missing,
    unparseable, malformed, or carries an unsupported schema version.
    Unsupported version also sets `_vault_disabled` so the writer can
    refuse-to-write and config_public flips vault_enabled off until
    process restart.
    """
    global _creds_cache, _creds_cache_key, _vault_disabled, _creds_unreadable
    path = _creds_path()
    if not os.path.lexists(path):
        # Genuinely absent: a fresh install. Writing creates it.
        _creds_unreadable = None
        return dict(_CREDS_EMPTY, vaults={})

    def unusable(reason):
        # Present but not usable (bad JSON, wrong shape, EACCES, EIO, a
        # dangling symlink...). Readers get an empty store; writers are
        # refused until the file is readable again - see _save_creds_atomic.
        global _creds_unreadable
        if _creds_unreadable != reason:
            _log("ERROR", "creds file {} unusable ({}) - saving and deleting "
                 "credentials is refused until it is fixed; nothing on "
                 "disk was changed".format(path, reason))
        _creds_unreadable = reason
        return dict(_CREDS_EMPTY, vaults={})

    try:
        st = os.stat(path)
        key = (st.st_mtime, st.st_size)
        if _creds_unreadable is None and _creds_cache is not None and key == _creds_cache_key:
            return _creds_cache
        with open(path, "r") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        return unusable(str(e) or type(e).__name__)
    if not isinstance(data, dict):
        # Operator typo or partial write from an external tool produced
        # a JSON array/string/number at the root.
        return unusable("root is not an object")
    if data.get("version") != _CREDS_SCHEMA_VERSION:
        if not _vault_disabled:
            _log("WARN",
                 "websh.creds.json schema version={} unsupported "
                 "(this build expects {}) — vault disabled until "
                 "operator action".format(
                     data.get("version"), _CREDS_SCHEMA_VERSION))
        _vault_disabled = True
        return dict(_CREDS_EMPTY, vaults={})
    if not isinstance(data.get("vaults"), dict):
        return unusable("missing or non-object 'vaults'")
    if _creds_unreadable is not None:
        _log("INFO", "creds file {} is readable again".format(path))
    _creds_unreadable = None
    _creds_cache = data
    _creds_cache_key = key
    return _creds_cache


def _write_file_all(fd, payload):
    """Write all bytes to a blocking file or fail before publishing it."""
    remaining = memoryview(payload)
    while remaining:
        n = os.write(fd, remaining)
        if n <= 0:
            raise OSError("file write made no progress")
        remaining = remaining[n:]


def _save_creds_atomic(data):
    """Persist `data` to websh.creds.json via tmp + fsync + rename.

    Acquires _creds_lock around the whole RMW so concurrent writes
    serialize. Mode 0600. Updates the in-process cache so the next
    _load_creds() returns the just-written value without re-reading.

    Refuses to write when _vault_disabled is set (an unsupported schema
    version file is on disk and we must not overwrite it). Callers
    should also check the flag and respond 501 before computing the
    payload — the RuntimeError raised here is a backstop.
    """
    if _vault_disabled:
        raise RuntimeError("vault disabled — refusing to write")
    if _creds_unreadable is not None:
        # Backstop: the handlers answer 503 before getting here.
        raise RuntimeError("creds file unusable — refusing to write")
    global _creds_cache, _creds_cache_key
    path = _creds_path()
    parent = os.path.dirname(path) or "."
    with _creds_lock:
        fd, tmp = tempfile.mkstemp(prefix=".websh.creds.", suffix=".tmp",
                                   dir=parent)
        # If anything between mkstemp and the successful replace raises
        # (chmod EACCES, replace cross-device, OOM serialising) we must
        # unlink the tmp file ourselves — mkstemp doesn't autoclean and
        # repeated failures would otherwise accumulate hidden files in
        # the operator's config dir.
        ok = False
        try:
            try:
                # A successful write can be short. Never rename a prefix
                # of the JSON over the only copy of every user's vault.
                payload = json.dumps(data, separators=(",", ":")).encode()
                _write_file_all(fd, payload)
                if os.fstat(fd).st_size != len(payload):
                    raise OSError(errno.EIO, "incomplete vault file")
                os.fsync(fd)
            finally:
                os.close(fd)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            ok = True
        finally:
            if not ok:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        # fsync the parent dir so the rename is durable across crash.
        try:
            dir_fd = os.open(parent, os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            # Some filesystems (tmpfs in CI) don't support O_DIRECTORY
            # or fsync on dirs. Best-effort.
            pass
        _creds_cache = data
        try:
            st = os.stat(path)
            _creds_cache_key = (st.st_mtime, st.st_size)
        except OSError:
            _creds_cache_key = (0, 0)


# Vault record AAD versions. v1 bound a blob to its slot only
# (vault_id:conn_id). A record's host/port/username are plaintext
# metadata next to the blob and /api/save needs no proof of key
# possession, so anyone who could READ websh.creds.json could re-POST a
# victim's iv/ct under the same ids with host=attacker.example - and on
# the victim's next click the server decrypted with the victim's key and
# auto-typed the password into the attacker's host. v2 binds the
# destination into the AAD, so a rebound record fails its GCM tag.
# Records without aad_v are v1: still readable (nothing to migrate them
# with server-side), but /api/save refuses to WRITE anything but v2, so
# a v1 record cannot be modified or re-created in a rebound form.
_AAD_VERSION = 2


def _credential_aad(vault_id, conn_id, aad_v, host=None, port=None,
                    username=None):
    if aad_v == 2:
        return "{}:{}:{}:{}:{}".format(
            vault_id, conn_id, host, int(port), username).encode("utf-8")
    return "{}:{}".format(vault_id, conn_id).encode("utf-8")


def _decrypt_credential(key_bytes, iv_b64, ct_b64, vault_id, conn_id,
                        aad=None):
    """Decrypt one stored blob. `aad` is the exact bytes from
    _credential_aad(); None means the v1 slot-only binding.

    Raises ValueError on malformed inputs (wrong key length, bad
    base64, wrong IV length, ct too short, non-string iv/ct). Raises
    InvalidTag when authentication fails — callers map that to 400
    vault_decrypt_failed.

    AAD = utf8(vault_id + ":" + conn_id) so blobs cannot be moved
    between slots even by an operator with shell access to the file.
    """
    if not HAS_CRYPTOGRAPHY:
        raise RuntimeError("cryptography not installed")
    if not isinstance(key_bytes, (bytes, bytearray)) or len(key_bytes) != 32:
        raise ValueError("key must be 32 bytes")
    if not isinstance(iv_b64, str) or not isinstance(ct_b64, str):
        raise ValueError("iv/ct must be base64 strings")
    try:
        iv = base64.b64decode(iv_b64, validate=True)
        ct = base64.b64decode(ct_b64, validate=True)
    except (binascii.Error, ValueError, TypeError) as e:
        raise ValueError("invalid base64: {}".format(e))
    if len(iv) != 12:
        raise ValueError("iv must be 12 bytes")
    if len(ct) < 17:
        raise ValueError("ct too short for GCM tag")
    if aad is None:
        aad = _credential_aad(vault_id, conn_id, 1)
    return AESGCM(bytes(key_bytes)).decrypt(iv, ct, aad)


def config_public():
    """Return config safe for the client (no passwords or keys)."""
    cfg = load_config()
    safe = []
    for c in cfg["connections"]:
        item = {
            "name": c.get("name", ""),
            "host": c.get("host", ""),
            "port": c.get("port", 22),
            "username": c.get("username", ""),
            "kind": c.get("kind", "ready"),
        }
        if c.get("kind") == "prompt":
            if c.get("allowed_users") is not None:
                item["allowed_users"] = c["allowed_users"]
            if c.get("denied_users") is not None:
                item["denied_users"] = c["denied_users"]
        safe.append(item)
    out = {
        "connections": safe,
        "restrict_hosts": cfg["restrict_hosts"],
        "isolate_storage": cfg.get("isolate_storage", False),
        "session_timeout": SESSION_TIMEOUT,
        "version": __version__,
        "proto": PROTO_VERSION,
        "vault_enabled": _vault_available(),
        "host_key_pin": True,
        # The client sends files in pieces (?offset=) only to a server
        # that appends them; an older one would overwrite the file with
        # each piece.
        "upload_chunks": True,
        # An upload piece may also come as {"b64": ...} JSON (the client's
        # fallback when binary POSTs are blocked on the user's machine).
        "upload_text": True,
        # Download completion and byte count after the remote cat exits.
        "download_framed": True,
        # A page can share one waiting output request across any number
        # of panes instead of exhausting HTTP/1.x's per-origin sockets.
        "output_batch": True,
        "mouse_check": True,
        # Sealed channel: whether this server can open one, and the
        # fingerprint of its identity key (the browser pins it on first
        # use and shows it next to the setting).
        "sealed": _sealed_public(),
    }
    # Optional connect-form prefill (websh.json "form_defaults"): lets a
    # deployment seed host/port/username in the manual form without
    # resorting to HTML rewriting in the front proxy (the nginx
    # sub_filter hack this replaces). Validated field-by-field — a bad
    # type or range drops that field, never the response. The client
    # ignores the section when restrict_hosts is on and connections are
    # configured (the manual form is locked to those connections).
    fd = cfg.get("form_defaults")
    if isinstance(fd, dict):
        clean = {}
        host = fd.get("host")
        if isinstance(host, str) and 0 < len(host.strip()) <= 255:
            clean["host"] = host.strip()
        username = fd.get("username")
        if isinstance(username, str) and 0 < len(username.strip()) <= 64:
            clean["username"] = username.strip()
        port = fd.get("port")
        if isinstance(port, int) and not isinstance(port, bool) \
                and MIN_PORT <= port <= MAX_PORT:
            clean["port"] = port
        if clean:
            out["form_defaults"] = clean
    return out


def find_config_connection(name, cfg=None):
    """Find a connection by name in config. Returns full entry with secrets."""
    if cfg is None:
        cfg = load_config()
    for c in cfg["connections"]:
        if c.get("name", "") == name:
            return c
    return None


def _prompt_conn_matches(c, host, port):
    """True if config entry `c` is a prompt connection targeting (host, port).

    Host comparison uses .lower() on both sides — the same as the denied_hosts
    convention (_parse_denied_hosts lowercases), so a card whose host casing
    differs from websh.json is not falsely rejected. (.lower(), not
    .casefold(): casefold over-collapses distinct IDN labels — e.g. German
    'straße' → 'strasse' — which would let a card match a different host.)
    Port is clamped the same way the connect path resolves it.
    """
    return (c.get("kind") == "prompt"
            and c.get("host", "").lower() == (host or "").lower()
            and clamp(c.get("port"), MIN_PORT, MAX_PORT, 22) == port)


def find_prompt_connection_by_host(host, port, cfg=None):
    """First named `prompt` connection whose (host, port) matches.

    A saved vault card carries no `connection` name; under restrict_hosts
    it is authorized by matching its target to a configured prompt
    connection. `ready` (fixed-credential) connections are intentionally
    not matched — they connect with operator-stored credentials, not a
    user's saved card. Returns the entry dict, or None.
    """
    if cfg is None:
        cfg = load_config()
    for c in cfg["connections"]:
        if _prompt_conn_matches(c, host, port):
            return c
    return None


def _resolve_saved_card_connection(host, port, conn_hint, cfg=None):
    """Pick the prompt connection that governs a saved card's (host, port).

    `conn_hint` is the connection name the client stamped on the card at save
    time. It reaches us in the connect body, so it is attacker-controllable —
    used ONLY to disambiguate among connections that already match the card's
    server-resolved host:port (e.g. two prompt connections on one bastion with
    different allowed_users). A hint naming a connection on a *different*
    host:port is ignored: it can never select a policy for a target the card
    does not actually address, so it cannot escalate past restrict_hosts or a
    connection's denied_users. In restricted mode only, fall back to the
    first host:port match for legacy cards and stale/deleted hints. In
    open mode a manual card must not inherit a profile by address alone.
    """
    if cfg is None:
        cfg = load_config()
    if conn_hint:
        entry = find_config_connection(conn_hint, cfg)
        if entry is not None and _prompt_conn_matches(entry, host, port):
            return entry
    if cfg["restrict_hosts"]:
        return find_prompt_connection_by_host(host, port, cfg)
    return None


def is_host_allowed(host, port, username, cfg=None):
    """Manual-connect gate.

    Two layers:

      1. When restrict_hosts is on, raw manual (host, port, username)
         POSTs are always rejected — callers must go through a named
         connection.
      2. When restrict_hosts is off, the host is checked against the
         denied_hosts deny-list (hostname exact match + DNS-resolved
         IP / CIDR match). Entries in the operator's `connections`
         array bypass this gate by going through the named-connection
         path, so a deny-list does not affect explicitly configured
         destinations.

    The (port, username) arguments are kept for forward compatibility —
    the enforcement site passes them in unchanged.
    """
    if cfg is None:
        cfg = load_config()
    if cfg["restrict_hosts"]:
        return False
    denied, reason = _is_denied_host(host, cfg)
    if denied:
        _log("INFO", "deny-list block: host={} reason={}".format(host, reason))
        return False
    return True


def check_prompt_user(entry, username):
    """Enforce allowed_users / denied_users on a Prompt connection.

    Returns (True, None) when the username is permitted, otherwise
    (False, error_message). The rule is ignored when the entry has a
    fixed username (the caller should not even call us in that case).
    """
    au = entry.get("allowed_users")
    du = entry.get("denied_users")
    if au:
        if username not in au:
            return False, "username is not in the allowed list for this connection"
        return True, None
    if du:
        if username in du:
            return False, "username is not allowed on this connection"
    return True, None


def _target_policy(cfg, host, port, username, is_saved, conn_hint):
    """Return (allowed, error, Prompt profile) for a card or manual POST.

    Check the destination, user and SSH policy against ONE config snapshot.
    A saved card never bypasses the open-mode deny-list, even when it
    carries a matching name. Only a permitted Prompt can supply SSH options.
    """
    if not cfg["restrict_hosts"] and not is_host_allowed(host, port, username, cfg):
        return False, "connections to this host are not allowed", None
    named = (_resolve_saved_card_connection(host, port, conn_hint, cfg)
             if is_saved else None)
    if named is None:
        if cfg["restrict_hosts"]:
            return False, "connections to this host are not allowed", None
        return True, None, None
    fixed_user = named.get("username", "")
    if fixed_user:
        if username != fixed_user:
            return False, "username is not allowed on this connection", None
    else:
        ok, err = check_prompt_user(named, username)
        if not ok:
            return False, err, None
    return True, None, named


def authorize_target(host, port, username, is_saved, conn_hint=None):
    """The allow/deny-only view of the same manual and saved-card gate."""
    ok, err, _ = _target_policy(load_config(), host, port, username,
                                is_saved, conn_hint)
    return ok, err


# ─── Validation ──────────────────────────────────────────────────────

def clamp(value, lo, hi, default):
    """Parse int and clamp to range. Returns default on failure.
    OverflowError: JSON `1e400` parses to float('inf'), and int(inf)
    raises that rather than ValueError - it was an unhandled traceback
    (dropped connection) on /api/connect and /api/save."""
    try:
        v = int(value)
        return max(lo, min(hi, v))
    except (TypeError, ValueError, OverflowError):
        return default


def _bad_rel_path(p):
    """True when `p` is unusable as a $HOME-relative remote path: empty,
    oversized, absolute, NUL-bearing, or traversing (a `..` segment).
    Shared by the upload family — keep the rules in one place so the
    staging path and its cleanup path can never drift apart."""
    return (not isinstance(p, str) or not p or len(p) > 4096 or p.startswith("/")
            or _ambiguous_file_path(p)
            or "\x00" in p or ".." in p.split("/"))


def _kill_reap(proc):
    """Best-effort kill + reap of a side-channel subprocess so it can't
    linger as a zombie. Both steps are individually guarded: the process
    may already be gone (kill) or stuck in the kernel (wait timeout)."""
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def _tmux_capture_tail(proc, limit, timeout):
    """Drain both pipes under one deadline, retaining only the newest
    stdout bytes and the start of any error. subprocess.run with
    capture_output would allocate the entire scrollback before slicing."""
    deadline = time.monotonic() + timeout
    tail = io.BytesIO()
    truncated = False
    errors = bytearray()
    with selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ)
        sel.register(proc.stderr, selectors.EVENT_READ)
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            for key, _ in sel.select(remaining):
                chunk = os.read(key.fd, 64 * 1024)
                if not chunk:
                    sel.unregister(key.fd)
                    continue
                if key.fileobj is proc.stderr:
                    # Continue draining after the diagnostic prefix fills:
                    # a blocked stderr write would also stop stdout.
                    errors.extend(chunk[:4096 - len(errors)])
                    continue
                # Grow only as needed. Once full, wrap and overwrite the
                # oldest bytes rather than shifting the whole buffer.
                if len(chunk) > limit:
                    chunk = chunk[-limit:]
                    truncated = True
                room = limit - tail.tell()
                if len(chunk) > room:
                    tail.write(chunk[:room])
                    tail.seek(0)
                    chunk = chunk[room:]
                    truncated = True
                tail.write(chunk)

    # Closing both pipes does not mean the child has exited.
    code = proc.wait(timeout=max(0, deadline - time.monotonic()))
    if code != 0:
        msg = errors.decode("utf-8", "replace").strip()[:300]
        return None, "tmux exit %d: %s" % (code, msg)
    if not truncated:
        return tail.getvalue(), None
    marker = ("[websh: capture truncated to the last %d bytes]\n"
              % limit).encode("utf-8")
    # The next write position is the oldest byte. Join the marker and
    # both spans in one allocation, with no intermediate full-size copy.
    pos = tail.tell()
    buf = tail.getbuffer()
    return b"".join((marker, buf[pos:], buf[:pos])), None


def _vault_available():
    """True when the encrypted credential vault can serve requests."""
    return HAS_CRYPTOGRAPHY and WEBSH_VAULT_ENABLE and not _vault_disabled


# ─── Session management ─────────────────────────────────────────────

sessions = OrderedDict()
sessions_lock = Lock()
# Reentrant so handlers can do `with _creds_lock: ... _save_creds_atomic(...)`.
# _save_creds_atomic reacquires the same lock internally; without RLock that
# self-acquisition would deadlock.
_creds_lock = RLock()


def _remote_errno_text(stderr, fallback):
    """The reason part of a coreutils/BusyBox error line, e.g.
    "rm: cannot remove '/x': Device or resource busy" -> "Device or
    resource busy". The snippets used to discard stderr and map exit
    codes to guesses, so EBUSY/EROFS/ENOTDIR/ENAMETOOLONG all surfaced
    as "permission denied" and a chmod-000 parent as "no such file"."""
    lines = [l.strip() for l in (stderr or b"").decode("utf-8", "replace")
             .splitlines() if l.strip()]
    if not lines:
        return fallback
    last = lines[-1]
    m = re.search(r"['\u2019\"]\s*:\s*([^:'\u2019\"]+)$", last)
    reason = (m.group(1) if m else last.rsplit(": ", 1)[-1]).strip()
    return reason[:200] or fallback


def _side_channel_status(msg):
    """HTTP status for a failed rm/mkdir/mv. These used to be 502 across
    the board - wrong semantically, and an intermediary may replace a
    5xx body with its own HTML page, which the client then failed to
    parse ("Unexpected token <")."""
    m = (msg or "").lower()
    if "no such file" in m:
        return 404
    if "too long" in m:
        return 400
    if ("exists" in m or "not empty" in m or "busy" in m
            or "not a directory" in m or "is a directory" in m):
        return 409
    if ("permission" in m or "not permitted" in m or "read-only" in m):
        return 403
    return 502


_UNADDRESSABLE_NAME = "This path cannot be identified safely by the file browser. Use the terminal."


def _ambiguous_file_path(path):
    # Older clients cached replacement-decoded names. Even a literal U+FFFD
    # in a valid UTF-8 name can be another file's cached display label.
    return isinstance(path, str) and ("\ufffd" in path or re.search(r"[\ud800-\udfff]", path) is not None)


class _DirectoryEntries(list):
    skipped_names = 0


def _sh_b64(var, b64):
    """Shell fragment assigning the base64-decoded value to $var, exactly.
    A bare `var=$(... | base64 -d)` would let command substitution strip
    every trailing newline, so a remote entry named "foo\n" resolved to
    "foo" - and rm/mv/mkdir then acted on the wrong file while reporting
    success. Appending a sentinel byte inside the substitution and
    stripping it afterwards preserves the decoded bytes verbatim; the
    `&&` between the two keeps base64's exit status meaningful."""
    return ('{v}=$(printf %s {b} | base64 -d && printf x) && '
            '{v}=${{{v}%x}}'.format(v=var, b=b64))


def _host_key_fingerprint(key):
    if not isinstance(key, str) or len(key) > 16384:
        raise ValueError("invalid SSH public host key")
    algorithm, sep, encoded = key.partition(" ")
    if not sep or not re.fullmatch(r"[a-zA-Z0-9@._+-]{1,128}", algorithm):
        raise ValueError("invalid SSH public host key")
    data = base64.b64decode(encoded, validate=True)
    name = algorithm.encode("ascii")
    if not data.startswith(struct.pack(">I", len(name)) + name) or len(data) <= 4 + len(name):
        raise ValueError("invalid SSH public host key")
    return "SHA256:" + base64.b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")


_HOST_TRUST_OPTIONS = {"stricthostkeychecking", "userknownhostsfile", "globalknownhostsfile",
                       "verifyhostkeydns", "checkhostip"}


def _host_trust_policy(host, port, username, options):
    """Preserve OpenSSH trust sources. For browser-only pins, narrow the
    session's private options to the configured plain host keys.
    """
    # -G expands the effective ssh_config including Host/Match blocks,
    # without making an SSH connection or supplying any credentials.
    args = ["ssh", "-G", "-p", str(port), "-l", username]
    for k, v in options.items():
        args.extend(["-o", "{}={}".format(k, v)])
    args.extend(["--", host])
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, timeout=5, check=True)
    config = dict(line.split(" ", 1) for line in result.stdout.decode().splitlines()
                  if " " in line)
    strict = config.get("stricthostkeychecking", "ask")
    if config.get("knownhostscommand", "none") != "none":
        return "external", strict
    # Disabling native checks or selecting an empty known_hosts file
    # supplies no independent verification. Require the browser pin
    # while leaving the operator's explicit options in place.
    # Even in permissive mode a CA can be configured. Retain all
    # algorithms there, while still requiring the browser check.
    managed = ("browser" if strict in ("no", "false", "off") else "operator", strict)
    if (any((k.lower() in ("userknownhostsfile", "globalknownhostsfile")
             and str(v).strip() not in ("none", "/dev/null"))
            or (k.lower() == "stricthostkeychecking" and str(v).lower() == "ask")
            for k, v in options.items())
            or config.get("verifyhostkeydns", "false") not in ("false", "no")
            or config.get("checkhostip", "no") not in ("false", "no")
            or config.get("stricthostkeychecking") in ("true", "yes", "accept-new")):
        return managed
    hostname = config.get("hostname", host)
    # A host CA may be listed without the non-default port. Check both
    # forms, respecting HostKeyAlias when it replaces the lookup name.
    lookups = [config.get("hostkeyalias") or hostname]
    if port != 22 and not config.get("hostkeyalias"):
        lookups.insert(0, "[{}]:{}".format(hostname, port))
    for setting in ("globalknownhostsfile", "userknownhostsfile"):
        for filename in config.get(setting, "").split():
            if filename in ("none", "/dev/null"):
                continue
            filename = os.path.expanduser(filename)
            if "%" in filename or "$" in filename:
                return managed  # let OpenSSH resolve its own tokens
            if not os.path.exists(filename):
                continue
            for index, lookup in enumerate(lookups):
                check = subprocess.run(["ssh-keygen", "-F", lookup, "-f", filename],
                                       stdout=subprocess.PIPE if index else subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=3)
                if check.returncode == 1:  # no matching entries
                    continue
                if not index or check.returncode != 0:  # exact match or lookup error
                    return managed
                # A plain key for port 22 must not select operator trust
                # for an independent port. Only host-wide CA and revocation
                # entries count in this second, unqualified lookup.
                if re.search(rb"(?m)^[ \t]*@(?:cert-authority|revoked)[ \t]", check.stdout):
                    return managed

    # Without a trusted CA, OpenSSH retries certificate verification
    # against the plain host key. A pin for the certificate cannot match
    # that key. Negotiate the plain key from the start, preserving the
    # effective order and restrictions of the profile and ssh_config.
    # A command-line "-*-cert-*" would instead reset the list to defaults.
    algorithms = config.get("hostkeyalgorithms", "").split(",")
    plain = [a for a in algorithms if a and "-cert-" not in a]
    if not plain:
        raise ValueError("No plain SSH host key is permitted. Configure a trusted host CA.")
    if plain != algorithms:
        for name in list(options):
            if name.lower() == "hostkeyalgorithms":
                del options[name]
        options["HostKeyAlgorithms"] = ",".join(plain)
    return "browser", "yes"


class SSHSession(object):
    """Manages a single SSH connection via PTY subprocess."""

    # ── Init / spawn ────────────────────────────────────────────────

    # Class-level defaults so `SSHSession.__new__(SSHSession)` (used by
    # tests that bypass __init__) still has these attributes — _signal()
    # reads them and would AttributeError on a stripped instance.
    _data_event = None
    _stream_active = False
    # Bumped by a new /api/stream that finds the slot held: the holder
    # sees its generation is stale and steps aside (see _stream).
    _stream_gen = 0
    _stream_taken_at = 0.0
    # Invariant: master_fd ∈ {a valid open fd, -1}. The sentinel -1 (rather
    # than None) means "closed / never opened" and lets master_fd-touching
    # methods early-return via `if self.master_fd < 0: return` instead of
    # swallowing OSError/ValueError from a stale fd via broad try/except.
    master_fd = -1
    _write_lock = Lock()  # fallback for a session created without __init__
    _resize_lock = Lock()
    _nonblocking = False
    # Input latency (see "Input latency" above): the samples since the
    # last input_lat line, and when the oldest input not yet followed by
    # PTY output was written (0.0: none waiting).
    _lat = None
    _lat_wait = 0.0

    def __init__(self, session_id, host, port, username, password, cols, rows,
                 key=None, ssh_options=None, is_background=False,
                 persistent=False, slot_id=None, tmux_cmd="tmux",
                 tmux_options=None, client_ip=None, host_key_pin=None):
        self.id = session_id
        # Source IP that opened this session — kept here only so the
        # MAX_SESSIONS_PER_IP gate can iterate the registry and count.
        # Not used for any auth or routing decision.
        self.client_ip = client_ip
        self.master_fd = -1
        self._write_lock = Lock()
        self._resize_lock = Lock()
        self.pid = None
        self.output_buf = bytearray()
        # Replay log: the retained tail of ALL output (never drained by
        # reads) and the absolute offset one past its last byte.
        self._replay = bytearray()
        self._replay_end = 0
        self.buf_lock = Lock()
        # Session recording (asciicast v2); None when disabled.
        self._rec = None
        self._rec_t0 = 0.0
        self._rec_lock = Lock()
        # Cross-thread wake signal: the PTY read-loop calls _signal() (which
        # is _data_event.set()) after every output_buf update; consumers
        # (_stream / _output) park in wait_for_data() which waits on the
        # event. threading.Event has identical kernel-multiplexed wake
        # latency to the previous os.pipe()-with-selectors setup (~15µs)
        # but isn't an fd, so there's nothing to leak across teardown and
        # no fd-reuse race to mitigate. Client-socket FIN detection still
        # uses a selector — see _build_session_selector and the
        # interleaved-short-waits loop in wait_for_data.
        self._data_event = Event()
        # Write ends of per-WAIT wake socketpairs (see wait_for_data):
        # _signal() pokes one byte into each so a parked waiter wakes
        # from a single blocking select instead of polling in slices.
        self._waiters = set()
        self._waiters_lock = Lock()
        self.alive = True
        # A failed write can stop the PTY loop, and an auth rejection
        # can be detected before its text reaches the buffer. Neither
        # means the reader has published its last byte yet.
        self._finished_at = None
        self.last_activity = time.time()
        # At most one /api/stream consumer per session. SSHSession.read()
        # is destructive: a second concurrent stream would race for bytes
        # and each would only see fragments. The flag is owned by the
        # _stream handler under sessions_lock; long-poll (/api/output)
        # has the same destructive read but its short-window nature
        # makes overlap a non-issue in practice and we keep it
        # unrestricted for backwards compatibility.
        self._stream_active = False
        self.is_background = is_background
        self._password = password
        self._password_sent = False
        self._pw_buf = b""
        self._pw_armed_at = time.time()
        self._pw_bytes_seen = 0
        self.auth_failed = False
        self._auth_buf = b""
        # Number of PTY bytes already scanned for auth-fail patterns.
        # Once we pass a small post-password window without hitting a
        # rejection, assume auth succeeded so later shell output can't
        # accidentally trip the detector.
        self._auth_bytes_seen = 0
        # Deadline for reading "permission denied" as ssh rejecting the
        # auto-typed password; 0 = not watching. See AUTH_FAIL_WINDOW_SECONDS.
        self._auth_watch_until = 0
        # Raw waitpid() status of the ssh child — used after exit to
        # classify auth vs network failure via the 255 exit code.
        self._exit_status = None
        # Serialize child teardown: _read_loop's finally and close() can run
        # in different threads, so exactly one of them may issue the
        # SIGKILL+waitpid (a second one risks signalling a recycled pid).
        self._reap_lock = Lock()
        self._child_reaped = False
        self._key_file = None
        # Strip any -o option that isn't on the safe allow-list (see
        # _SSH_OPTIONS_ALLOWED). Filter here so SSHSession is also
        # defended when constructed from places other than _connect
        # (e.g. tests, future code paths).
        self._ssh_options, _ssh_opts_dropped = _filter_ssh_options(ssh_options)
        if _ssh_opts_dropped:
            _log("WARN", ("session {}: dropped ssh_options not in allow-list: "
                          "{} — edit websh.json to remove or use the system "
                          "ssh_config on the websh host").format(
                _audit_id(session_id), ", ".join(sorted(_ssh_opts_dropped))))
        self.persistent = bool(persistent and slot_id)
        self.slot_id = slot_id if self.persistent else None
        self.tmux_attach = uuid.uuid4().hex if self.persistent else None
        self.tmux_cmd = tmux_cmd if _TMUX_CMD_RE.match(tmux_cmd or "") else "tmux"
        self._tmux_options = list(tmux_options or ())

        # Connection coordinates kept for the ControlMaster side-channel
        # (re-used by upload_file, finalize_upload, remove_remote_tmp,
        # push_tmux_options, tmux_capture, terminate_remote_tmux).
        self._host = host
        self._port = port
        self._username = username

        # Per-session ssh ControlPath. Opened by the master ssh process
        # (see _spawn). A second `ssh -S <path> ...` invocation
        # piggybacks on the same authenticated channel — used for
        # tmux kill-session in persistent sessions and for binary
        # file uploads (cat > $HOME/...) without PTY overhead.
        self._control_path = os.path.join(
            tempfile.gettempdir(),
            "websh-mux-{}.sock".format(self.id.replace("-", "")[:16]))

        self._host_key_dir = None
        self.host_key_policy = None
        try:
            if host_key_pin is not None:
                policy, native_strict = _host_trust_policy(host, port, username, self._ssh_options)
                if policy == "external" and host_key_pin:
                    raise ValueError("This saved pin cannot be combined with the operator's "
                                     "KnownHostsCommand. Contact the SSH administrator.")
                self.host_key_policy = "browser" if policy == "browser" or host_key_pin else "operator"
                if self.host_key_policy == "browser":
                    self._host_key_dir = tempfile.TemporaryDirectory(prefix="websh-host-key-")
                    self._host_key_native = policy != "browser"
                    with open(os.path.join(self._host_key_dir.name, "approved"),
                              "w", encoding="ascii") as f:
                        f.write(host_key_pin)
                # KnownHostsCommand must accept the offered key before
                # OpenSSH can proceed, independently of native strictness.
                if not any(k.lower() == "stricthostkeychecking" for k in self._ssh_options):
                    self._ssh_options["StrictHostKeyChecking"] = (
                        native_strict if native_strict in ("ask", "accept-new") else "yes")
            if key:
                self._key_file = self._write_key(key)
            self._spawn(host, port, username, cols, rows)
            # A rejected first key can terminate SSH before the handler
            # reads its offer. Keep the files until that read completes,
            # even if the reader releases the rest of the session first.
            self._host_key_pending = self._host_key_dir is not None
            self._reader = Thread(target=self._run_reader, daemon=True)
            self._reader.start()
        except BaseException:
            # Half-built session: the caller never gets a handle to close,
            # so release what is already on disk - the 0600 key file and
            # the recording opened before the fork - here. If the fork
            # itself failed there is no child to reap. If the reader
            # failed to start, close() also reaps the spawned child.
            if self.pid is None:
                self._child_reaped = True
            self._host_key_pending = False
            self.close()
            raise

    def host_key_offer(self):
        try:
            return self._read_host_key_offer()
        finally:
            self._release_host_key_dir(offer_read=True)

    def _release_host_key_dir(self, *, offer_read=False):
        with self._write_lock:
            if offer_read:
                self._host_key_pending = False
            directory = getattr(self, "_host_key_dir", None)
            if directory is None or self.alive or self._host_key_pending:
                return
            self._host_key_dir = None
        directory.cleanup()

    def _read_host_key_offer(self):
        directory = getattr(self, "_host_key_dir", None)
        if directory is None:
            return None     # ordinary session or operator-managed trust
        path = os.path.join(directory.name, "offered")
        accepted = os.path.join(directory.name, "accepted")
        deadline = time.monotonic() + 12
        while True:
            if os.path.isfile(accepted):
                return None
            try:
                with open(path, encoding="ascii") as f:
                    offered = f.read(16385)
                fingerprint = _host_key_fingerprint(offered)
                return {"error": "Confirm the SSH host key before connecting",
                        "code": "host_key_confirmation", "host": self._host,
                        "port": self._port, "key": offered, "fingerprint": fingerprint}
            except FileNotFoundError:
                if not self.alive or time.monotonic() >= deadline:
                    message = ("SSH host key verification failed before authentication. "
                               "Check the host and port and use OpenSSH 8.5 or newer.")
                    if any(k.lower() == "proxyjump" and str(v).lower() != "none"
                           for k, v in self._ssh_options.items()):
                        message += " ProxyJump requires a bastion that can sign in without prompts."
                    raise ValueError(message)
                time.sleep(0.025)

    @staticmethod
    def _write_key(key_data):
        """Write SSH private key to a secure temp file. Returns path."""
        fd, path = tempfile.mkstemp(prefix="websh_key_", suffix=".pem")
        try:
            try:
                _write_file_all(fd, (key_data.strip() + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            os.chmod(path, 0o600)
        except BaseException:
            # The caller only owns the path after a successful return.
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        return path

    def _build_ssh_cmd(self, host, port, username):
        """Build the ssh argv for this session.

        OpenSSH uses the first value for many repeated options. Build
        defaults only for options the profile did not explicitly set so
        documented per-profile ssh_options can actually override them.
        """
        opt_lc = {
            k.lower(): str(v)
            for k, v in self._ssh_options.items()
            if isinstance(k, str)
        }
        strict = opt_lc.get("stricthostkeychecking")
        strict_disabled = (
            strict is None
            or strict.strip().lower() in ("no", "false", "off")
        )
        ssh_cmd = [
            "ssh",
            "-p", str(port),
            "-l", username,
        ]
        if getattr(self, "_host_key_dir", None):
            # argv_split in OpenSSH handles quoting before expanding %K.
            # Escape literal percent in installation paths as well.
            helper = " ".join(shlex.quote(x.replace("%", "%%")) for x in
                              (sys.executable, os.path.abspath(__file__), "--ssh-host-key",
                               self._host_key_dir.name, "operator" if self._host_key_native else "browser"))
            ssh_cmd.extend(["-o", "KnownHostsCommand=" + helper + " %I %t %K",
                            "-o", "UpdateHostKeys=no"])

        defaults = [
            ("StrictHostKeyChecking", "no"),
            ("ConnectTimeout", "10"),
            ("ServerAliveInterval", "15"),
            ("ServerAliveCountMax", "3"),
            # Cap password retries at one — on rejection ssh exits 255
            # cleanly instead of looping on the PTY, giving us a
            # locale-proof primary auth-failure signal.
            ("NumberOfPasswordPrompts", "1"),
            # The session authenticates with what the web user supplied
            # and nothing else. Without these, ssh also offered whatever
            # the websh host has - the service account's ssh-agent
            # (SSH_AUTH_SOCK was inherited) and its default ~/.ssh/id_*
            # keys - so an anonymous visitor who typed only a host and a
            # username got a shell wherever the OPERATOR's keys are
            # authorized. A profile may still set these explicitly.
            ("IdentityAgent", "none"),
            ("IdentitiesOnly", "yes"),
        ]
        if not self._key_file:
            # Password (or keyboard-interactive) session: no key was
            # given, so no key may be tried - not even the default ones
            # ssh loads when no -i is passed.
            defaults.append(("PubkeyAuthentication", "no"))
        if strict_disabled:
            # With StrictHostKeyChecking=no, also keep host keys out of
            # the websh user's known_hosts by default. If a profile
            # opts into strict/TOFU verification, omit this default so
            # OpenSSH can use its normal known_hosts files unless the
            # profile provides an explicit UserKnownHostsFile.
            defaults.insert(1, ("UserKnownHostsFile", "/dev/null"))
        for k, v in defaults:
            if k.lower() not in opt_lc:
                ssh_cmd.extend(["-o", "{}={}".format(k, v)])

        # ControlMaster on every session: the master ssh owns this socket,
        # later `ssh -S <sock> <host> ...` invocations piggyback on the
        # same authenticated channel (tmux kill-session for persistent;
        # binary file uploads for any session). ControlPersist=no ties the
        # socket lifetime to the master so no orphaned masters survive.
        ssh_cmd.extend([
            "-o", "ControlMaster=auto",
            "-o", "ControlPath=" + self._control_path,
            "-o", "ControlPersist=no",
        ])
        if self.persistent:
            # Force remote TTY allocation — required when ssh has a trailing
            # remote command (default is no TTY, but tmux needs one).
            ssh_cmd.insert(1, "-tt")

        if self._key_file:
            ssh_cmd.extend(["-i", self._key_file])

        # Per-connection SSH options from config
        for k, v in self._ssh_options.items():
            ssh_cmd.extend(["-o", "{}={}".format(k, v)])

        ssh_cmd.append("--")
        ssh_cmd.append(host)

        if self.persistent:
            # tmux on the target: attach if exists (-A), detach any stale
            # client (-D). First-time creation starts a login shell.
            # When TMUX_IDLE_TTL > 0 the remote command also spawns a
            # watchdog that reaps the session after TTL seconds idle.
            # slot_id + tmux_cmd are validated so no escaping needed.
            ssh_cmd.append(_build_remote_command(
                self.slot_id, self.tmux_cmd, TMUX_IDLE_TTL,
                tmux_options=self._tmux_options,
                tmux_attach=getattr(self, "tmux_attach", None)))
        return ssh_cmd

    def _spawn(self, host, port, username, cols, rows):
        """Fork a PTY and exec ssh."""
        env = os.environ.copy()
        # SSH_AUTH_SOCK stays: a ProxyJump bastion (operator-configured)
        # may authenticate with the service account's agent. The
        # DESTINATION never does - IdentityAgent=none in _build_ssh_cmd
        # applies to it alone, not to the jump hop.
        env["TERM"] = "xterm-256color"
        env["LANG"] = "en_US.UTF-8"
        env["LC_ALL"] = "en_US.UTF-8"

        ssh_cmd = self._build_ssh_cmd(host, port, username)

        # Open the recording before the fork so even the earliest PTY
        # bytes (banner, password prompt) land in the file.
        self._rec_open(cols, rows)

        pid, fd = pty.fork()
        if pid == 0:
            # In the forked child: only call os._exit on execvpe failure.
            # sys.exit raises SystemExit which runs atexit handlers and
            # flushes Python buffers — both inherited from the parent.
            # In the child those handlers may delete files, release locks,
            # or write garbage to the user's terminal (stdio is the PTY
            # slave). os._exit skips all that and exits immediately.
            try:
                os.execvpe("ssh", ssh_cmd, env)
            finally:
                os._exit(127)

        self.pid = pid
        self.master_fd = fd
        self._set_winsize(cols, rows)

    def _set_winsize(self, cols, rows):
        # Entry-guard: master_fd may be -1 if the session never spawned
        # ssh (e.g. test instance via __new__) or has been torn down.
        if self.master_fd < 0:
            return
        try:
            fcntl.ioctl(
                self.master_fd, termios.TIOCSWINSZ,
                struct.pack("HHHH", rows, cols, 0, 0),
            )
        except (OSError, ValueError):
            # OSError: EBADF / EINVAL on a stale fd. ValueError: Python's
            # own check for negative fd. Either way the session is being
            # torn down; ioctl is best-effort.
            pass

    # ── Read loop / output buffer ───────────────────────────────────

    # ── Session recording (asciicast v2) ────────────────────────────

    def _rec_open(self, cols, rows):
        """Start recording when WEBSH_RECORD_DIR is set. Best-effort."""
        if not WEBSH_RECORD_DIR:
            return
        try:
            # Keep even an existing directory private: recordings can
            # contain sensitive output, including old files named by SID.
            os.makedirs(WEBSH_RECORD_DIR, mode=0o700, exist_ok=True)
            os.chmod(WEBSH_RECORD_DIR, 0o700)
            name = "%s-%s.cast" % (time.strftime("%Y%m%d-%H%M%S"), _audit_id(self.id))
            path = os.path.join(WEBSH_RECORD_DIR, name)
            # O_EXCL: never truncate an existing recording on a collision.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            # Line-buffered so a crash loses at most one event and the
            # file can be live-tailed, matching asciinema's behavior.
            self._rec = os.fdopen(fd, "w", encoding="utf-8", buffering=1)
            self._rec_t0 = time.monotonic()
            self._rec_bytes = 0
            # Incremental decoders (one per direction): a multibyte
            # UTF-8 sequence split across PTY reads must not become
            # U+FFFD at every chunk boundary.
            import codecs as _codecs
            self._rec_dec = {}
            self._rec_mkdec = lambda: _codecs.getincrementaldecoder(
                "utf-8")("replace")
            self._rec.write(json.dumps({
                "version": 2,
                "width": cols,
                "height": rows,
                "timestamp": int(time.time()),
                "env": {"TERM": "xterm-256color"},
            }) + "\n")
        except Exception as e:
            _log("WARN", "session {} recording disabled: {}".format(
                _audit_id(self.id), e))
            self._rec = None

    def _record(self, kind, text):
        """Append one event ([t, kind, text] JSONL). Never raises: a
        broken recording must not kill the session — it logs once and
        disables itself. getattr: tests (and the cleanup loop) touch
        sessions built via __new__ that never ran __init__."""
        if getattr(self, "_rec", None) is None:
            return
        try:
            if isinstance(text, bytes):
                dec = self._rec_dec.get(kind)
                if dec is None:
                    dec = self._rec_dec[kind] = self._rec_mkdec()
                text = dec.decode(text)
                if not text:
                    return     # mid-sequence; flushed with the next chunk
            with self._rec_lock:
                f = self._rec
                if f is None:
                    return
                # Timestamp under the lock so concurrent writers (the
                # PTY reader vs input/resize handlers) cannot produce
                # out-of-order events.
                line = json.dumps(
                    [round(time.monotonic() - self._rec_t0, 6), kind, text])
                f.write(line + "\n")
                self._rec_bytes += len(line) + 1
                if (WEBSH_RECORD_MAX_BYTES
                        and self._rec_bytes >= WEBSH_RECORD_MAX_BYTES):
                    self._rec = None
                    f.close()
                    _log("WARN", "session {} recording capped at {} bytes"
                         .format(_audit_id(self.id), WEBSH_RECORD_MAX_BYTES))
        except Exception as e:
            _log("WARN", "session {} recording stopped: {}".format(
                _audit_id(self.id), e))
            self._rec = None

    def _rec_close(self):
        if getattr(self, "_rec", None) is None:
            self._rec = None
            return
        with self._rec_lock:
            f = self._rec
            self._rec = None
        if f is not None:
            try:
                f.close()
            except Exception:
                pass

    def _run_reader(self):
        """Publish EOF only after draining the PTY and releasing resources."""
        try:
            self._read_loop()
        finally:
            self.close()
            with sessions_lock:
                self._finished_at = time.monotonic()
                if sessions.get(self.id) is self:
                    _trim_finished_sessions()
            self._signal()

    def _read_loop(self):
        """Background thread: reads PTY output into buffer."""
        # Entry-guard: pty.fork() may have failed in __init__ (or a test
        # constructed the session via __new__ without spawning ssh).
        if self.master_fd < 0:
            self.alive = False
            self._signal()
            return
        try:
            while self.alive:
                # The timeout only bounds how fast we notice alive=False
                # when the fd was NOT closed (close() resets master_fd to
                # -1 first, so the next poll raises ValueError and we
                # break instantly; data / child-exit EOF-EIO wake poll
                # immediately). 0.25s cuts idle wakeups 5x vs the old
                # 0.05s — 50 idle sessions burn 200 wakeups/s instead of
                # 1000 — at the cost of ≤250ms extra on the rare
                # alive-flag-only exits (e.g. write() hitting OSError).
                # Output latency is unaffected.
                try:
                    readable = _wait_fd(self.master_fd, 0.25)
                except (ValueError, OSError):
                    break

                if readable:
                    # Linux PTYs surface EOF as OSError(EIO) rather than an
                    # empty read — this is the canonical pexpect/ptyprocess
                    # pattern, NOT a paranoid catch. Don't tighten further.
                    try:
                        data = os.read(self.master_fd, PTY_READ_SIZE)
                    except BlockingIOError:
                        # The writer makes the master nonblocking. A
                        # spurious wake must not be mistaken for EOF.
                        continue
                    except OSError:
                        break
                    if not data:
                        break
                    if self._lat_wait:
                        self.lat_note_output()
                    self._record("o", data)

                    # Auto-type password on prompt (accumulate to handle split reads)
                    key_dir = getattr(self, "_host_key_dir", None)
                    if (self._password and not self._password_sent
                            and (not key_dir or os.path.isfile(os.path.join(key_dir.name, "accepted")))):
                        self._pw_buf += data
                        if len(self._pw_buf) > 256:
                            self._pw_buf = self._pw_buf[-256:]
                        self._pw_bytes_seen += len(data)
                        text = self._pw_buf.decode("latin-1", errors="replace").lower()
                        # The window is checked BEFORE the prompt: an armed
                        # session that sat idle past it must not answer a
                        # later "[sudo] password for u:".
                        if (self._pw_bytes_seen > PASSWORD_ARM_MAX_BYTES or
                                time.time() - self._pw_armed_at
                                > PASSWORD_ARM_MAX_SECONDS):
                            self._disarm_password("no prompt within the auth window")
                        elif _is_login_prompt(text) and not self._more_output_soon():
                            self._send_password()

                    # After we sent the password, watch for ssh's
                    # "Permission denied" so we don't loop on bad creds.
                    # Scope the scan to the first 4 KB post-password so
                    # later shell output (e.g. `sudo: permission denied`
                    # from a user's command) can't kill the session.
                    # We also treat a *second* "password:" prompt as a
                    # rejection signal — some targets phrase the failure
                    # differently and the second prompt is unambiguous.
                    elif (self._password_sent and not self.auth_failed
                          and self._auth_bytes_seen < 4096
                          and time.time() < getattr(self, "_auth_watch_until", 0)):
                        self._auth_bytes_seen += len(data)
                        self._auth_buf += data
                        if len(self._auth_buf) > 512:
                            self._auth_buf = self._auth_buf[-512:]
                        atext = self._auth_buf.decode(
                            "latin-1", errors="replace").lower()
                        fail = (any(p in atext for p in AUTH_FAIL_PATTERNS)
                                or any(p in atext for p in PASSWORD_PROMPTS))
                        if fail:
                            self.auth_failed = True
                            _log("INFO", "session {} auth failed{}".format(
                                _audit_id(self.id),
                                " [bg]" if self.is_background else ""))
                            # The connect record said result=ok (ssh
                            # spawned); this is the event fail2ban and an
                            # auditor actually need to see brute force
                            # relayed through websh.
                            _access_log_emit(
                                "auth_failed", getattr(self, "client_ip", ""),
                                sid=self.id,
                                target_host=getattr(self, "_host", ""),
                                target_user=getattr(self, "_username", ""))
                            # Append this final chunk so the client sees
                            # *why* (the rejection message + the re-prompt)
                            # before we tear down.
                            with self.buf_lock:
                                self._append_output_locked(data)
                            self._signal()
                            self._auth_buf = b""
                            try:
                                os.kill(self.pid, signal.SIGTERM)
                            except Exception:
                                pass
                            break

                    with self.buf_lock:
                        self._append_output_locked(data)
                    self._signal()

                # Check if child exited. Done under _reap_lock (see
                # _poll_child_exit) so the waitpid + status/flag writes are
                # atomic w.r.t. a concurrent close()->_reap_child: otherwise
                # the pid could be reaped here and recycled by the OS before
                # we record it, and the other thread would SIGTERM a stranger.
                if self._poll_child_exit():
                    break
        finally:
            # Drain remaining PTY data (exit escape sequences, etc.)
            # Narrow catch: poll/os.read on a torn-down fd raises OSError
            # or ValueError; anything else is a real bug we shouldn't hide.
            try:
                for _ in range(PTY_DRAIN_ROUNDS):
                    if _wait_fd(self.master_fd, PTY_DRAIN_INTERVAL):
                        leftover = os.read(self.master_fd, PTY_READ_SIZE)
                        if leftover:
                            self._record("o", leftover)
                            with self.buf_lock:
                                self._append_output_locked(leftover)
                            self._signal()
                        else:
                            break
                    else:
                        break
            except (OSError, ValueError):
                pass

            # Reap the child if we broke out before the inline WNOHANG reap
            # (the auth-fail branch SIGTERMs and breaks, and a fast exit
            # often surfaces as EIO before the inline reap sees it).
            # Otherwise the ssh child lingers as a zombie holding a counted
            # session slot until /api/disconnect or SESSION_TIMEOUT calls
            # close(). It must run BEFORE the exit-255 check below: that
            # check needs the exit status, and when the reap came after
            # it, a rejected key (ssh exits 255 at once, no prompt ever)
            # was reported as "SSH process exited immediately" instead of
            # an authentication failure the user can act on.
            self._reap_child()

            # ssh exit status 255 = anything ssh itself rejected: auth
            # failure, connection refused, host key mismatch, etc. If the
            # output tail contains an auth-shaped phrase, classify as
            # auth_failed so the client can re-prompt for credentials.
            # This complements the inline text scan: the exit-code path
            # is locale-proof, catches key-only auth rejection (which
            # never reaches a "password:" prompt), and is impossible to
            # miss on slow or chatty targets.
            if (not self.auth_failed
                    and self._exit_status is not None
                    and os.WIFEXITED(self._exit_status)
                    and os.WEXITSTATUS(self._exit_status) == 255):
                with self.buf_lock:
                    # The replay log, not output_buf: a reader may already
                    # have drained the latter, taking the tail with it.
                    tail = (getattr(self, "_replay", b"") or self.output_buf)[
                        -2048:].decode("latin-1", errors="replace").lower()
                if any(p in tail for p in AUTH_FAIL_PATTERNS):
                    self.auth_failed = True
                    _log("INFO", "session {} auth failed (exit 255){}".format(
                        _audit_id(self.id),
                        " [bg]" if self.is_background else ""))

            # Append terminal reset so the frontend restores normal screen
            with self.buf_lock:
                self._append_output_locked(TERM_RESET)
                self.alive = False

            # Wake any consumer parked in wait_for_data so it observes
            # alive=False without waiting up to KEEPALIVE_INTERVAL.
            self._signal()
            # The reader owns the recording tail: closing here (after
            # the drain above) captures the session's final output.
            # close()'s _rec_close stays as a backstop for sessions
            # whose reader never ran.
            self._rec_close()

    def _poll_child_exit(self):
        """Non-blocking WNOHANG check for the ssh child's self-exit, run from
        the read loop. The waitpid AND the resulting _exit_status/_child_reaped
        writes happen under _reap_lock so they are atomic with respect to a
        concurrent close()->_reap_child(): once waitpid() reaps the child its
        pid is free for OS recycling, so if the status write happened outside
        the lock _reap_child could observe _exit_status is None / _child_reaped
        False and SIGTERM a recycled (innocent) pid in the gap. Setting
        _child_reaped here also makes the finally's _reap_child() a clean
        no-op. Returns True when the loop should break."""
        with self._reap_lock:
            if self._exit_status is not None or self._child_reaped:
                return True
            try:
                pid, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                # No such child — already reaped elsewhere, or never ours.
                # Mark reaped so _reap_child() won't kill a recycled pid.
                self._child_reaped = True
                return True
            if pid != 0:
                self._exit_status = status
                self._child_reaped = True
                return True
        return False

    def _reap_child(self):
        """Bounded reap of the ssh child: SIGTERM, poll WNOHANG, then
        SIGKILL. Serialized via _reap_lock and a one-shot _child_reaped flag
        so that, across the read-loop thread (this method runs in its finally)
        and the disconnect/cleanup thread (close() calls this too), exactly
        one caller ever issues the kill sequence — a second one could SIGKILL
        a recycled pid. Also skips entirely if the inline WNOHANG reap in
        _read_loop already captured the exit status (normal self-exit)."""
        with self._reap_lock:
            if self._child_reaped or self._exit_status is not None:
                return
            self._child_reaped = True
            try:
                os.kill(self.pid, signal.SIGTERM)
            except Exception:
                pass
            for _ in range(10):
                try:
                    pid, status = os.waitpid(self.pid, os.WNOHANG)
                    if pid != 0:
                        self._exit_status = status
                        return
                except ChildProcessError:
                    return
                time.sleep(0.05)
            try:
                os.kill(self.pid, signal.SIGKILL)
                _, status = os.waitpid(self.pid, 0)
                self._exit_status = status
            except Exception:
                pass

    def _append_output_locked(self, data):
        """Append PTY output to both the legacy drain buffer and the replay
        log. Caller holds buf_lock. Both are bounded; the replay log trims
        with 50% slack so it isn't re-sliced on every chunk. Mutable
        buffers grow in place. Readers take immutable snapshots while
        holding this same lock, never exposing a view to an HTTP worker."""
        self.output_buf += data
        if len(self.output_buf) > OUTPUT_BUF_MAX:
            self.output_buf = self.output_buf[-OUTPUT_BUF_KEEP:]
        if getattr(self, "_replay", None) is None:
            return                         # bare test fixtures
        self._replay += data
        self._replay_end += len(data)
        if len(self._replay) > OUTPUT_REPLAY_BYTES + OUTPUT_REPLAY_BYTES // 2:
            self._replay = self._replay[-OUTPUT_REPLAY_BYTES:]

    def available_since(self, cursor):
        """Bytes retained for a cursor, without copying or consuming any."""
        with self.buf_lock:
            behind = self._replay_end - cursor
            retained = len(self._replay)
            # A cursor ahead of the session restarts at the oldest byte.
            return retained if behind < 0 else min(behind, retained)

    def read_since(self, cursor, max_bytes=None):
        """Cursor read for lossless reconnect: the output from absolute
        offset `cursor` on, WITHOUT consuming it. Returns (data, end,
        lost, reset): `end` is the next cursor; `lost` counts bytes that
        fell out of the replay window before this reader asked for them;
        `reset` means the cursor was not one this session ever issued
        (ahead of its output) and the reader must start over from the
        retained window.

        `max_bytes` optionally bounds one reader's chunk. Its returned
        cursor advances only across those bytes, so a batched reader
        can give each pane a fair share without losing the remainder.

        Cursor readers also clear the legacy drain buffer: it only exists
        for readers without a cursor (older clients), and would otherwise
        sit at its cap for the life of the session."""
        with self.buf_lock:
            end = self._replay_end
            start = end - len(self._replay)
            reset = cursor > end
            if reset:
                cursor = start
            lost = max(0, start - cursor)
            offset = max(cursor, start) - start
            stop = None if max_bytes is None else offset + max_bytes
            with memoryview(self._replay)[offset:stop] as chunk:
                data = chunk.tobytes()
            if max_bytes is not None:
                end = max(cursor, start) + len(data)
            self.output_buf = bytearray()
        if data:
            self.last_activity = time.time()
        return data, end, lost, reset

    def read(self):
        """Return and clear buffered output."""
        with self.buf_lock:
            data = bytes(self.output_buf)
            self.output_buf = bytearray()
        # Only count non-empty reads as activity. Long-poll calls read()
        # in a tight loop, so bumping on every call would freshen
        # last_activity ~100×/s and defeat the server-side idle timeout.
        if data:
            self.last_activity = time.time()
        return data

    # ── Cross-thread signalling / wait ──────────────────────────────

    def _signal(self):
        """Wake any consumer thread blocked in wait_for_data(). Setting
        an already-set Event is a no-op, so wakeups coalesce naturally.
        Event.set() does not raise. Parked waiters additionally get one
        byte on their per-wait wake socket so they return from a single
        blocking select; a full pipe / closed peer is irrelevant (any
        readable byte means wake, and the waiter is tearing down)."""
        ev = self._data_event
        if ev is None:
            return
        ev.set()
        waiters = getattr(self, "_waiters", None)
        if not waiters:
            return
        # Send UNDER the lock: the waiter's finally discards its socket
        # under the same lock before closing it, so a send can never
        # overlap a close — without this, a send racing the close could
        # in principle hit a recycled fd number (send is non-blocking,
        # so the hold time is bounded).
        with self._waiters_lock:
            for w in list(waiters):
                try:
                    w.send(b"x")
                except (OSError, ValueError):
                    pass

    # Slice length for the interleaved short-wait loop in wait_for_data.
    # The Event itself wakes within microseconds of _signal(); the slice
    # only bounds the *FIN-detection* latency, since the client socket
    # isn't selectable through Event.wait. 20 ms keeps disconnect
    # detection well below human perception while remaining far cheaper
    # than the previous 50 Hz busy-poll baseline (which empirical
    # measurement showed was acceptable for the FIN path).
    _WAIT_SLICE = 0.02

    def wait_for_data(self, client_socket, timeout, selector=None):
        """Block up to `timeout` seconds. Returns when:
          - new PTY data has been signaled (Event set), OR
          - the client socket is readable (FIN, or peer-side bytes —
            caller distinguishes via Handler._client_gone()), OR
          - the timeout elapses (caller decides keepalive vs deadline).
        Returns nothing; caller re-checks state via session.read() and
        Handler._client_gone().

        Implementation: threading.Event isn't selectable, so we can't
        kernel-multiplex the data-event with the client socket the way
        the previous os.pipe()-backed version did. Instead we interleave
        short Event.wait slices (20 ms) with non-blocking selector polls
        for the socket. Wake-on-data is still instant (Event.wait
        returns from set() in microseconds); FIN detection is bounded by
        one slice (~20 ms), which is dramatically faster than the old
        50 Hz POLL_INTERVAL busy-poll and matches what empirical review
        deemed UX-imperceptible.

        `selector` is optional. If provided, the caller owns it and is
        expected to have client_socket registered (see
        Handler._build_session_selector); we use selector.select(0) for
        a non-blocking readiness peek between Event waits. When None,
        we run pure Event-only waits (no FIN fast-path)."""
        if timeout <= 0:
            return
        ev = self._data_event
        if ev is None:
            # Tests bypassing __init__ may strip this — preserve a
            # graceful fallback that lets the caller's loop tick.
            time.sleep(min(timeout, POLL_INTERVAL))
            return
        # Drain any pre-existing signal first: matches the old contract
        # where a signal that arrived before the wait still wakes it.
        if ev.is_set():
            ev.clear()
            return
        waiters = getattr(self, "_waiters", None)
        if waiters is not None:
            # Parked path: one blocking select on (wake socket, client
            # socket) for the whole timeout — zero wakeups while idle,
            # vs 50/second in the slice loop below. The socketpair is
            # PER WAIT: registered under the lock, discarded under
            # the same lock before closing (and _signal sends under it
            # too), so nothing outlives the wait and a signal can never
            # touch a closed/recycled fd. The Event stays as the state
            # carrier.
            try:
                wake_r, wake_w = socket.socketpair()
            except OSError:
                wake_r = wake_w = None   # fd exhaustion: slice fallback
            if wake_r is not None:
                sel = None
                try:
                    wake_r.setblocking(False)
                    wake_w.setblocking(False)
                    with self._waiters_lock:
                        waiters.add(wake_w)
                    # A signal may have landed between the is_set()
                    # check above and our registration — it would have
                    # missed our wake socket. Re-check.
                    if ev.is_set():
                        ev.clear()
                        return
                    try:
                        sel = selectors.DefaultSelector()
                    except OSError:
                        # epoll-fd exhaustion: fall through to the slice
                        # loop below (the finally cleans the pair up).
                        sel = None
                    if sel is None:
                        wake_r_failed = True
                    else:
                        wake_r_failed = False
                        sel.register(wake_r, selectors.EVENT_READ)
                    if not wake_r_failed:
                        if client_socket is not None:
                            try:
                                sel.register(client_socket,
                                             selectors.EVENT_READ)
                            except (KeyError, ValueError, OSError):
                                pass
                        sel.select(timeout)
                        if ev.is_set():
                            ev.clear()
                        return
                finally:
                    with self._waiters_lock:
                        waiters.discard(wake_w)
                    if sel is not None:
                        try:
                            sel.close()
                        except Exception:
                            pass
                    for sock in (wake_r, wake_w):
                        try:
                            sock.close()
                        except Exception:
                            pass

        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            # Non-blocking peek at the client socket so a peer FIN
            # doesn't have to wait for the next slice boundary if it
            # arrived while we were running.
            if selector is not None:
                try:
                    events = selector.select(0)
                except (OSError, ValueError, RuntimeError):
                    # Selector died mid-flight (session teardown).
                    # Keep ticking via a short sleep instead of
                    # spinning at selector-error rate.
                    time.sleep(min(remaining, 0.05))
                    return
                if events:
                    return
            slice_timeout = min(self._WAIT_SLICE, remaining)
            if ev.wait(slice_timeout):
                ev.clear()
                return

    # ── Output helpers (unread / write / resize) ────────────────────

    def unread(self, data):
        """Push bytes back to the front of the output buffer.

        Used when a reader (SSE _stream / long-poll) drained the buffer
        but couldn't deliver the bytes to the client (BrokenPipe). The
        next reader picks them up instead of losing them. Keeping order:
        prepend, since unread bytes are older than anything that arrived
        in the meantime.

        Same OUTPUT_BUF_MAX truncation as the PTY-reader path: if a
        large unread combined with fresh PTY output would push us over
        the cap, drop the oldest bytes. This matches the existing
        'keep the recent terminal state' policy."""
        if not data:
            return
        with self.buf_lock:
            self.output_buf = bytearray(data) + self.output_buf
            if len(self.output_buf) > OUTPUT_BUF_MAX:
                self.output_buf = self.output_buf[-OUTPUT_BUF_KEEP:]
        # Wake any consumer parked in wait_for_data so unread bytes get
        # delivered immediately instead of waiting for the next PTY
        # signal or the keepalive deadline. In the current code paths
        # the next consumer always reads on entry so this is defensive
        # consistency with _read_loop, but it makes the contract simpler
        # to reason about: any output_buf mutation that produces bytes
        # to deliver also signals.
        self._signal()

    def _more_output_soon(self):
        """True if the PTY produces more output within
        PASSWORD_PROMPT_QUIET_SECONDS. Used only while a prompt-shaped
        line is on screen: a real prompt is followed by silence, a banner
        by more banner. Nothing is read here - the loop picks it up."""
        try:
            return _wait_fd(self.master_fd, PASSWORD_PROMPT_QUIET_SECONDS)
        except (ValueError, OSError):
            return True

    def _disarm_password(self, why):
        """Forget the stored password without ever typing it. See
        PASSWORD_ARM_MAX_BYTES."""
        if self._password is None:
            return
        self._password = None
        self._pw_buf = b""
        _log("INFO", "session {} password auto-type disarmed: {}".format(
            _audit_id(self.id), why))

    def _send_password(self):
        # A keystroke can disarm the password while _more_output_soon
        # waits. Check again under the same lock as the keystroke.
        with self._write_lock:
            if not self._password or self._password_sent or not self.alive:
                return
            if time.time() - self._pw_armed_at > PASSWORD_ARM_MAX_SECONDS:
                self._disarm_password("no prompt within the auth window")
                return
            if not self._write_pty_locked((self._password + "\n").encode(),
                                          time.monotonic() + PTY_WRITE_TIMEOUT):
                self._password = None
                return
            _log("INFO", "session {} auto-typed password{}".format(
                _audit_id(self.id), " [bg]" if self.is_background else ""))
            self._password_sent = True
            self._password = None
            self._pw_buf = b""
            self._auth_watch_until = time.time() + AUTH_FAIL_WINDOW_SECONDS

    def _write_pty_locked(self, data, deadline):
        """One ordered, bounded PTY write. A positive short write commits
        that many bytes. Never rewind, even on a later error."""
        try:
            fd = self.master_fd
            if fd < 0:
                raise OSError("closed PTY")
            # A blocking write of a large paste can sleep indefinitely
            # after POLLOUT. Use nonblocking writes, polling only if the
            # buffer fills. Short waits let a concurrent close stop us.
            if data and not self._nonblocking:
                os.set_blocking(fd, False)
                self._nonblocking = True
            remaining = memoryview(data)
            stall = time.monotonic() + PTY_WRITE_TIMEOUT
            while remaining:
                wait = min(deadline, stall) - time.monotonic()
                if wait <= 0 or not self.alive:
                    raise TimeoutError("PTY write interrupted")
                try:
                    n = os.write(fd, remaining)
                except BlockingIOError:
                    _wait_fd(fd, min(wait, 0.25), write=True)
                    continue
                except InterruptedError:
                    continue
                if n <= 0:
                    raise OSError("PTY write made no progress")
                remaining = remaining[n:]
                stall = time.monotonic() + PTY_WRITE_TIMEOUT
            return True
        except OSError:
            # Keep draining output but never append a later batch to
            # an unknown command prefix, including from cached clients.
            self.alive = False
            return False

    def write(self, data):
        """Send a complete input batch to SSH before acknowledging it."""
        # Allow a progressing paste to outlast the stall timeout. The
        # browser grants 10 s plus 1 s per 20,000 UTF-16 code units.
        # Even three UTF-8 bytes per unit fit within that overall limit.
        deadline = time.monotonic() + 8.0 + len(data) / 65536
        if not self._write_lock.acquire(timeout=PTY_WRITE_TIMEOUT):
            return False
        try:
            if not self.alive or time.monotonic() >= deadline:
                return False
            return self._write_input_locked(data, deadline)
        finally:
            self._write_lock.release()

    def _write_input_locked(self, data, deadline):
        # A real keystroke means the user is at a shell (or answering the
        # prompt themselves): whatever ssh prints from now on is not its
        # own login prompt, so the auto-typer must not fire on it.
        if (getattr(self, "_password", None) and not self._password_sent
                and data.strip(b"\r\n\t ")):
            self._disarm_password("user input")
        # ...and once they type, what the remote prints is the answer to
        # THEIR command: "Permission denied" from `ls /root` is not ssh
        # rejecting the password we typed.
        if getattr(self, "_auth_watch_until", 0) and data.strip(b"\r\n\t "):
            self._auth_watch_until = 0
        self.last_activity = time.time()
        # Input recording (keystrokes — which include passwords typed at
        # prompts inside the session) is hard-disabled; see WEBSH_RECORD_INPUT.
        # The 'i' event is never written — recording is output-only.
        return self._write_pty_locked(data, deadline)

    def _lat_window(self):
        w = self._lat
        if w is None:
            with _lat_create_lock:
                w = self._lat
                if w is None:
                    w = self._lat = _LatWindow()
        return w

    def lat_before_write(self):
        """Called just BEFORE an input batch goes to the PTY: the first
        write not yet followed by output starts the `pty` clock here.
        Not after the write - a fast echo can be read by the reader
        thread before os.write() returns, and the clock would then wait
        for the NEXT output and book it to this key. Under the window's
        lock, which lat_note_output takes too."""
        w = self._lat_window()
        now = time.monotonic()
        with w.lock:
            if (not self._lat_wait
                    or now - self._lat_wait > LAT_ECHO_WINDOW):
                self._lat_wait = now

    def lat_note_input(self, t_recv, t_written):
        """One input batch reached the PTY: `srv` is how long the handler
        took to get it there (monotonic seconds)."""
        w = self._lat_window()
        with w.lock:
            w.n += 1
            ms = (t_written - t_recv) * 1000.0
            _lat_add(w.srv, w.n, ms)
            if ms > w.srv_max:
                w.srv_max = ms

    def lat_note_output(self):
        """The PTY produced output after an input: one `pty` sample, if
        it came within LAT_ECHO_WINDOW (else the input had no echo)."""
        w = self._lat
        if w is None:
            self._lat_wait = 0.0
            return
        with w.lock:
            # The time is read under the lock: read before it, a clock
            # started meanwhile by lat_before_write would look negative.
            dt = time.monotonic() - self._lat_wait
            self._lat_wait = 0.0
            if 0 <= dt <= LAT_ECHO_WINDOW:
                w.pty_n += 1
                ms = dt * 1000.0
                _lat_add(w.pty, w.pty_n, ms)
                if ms > w.pty_max:
                    w.pty_max = ms

    def resize(self, cols, rows):
        self.last_activity = time.time()
        self._record("r", "%dx%d" % (cols, rows))
        # Pin the fd through ioctl without waiting behind a long paste.
        # Only close() needs to exclude both operations at once.
        with self._resize_lock:
            self._set_winsize(cols, rows)

    # ── Persistent tmux (terminate / capture / push options) ────────

    def terminate_remote_tmux(self):
        """Kill the remote tmux session deterministically.

        Primary path: open a second ssh on the same ControlMaster socket
        and run `tmux kill-session` directly on the target. This is
        prefix-agnostic (doesn't care what the user's tmux prefix is or
        whether they're inside vim), reuses the existing authentication
        (no password re-prompt), and completes in one round trip.

        Fallback path: if the control socket isn't ready (master still
        authenticating) or the side-channel ssh fails, poke the PTY
        directly — first the default Ctrl-B prefix, then a Ctrl-C
        followed by a shell-level `tmux kill-session`. This is only
        best-effort (misses on non-default prefix + foreground editor),
        but retained as a safety net.

        Safe to call on non-persistent sessions: it's a no-op.
        """
        if not self.persistent or not self.slot_id:
            return
        target_name = "websh-" + self.slot_id

        # Primary: ControlMaster side-channel.
        if (self._control_path and os.path.exists(self._control_path)
                and self._host and self._username):
            try:
                result = subprocess.run(
                    ["ssh",
                     "-o", "ControlPath=" + self._control_path,
                     "-o", "BatchMode=yes",
                     "-o", "ConnectTimeout=3",
                     "-p", str(self._port),
                     "-l", self._username,
                     "--", self._host,
                     self.tmux_cmd, "kill-session", "-t", target_name],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
                if result.returncode == 0:
                    _log("INFO", "session {} tmux kill-session {} via mux ok"
                         .format(_audit_id(self.id), target_name))
                    return
            except (OSError, subprocess.SubprocessError):
                pass

        # Fallback: poke the PTY if the master is still alive.
        if not self.alive or self.master_fd < 0:
            return
        target = target_name.encode()
        if self.write(b"\x02:kill-session -t " + target + b"\r"):
            time.sleep(0.4)
            if self.write(b"\x03tmux kill-session -t " + target + b"\r"):
                time.sleep(0.4)

    # ── ControlMaster side-channel plumbing ─────────────────────────
    #
    # Every side-channel operation (tmux capture/options, file transfer,
    # ls) runs a one-shot command over the existing ControlMaster socket
    # with the same ssh argv. Build it in exactly one place so a future
    # option change can't silently miss one of the seven call sites.
    # terminate_remote_tmux is deliberately NOT on this helper: it
    # re-dials with -p/-l/ConnectTimeout because its socket may belong
    # to a master that is still authenticating.

    def _mux_ready(self):
        """True when the ControlMaster socket exists and can be dialed."""
        return bool(self._control_path) and os.path.exists(self._control_path)

    def _mux_argv(self, remote_cmd):
        """argv for a one-shot remote command over the ControlMaster.

        sshd hands the command string to the remote user's LOGIN shell,
        which may be zsh, fish or csh. Every snippet here is POSIX sh, and
        under zsh's default NOMATCH the listing's `for f in * .[!.]* ..?*`
        aborted with "no matches found: ..?*" whenever one pattern matched
        nothing - i.e. almost always - so the file browser could not list
        any directory for a zsh user (the macOS default). Running it as
        `exec sh -c '<snippet>'` makes the login shell parse one quoted
        word and nothing else; the snippet itself always runs in sh."""
        return [
            "ssh", "-T",
            "-o", "BatchMode=yes",
            "-o", "ControlPath=" + self._control_path,
            "--", self._host, "exec sh -c " + shlex.quote(remote_cmd),
        ]

    def _mux_run(self, remote_cmd, timeout, timeout_msg,
                 err_prefix="ssh error: "):
        """subprocess.run a remote command over the ControlMaster with
        the shared timeout/exception handling. Returns (CompletedProcess,
        None) on spawn success — the caller still interprets returncode/
        stdout/stderr, which genuinely differ per operation — or
        (None, error_string)."""
        try:
            proc = subprocess.run(self._mux_argv(remote_cmd),
                                  capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None, timeout_msg
        except Exception as e:
            # `or repr(e)` keeps the error truthy even for the rare
            # exception with an empty str() — callers branch on `if err:`.
            return None, err_prefix + (str(e) or repr(e))
        return proc, None

    def resumed_tmux(self, previous):
        """Verify where keys held across a lost SSH session would go."""
        if (not self.alive or not self.persistent or not self.slot_id
                or not self.tmux_attach or not self._mux_ready()
                or not isinstance(previous, str)
                or not re.fullmatch(r"[0-9a-f]{32}", previous)):
            return False
        # One read over the authenticated side channel, never a probe
        # typed into the shell or the foreground program. '=name:' gives
        # display-message the active pane of this exact session.
        fmt = ("#{@websh_previous} #{@websh_current} "
               "#{session_id} #{pane_id} #{pane_pid} #{pane_dead}")
        query = (self.tmux_cmd + " display-message -p -t " +
                 shlex.quote("=websh-" + self.slot_id + ":") + " " + shlex.quote(fmt))
        proc, err = self._mux_run(query, 4, "tmux identity lookup timeout")
        if err or proc.returncode:
            return False
        fields = proc.stdout.decode("ascii", "replace").split()
        if len(fields) != 12 or fields[-1] != "0":
            return False
        identity = fields[8:11]
        return (self.alive and fields[:4] == [previous] + identity
                and fields[4:8] == [self.tmux_attach] + identity
                and bool(re.fullmatch(r"\$[0-9]+ %[0-9]+ [1-9][0-9]*", " ".join(identity))))

    def tmux_capture(self):
        """Capture the full tmux pane buffer (scrollback + visible) over
        the ControlMaster channel. Only meaningful for persistent
        sessions — xterm.js can't see tmux's own scrollback. Returns
        (bytes, error)."""
        if not self.persistent or not self.slot_id:
            return None, "not a persistent session"
        if not self._mux_ready():
            return None, "control socket not ready"
        # `-S -<N>` reads the most recent N lines of history (was `-S -`,
        # the whole history, which on a 10M-line scrollback buffers
        # hundreds of MB into server RAM); `-J` joins lines that tmux had
        # wrapped to fit the pane width, `-p` prints to stdout. tmux_cmd
        # and slot_id are pre-validated regex-restricted strings, safe to
        # inline.
        tname = "websh-" + self.slot_id
        remote_cmd = (self.tmux_cmd + " capture-pane -p -J -S -" +
                      str(MAX_TMUX_CAPTURE_LINES) + " -t " + tname)
        proc = None
        try:
            proc = subprocess.Popen(
                self._mux_argv(remote_cmd), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            return _tmux_capture_tail(proc, MAX_TMUX_CAPTURE_BYTES, 30)
        except subprocess.TimeoutExpired:
            return None, "tmux capture timeout"
        except Exception as e:
            return None, "ssh error: " + (str(e) or repr(e))
        finally:
            if proc is not None:
                if proc.returncode is None:
                    _kill_reap(proc)
                proc.stdout.close()
                proc.stderr.close()

    def reset_mouse_reporting(self, *, stale_only=False):
        """Recover a pane left in application mouse mode.

        Write terminal OUTPUT, never send-keys/input: the shell's partial
        command and the pane's screen/history must remain untouched.
        Only mouse modes change; focus and bracketed paste stay as-is.
        For automatic checks, (False, "") means leave the pane alone.
        """
        if not self.persistent or not self.slot_id:
            return False, "not a persistent session"
        if not self.alive or not self._mux_ready():
            return False, "control socket not ready"
        name = "websh-" + self.slot_id
        # The trailing ':' gives this exact session a pane context.
        # '=name' alone can succeed with an empty display-message result.
        fmt = "#{pane_id} #{pane_tty}"
        if stale_only:
            # mouse_all_flag is DEC 1003 (motion even without a button).
            # mouse_any_flag would also match ordinary clicks and drags.
            fmt += (" #{pane_pid} #{pane_current_command} #{mouse_all_flag}"
                    " #{alternate_on} #{pane_in_mode} #{pane_dead}")
        query = (self.tmux_cmd + " display-message -p -t " +
                 shlex.quote("=" + name + ":") + " " + shlex.quote(fmt))
        proc, err = self._mux_run(query, 10, "mouse reset lookup timeout")
        if err:
            return False, err
        if proc.returncode != 0:
            return False, "could not resolve the tmux pane"
        fields = proc.stdout.decode("utf-8", "replace").strip().split()
        guard = ""
        if stale_only:
            # Unknown formats on old tmux, copy mode, an alternate screen
            # or a running program must all leave mouse handling alone.
            if (len(fields) != 8 or fields[4:] != ["1", "0", "0", "0"]
                    or not re.fullmatch(r"[1-9][0-9]*", fields[2])
                    or fields[3] not in ("bash", "zsh", "fish", "ksh", "dash", "sh")):
                return False, ""
            pid, shell = fields[2:4]
            # pane_current_command can fall back to the login shell.
            # Verify that the pane's original process is itself a shell
            # and still owns the foreground process group before opening
            # the tty. If ps cannot tell, skip the repair.
            guard = ("set -f; fg=$(ps -p " + pid + " -o pgid= -o tpgid= -o comm=) "
                     '&& set -- $fg && [ "$#:$1:$2:$3" = ' +
                     shlex.quote("3:" + pid + ":" + pid + ":" + shell) +
                     " ] || exit 3; ")
            # Check the active pane in the exact session again, including
            # its ID, tty, process, foreground command and terminal modes.
            recheck = query
            expected = " ".join(fields)
            fields = fields[:2]
        if (len(fields) != 2 or not re.fullmatch(r"%[0-9]+", fields[0])
                or not re.fullmatch(r"/dev/(?:pts/[0-9]+|tty[A-Za-z0-9]+)",
                                    fields[1])):
            return False, "invalid tmux pane terminal"
        pane, tty = fields
        # Pin the open tty BEFORE revalidating the stable pane ID. A
        # removed pane's path can be reused; the open fd cannot retarget.
        # The second lookup must not follow a newly active neighbour.
        if not stale_only:
            recheck = (self.tmux_cmd + " display-message -p -t " +
                       shlex.quote(pane) + " '#{session_name} #{pane_tty}'")
            expected = name + " " + tty
        command = (guard + "[ -c " + shlex.quote(tty) + " ] && exec 3>" +
                   shlex.quote(tty) + " && current=$(" + recheck +
                   ') && [ "$current" = ' + shlex.quote(expected) + " ] && "
                   "printf '\\033[?9;1000;1001;1002;1003;1005;1006;1015;1016l' >&3")
        proc, err = self._mux_run(command, 10, "mouse reset timeout")
        if err:
            return False, err
        if stale_only and proc.returncode == 3:
            return False, ""
        if proc.returncode != 0:
            return False, "could not reset mouse reporting for the tmux pane"
        return True, ""

    def push_tmux_options(self, options):
        """Apply per-session tmux options live, without typing into the
        foreground PTY. Runs `tmux set -g …` over the ControlMaster
        side-channel so the change can't bleed into a running editor /
        pager occupying the user's shell. `options` is a list of
        (opt, val) tuples already validated against the same allow-list
        used at connect time. Returns (ok, error)."""
        if not self.persistent or not self.slot_id:
            return False, "not a persistent session"
        if not self._mux_ready():
            return False, "control socket not ready"
        if not options:
            return True, ""
        # Each opt/val pair has been pre-validated, so direct
        # interpolation is safe. Chained via tmux's own `\;` separator
        # so the whole batch hits a *single* tmux invocation on the
        # target — same shape as `_build_remote_command` uses at
        # connect time.
        parts = ["set -g " + opt + " " + val for opt, val in options]
        remote_cmd = self.tmux_cmd + " " + " \\; ".join(parts)
        proc, err = self._mux_run(remote_cmd, 10, "tmux set timeout")
        if err:
            return False, err
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip()[:300]
            return False, "tmux exit %d: %s" % (proc.returncode, err)
        return True, ""

    # ── File transfer (ControlMaster side-channel) ──────────────────

    # Chunked upload: a piece that does not start where the file on the
    # remote host ends is refused with this exit status, and the actual
    # size is printed, so the client resumes from there. Concurrent
    # retries can both pass that size check: positional writes keep their
    # identical bytes at the same offset instead of appending them twice.
    UPLOAD_EXIT_OFFSET = 7

    def upload_file(self, rel_path, body_stream, length,
                    timeout=UPLOAD_TIMEOUT, offset=None):
        """Stream `length` bytes from body_stream into $HOME/<rel_path> on the
        remote host, riding on the existing ControlMaster channel — so no
        re-auth and no PTY overhead. Returns (ok, error).

        offset=None writes the whole file in one go (older clients).
        A chunk writes at `offset` only if the file is exactly that long
        (an absent file counts as empty), otherwise (False, "offset
        mismatch size=<n>"). Chunked uploads use a unique path per file;
        a repeated first piece must never truncate later pieces."""
        if not self.alive:
            return False, "session is dead"
        if not self._mux_ready():
            return False, "control socket not ready"

        # rel_path is base64-encoded and decoded inside the remote shell so
        # it can never be parsed as shell metacharacters even if we got it
        # wrong upstream.
        b64name = base64.b64encode(
            rel_path.encode("utf-8")).decode("ascii")
        if offset is None:
            body = 'cat > "$HOME/$n"'
        else:
            # $(( )) strips the leading blanks some `wc` print, which
            # `test -eq` would reject.
            # Use portable dd rather than append: two requests may both
            # pass the size check before either writes. Retries carry
            # bytes from the same immutable file, so overlapping writes
            # at fixed positions are safe, including a delayed offset 0.
            # An unaligned seek consumes at most 4095 bytes with bs=1
            # before switching to 4 KiB blocks. The first dd cannot read
            # ahead into the second one's input; && preserves failures.
            block = 4096
            prefix = (-offset) % block
            write = ('dd of="$HOME/$n" bs=%d seek=%d conv=notrunc'
                     % (block, (offset + prefix) // block))
            if prefix:
                write = ('dd of="$HOME/$n" bs=1 count=%d seek=%d '
                         'conv=notrunc && ' % (prefix, offset)) + write
            body = ('sz=0; [ -e "$HOME/$n" ] && sz=$(( $(wc -c < "$HOME/$n") )); '
                    '[ "$sz" -eq %d ] || { echo "$sz"; exit %d; }; '
                    % (offset, self.UPLOAD_EXIT_OFFSET)) + write
        remote_cmd = _sh_b64('n', b64name) + ' && ' + body

        proc = subprocess.Popen(
            self._mux_argv(remote_cmd),
            stdin=subprocess.PIPE,
            # `cat >` produces no stdout except the size a refused chunk
            # reports; the pipe is tiny and read after exit. stderr is
            # kept (for the "ssh exit N: <msg>" error below) but MUST be
            # drained while we write stdin — see _drain below.
            stdout=subprocess.PIPE if offset is not None else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        # Drain ssh's stderr concurrently. Otherwise a >~64 KB stderr burst
        # (host-key/banner/MOTD warnings, or a remote `cat` error such as
        # "No space left on device") fills the pipe, ssh blocks on the write,
        # stops reading our stdin, and proc.stdin.write() below deadlocks.
        # We keep at most 64 KB of the text for the error message but keep
        # reading to EOF so the pipe never backs up.
        def _drain_pipe(pipe, buf, cap):
            # Read to EOF, keeping at most `cap` bytes.
            kept = 0
            try:
                while True:
                    chunk = pipe.read(4096)
                    if not chunk:
                        break
                    if kept < cap:
                        buf.append(chunk)
                        kept += len(chunk)
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        _err_buf = []
        _drain = Thread(target=_drain_pipe, args=(proc.stderr, _err_buf, 65536),
                        daemon=True)
        _drain.start()
        _out_buf = []
        _drain_out = None
        if proc.stdout is not None:
            _drain_out = Thread(target=_drain_pipe, args=(proc.stdout, _out_buf, 4096),
                                daemon=True)
            _drain_out.start()

        def _refused():
            # The size the remote printed before refusing the piece.
            _drain.join(timeout=5)
            if _drain_out is not None:
                _drain_out.join(timeout=5)
            out = b"".join(_out_buf).decode("ascii", "replace").strip()
            try:
                size = int(out.split()[0])
            except (ValueError, IndexError):
                size = -1
            return False, "offset mismatch size=%d" % size

        BUF = 256 * 1024
        remaining = length
        chunk = b""
        deadline = time.time() + max(60, timeout)
        in_fd = proc.stdin.fileno()
        # Non-blocking so a write never sleeps past the poll() below:
        # a blocking pipe write of a 256 KB chunk only returns once ALL
        # of it fits, whatever poll() said about the first 4 KB.
        os.set_blocking(in_fd, False)
        try:
            while remaining > 0:
                if time.time() > deadline:
                    raise IOError("upload timeout")
                chunk = body_stream.read(min(BUF, remaining))
                if not chunk:
                    break
                # Raw writes gated by poll(): the buffered
                # proc.stdin.write() blocked without bound once the remote
                # stopped reading, so the deadline above (checked only at
                # the top of the loop) never fired.
                view = memoryview(chunk)
                while view:
                    if not _wait_fd(in_fd, min(TRANSFER_IDLE_TIMEOUT,
                                               max(0.0, deadline - time.time())),
                                    write=True):
                        raise IOError("upload stalled: remote stopped reading")
                    try:
                        n = os.write(in_fd, view)
                    except BlockingIOError:
                        continue
                    view = view[n:]
                remaining -= len(chunk)
                # Multi-GB uploads can outlast SESSION_TIMEOUT; without
                # this stamp the cleanup loop would close the master
                # mid-stream and the side-channel ssh would die with it.
                self.last_activity = time.time()
            try:
                proc.stdin.close()
            except Exception:
                pass
        except Exception as e:
            # Close our write end too (the success path does; the error
            # path must as well, or the BufferedWriter fd lingers until GC).
            try:
                proc.stdin.close()
            except Exception:
                pass
            if offset is not None and isinstance(e, (BrokenPipeError, ConnectionResetError)):
                # A refused piece: the remote exited before reading stdin.
                # Swallow the rest of the body first, so the reply goes
                # out on a request that was received whole (a proxy that
                # is still sending the body may otherwise drop the 409).
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                if proc.returncode == self.UPLOAD_EXIT_OFFSET:
                    left = remaining - len(chunk)   # the chunk itself was read already
                    end = time.time() + 30
                    while left > 0 and time.time() < end:
                        piece = body_stream.read(min(BUF, left))
                        if not piece:
                            break
                        left -= len(piece)
                    return _refused()
            _kill_reap(proc)
            _drain.join(timeout=5)
            # A torn-down stdin pipe (BrokenPipe/ConnectionReset) means the
            # remote `cat >` already died (e.g. "No space left on device")
            # and ssh tore the pipe down before we finished writing — so the
            # *useful* cause is in the drained stderr, not "[Errno 32] Broken
            # pipe". Surface its tail in that case only. A purely-local
            # failure (upload timeout, body read error) keeps the generic
            # message even if ssh happened to print a banner to stderr, so we
            # never misattribute a local cause to the remote.
            remote = b"".join(_err_buf).decode("utf-8", "replace").strip()
            if remote and isinstance(e, (BrokenPipeError, ConnectionResetError)):
                return False, "stream error: %s (remote: %s)" % (
                    str(e), remote[:300])
            return False, "stream error: " + str(e)

        try:
            proc.wait(timeout=max(60, timeout))
        except subprocess.TimeoutExpired:
            _kill_reap(proc)
            _drain.join(timeout=5)
            return False, "ssh side-channel timeout"

        # proc has exited, so stderr is at EOF and the drain thread is
        # finishing; join it to collect the captured text.
        _drain.join(timeout=5)
        if _drain_out is not None:
            _drain_out.join(timeout=5)
        if proc.returncode == self.UPLOAD_EXIT_OFFSET and offset is not None:
            return _refused()
        if proc.returncode != 0:
            msg = b"".join(_err_buf).decode("utf-8", "replace").strip()[:300]
            return False, "ssh exit %d: %s" % (proc.returncode, msg)
        if remaining > 0:
            return False, "client sent fewer bytes than Content-Length"
        return True, ""

    def finalize_upload(self, tmp_name, final_name, dest_dir=None, *, home=False):
        """Move $HOME/<tmp_name> into a directory on the remote host
        with auto-increment-on-conflict — without typing into the
        foreground PTY.

        A validated absolute dest_dir or home=True works on any pane.
        With neither, resolve the foreground pane's current directory
        through tmux, retaining the non-persistent reply for old clients.

        Returns (ok, final_path_or_error)."""
        if not home and dest_dir is None and (not self.persistent or not self.slot_id):
            return False, "non-persistent"
        if _ambiguous_file_path(dest_dir) or _ambiguous_file_path(final_name):
            return False, _UNADDRESSABLE_NAME
        if not self._mux_ready():
            return False, "control socket not ready"

        # Both names are base64-encoded in case the user picked a file
        # name with shell metacharacters / newlines / unicode. The
        # decoded values land in shell vars and never touch the parser.
        b_tmp = base64.b64encode(tmp_name.encode("utf-8")).decode("ascii")
        b_final = base64.b64encode(final_name.encode("utf-8")).decode("ascii")

        if home:
            cwd_expr = 'cwd="$HOME"; '
        elif dest_dir is not None:
            # The caller named the directory: decode it into $cwd the same
            # way as every other name, so a directory with spaces, quotes
            # or a newline in it is never parsed as shell syntax.
            b_dir = base64.b64encode(dest_dir.encode("utf-8")).decode("ascii")
            cwd_expr = _sh_b64('c', b_dir) + '; cwd="$c"; '
        else:
            cwd_expr = self.pane_cwd_expr() + 'cwd="${D:-$HOME}"; '

        # Prepare the file on the destination filesystem. Linking into "."
        # publishes the staging file's basename with one no-replace syscall,
        # including when the destination exists as a directory or dangling
        # symlink. The original is kept until publication succeeds.
        remote_cmd = (
            _sh_b64('t', b_tmp) + '; ' + _sh_b64('f', b_final) + '; ' +
            cwd_expr +
            '[ -d "$cwd" ] || exit 3; cd -- "$cwd" || exit 4; '
            't="$HOME/$t"; [ -f "$t" ] && [ ! -L "$t" ] || exit 5; '
            'stage=$(mktemp -d ./.websh-place.XXXXXXXX) || exit 5; '
            "old=$f; trap 'rm -f -- \"$stage/$old\" \"$stage/$f\"; rmdir -- \"$stage\"' EXIT; "
            'ln -- "$t" "$stage/$f" 2>/dev/null || cp -p -- "$t" "$stage/$f" || exit 5; '
            'o=$f; b=${f%.*}; e=${f##*.}; n=0; '
            'while [ -e "./$f" ] || [ -L "./$f" ] || ! ln -- "$stage/$f" . 2>/dev/null; do '
              # Some destination filesystems support only ordinary files.
              # Reserve a regular entry with exclusive creation and rename
              # our same-filesystem staging file over our own reservation.
              'if [ ! -e "./$f" ] && [ ! -L "./$f" ]; then '
                'marker="$stage/.missing"; [ "$f" != .missing ] || marker="$stage/.missing2"; '
                'if ln -s -- "$marker/$f" . 2>/dev/null || '
                  '{ [ ! -e "./$f" ] && [ ! -L "./$f" ] && (set -C; : > "./$f") 2>/dev/null; }; then '
                  'mv -f -- "$stage/$f" "./$f" || { rm -- "./$f"; exit 5; }; break; fi; '
                '[ -e "./$f" ] || [ -L "./$f" ] || exit 5; fi; '
              'old=$f; n=$((n+1)); '
              'if [ "$b.$e" = "$o" ]; then f="$b($n).$e"; else f="$o($n)"; fi; '
              'mv -- "$stage/$old" "$stage/$f" || exit 5; '
            'done; rm -- "$t" || exit 5; printf %s "$cwd/$f"'
        )
        proc, err = self._mux_run(remote_cmd, UPLOAD_TIMEOUT, "finalize timeout")
        if err:
            return False, err
        if proc.returncode == 3:
            return False, "no such file or directory"
        if proc.returncode == 4:
            return False, _remote_errno_text(proc.stderr, "permission denied")
        if proc.returncode == 5:
            # mv's own message carries the errno (busybox and coreutils
            # both), so the user sees "Permission denied" / "Read-only
            # file system" rather than an exit code.
            return False, _remote_errno_text(proc.stderr, "move failed")
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip()[:300]
            return False, "finalize exit %d: %s" % (proc.returncode, err)
        return True, proc.stdout.decode("utf-8", "replace")

    def remove_remote_tmp(self, rel_path):
        """Best-effort delete $HOME/<rel_path> over the ControlMaster
        side-channel. Used to clean up a partial / staged upload that
        the user cancelled — keystroke-free, so no risk of poking a
        running editor in the foreground PTY. Idempotent. rel_path
        must come from the caller's path validator."""
        if not self._mux_ready():
            return False, "control socket not ready"
        b = base64.b64encode(rel_path.encode("utf-8")).decode("ascii")
        # The `--` after rm protects against an attacker-supplied path
        # that starts with `-` even though the upstream validator
        # already rejected absolute paths and `..`.
        remote_cmd = (
            _sh_b64('n', b) + ' && '
            'rm -f -- "$HOME/$n"'
        )
        proc, err = self._mux_run(remote_cmd, 10, "rm timeout")
        if err:
            return False, err
        if proc.returncode != 0:
            return False, "rm exit %d" % proc.returncode
        return True, ""

    def pane_cwd_expr(self):
        """Shell snippet that assigns the pane's current working
        directory to $D, or the empty string when this session has no
        way to know it.

        Only tmux-backed (persistent) sessions can answer: the
        interactive shell runs on the remote host as a child of sshd,
        so the local side has no view of its cwd, but tmux tracks it
        for us in `#{pane_current_path}`. Non-persistent panes fall
        back to $HOME here — the frontend has a second source (OSC 7)
        that covers them when the remote shell emits it."""
        if not self.persistent or not self.slot_id:
            return ""
        # Command substitution drops *all* trailing newlines. Protect
        # the output with a sentinel and trim exactly one character
        # (tmux display -p's record delimiter) plus the sentinel. Both
        # listing and placement must preserve the directory verbatim.
        target = shlex.quote("=websh-" + self.slot_id + ":")
        return ('D=$(' + self.tmux_cmd + ' display -p -t ' + target +
                ' "#{pane_current_path}" 2>/dev/null && printf x) '
                '&& [ "$D" != x ] && D=${D%?x} || D=; ')

    def list_dir(self, remote_path, pane_cwd=False):
        """List a directory via the ControlMaster side-channel.
        remote_path may be absolute, ~, ~/sub, or relative-to-$HOME.

        With pane_cwd=True the listing starts from the pane's current
        working directory instead of remote_path, falling back to $HOME
        when this session can't resolve one. The resolution happens
        inside the same remote command as the listing, so "where am I"
        and "what's there" stay a single ssh roundtrip.

        Returns (entries, abs_path, error_string)."""
        if not self._mux_ready():
            return None, None, "control socket not ready"

        if not pane_cwd and _ambiguous_file_path(remote_path):
            return None, None, _UNADDRESSABLE_NAME
        b64 = base64.b64encode(("" if pane_cwd else remote_path).encode("utf-8")).decode("ascii")
        # Entry rows are NUL-terminated (not \n) so filenames containing
        # an embedded newline don't split a row in half. The PWD: line
        # before the entries is NUL-terminated too: a directory whose
        # own name ends in a newline or a space must round-trip exactly,
        # because every rm/mv/mkdir the browser issues is based on it.
        # Pure POSIX shell loop (no GNU `find -printf`) so this works on
        # BusyBox / Alpine / dash targets in addition to glibc Linux.
        # GNU stat can emit NUL records for bounded batches, avoiding
        # one remote process per file. Verify the GNU implementation:
        # uutils accepts --printf but %n replaces non-UTF-8 filename bytes,
        # breaking the raw-name join. Its per-file -c metadata is safe.
        # Keep the POSIX per-file fallback
        # for BusyBox (-c), BSD/macOS (-f), and no-stat hosts (0/0).
        # Metadata is joined by raw filename, not display-decoded text.
        if pane_cwd:
            # $D comes from tmux (empty for a session that can't tell us);
            # the [ -n ] guard turns "no answer" into the historical $HOME
            # start point rather than a cd to "". The leading `D=` clears
            # any inherited value first — without it, a remote profile
            # that happens to export D would silently become the start
            # directory for every session that can't ask tmux.
            resolve = 'D=; ' + self.pane_cwd_expr() + '[ -n "$D" ] || D="$HOME"; '
        else:
            resolve = (
                _sh_b64('P', b64) + '; '
                'case "$P" in '
                  '/*) D="$P";; '
                  '"~") D="$HOME";; '
                  # Strip the prefix through the first slash. Bash would
                  # expand an unquoted tilde inside a parameter pattern.
                  '"~/"*) D="$HOME/${P#*/}";; '
                  '*) D="$HOME/$P";; '
                'esac; '
            )
        # In pane-cwd mode the start point is only a hint: tmux reports
        # a directory that was deleted under the shell as "path
        # (deleted)", and a chmod 000 cwd can't be entered. Both used to
        # fail the whole listing ("directory not found", no breadcrumbs,
        # Up disabled). Fall back to $HOME - the reply's PWD tells the
        # client where it actually landed. An explicit path still fails.
        enter = ('cd "$D" 2>/dev/null || cd "$HOME" 2>/dev/null || exit 1; '
                 if pane_cwd else 'cd "$D" 2>/dev/null || exit 1; ')
        remote_cmd = (
            resolve +
            enter +
            'printf "PWD:%s\\0" "$PWD"; '
            'batch=0; case "$(stat --version 2>/dev/null)" in '
              '"stat (GNU coreutils)"*) '
                'stat --printf "" -- . >/dev/null 2>&1 && batch=1;; '
            'esac; '
            'set --; argchars=0; '
            'for f in * .[!.]* ..?*; do '
              '[ -e "$f" ] || [ -L "$f" ] || continue; '
              # A link to a directory is "L" here (sent as type "l" +
              # "dir": true): the browser lists and opens it as a folder.
              'if [ -L "$f" ]; then if [ -d "$f" ]; then t=L; else t=l; fi; '
              'elif [ -d "$f" ]; then t=d; '
              'elif [ -f "$f" ]; then t=f; '
              'else t=o; fi; '
              'if [ "$batch" -eq 1 ]; then '
                'sm="0 0"; set -- "$@" "./$f"; '
                'argchars=$((argchars + ${#f} + 3)); '
              'else '
                'sm=$(stat -c "%s %Y" -- "$f" 2>/dev/null '
                      '|| stat -f "%z %m" -- "$f" 2>/dev/null '
                      '|| echo "0 0"); '
              'fi; '
              's=${sm% *}; m=${sm#* }; '
              'printf "%s\\t%s\\t%s\\t%s\\0" "$t" "$s" "$m" "$f"; '
              # 64 names and ~8 KiB of characters bound each argv. Even
              # multibyte names stay well below GNU/Linux ARG_MAX.
              'if [ "$#" -ge 64 ] || [ "$argchars" -ge 8192 ]; then '
                'stat --printf "S\\t%s\\t%Y\\t%n\\0" -- "$@" 2>/dev/null || :; '
                'set --; argchars=0; '
              'fi; '
            'done; '
            'if [ "$#" -gt 0 ]; then '
              'stat --printf "S\\t%s\\t%Y\\t%n\\0" -- "$@" 2>/dev/null || :; '
            'fi'
        )
        # err_prefix="" keeps this method's historical bare str(e) message.
        result, err = self._mux_run(remote_cmd, 10, "timeout", err_prefix="")
        if err:
            return None, None, err
        if result.returncode != 0:
            return None, None, "directory not found"

        # Peel the PWD:<path>\0 preamble off the front, then split the
        # rest on NUL — each `printf ... \0` row from the loop ends
        # with \0 so embedded newlines in filenames stay intact. The
        # path is taken verbatim (no strip): see the comment above.
        raw = result.stdout
        abs_path = remote_path
        nul = raw.find(b"\0")
        if nul >= 0 and raw[:4] == b"PWD:":
            try:
                abs_path = raw[4:nul].decode("utf-8")
            except UnicodeDecodeError:
                return None, None, _UNADDRESSABLE_NAME
            if _ambiguous_file_path(abs_path):
                return None, None, _UNADDRESSABLE_NAME
            raw = raw[nul + 1:]

        # S records are GNU metadata; all other records are the same
        # type/size/mtime/name rows as the portable fallback. A file that
        # disappears between enumeration and stat retains zero metadata.
        metadata = {}
        rows = []
        for row in raw.split(b"\0"):
            parts = row.split(b"\t", 3)
            if len(parts) == 4 and parts[0] == b"S" and parts[3].startswith(b"./"):
                metadata[parts[3][2:]] = parts[1:3]
            elif row:
                rows.append(row)
        entries = _DirectoryEntries()
        for row in rows:
            raw_parts = row.split(b"\t", 3)
            if len(raw_parts) == 4 and raw_parts[3] in metadata:
                raw_parts[1:3] = metadata[raw_parts[3]]
                row = b"\t".join(raw_parts)
            try:
                parts = row.decode("utf-8").split("\t", 3)
            except UnicodeDecodeError:
                entries.skipped_names += 1
                continue
            if len(parts) != 4 or not parts[3]:
                continue
            ftype, size_s, mtime_s, name = parts
            if _ambiguous_file_path(name):
                entries.skipped_names += 1
                continue
            entry = {
                "name": name,
                "type": "l" if ftype == "L" else ftype,
                "size": int(size_s) if size_s.isdigit() else 0,
                "mtime": int(mtime_s) if mtime_s.isdigit() else 0,
            }
            if ftype == "L":
                entry["dir"] = True     # a symlink whose target is a directory
            entries.append(entry)
        entries.sort(key=lambda e: (not (e["type"] == "d" or e.get("dir")),
                                    e["name"].lower()))
        return entries, abs_path, None

    def remove_path(self, abs_path):
        """Delete one absolute path via the ControlMaster side-channel.
        Returns (ok, error_string).

        Grants no privilege the session doesn't already have — the user
        is sitting at an interactive shell on the same host as the same
        account and could type `rm` themselves. What this does buy is
        that the delete is keystroke-free, so it can't disturb a vim /
        less / htop running in the foreground PTY.

        Deliberately NOT recursive. A directory is removed with rmdir,
        so a mis-click on a populated tree fails loudly instead of
        destroying it; the user can still `rm -rf` in the terminal when
        they mean it. Symlinks are unlinked, never followed — hence the
        `! -L` guard, without which a link to a directory would send
        rmdir at the link's target."""
        if _ambiguous_file_path(abs_path):
            return False, _UNADDRESSABLE_NAME
        if not self._mux_ready():
            return False, "control socket not ready"

        b64 = base64.b64encode(abs_path.encode("utf-8")).decode("ascii")
        # Distinct exit codes so the caller can explain the failure
        # instead of surfacing a bare "exit 1". Every `--` guards a
        # filename that begins with a dash.
        remote_cmd = (
            _sh_b64('P', b64) + '; '
            # Exit 3 ("already gone") only when the entry's directory is
            # there and searchable: `[ -e ]` and `[ -L ]` are also both
            # false when stat fails with EACCES/ESTALE, and reporting that
            # as a successful delete left the file in place under an
            # "Already deleted" toast. Anything else is exit 6.
            'if ! [ -e "$P" ] && ! [ -L "$P" ]; then '
              'D="${P%/*}"; [ -n "$D" ] || D=/; '
              '[ -d "$D" ] && [ -x "$D" ] && exit 3; exit 6; '
            'fi; '
            'if [ -d "$P" ] && [ ! -L "$P" ]; then '
              'rmdir -- "$P" || exit 5; '
            'else '
              'rm -f -- "$P" || exit 5; '
            'fi'
        )
        proc, err = self._mux_run(remote_cmd, 10, "rm timeout")
        if err:
            return False, err
        if proc.returncode == 0:
            return True, ""
        if proc.returncode == 3:
            # Already gone: the goal state holds. Reporting a failure made
            # a retry after a lost response say "Delete failed" about a
            # delete that had succeeded.
            return True, "already gone"
        if proc.returncode == 6:
            return False, "permission denied"
        return False, _remote_errno_text(
            proc.stderr, "delete failed (exit %d)" % proc.returncode)

    def make_dir(self, abs_path):
        """Create one directory via the ControlMaster side-channel.
        Non-recursive `mkdir` — the parent (the directory the browser is
        showing) already exists, and refusing to create intermediate
        levels keeps a fat-fingered path from quietly making a tree.
        Returns (ok, error_string)."""
        if _ambiguous_file_path(abs_path):
            return False, _UNADDRESSABLE_NAME
        if not self._mux_ready():
            return False, "control socket not ready"

        b64 = base64.b64encode(abs_path.encode("utf-8")).decode("ascii")
        remote_cmd = (
            _sh_b64('P', b64) + '; '
            'if [ -e "$P" ] || [ -L "$P" ]; then exit 4; fi; '
            'mkdir -- "$P" || exit 5'
        )
        proc, err = self._mux_run(remote_cmd, 10, "mkdir timeout")
        if err:
            return False, err
        if proc.returncode == 0:
            return True, ""
        if proc.returncode == 4:
            return False, "name already exists"
        return False, _remote_errno_text(
            proc.stderr, "mkdir failed (exit %d)" % proc.returncode)

    def rename_entry(self, abs_path, new_name):
        """Rename one entry within its own directory. new_name is a bare
        filename — the destination is always dirname(abs_path)/new_name,
        so this can't move an entry elsewhere or be tricked into writing
        an attacker-chosen absolute path (the HTTP layer also rejects a
        new_name containing '/'). Refuses to clobber an existing target.
        Returns (ok, error_string)."""
        if _ambiguous_file_path(abs_path) or _ambiguous_file_path(new_name):
            return False, _UNADDRESSABLE_NAME
        if not self._mux_ready():
            return False, "control socket not ready"

        b_src = base64.b64encode(abs_path.encode("utf-8")).decode("ascii")
        b_name = base64.b64encode(new_name.encode("utf-8")).decode("ascii")
        remote_cmd = (
            _sh_b64('S', b_src) + '; ' +
            _sh_b64('N', b_name) + '; '
            # ${S%/*} instead of $(dirname): same trailing-newline hazard.
            'D=${S%/*}; [ -n "$D" ] || D=/; '
            'if [ ! -e "$S" ] && [ ! -L "$S" ]; then exit 3; fi; '
            'if [ -e "$D/$N" ] || [ -L "$D/$N" ]; then exit 4; fi; '
            'cd -- "$D" || exit 5; '
            'if [ -d "$S" ] && [ ! -L "$S" ]; then '
              # Reserve this exact directory entry. GNU and BusyBox mv -T
              # replace an empty directory. BSD's rename(2) does the same.
              'mkdir -- "./$N" || { '
                '[ -e "./$N" ] || [ -L "./$N" ] || exit 5; exit 4; }; '
              'if LC_ALL=C mv -T -- "$S" "./$N"; then exit 0; fi; '
              'if command -v perl >/dev/null 2>&1; then '
                'perl -e \'rename($ARGV[0], $ARGV[1]) or die "$!\\n"\' -- "$S" "./$N" && exit 0; '
              'elif command -v python3 >/dev/null 2>&1; then '
                'python3 -c \'import os,sys; os.rename(*sys.argv[1:])\' "$S" "./$N" && exit 0; '
              # Plain mv after rmdir would reopen the collision race.
              'else rmdir -- "./$N" || exit 5; exit 6; fi; '
              'rmdir -- "./$N"; exit 5; '
            'else '
              # A symlink to a missing entry in our private empty directory
              # reserves the name even on filesystems without hardlinks.
              # Its target gives ENOENT on BusyBox too (a self-link gives
              # ELOOP, which BusyBox mv treats as a fatal stat failure).
              'marker=$(mktemp -d ./.websh-rename.XXXXXXXX) || exit 5; '
              'if ln -s -- "$marker/$N" . 2>/dev/null || '
                  '{ [ ! -e "./$N" ] && [ ! -L "./$N" ] && (set -C; : > "./$N") 2>/dev/null; }; then '
                'mv -f -- "$S" "./$N"; rc=$?; [ "$rc" = 0 ] || rm -- "./$N"; '
                'rmdir -- "$marker"; [ "$rc" = 0 ] || exit 5; '
              'else rmdir -- "$marker"; [ -e "./$N" ] || [ -L "./$N" ] || exit 5; exit 4; fi; '
            'fi'
        )
        proc, err = self._mux_run(remote_cmd, 10, "rename timeout")
        if err:
            return False, err
        if proc.returncode == 0:
            return True, ""
        if proc.returncode == 3:
            return False, "no such file or directory"
        if proc.returncode == 4:
            return False, "a file with that name already exists"
        if proc.returncode == 6:
            # No rename(2) helper. Retain the remote error if mv understood
            # -T but the filesystem refused this particular operation.
            if not proc.stderr.strip() or re.search(
                    rb"(?i)(invalid|illegal|unknown|unrecognized|unsupported) (option|flag)|"
                    rb"usage: mv\b|-T (is )?(not supported|unsupported)|mv: not found", proc.stderr):
                return False, ("Safe directory rename is not supported on this host. "
                               "It requires mv -T, Perl or Python 3.")
        return False, _remote_errno_text(
            proc.stderr, "rename failed (exit %d)" % proc.returncode)

    def download_file(self, remote_path):
        """Stream a file via ControlMaster. Returns (Popen, error).
        Subprocess stdout starts with a header "OK\\t<size>\\n" or
        "ERR\\t<msg>\\n" so the caller can detect failure before
        sending HTTP response headers."""
        if _ambiguous_file_path(remote_path):
            return None, _UNADDRESSABLE_NAME
        if not self._mux_ready():
            return None, "control socket not ready"

        b64 = base64.b64encode(remote_path.encode("utf-8")).decode("ascii")
        remote_cmd = (
            _sh_b64('P', b64) + '; '
            'case "$P" in '
              '/*) F="$P";; '
              '"~") F="$HOME";; '
              '"~/"*) F="$HOME/${P#*/}";; '
              '*) F="$HOME/$P";; '
            'esac; '
            'if [ -f "$F" ]; then '
              # -L: measure what cat will stream. `[ -f ]` follows a
              # symlink but plain stat reports the LINK's size, so a 12-byte
              # link to a 100 KB file sent Content-Length: 12 and the
              # browser saved 12 bytes as "Download complete".
              'SZ=$(stat -L -c%s "$F" 2>/dev/null || stat -L -f%z "$F" 2>/dev/null || printf -- -1); '
              # procfs/sysfs files report size 0 but have content
              # (/proc/cpuinfo): a declared length of 0 made the browser
              # save an empty file. Stream those with no declared length;
              # a truly empty file then simply ends at once.
              '[ "$SZ" = 0 ] && SZ=-1; '
              'printf "OK\\t%s\\n" "$SZ"; '
              'cat -- "$F"; '
            'else printf "ERR\\tFile not found\\n"; fi'
        )
        try:
            # stderr→DEVNULL: the protocol header (OK/ERR on stdout) already
            # signals failure to the caller, and a PIPE that nobody drains
            # would deadlock the child once ssh writes >~64 KB of warnings
            # (host-key prompts, banners, debug). Same pattern as
            # terminate_remote_tmux.
            proc = subprocess.Popen(
                self._mux_argv(remote_cmd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            return proc, None
        except Exception as e:
            return None, str(e)

    # ── Lifecycle (close / expiry) ──────────────────────────────────

    def close(self):
        self.alive = False
        self._rec_close()
        # Wake any parked waiters. The reader publishes completion
        # separately once every remaining PTY byte is available.
        self._signal()
        # Never close a descriptor still in use by a writer. Setting
        # alive=False above also wakes a blocked writer at its next poll.
        with self._write_lock, self._resize_lock:
            fd = self.master_fd
            # Reset the sentinel BEFORE the syscall so any concurrent
            # method that reads master_fd under the gap (close racing
            # with read/write) early-returns instead of touching a fd
            # number that's about to be reused by the kernel.
            self.master_fd = -1
            # Explicit disconnect and reader teardown may race. Only
            # the thread that takes the names may unlink them.
            key, self._key_file = self._key_file, None
            control, self._control_path = self._control_path, None
            self._password = None
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        # SIGTERM, wait briefly, SIGKILL if still alive, then reap — shared
        # with _read_loop's finally via _reap_child so only one thread ever
        # issues the kill sequence (avoids a SIGKILL landing on a recycled
        # pid if both ran concurrently).
        self._reap_child()
        self._release_host_key_dir()
        if key:
            try:
                os.unlink(key)
            except Exception:
                pass
        if control:
            # The master ssh owns the socket and cleans it up on exit,
            # but if it died ungracefully (SIGKILL) the stale node
            # remains. Unlink defensively.
            try:
                os.unlink(control)
            except OSError:
                pass
        # No pipe fds to clean up — the cross-thread wake signal is a
        # threading.Event, which has no fd, no kernel resource, and no
        # teardown ordering hazard. The previous implementation needed
        # weakref.finalize here to defeat an fd-reuse race; switching to
        # Event removed both the race and the cleanup.

    def is_expired(self):
        finished = getattr(self, "_finished_at", None)
        if finished is not None:
            return time.monotonic() - finished > SESSION_TIMEOUT
        return time.time() - self.last_activity > SESSION_TIMEOUT


def cleanup():
    """Remove timed-out sessions and stale rate limit entries."""
    # Pop expired sessions OUT of the registry under the lock, then close
    # them OUTSIDE it. close() does SIGTERM -> up to ~0.5s of WNOHANG polls
    # -> SIGKILL -> a blocking waitpid; holding sessions_lock across that
    # stalls every endpoint that takes the lock (input/output/connect/
    # disconnect/stream). close() only touches per-session state, never the
    # registry, so running it unlocked is safe.
    expired = []
    with sessions_lock:
        for sid in [sid for sid, s in sessions.items() if s.is_expired()]:
            expired.append((sid, sessions.pop(sid)))
    for sid, s in expired:
        _log("INFO", "session {} expired, cleaning up".format(_audit_id(sid)))
        # Isolate each close so one wedged teardown can't skip the rest of
        # the batch (the session is already out of the registry regardless).
        try:
            s.close()
        except Exception as e:
            _log("WARN", "session {} close failed: {}".format(_audit_id(sid), e))
    # Prune stale per-IP entries to prevent unbounded memory growth.
    # Without this the dicts grow proportionally to attacker activity and
    # never shrink — the worst possible scaling profile for a long-running
    # deploy. An IP whose newest event has aged out of the window
    # disappears from RAM entirely.
    now = time.time()
    _prune_stale(_rate_limits, _rate_lock, now - RATE_LIMIT_WINDOW)
    _prune_stale(_client_diag_limits, _client_diag_lock,
                 now - CLIENT_DIAG_WINDOW)
    _prune_stale(_client_lat_limits, _client_lat_lock,
                 now - CLIENT_LAT_WINDOW)
    _prune_stale(_side_channel_rate_limits, _side_channel_rate_lock,
                 now - SIDE_CHANNEL_RATE_WINDOW)
    # Scan-pattern values are (ts, host) tuples, not bare timestamps.
    _prune_stale(_scan_pattern, _scan_pattern_lock,
                 now - SCAN_PATTERN_WINDOW, ts_of=lambda e: e[0])
    _sealed_prune()
    if time.monotonic() - _input_lat_last >= INPUT_LAT_WINDOW:
        try:
            input_lat_flush()
        except Exception as e:
            _log("WARN", "input_lat summary failed: {}".format(e))


def _cleanup_loop():
    """Background thread: periodically removes expired sessions."""
    while True:
        time.sleep(30)
        try:
            cleanup()
        except Exception:
            pass


# ─── Sealed channel ──────────────────────────────────────────────────
#
# An opt-in second encryption layer under TLS, for networks that read
# HTTPS (a corporate root CA, DPI). With "Encrypt traffic inside websh"
# on, the page opens a channel (/api/seal_open: ephemeral ECDH P-256,
# the reply signed by this server's long-lived identity key, which the
# browser pins on first use) and then sends every API call as one
# AES-256-GCM frame to /api/sealed?c=<channel>, as {"f": base64} JSON.
# The frame carries the
# inner method, action, query and body; the server dispatches it to the
# SAME handler a plain request would reach (Handler._sealed), and the
# reply goes back as text/event-stream, one `data: <base64 frame>` event
# per frame, so the SSE stream and downloads still stream. Wire contract: docs/protocol.md
# "Sealed channel"; what it protects and what not: docs/security.md.
#
# Channels live in memory only: a restart forgets them. The client can
# reopen and retry reads, but an outer 410 is unauthenticated and cannot
# authorize resending a mutation that may already have executed.
# Without `cryptography` the mode is unavailable (501).

SEALED_WIRE_VERSION = 2          # separate from the plain API's proto
SEALED_CHANNEL_IDLE = 3600        # seconds an unused channel survives
SEALED_CHANNEL_MAX = 2000         # oldest dropped beyond this
SEALED_REPLAY_WINDOW = 4096       # seqs this far below the highest are refused
# Inner actions that must not travel sealed: the handshake itself, the
# plain bootstrap calls, and the diagnostics beacon (not sent at all in
# sealed mode).
SEALED_FORBIDDEN = frozenset({"seal_open", "sealed", "config", "ping",
                              "client_diag"})
# The largest request accepted: a frame holding a full request body plus
# one upload piece (the client's largest is 4 MiB) and its overhead, as
# base64 inside {"f": ...} (4/3 of the frame).
# A text upload piece ({"b64": ...}, see Handler._upload) is read into
# memory to decode: the client's largest piece (4 MiB) as base64, and
# room to spare.
UPLOAD_TEXT_MAX_BODY = (8 * 1024 * 1024) * 4 // 3 + 1024
SEALED_MAX_BODY = (max(MAX_BODY_SIZE, 8 * 1024 * 1024) + 64 * 1024) * 4 // 3 \
    + 1024

_sealed_lock = Lock()
_sealed_id = None                 # (private key, SPKI DER, fingerprint)
_sealed_id_path = None            # the path _sealed_id / _sealed_id_error are for
_sealed_id_error = None           # why the identity could not be loaded
_sealed_channels = OrderedDict()  # channel id -> _SealedChannel
_sealed_channels_lock = Lock()


def _sealed_key_path():
    """WEBSH_SEALED_KEY_FILE (env only), else websh.sealed.key in the
    directory of the vault's credential store."""
    env = str(_knob("WEBSH_SEALED_KEY_FILE", "")).strip()
    if env:
        return env
    return os.path.join(os.path.dirname(os.path.abspath(_creds_path())),
                        "websh.sealed.key")


def _sealed_fingerprint(spki_der):
    """SHA-256 of the SubjectPublicKeyInfo DER: uppercase hex in 16
    groups of 4, the form the browser shows next to the setting."""
    h = hashlib.sha256(spki_der).hexdigest().upper()
    return " ".join(h[i:i + 4] for i in range(0, len(h), 4))


def _sealed_identity(create=False):
    """(private key, SPKI DER, fingerprint), or None when sealed mode is
    unavailable. Loaded once per path. A missing file is created (mode
    0600) by main() at start (`create`), or on first use when
    WEBSH_SEALED_KEY_FILE names it - never at the implicit default path
    by a request, so importing the module (tests, tools) cannot leave a
    key in whatever the working directory is. An existing file that
    cannot be read or is not a P-256 key is never overwritten - the
    browsers that pinned it would all see a key change - and leaves the
    mode unavailable until it is fixed and the server restarted."""
    global _sealed_id, _sealed_id_path, _sealed_id_error
    if not HAS_SEALED_CRYPTO:
        return None
    path = _sealed_key_path()
    with _sealed_lock:
        if _sealed_id_path == path:
            return _sealed_id
        explicit = bool(str(_knob("WEBSH_SEALED_KEY_FILE", "")).strip())
        try:
            try:
                with open(path, "rb") as f:
                    pem = f.read()
            except FileNotFoundError:
                if not (create or explicit):
                    return None     # main() creates it; nothing cached
                key = _c_ec.generate_private_key(_c_ec.SECP256R1())
                pem = key.private_bytes(
                    _c_ser.Encoding.PEM, _c_ser.PrivateFormat.PKCS8,
                    _c_ser.NoEncryption())
                # Publish a complete, synced 0600 file without replacing an
                # identity another process may have created in the meantime.
                fd, stage = tempfile.mkstemp(prefix=".websh-identity-",
                                             dir=os.path.dirname(path) or ".")
                try:
                    try:
                        _write_file_all(fd, pem)
                        if os.fstat(fd).st_size != len(pem):
                            raise OSError(errno.EIO, "incomplete sealed identity")
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                    try:
                        os.link(stage, path)
                    except FileExistsError:
                        with open(path, "rb") as f:
                            pem = f.read()
                    else:
                        _log("INFO", "sealed channel: created identity key {}"
                             .format(path))
                finally:
                    os.unlink(stage)
            key = _c_ser.load_pem_private_key(pem, password=None)
            if not isinstance(key, _c_ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
                raise ValueError("not an ECDSA P-256 key")
            spki = key.public_key().public_bytes(
                _c_ser.Encoding.DER,
                _c_ser.PublicFormat.SubjectPublicKeyInfo)
            _sealed_id = (key, spki, _sealed_fingerprint(spki))
            _sealed_id_error = None
        except Exception as e:
            _sealed_id = None
            _sealed_id_error = "{}: {}".format(path, e)
            _log("ERROR", "sealed channel: unavailable, identity key {}"
                 .format(_sealed_id_error))
        _sealed_id_path = path
        return _sealed_id


def _sealed_public():
    """The /api/config "sealed" object."""
    ident = _sealed_identity()
    return {"available": ident is not None,
            "identity": ident[2] if ident else None,
            "wire": SEALED_WIRE_VERSION}


class _SealedChannel:
    """One browser's channel: its two AES-GCM keys and the replay
    window over the request seqs it has used."""

    def __init__(self, cid, k_c2s, k_s2c):
        self.cid = cid
        self.c2s = AESGCM(k_c2s)
        self.s2c = AESGCM(k_s2c)
        self.aad_c2s = (cid + ":c2s").encode("ascii")
        self.aad_s2c = (cid + ":s2c").encode("ascii")
        self.last_used = time.time()
        self.lock = Lock()
        self.max_seq = -1
        self.seen = set()

    def take_seq(self, seq):
        """True (and remembered) when `seq` was never used on this
        channel and is not older than the replay window."""
        with self.lock:
            if seq in self.seen or seq <= self.max_seq - SEALED_REPLAY_WINDOW:
                return False
            self.seen.add(seq)
            if seq > self.max_seq:
                self.max_seq = seq
                floor = seq - SEALED_REPLAY_WINDOW
                if len(self.seen) > 2 * SEALED_REPLAY_WINDOW:
                    self.seen = {s for s in self.seen if s > floor}
            return True

    def open_frame(self, frame):
        """Decrypt one c2s frame; raises on anything but a valid one."""
        if len(frame) < 12 + 16:
            raise ValueError("short frame")
        return self.c2s.decrypt(frame[:12], frame[12:], self.aad_c2s)

    def seal_frame(self, plain, request_seq, frame_index):
        """One s2c frame as one SSE event: `data: <base64>` and a blank
        line. Text, not binary: an HTTPS-intercepting security product
        on the owner's machine answered every application/octet-stream
        POST itself with 503 and never let it through, while JSON and
        text/event-stream pass (docs/protocol.md "Sealed channel")."""
        iv = os.urandom(12)
        # The channel is shared by concurrent requests. A channel-only
        # tag lets an intermediary substitute another request's reply.
        # Bind every frame, including header/end, to this immutable
        # request seq and its own position within the response.
        aad = self.aad_s2c + (":{}:{}:{}".format(
            SEALED_WIRE_VERSION, request_seq, frame_index)).encode("ascii")
        frame = iv + self.s2c.encrypt(iv, plain, aad)
        return b"data: " + base64.b64encode(frame) + b"\n\n"


def _sealed_open(client_raw):
    """Handshake: returns the /api/seal_open reply, or raises ValueError
    for a bad client key."""
    ident = _sealed_identity()
    if ident is None:
        raise RuntimeError("sealed mode unavailable")
    if len(client_raw) != 65 or client_raw[:1] != b"\x04":
        raise ValueError("bad key")
    client_pub = _c_ec.EllipticCurvePublicKey.from_encoded_point(
        _c_ec.SECP256R1(), client_raw)
    eph = _c_ec.generate_private_key(_c_ec.SECP256R1())
    server_raw = eph.public_key().public_bytes(
        _c_ser.Encoding.X962, _c_ser.PublicFormat.UncompressedPoint)
    shared = eph.exchange(_c_ec.ECDH(), client_pub)
    salt = client_raw + server_raw

    def derive(info):
        return _c_HKDF(algorithm=_c_hashes.SHA256(), length=32, salt=salt,
                       info=info).derive(shared)

    cid = os.urandom(16).hex()
    chan = _SealedChannel(cid, derive(b"websh sealed c2s"),
                          derive(b"websh sealed s2c"))
    transcript = client_raw + server_raw + cid.encode("ascii") + b":sealed:2"
    der = ident[0].sign(transcript,
                        _c_ec.ECDSA(_c_hashes.SHA256()))
    r, s = _c_decode_dss(der)
    sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    with _sealed_channels_lock:
        _sealed_channels[cid] = chan
        while len(_sealed_channels) > SEALED_CHANNEL_MAX:
            _sealed_channels.popitem(last=False)
    b64 = lambda b: base64.b64encode(b).decode("ascii")
    return {"wire": SEALED_WIRE_VERSION, "channel": cid, "pub": b64(server_raw),
            "identity": b64(ident[1]), "sig": b64(sig)}


def _sealed_channel(cid):
    """The live channel `cid`, or None (unknown or idle too long)."""
    now = time.time()
    with _sealed_channels_lock:
        chan = _sealed_channels.get(cid) if isinstance(cid, str) else None
        if chan is None:
            return None
        if now - chan.last_used > SEALED_CHANNEL_IDLE:
            del _sealed_channels[cid]
            return None
        chan.last_used = now
        _sealed_channels.move_to_end(cid)
        return chan


def _sealed_prune():
    """Drop idle channels (called from cleanup())."""
    cutoff = time.time() - SEALED_CHANNEL_IDLE
    with _sealed_channels_lock:
        for cid in [c for c, ch in _sealed_channels.items()
                    if ch.last_used < cutoff]:
            del _sealed_channels[cid]


class _SealedWriter:
    """Stands in for Handler.wfile while an inner request runs: the
    inner status line and headers become the first frame, every write
    one more frame, sent at once (an SSE event or a download chunk is
    not held back). finish() writes the empty frame that marks a clean
    end - unless the inner reply declared a Content-Length it did not
    reach, which is a truncated body, as it would be in plain HTTP."""

    def __init__(self, chan, raw, request_seq):
        self.chan = chan
        self.raw = raw
        self.status = None
        self.headers = {}
        self.started = False
        self.sent = 0
        self.request_seq = request_seq
        self.frame_index = 0

    def _write_frame(self, plain):
        frame = self.chan.seal_frame(plain, self.request_seq, self.frame_index)
        self.frame_index += 1
        self.raw.write(frame)

    def start(self):
        head = {"status": self.status or 200, "headers": self.headers}
        self._write_frame(json.dumps(head).encode("utf-8"))
        self.started = True

    def write(self, data):
        if not data:
            return 0      # an empty frame means "end"; nothing to send
        data = bytes(data)
        self._write_frame(data)
        self.sent += len(data)
        return len(data)

    def flush(self):
        self.raw.flush()

    def finish(self):
        if not self.started:
            return        # the handler wrote nothing: no reply, as plain
        declared = None
        for k, v in self.headers.items():
            if k.lower() == "content-length":
                try:
                    declared = int(v)
                except (TypeError, ValueError):
                    pass
        if declared is not None and self.sent < declared:
            return
        self._write_frame(b"")
        self.raw.flush()


# ─── HTTP handler ────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):

    # Per-connection socket timeout (seconds). StreamRequestHandler.setup()
    # applies this to the client socket, so it bounds every blocking recv
    # and send. Without it (BaseHTTPRequestHandler's default is None) a
    # slowloris client that dribbles its request line/headers — or one that
    # stops reading mid-response so a send blocks on a full TCP window —
    # pins a worker thread forever; since the worker pool is hard-capped
    # (MAX_THREADS), a handful of stuck connections make the server return
    # 503 to everyone. 30 s comfortably exceeds the 15 s SSE keepalive and
    # the 10 s long-poll window (both write/park on far shorter cadences),
    # and a write timeout on a streaming response is an OSError that
    # _stream_session/_output already treat as "client gone". It is a
    # per-operation timeout, not a whole-request deadline, so it does not
    # abort a slow-but-steady large upload (recv resets on any byte) — it
    # only reclaims connections that go fully silent.
    timeout = 30

    # ── HTTP plumbing ───────────────────────────────────────────────

    def log_message(self, fmt, *args):
        pass

    def _build_session_selector(self, session):
        """Build a selectors.DefaultSelector with the client socket
        pre-registered for FIN detection, so a long-running endpoint
        (_stream/_output) can call sel.select(0) many times without
        paying epoll_create1+ctl+close on each iteration. The caller
        owns the returned selector — close it (try/finally or
        with-style). The session arg is unused now (the cross-thread
        data signal is a threading.Event handled inside
        Session.wait_for_data) but kept for call-site stability and
        future use. Register failure on a torn-down client socket is
        swallowed: wait_for_data still ticks forward via Event.wait."""
        sel = selectors.DefaultSelector()
        try:
            sel.register(self.connection.fileno(),
                         selectors.EVENT_READ)
        except (ValueError, OSError):
            pass
        return sel

    def _output_cursor(self, params):
        """The reader's output cursor, or None for a legacy (cursor-less)
        reader. SSE's Last-Event-ID wins over ?since: EventSource re-sends
        its ORIGINAL URL on an automatic reconnect, but carries the id of
        the last event it actually received in that header."""
        raw = self.headers.get("Last-Event-ID")
        if raw is None or not raw.strip():
            raw = params.get("since", [None])[0]
        if raw is None:
            return None
        try:
            v = int(str(raw).strip())
        except ValueError:
            return None
        return v if v >= 0 else None

    def _client_gone(self):
        """Return True if the peer has half-closed (sent FIN) or the
        socket has otherwise died. Non-blocking peek; if there's nothing
        readable yet, the OS raises EAGAIN/EWOULDBLOCK and we treat it
        as 'still connected'. Used by long-running endpoints to bail
        out before draining destructive state into a dead socket.

        The peek is made non-blocking by forcing a zero timeout for the
        recv and restoring the connection's previous timeout afterwards.
        We deliberately do NOT rely on MSG_DONTWAIT: when the socket
        carries a timeout (Handler.timeout is set), CPython wraps even a
        MSG_DONTWAIT recv in a select() that waits up to that timeout, so
        the "non-blocking" peek would block for the whole Handler.timeout
        window. settimeout(0.0) makes the recv truly non-blocking on every
        platform regardless of the socket's mode."""
        sock = self.connection
        prev = sock.gettimeout()
        try:
            sock.settimeout(0.0)
            try:
                peek = sock.recv(1, socket.MSG_PEEK)
                if peek == b"":
                    return True
                return self._consume_unsolicited(sock)
            finally:
                try:
                    sock.settimeout(prev)
                except OSError:
                    pass
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            return True

    # Unsolicited bytes tolerated per request before the peer is treated
    # as broken. Nothing legitimate sends anything after the request on
    # this HTTP/1.0 close-after-response server.
    _UNSOLICITED_MAX = 1024 * 1024

    def _consume_unsolicited(self, sock):
        """Called when the peer sent bytes we will never read. The socket
        must not stay readable: both wake paths in wait_for_data treat a
        readable client socket as a wake reason, and _client_gone() only
        reports EOF, so one stray byte turned /api/stream into a 100%-CPU
        loop for the life of the session. Read the bytes away (socket is
        already non-blocking here); past a generous total budget, report
        the peer as gone. Returns True when the request should end."""
        total = getattr(self, "_unsolicited_seen", 0)
        while True:
            try:
                chunk = sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                break
            if not chunk:
                return True
            total += len(chunk)
            if total > self._UNSOLICITED_MAX:
                _log("WARN", "closing {}: {} unsolicited bytes on the "
                     "request socket".format(self._client_ip(), total))
                return True
        self._unsolicited_seen = total
        return False

    # Set once the status line is on the wire, so the _dispatch backstop
    # knows whether a 500 can still be sent.
    _headers_sent = False

    # While a sealed request's inner handler runs (Handler._sealed), its
    # status and headers go into this _SealedWriter instead of onto the
    # wire. None for every plain request: those three methods then do
    # exactly what BaseHTTPRequestHandler does.
    _sealed_out = None

    def send_response(self, code, message=None):
        self._headers_sent = True
        out = self._sealed_out
        if out is not None:
            out.status = code
            out.headers = {}
            return
        BaseHTTPRequestHandler.send_response(self, code, message)

    def send_header(self, keyword, value):
        out = self._sealed_out
        if out is not None:
            out.headers[keyword] = value
            return
        BaseHTTPRequestHandler.send_header(self, keyword, value)

    def end_headers(self):
        out = self._sealed_out
        if out is not None:
            out.start()
            return
        BaseHTTPRequestHandler.end_headers(self)

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        # Cap the body BEFORE reading so a huge/bogus Content-Length can't
        # buffer gigabytes into RAM (memory-exhaustion DoS). Every caller
        # wraps this in try/except and turns a raised error into a 400.
        try:
            n = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            raise ValueError("invalid Content-Length")
        if n < 0:
            raise ValueError("invalid Content-Length")
        if n > MAX_BODY_SIZE:
            raise ValueError("request body too large")
        return self.rfile.read(n) if n else b""

    def _json_body(self):
        """Parse the request body as a JSON object. Returns the dict, or
        None after replying 400. Non-dict JSON (a bare list / string /
        number) is rejected too: every caller immediately does
        body.get(), which previously blew up with AttributeError — a
        dropped connection — instead of the 400 the malformed-JSON case
        gets."""
        # CSRF layer 2: a cross-site <form> can only send text/plain,
        # urlencoded or multipart. Requiring the JSON media type means a
        # forged form post never reaches a handler even if the Origin
        # check in _csrf_gate() is somehow bypassed. The bundled client
        # and the PHP shim both send application/json.
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0]
        if ctype.strip().lower() != "application/json":
            self._json({"error": "content-type must be application/json"},
                       415)
            return None
        try:
            body = json.loads(self._body().decode("utf-8"))
        except Exception:
            self._json({"error": "invalid json"}, 400)
            return None
        if not isinstance(body, dict):
            self._json({"error": "invalid json"}, 400)
            return None
        return body

    def _csrf_gate(self):
        """CSRF layer 1 for every state-changing method. A browser sends
        `Origin` on every cross-site POST/DELETE (and on same-origin ones
        too, in current engines), so an Origin whose host is not the
        host this request was addressed to is a forged request: 403.
        `Sec-Fetch-Site: cross-site` is the same signal from a browser
        that omitted Origin. No Origin and no Sec-Fetch-Site means a
        non-browser client (curl, the PHP shim, monitoring) - those are
        not CSRF victims and pass. `Origin: null` (sandboxed iframe,
        data: URL, some redirects) is rejected: nothing legitimate posts
        to websh from there. Returns True when the reply was sent."""
        origin = self.headers.get("Origin")
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if origin is None:
            if site in ("cross-site", "same-site"):
                self._json({"error": "cross-site request refused"}, 403)
                return True
            return False
        origin = origin.strip()
        o_host = urllib.parse.urlsplit(origin).netloc.lower() \
            if "://" in origin else ""
        if not o_host:
            self._json({"error": "cross-site request refused"}, 403)
            return True
        allowed = {(self.headers.get("Host") or "").strip().lower()}
        # Behind a trusted reverse proxy the browser-facing host may only
        # be visible in X-Forwarded-Host.
        if self._peer()[1]:
            fwd = (self.headers.get("X-Forwarded-Host") or "").split(",")[0]
            if fwd.strip():
                allowed.add(fwd.strip().lower())
        allowed.discard("")
        if o_host in allowed:
            return False
        _warn_proxy_host_once(self.headers.get("Host") or "", o_host)
        self._json({"error": "cross-site request refused"}, 403)
        return True

    def _path(self):
        p = self.path.split("?")[0].rstrip("/")
        return p or "/"

    def _resolve_action(self):
        """Extract API action from /api/<action> or api.php?action=<action>."""
        p = self._path()
        if p.startswith("/api/"):
            return p[5:]
        if p == "/api.php" or p.endswith("/api.php"):
            params = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query)
            return params.get("action", [""])[0]
        return ""

    def _serve_static(self, filename, content_type):
        """Serve a static file from the script directory."""
        filepath = os.path.join(_SCRIPT_DIR, filename)
        if not os.path.isfile(filepath):
            self.send_response(404)
            self.end_headers()
            return
        data, gz, etag = _static_blob(filepath)
        # Negotiate gzip. websh.js is ~230 KB raw / ~75 KB gzipped and was
        # re-sent in full on every page load: no compression, no
        # validator, Cache-Control: no-cache. no-cache stays (a deploy
        # must be picked up immediately) but now revalidates cheaply:
        # a matching If-None-Match gets a body-less 304.
        use_gz = gz is not None and _accepts_gzip(
            self.headers.get("Accept-Encoding", ""))
        tag = etag[:-1] + '-gz"' if use_gz else etag
        inm = self.headers.get("If-None-Match", "")
        if inm and (inm.strip() == "*" or tag in
                    [t.strip().replace("W/", "", 1) for t in inm.split(",")]):
            self.send_response(304)
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            return
        body = gz if use_gz else data
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("ETag", tag)
        self.send_header("Cache-Control", "no-cache")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    # Content-Security-Policy + companions for the credential-handling page.
    # The policy permits exactly what the app already loads (self, the
    # xterm CDN, Google Fonts, data: URIs) so it does not break anything,
    # while hardening clickjacking (frame-ancestors), plugins (object-src),
    # base-tag hijacking (base-uri) and exfiltration (connect-src 'self').
    # script-src keeps 'unsafe-inline' because the no-build UI relies on
    # inline event handlers — operators who vendor the assets can tighten it.
    _CSP = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net "
        "https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'"
    )

    def _send_security_headers(self):
        self.send_header("Content-Security-Policy", self._CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    # ── Dispatch ────────────────────────────────────────────────────
    #
    # One table per HTTP method, action → handler-method name. Adding an
    # endpoint is one table row (plus a row in the PHP proxy's switch for
    # shared-hosting mode). Values are attribute names rather than bound
    # methods so the tables can live on the class.

    _POST_ROUTES = {
        "connect":         "_connect",
        "connect_pinned":  "_connect_pinned",
        "input":           "_input",
        "output_many":     "_output_many",
        "resize":          "_resize",
        "disconnect":      "_disconnect",
        "upload":          "_upload",
        "upload_finalize": "_upload_finalize",
        "upload_cancel":   "_upload_cancel",
        "tmux_options":    "_tmux_options",
        "mouse_check":     "_mouse_check",
        "mouse_reset":     "_mouse_reset",
        "rm":              "_rm",
        "mkdir":           "_mkdir",
        "mv":              "_mv",
        "save":            "_save_credential",
        "client_diag":     "_client_diag",
        "client_lat":      "_client_lat",
        "seal_open":       "_seal_open",
        "sealed":          "_sealed",
        # Compatibility with the bundled frontend in Python-only mode.
        # The PHP shim translates POST ?action=save_delete into
        # DELETE /api/save; when server.py serves api.php-style URLs
        # directly, do the same dispatch here.
        "save_delete":     "_delete_credential",
    }

    _GET_ROUTES = {
        "output":       "_output",
        "stream":       "_stream",
        "config":       "_config",
        "ping":         "_ping",
        "tmux_capture": "_tmux_capture",
        "ls":           "_ls",
        "download":     "_download",
    }

    _DELETE_ROUTES = {
        "save": "_delete_credential",
    }

    def _dispatch(self, routes):
        name = routes.get(self._resolve_action())
        if name is None:
            self._json({"error": "not found"}, 404)
            return
        try:
            getattr(self, name)()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as e:
            # The client went away mid-request: a closed tab, a cancelled
            # upload, a long-poll the browser dropped (_output re-raises
            # after unread() on purpose). Routine, not a server fault -
            # it was logged as "[ERROR] unhandled error", and a 500 was
            # then written into the dead socket.
            _log("INFO", "client went away during {} for {}: {}".format(
                name, self._client_ip(), type(e).__name__))
        except Exception as e:
            # Last line of defence. An exception escaping a handler used
            # to reach the worker's handle_error: traceback on stderr,
            # socket closed, and the client saw an aborted connection
            # with no status at all (e.g. PermissionError from
            # _save_creds_atomic when the creds dir is unwritable). Reply
            # 500 if the headers have not gone out yet; either way, log.
            _log("ERROR", "unhandled error in {} for {}: {}: {}".format(
                name, self._client_ip(), type(e).__name__, e))
            if not getattr(self, "_headers_sent", False):
                try:
                    self._json({"error": "internal error"}, 500)
                except Exception:
                    pass

    def do_POST(self):
        if self._csrf_gate() or self._auth_gate():
            return
        self._dispatch(self._POST_ROUTES)

    def do_GET(self):
        # /api/ping stays open: docker healthchecks and the PHP shim's
        # auto-start probe must work before any auth proxy is involved.
        # It reveals only liveness + version, which the proxy-protected
        # deployment model already exposes to the proxy itself.
        if self._resolve_action() != "ping" and self._auth_gate():
            return
        static = _STATIC_FILES.get(self._path())
        if static:
            self._serve_static(*static)
            return
        self._dispatch(self._GET_ROUTES)

    def do_DELETE(self):
        if self._csrf_gate() or self._auth_gate():
            return
        self._dispatch(self._DELETE_ROUTES)

    def _config(self):
        self._json(config_public())

    def _ping(self):
        self._json({"ok": True, "version": __version__, "proto": PROTO_VERSION})

    # ── Sealed channel ──────────────────────────────────────────────

    def _reply_sealed_unavailable(self):
        self._json({"error": "sealed mode unavailable"}, 501)

    def _seal_open(self):
        """POST /api/seal_open {"wire": 2, "pub": b64(P-256 point)} - open a
        sealed channel (see the "Sealed channel" section above). Costs an
        ECDH, a key generation and a signature, so it shares the per-IP
        side-channel rate limit."""
        if _sealed_identity() is None:
            self._reply_sealed_unavailable()
            return
        if self._side_channel_throttled():
            return
        body = self._json_body()
        if body is None:
            return
        if type(body.get("wire")) is not int or body["wire"] != SEALED_WIRE_VERSION:
            self._json({"error": "Encrypted traffic requires an updated client. "
                                 "Reload the page before reconnecting.",
                        "code": "sealed_upgrade_required",
                        "wire": SEALED_WIRE_VERSION}, 409)
            return
        pub = body.get("pub")
        try:
            if not isinstance(pub, str):
                raise ValueError("pub must be a string")
            reply = _sealed_open(base64.b64decode(pub, validate=True))
        except (ValueError, TypeError, binascii.Error):
            self._json({"error": "bad key"}, 400)
            return
        self._json(reply)

    def _sealed(self):
        """POST /api/sealed?c=<channel> - one sealed request. The body is
        {"f": base64(one c2s frame)}; the frame's plaintext is a JSON header line (seq, method, action, query,
        and for upload pieces len/pad), then the inner body. Nothing runs
        unless the channel is known, the frame decrypts and its seq is
        new. The inner request then goes through _dispatch exactly as the
        plain /api/<action> would - same handler, rate limits and
        access-log events - with only the transport swapped: path,
        headers and body are the inner ones, and the reply is written
        through a _SealedWriter as a stream of s2c frames."""
        if _sealed_identity() is None:
            self._reply_sealed_unavailable()
            return
        params = urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query)
        chan = _sealed_channel(params.get("c", [""])[0])
        if chan is None:
            self._json({"error": "channel unknown"}, 410)
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            n = -1
        if n <= 0:
            self._json({"error": "bad frame"}, 400)
            return
        if n > SEALED_MAX_BODY:
            self._json({"error": "request body too large"}, 413)
            return
        try:
            raw = self.rfile.read(n)
        except socket.timeout:
            raw = b""
        if len(raw) < n:
            # A proxy that cuts request bodies: the upload code knows
            # this text and shrinks its pieces (docs/invariants.md O7b).
            self._json({"error": "client sent fewer bytes than "
                                 "Content-Length"}, 400)
            return
        # The frame travels as {"f": "<base64(frame)>"} (JSON, see
        # seal_frame for why not raw bytes).
        try:
            env = json.loads(raw.decode("utf-8"))
            f = env.get("f") if isinstance(env, dict) else None
            if not isinstance(f, str):
                raise ValueError("no frame")
            plain = chan.open_frame(base64.b64decode(f, validate=True))
        except Exception:
            self._json({"error": "bad frame"}, 400)
            return
        head, _, inner_body = plain.partition(b"\n")
        try:
            hdr = json.loads(head.decode("utf-8"))
            if not isinstance(hdr, dict):
                raise ValueError("header")
            seq = hdr.get("seq")
            method = hdr.get("method")
            action = hdr.get("action")
            query = hdr.get("query") or {}
            if not isinstance(seq, int) or isinstance(seq, bool) or \
                    seq < 0 or method not in ("GET", "POST") or \
                    not isinstance(action, str) or \
                    not re.match(r"^[a-z_]{1,32}$", action) or \
                    not isinstance(query, dict):
                raise ValueError("header")
            q = []
            for k, v in query.items():
                if isinstance(v, bool) or not isinstance(v, (str, int)):
                    raise ValueError("query")
                q.append((str(k), str(v)))
            length = hdr.get("len")
            if length is not None:
                if not isinstance(length, int) or isinstance(length, bool) \
                        or not 0 <= length <= len(inner_body):
                    raise ValueError("len")
                inner_body = inner_body[:length]
        except Exception:
            self._json({"error": "bad frame"}, 400)
            return
        if not chan.take_seq(seq):
            self._json({"error": "replay"}, 400)
            return
        if action in SEALED_FORBIDDEN:
            self._json({"error": "action not allowed sealed"}, 400)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.wfile.flush()

        out = _SealedWriter(chan, self.wfile, seq)
        if hdr.get("pad") is True:
            # Upload padding past the real end of the file: acknowledged,
            # nothing executed, the file is not touched.
            body = json.dumps({"ok": True, "pad": True}).encode("utf-8")
            out.status = 200
            out.headers = {"Content-Type": "application/json",
                           "Content-Length": str(len(body))}
            out.start()
            out.write(body)
            out.finish()
            return

        inner_headers = http.client.HTTPMessage()
        for k, v in self.headers.items():
            if k.lower() not in ("content-length", "content-type",
                                 "last-event-id", "transfer-encoding",
                                 "expect"):
                inner_headers[k] = v
        inner_headers["Content-Length"] = str(len(inner_body))
        if method == "POST":
            # An upload piece inside a frame is raw bytes; everything
            # else posted is JSON.
            inner_headers["Content-Type"] = "application/octet-stream" \
                if action == "upload" else "application/json"
        saved = (self.path, self.headers, self.rfile, self.wfile,
                 self.command)
        self.path = "/api/" + action + \
            ("?" + urllib.parse.urlencode(q) if q else "")
        self.headers = inner_headers
        self.rfile = io.BytesIO(inner_body)
        self.wfile = out
        self.command = method
        self._headers_sent = False
        self._sealed_out = out
        try:
            self._dispatch(self._POST_ROUTES if method == "POST"
                           else self._GET_ROUTES)
        finally:
            self._sealed_out = None
            (self.path, self.headers, self.rfile, self.wfile,
             self.command) = saved
            self._headers_sent = True
        try:
            out.finish()
        except OSError:
            pass    # the client left; nothing to tell it

    # ── Source-IP / session-ID validation ───────────────────────────

    def _peer(self):
        """(address, trusted) for the connection's peer. A Unix-socket
        peer has no IP (client_address is a path, usually ''); only
        processes of the websh account can open the 0600 socket — in
        practice api.php — so it is trusted and reported as loopback."""
        if not isinstance(self.client_address, tuple):
            return "127.0.0.1", True
        peer = self.client_address[0]
        return peer, peer in _TRUSTED_PROXIES

    def _client_ip(self):
        """Return the IP we treat as the request's source for rate-limit
        and per-IP-cap purposes.

        Uses the TCP peer by default. When the peer is in TRUSTED_PROXIES
        (or on the Unix socket) we read the FIRST X-Forwarded-For token —
        but only if it parses as a valid IP literal. Anything else (typo,
        intentional garbage, an injected oversized blob) falls back to
        the peer.

        Important: when running behind a reverse proxy, the proxy MUST
        OVERWRITE this header (`proxy_set_header X-Forwarded-For $remote_addr;`
        on nginx, or use X-Real-IP), not append to it. A proxy that
        appends lets a client put any IP they like in the first token,
        bypassing per-IP rate-limiting and the per-IP session cap. The
        ip_address() validation here only stops obvious garbage and
        attacker-controlled non-IP bytes from ending up as the registry
        comparison key — it does NOT compensate for an appending proxy.
        """
        peer, trusted = self._peer()
        if trusted:
            xff = self.headers.get("X-Forwarded-For", "")
            if xff:
                token = xff.split(",", 1)[0].strip()
                if token:
                    try:
                        ipaddress.ip_address(token)
                    except ValueError:
                        return peer
                    return token
        return peer

    def _client_identity(self):
        """The authenticated identity, or "" when unauthenticated.
        Only meaningful when WEBSH_AUTH_HEADER is configured; the header
        is read exclusively from trusted proxies (same rule as
        X-Forwarded-For) so a direct client cannot mint identities."""
        if not WEBSH_AUTH_HEADER:
            return ""
        if not self._peer()[1]:
            return ""
        values = self.headers.get_all(WEBSH_AUTH_HEADER) or []
        if len(values) > 1:
            # A proxy that APPENDS its trusted header after a
            # client-smuggled one would otherwise let the client's
            # first value win (headers.get returns the first).
            # Duplicates mean the proxy is not overwriting — refuse.
            return ""
        return (values[0] if values else "").strip()[:256]

    def _auth_gate(self):
        """401 unless the request carries an identity. True = blocked
        (response already written). No-op when the feature is off."""
        if not WEBSH_AUTH_HEADER:
            return False
        if self._client_identity():
            return False
        self._json({"error": "unauthorized"}, 401)
        return True

    def _valid_sid(self, sid):
        # A JSON body can carry any type here. re.match raises TypeError
        # on a list/dict/int, which the dispatch backstop turned into a
        # 500 (and an ERROR log line) for every session endpoint - a
        # request that should simply be told "no such session".
        return isinstance(sid, str) and bool(sid) and bool(_UUID_RE.match(sid))

    def _require_session(self, sid):
        """Validate `sid`, look it up, and reply 404 when it does not name
        a live session. Returns the SSHSession, or None when a response
        has already been written.

        Rejects `_SessionPlaceholder` slots too: a placeholder only exists
        for the duration of `_connect`'s ssh spawn, and no endpoint can do
        anything useful with one — before this helper, hitting a non-stream
        endpoint inside that window raised AttributeError (a 500 from
        /api/input, whose write sits in a try/except; a dropped connection
        with no response everywhere else) instead of the 404 the registry
        miss gets a moment later."""
        if not self._valid_sid(sid):
            self._json({"error": "session not found"}, 404)
            return None
        with sessions_lock:
            session = sessions.get(sid)
        if not session or isinstance(session, _SessionPlaceholder):
            self._json({"error": "session not found"}, 404)
            return None
        if WEBSH_AUTH_HEADER and \
                getattr(session, "owner", "") != self._client_identity():
            # Another user's session: deny without confirming existence
            # beyond the 403 (the sid itself was a 128-bit secret only
            # its owner should hold; a cross-user probe is noteworthy —
            # hence the audit record).
            _access_log_emit("authz_denied", self._client_ip(),
                             sid=sid, auth_user=self._client_identity())
            self._json({"error": "forbidden"}, 403)
            return None
        return session

    def _side_channel_throttled(self, reserve=None):
        """Apply the per-IP side-channel rate limit. Returns True (and has
        already written a 429) when the caller should stop. Each
        side-channel endpoint spawns an ssh subprocess and pins a worker,
        so this caps the amplification an unbounded loop could cause."""
        ip = self._client_ip()
        if _check_side_channel_rate_limit(ip):
            return False
        # The last piece (or an unrelated ls behind the same NAT) can
        # spend the last token. Keep a bounded allowance for placement
        # and a separate one for cleanup, pruned by the same window.
        if reserve and _rate_limit_take(
                _side_channel_rate_limits, _side_channel_rate_lock,
                (ip, reserve), min(24, SIDE_CHANNEL_RATE_MAX),
                SIDE_CHANNEL_RATE_WINDOW):
            return False
        self._json({"error": "rate_limited", "code": "rate_limited"}, 429)
        return True

    # ── Vault save / delete ─────────────────────────────────────────

    def _reply_creds_unreadable(self, event):
        _access_log_emit(event, self._client_ip(), result="error",
                         error="creds_unreadable")
        self._json({"error": "credential store temporarily unavailable",
                    "code": "creds_unreadable"}, 503)

    def _reply_vault_unavailable(self):
        """The shared 501 for every vault-gated path; pairs with
        _vault_available()."""
        self._json({"error": "credential vault unavailable "
                    "(cryptography missing / WEBSH_VAULT_ENABLE not "
                    "set / websh.creds.json schema unsupported — "
                    "see server log)"}, 501)

    def _save_credential(self):
        ip = self._client_ip()
        if not _check_rate_limit(ip):
            _access_log_emit("save", ip, result="rate_limited")
            self._json({"error": "too many requests", "code": "rate_limited"}, 429)
            return
        if not _vault_available():
            self._reply_vault_unavailable()
            return
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            content_length = 0
        if content_length > _MAX_VAULT_REQUEST_BYTES:
            self._json({"error": "request body too large"}, 413)
            return
        body = self._json_body()
        if body is None:
            return
        vault_id = (body.get("vault_id") or "").strip()
        conn_id  = (body.get("conn_id") or "").strip()
        host     = (body.get("host") or "").strip()
        port     = clamp(body.get("port"), MIN_PORT, MAX_PORT, 22)
        username = (body.get("username") or "").strip()
        iv_b64   = body.get("iv") or ""
        ct_b64   = body.get("ct") or ""

        def _bad(detail):
            self._json({"error": "vault_input_invalid",
                        "detail": detail}, 400)

        if not _VAULT_ID_RE.match(vault_id):
            return _bad("invalid vault_id")
        if not _CONN_ID_RE.match(conn_id):
            return _bad("invalid conn_id")
        if not host or not username:
            return _bad("host and username are required")
        if not _valid_host(host) or not _valid_username(username):
            return _bad("invalid host or username")
        try:
            iv = base64.b64decode(iv_b64, validate=True)
            ct = base64.b64decode(ct_b64, validate=True)
        except (binascii.Error, ValueError):
            return _bad("iv/ct must be base64")
        if len(iv) != 12:
            return _bad("iv must be 12 bytes")
        if len(ct) < 17:
            return _bad("ct too short for GCM tag")
        raw_opts = body.get("ssh_options", {})
        if raw_opts is not None and not isinstance(raw_opts, dict):
            return _bad("ssh_options must be an object")
        ssh_options, dropped = _filter_ssh_options(raw_opts or {})
        # Reject vault-side file-path and routing options (read-oracle,
        # arbitrary file write via known-hosts, deny-list bypass via
        # ProxyJump). See _VAULT_DENY_SSH_OPTIONS.
        for k in list(ssh_options.keys()):
            if isinstance(k, str) and k.lower() in _VAULT_DENY_SSH_OPTIONS:
                dropped.append(k)
                del ssh_options[k]
        if dropped:
            _log("WARN", "save dropped ssh_options keys: {}".format(dropped))

        if body.get("aad_v") != _AAD_VERSION:
            return _bad("aad_v {} required: the blob must bind its "
                        "destination".format(_AAD_VERSION))
        rec = {"host": host, "port": port, "username": username,
               "iv": iv_b64, "ct": ct_b64, "aad_v": _AAD_VERSION}
        if ssh_options:
            rec["ssh_options"] = ssh_options

        with _creds_lock:
            # RMW must be atomic — without the outer lock, a concurrent save
            # to a different (vault_id, conn_id) slot could read the same
            # pre-state and clobber our update on its own save.
            data = _load_creds()
            if _creds_unreadable is not None:
                self._reply_creds_unreadable("save")
                return
            new_vaults = dict(data.get("vaults", {}))
            slot = dict(new_vaults.get(vault_id, {}))
            slot[conn_id] = rec
            new_vaults[vault_id] = slot
            new_data = {"version": _CREDS_SCHEMA_VERSION, "vaults": new_vaults}
            _save_creds_atomic(new_data)

        _access_log_emit("save", self._client_ip(), result="ok",
                         target_host=host, target_user=username,
                         target_port=port)
        self._json({})

    def _delete_credential(self):
        ip = self._client_ip()
        if not _check_rate_limit(ip):
            _access_log_emit("save_delete", ip, result="rate_limited")
            self._json({"error": "too many requests", "code": "rate_limited"}, 429)
            return
        if not _vault_available():
            self._reply_vault_unavailable()
            return
        params = urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query)
        vault_id = (params.get("vault_id", [""])[0] or "").strip()
        conn_id  = (params.get("conn_id",  [""])[0] or "").strip()
        if not _VAULT_ID_RE.match(vault_id) or not _CONN_ID_RE.match(conn_id):
            self._json({"error": "vault_input_invalid",
                        "detail": "invalid vault_id or conn_id"}, 400)
            return
        with _creds_lock:
            data = _load_creds()
            if _creds_unreadable is not None:
                # Not "not found": the entry may well be in the file we
                # cannot read, and a client would drop its card on a 404.
                self._reply_creds_unreadable("save_delete")
                return
            slot = dict(data.get("vaults", {}).get(vault_id, {}))
            if conn_id not in slot:
                self._json({"error": "not found"}, 404)
                return
            slot.pop(conn_id)
            new_vaults = dict(data.get("vaults", {}))
            if slot:
                new_vaults[vault_id] = slot
            else:
                # Reap empty vault entry so iteration stays cheap.
                new_vaults.pop(vault_id, None)
            new_data = {"version": _CREDS_SCHEMA_VERSION,
                        "vaults": new_vaults}
            _save_creds_atomic(new_data)
        _access_log_emit("save_delete", self._client_ip(), result="ok")
        # 204 No Content
        self.send_response(204)
        self.end_headers()

    # ── Connect ─────────────────────────────────────────────────────

    def _connect_pinned(self):
        self._connect(require_pin=True)

    def _connect(self, require_pin=False):
        # Rate limit by IP
        ip = self._client_ip()
        t0 = time.time()
        if not _check_rate_limit(ip):
            _log("WARN", "rate limited: {}".format(ip))
            _access_log_emit("connect", ip, result="rate_limited")
            self._json({"error": "too many connection attempts", "code": "rate_limited"}, 429)
            return

        body = self._json_body()
        if body is None:
            return

        cols = clamp(body.get("cols"), MIN_COLS, MAX_COLS, 80)
        rows = clamp(body.get("rows"), MIN_ROWS, MAX_ROWS, 24)
        is_bg = bool(body.get("background", False))
        host_key_pin = body.get("host_key_pin")
        if (require_pin or "host_key_pin" in body) and host_key_pin != "":
            try:
                _host_key_fingerprint(host_key_pin)
            except (ValueError, TypeError):
                self._json({"error": "invalid SSH public host key"}, 400)
                return

        # Persistent session flags. `resume_slot_id` implies persistent=true and
        # reuses the existing tmux session on the target. `slot_id` + persistent
        # starts a new session that later refreshes can resume.
        resume_slot_id = (body.get("resume_slot_id") or "").strip()
        slot_id_in = (body.get("slot_id") or "").strip()
        persistent = bool(body.get("persistent", False)) or bool(resume_slot_id)
        if persistent:
            slot_id = resume_slot_id or slot_id_in
            if not _SLOT_ID_RE.match(slot_id):
                self._json({"error": "invalid slot_id"}, 400)
                return
        else:
            slot_id = None

        tmux_cmd = (body.get("tmux_cmd") or "tmux").strip()
        if not _TMUX_CMD_RE.match(tmux_cmd):
            self._json({"error": "invalid tmux_cmd"}, 400)
            return
        tmux_options = _validate_tmux_options(body) if persistent else []

        # Resolve credentials: saved vault card, named connection, or manual body.
        conn_name = body.get("connection", "").strip()
        sv_vault = (body.get("vault_id") or "").strip()
        sv_conn  = (body.get("conn_id")  or "").strip()
        sv_vkey  = body.get("vault_key") or ""
        is_saved = bool(sv_vault or sv_conn or sv_vkey)
        ssh_options = {}
        if is_saved:
            # ── Saved-variant: resolve host/username/password from vault ──
            if not _vault_available():
                self._reply_vault_unavailable()
                return
            if not _VAULT_ID_RE.match(sv_vault) or not _CONN_ID_RE.match(sv_conn):
                self._json({"error": "vault_input_invalid",
                            "detail": "invalid vault_id or conn_id"}, 400)
                return
            try:
                vault_key_bytes = base64.b64decode(sv_vkey, validate=True)
            except (binascii.Error, ValueError):
                self._json({"error": "vault_input_invalid",
                            "detail": "vault_key must be base64"}, 400)
                return
            if len(vault_key_bytes) != 32:
                self._json({"error": "vault_input_invalid",
                            "detail": "vault_key must be 32 bytes"}, 400)
                return
            data = _load_creds()
            if _creds_unreadable is not None:
                # The entry may exist in the file we cannot read; "not
                # found" would send the client down its vault_not_found
                # path (a stale card) for what is an operator problem.
                self._reply_creds_unreadable("connect")
                return
            rec = data.get("vaults", {}).get(sv_vault, {}).get(sv_conn)
            if rec is None:
                _access_log_emit("connect", ip, result="cred_not_found")
                self._json({"error": "saved entry not found"}, 404)
                return
            try:
                rec_aad_v = 2 if rec.get("aad_v") == 2 else 1
                plaintext = _decrypt_credential(
                    vault_key_bytes, rec.get("iv", ""), rec.get("ct", ""),
                    sv_vault, sv_conn,
                    aad=_credential_aad(
                        sv_vault, sv_conn, rec_aad_v,
                        rec.get("host"), rec.get("port", 22),
                        rec.get("username")))
            except InvalidTag:
                _access_log_emit("connect", ip, result="cred_decrypt_failed")
                # 400 not 401 — avoid upstream auth re-prompt loops.
                self._json({"error": "vault_decrypt_failed"}, 400)
                return
            except (ValueError, RuntimeError) as e:
                self._json({"error": "vault_input_invalid",
                            "detail": str(e)}, 400)
                return
            try:
                creds = json.loads(plaintext.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._json({"error": "vault_decrypt_failed",
                            "detail": "blob plaintext is not JSON"}, 400)
                return
            if not isinstance(creds, dict):
                # AAD-bound blob decrypted cleanly but plaintext isn't a
                # JSON object — hand-edited file, or a vault payload from
                # a future schema. Cannot extract password/key safely.
                self._json({"error": "vault_decrypt_failed",
                            "detail": "blob plaintext is not a JSON object"}, 400)
                return
            host = (rec.get("host") or "").strip()
            port = clamp(rec.get("port"), MIN_PORT, MAX_PORT, 22)
            username = (rec.get("username") or "").strip()
            ssh_options = rec.get("ssh_options") or {}
            if isinstance(ssh_options, dict):
                # Drop vault-side file-path/routing entries even if a prior
                # version stored them; the operator config (websh.json) is the
                # trusted source for these. See _VAULT_DENY_SSH_OPTIONS.
                ssh_options = {k: v for k, v in ssh_options.items()
                               if isinstance(k, str)
                               and k.lower() not in _VAULT_DENY_SSH_OPTIONS}
            else:
                ssh_options = {}
            password = creds.get("password") or ""
            key = creds.get("key") or ""
            key_pass = creds.get("key_pass") or ""
            if not isinstance(password, str) or not isinstance(key, str) \
                    or not isinstance(key_pass, str):
                self._json({"error": "vault_decrypt_failed",
                            "detail": "non-string credential field"}, 400)
                return
            # Mirror manual-mode client routing (websh.js:816): for a
            # passphrase-protected key, the passphrase rides into the
            # password field so the PTY auth-detector answers the
            # "Enter passphrase for key" prompt with it. SSHSession
            # doesn't have a separate key_pass arg by design — it
            # pipes whatever's in `password` to whatever ssh prompts.
            if key and key_pass and not password:
                password = key_pass
            # Best-effort scrub of bytearrays. Python str copies in
            # `password`/`key` linger until GC; hardened deploy recipe
            # is what actually closes the read window.
            try:
                pa = bytearray(plaintext)
                for i in range(len(pa)):
                    pa[i] = 0
            except TypeError:
                pass
            try:
                ka = bytearray(vault_key_bytes)
                for i in range(len(ka)):
                    ka[i] = 0
            except TypeError:
                pass
        elif conn_name:
            entry = find_config_connection(conn_name)
            if not entry:
                self._json({"error": "connection not found"}, 404)
                return
            host = entry.get("host", "")
            port = clamp(entry.get("port"), MIN_PORT, MAX_PORT, 22)
            ssh_options = entry.get("ssh_options", {})
            fixed_user = entry.get("username", "")
            username = fixed_user
            if entry.get("kind") == "prompt" and not fixed_user:
                username = body.get("username", "").strip()
            # A profile can be edited between /config and /connect, or
            # while a pane is open. Check the target the visitor saw
            # before using any credentials. Old clients omit this guard.
            if "expected_target" in body:
                expected = body["expected_target"]
                if (not isinstance(expected, dict)
                        or not isinstance(expected.get("host"), str)
                        or type(expected.get("port")) is not int
                        or not isinstance(expected.get("username"), str)):
                    self._json({"error": "invalid expected_target"}, 400)
                    return
                if (expected["host"] != host or expected["port"] != port
                        or expected["username"] != username):
                    self._json({"error": "connection target changed",
                                "code": "target_changed"}, 409)
                    return
            if entry.get("kind") == "prompt":
                # User supplies credentials at connect time.
                password = body.get("password", "")
                key = body.get("key", "")
                if not username:
                    self._json({"error": "username is required"}, 400)
                    return
                if not password and not key:
                    self._json({"error": "password or key is required"}, 400)
                    return
                if not fixed_user:
                    ok, err = check_prompt_user(entry, username)
                    if not ok:
                        self._json({"error": err}, 403)
                        return
            else:
                password = entry.get("password", "")
                key = entry.get("key", "")
        else:
            host = body.get("host", "").strip()
            username = body.get("username", "").strip()
            port = clamp(body.get("port"), MIN_PORT, MAX_PORT, 22)
            password = body.get("password", "")
            key = body.get("key", "")

        if not host or not username:
            self._json({"error": "host and username are required"}, 400)
            return

        # Reject anything that isn't a plain hostname/IP + login name:
        # ssh flags (`-o...`), and the `user@host` / `ssh://` destination
        # forms that getaddrinfo() cannot resolve - which is how they
        # used to bypass the deny-list (resolution failure = fall-open).
        if not _valid_host(host) or not _valid_username(username):
            self._json({"error": "invalid host or username"}, 400)
            return

        # A saved vault card or a free-form manual POST must pass
        # _target_policy() (named connections were vetted above). A saved
        # card may carry the `connection` name it was saved from — passed as
        # a disambiguation hint only; is_saved still routes it here, so a
        # card cannot skip the gate by also setting `connection`.
        if is_saved or not conn_name:
            cfg = load_config()
            ok, deny_err, profile = _target_policy(
                cfg, host, port, username, is_saved, conn_name)
            if not ok:
                _access_log_emit("connect", ip, result="deny_blocked",
                                 target_host=host, target_user=username)
                # Feed the scan-pattern detector for deny-list rejections
                # (real scans, restrict_hosts off) and for saved-card
                # rejections under restrict_hosts — a saved card is a real
                # accept/reject surface, so host/slot probing through it
                # should accumulate. A stale-UI manual POST under
                # restrict_hosts still does NOT (the deny_blocked record
                # still surfaces it); the detector keys on distinct hosts,
                # so one honest broken card never trips it, only a sweep does.
                if ((not cfg["restrict_hosts"] or is_saved)
                        and _record_deny_for_scan(ip, host)):
                    # Separate scan_pattern record so fail2ban can ban on
                    # this signal without also banning deny_blocked typos.
                    _access_log_emit("connect", ip, result="scan_pattern",
                                     target_host=host, target_user=username)
                self._json({"error": deny_err}, 403)
                return
            if profile is not None:
                # The card stores credentials, not operator policy. Never
                # merge client options: SSH option names are case-insensitive
                # and the first occurrence of several options wins.
                ssh_options = profile.get("ssh_options", {})
            elif is_saved and host_key_pin is not None:
                # A card cannot opt out of host verification. Only an
                # authorized Prompt profile can supply trust settings.
                ssh_options = {k: v for k, v in ssh_options.items()
                               if k.lower() not in _HOST_TRUST_OPTIONS}

        # Check session limits and reserve a counted slot atomically.
        # Per-IP cap (if enabled) runs first so a single abuser cannot
        # starve everyone else by holding all the global slots. fg/bg
        # are counted separately for the global caps (a file-transfer
        # side channel should not push a user out of an interactive
        # session and vice versa) but they share the per-IP bucket —
        # abuse is abuse regardless of classification.
        #
        # We insert a _SessionPlaceholder under the gate lock and only
        # then drop it to spawn ssh (which is wall-clock-slow). The next
        # connect from the same IP / class observes a count that
        # includes this in-flight slot, closing the TOCTOU window where
        # N concurrent connects all observed `count == cap-1` and all
        # passed the gate. Either we swap the placeholder for the real
        # Session on success, or pop it on failure.
        sid = str(uuid.uuid4())
        with sessions_lock:
            if MAX_SESSIONS_PER_IP > 0:
                per_ip = _per_ip_session_count(ip)
                if per_ip >= MAX_SESSIONS_PER_IP:
                    _log("WARN", "per-IP session cap hit: ip={} count={}".format(
                        ip, per_ip))
                    _access_log_emit("connect", ip,
                                     result="session_cap_per_ip",
                                     target_host=host, target_user=username)
                    self._json({"error": "too many active sessions from your IP",
                                "code": "session_cap_per_ip"},
                               429)
                    return
            if is_bg:
                count = sum(1 for s in sessions.values()
                            if s.is_background and _occupies_session_slot(s))
                if count >= MAX_BG_SESSIONS:
                    _access_log_emit("connect", ip,
                                     result="session_cap_global",
                                     target_host=host, target_user=username,
                                     classification="background")
                    self._json({"error": "too many background sessions",
                                "code": "session_cap_background"}, 429)
                    return
            else:
                count = sum(1 for s in sessions.values()
                            if not s.is_background and _occupies_session_slot(s))
                if count >= MAX_SESSIONS:
                    _access_log_emit("connect", ip,
                                     result="session_cap_global",
                                     target_host=host, target_user=username,
                                     classification="foreground")
                    self._json({"error": "too many active sessions",
                                "code": "session_cap_global"}, 429)
                    return
            sessions[sid] = _SessionPlaceholder(client_ip=ip,
                                                is_background=is_bg)

        session = None
        try:
            session = SSHSession(
                session_id=sid,
                host=host,
                port=port,
                username=username,
                password=password,
                cols=cols,
                rows=rows,
                key=key,
                ssh_options=ssh_options,
                is_background=is_bg,
                persistent=persistent,
                slot_id=slot_id,
                tmux_cmd=tmux_cmd,
                tmux_options=tmux_options,
                client_ip=ip,
                **({"host_key_pin": host_key_pin} if host_key_pin is not None else {})
            )
            if host_key_pin is not None:
                offer = session.host_key_offer()
                if offer:
                    with sessions_lock:
                        sessions.pop(sid, None)
                    session.close()
                    self._json(offer, 409)
                    return
            # Identity stamp for header-trust auth: every session
            # endpoint compares this against the request's identity.
            # Empty when the feature is off (and never compared then).
            session.owner = self._client_identity()
            with sessions_lock:
                # Swap placeholder for the real Session. The slot was
                # already counted under the gate lock, so this never
                # bumps any cap.
                sessions[sid] = session
                # The child may have exited before the placeholder swap.
                if not _occupies_session_slot(session):
                    _trim_finished_sessions()

            time.sleep(CONNECT_SETTLE_TIME)
            _log("INFO", "new session {} for {}@{}:{}{}".format(
                _audit_id(sid), username, host, port,
                " [persistent]" if persistent else ""))
            # NOT forgiven here: "ssh spawned" is not "authenticated". A
            # scanner interleaving one connect to any non-denied host
            # (auth failing is fine) used to reset its own counter. The
            # forgiveness happens in _input, on the first real keystroke
            # of a session that did not fail auth - see _forgive_scan_for_ip.
            _access_log_emit("connect", ip, result="ok", sid=sid,
                             auth_user=self._client_identity(),
                             target_host=host, target_user=username,
                             persistent=persistent,
                             latency_ms=int((time.time() - t0) * 1000))
            self._json({
                "session_id": sid,
                "status": "connecting",
                "alive": session.alive,
                "auth_failed": session.auth_failed,
                "persistent": persistent,
                **({"tmux_attach": session.tmux_attach}
                   if persistent and isinstance(getattr(session, "tmux_attach", None), str) else {}),
                "slot_id": slot_id,
                "tmux_cmd": session.tmux_cmd,
                **({"host_key_policy": session.host_key_policy} if host_key_pin is not None else {})
            })
        except Exception as e:
            # Spawn failed before the swap. Pop the placeholder so it
            # does not occupy a counted slot forever, and (if the real
            # Session was constructed but registry insert raised) close
            # it. The pop is best-effort: if the swap above already ran
            # and a later step raised, we'd be popping the real Session
            # — that's fine, close() below releases its resources.
            with sessions_lock:
                stale = sessions.pop(sid, None)
            if session is not None:
                session.close()
            elif stale is not None and hasattr(stale, "close"):
                # Placeholder pop — no-op close() but keep the call
                # symmetric with the real-session branch.
                stale.close()
            _access_log_emit("connect", ip, result="error",
                             target_host=host, target_user=username,
                             error=str(e)[:200])
            self._json({"error": str(e)}, 500)

    # ── I/O endpoints (input / output / stream / resize) ────────────

    def _input(self):
        t_recv = time.monotonic()      # input_lat `srv` starts here
        # The one JSON handler that used to parse its own body: a valid-
        # JSON non-object ([1,2], "str") reached body.get() outside the
        # try and the AttributeError dropped the connection with no
        # response. _json_body() covers that and the media-type gate.
        body = self._json_body()
        if body is None:
            return

        sid = body.get("session_id", "")
        session = self._require_session(sid)
        if session is None:
            return

        try:
            data = body.get("data", "")
            if not isinstance(data, str):
                self._json({"error": "data must be a string"}, 400)
                return
            if "resume_tmux" in body:
                if self._side_channel_throttled():
                    return
                if not session.resumed_tmux(body["resume_tmux"]):
                    self._json({"ok": False, "code": "tmux_changed",
                                "error": "could not confirm the previous tmux pane"}, 409)
                    return
            # Measurement must never fail or hold a keystroke: a session
            # object without the hooks, or any error in them, just goes
            # unmeasured.
            if data:
                before = getattr(session, "lat_before_write", None)
                if before is not None:
                    try:
                        before()
                    except Exception:
                        pass
            ok = session.write(data.encode("utf-8"))
            if ok and data:
                note = getattr(session, "lat_note_input", None)
                if note is not None:
                    try:
                        note(t_recv, time.monotonic())
                    except Exception:
                        pass
            if ok and session.alive and not session.auth_failed \
                    and data.strip():
                # A real keystroke into a session that did not fail auth
                # is the "this IP is a person" signal the scan-pattern
                # detector forgives on (see _forgive_scan_for_ip).
                _forgive_scan_for_ip(self._client_ip())
            reply = {"ok": ok, "alive": session.alive}
            if not ok:
                # Not a before-write refusal. Some bytes may already
                # have reached the shell, so clients must not retry.
                reply["code"] = "input_incomplete"
            # Where the session's output stands. A client whose output
            # channel died quietly (Wi-Fi switched, laptop slept: no FIN,
            # no error) sees its own cursor fall behind this and restarts
            # the channel, instead of showing nothing until a reload.
            end = getattr(session, "_replay_end", None)
            if isinstance(end, int):
                reply["cursor"] = end
            self._json(reply)
        except Exception as e:
            self._json({"error": "input error: " + str(e)}, 500)

    @staticmethod
    def _output_state(session, cursor):
        """Only the reader of the last retained byte may see a terminal
        flag. Check completion FIRST. Once published, the replay end and
        auth result are final, even if the PTY finished just after this
        request read a shorter prefix (or nothing at all)."""
        done = getattr(session, "_finished_at", None if session.alive else 0) is not None
        auth_failed = session.auth_failed
        if cursor is None:
            pending = bool(getattr(session, "output_buf", None))
        else:
            pending = cursor < getattr(session, "_replay_end", cursor)
        if not done or pending:
            return True, False
        return False, auth_failed

    def _output(self):
        params = urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query)
        sid = params.get("session_id", [""])[0]

        session = self._require_session(sid)
        if session is None:
            return
        cursor = self._output_cursor(params)

        # Long-poll: wait up to POLL_TIMEOUT seconds for data. Bail
        # early if the client hung up so we don't drain bytes into a
        # closed socket (read() is destructive — those bytes would
        # be lost) and don't spin a worker for the full timeout.
        # Wait machinery: the PTY reader calls session._signal()
        # (a threading.Event) on every output_buf update; we park in
        # session.wait_for_data() which interleaves Event waits with
        # non-blocking selector polls of the client socket for FIN
        # detection. The selector is built once and reused across
        # iterations to avoid epoll_create1+close churn.
        deadline = time.time() + POLL_TIMEOUT
        sel = self._build_session_selector(session)
        try:
            while True:
                if self._client_gone():
                    return
                if _shutting_down:
                    # Transient for the client (it retries the SAME
                    # session); the restarted server then says 404 and
                    # the pane re-attaches. Not {"alive": false}, which
                    # means the remote shell itself ended.
                    self._json({"error": "server restarting",
                                "code": "restarting"}, 503)
                    return
                extra = {}
                if cursor is None:
                    data = session.read()
                else:
                    data, nxt, lost, reset = session.read_since(cursor)
                    extra = {"cursor": nxt}
                    if lost or reset:
                        extra.update({"lost": lost, "reset": reset})
                alive, auth_failed = self._output_state(session, extra.get("cursor"))
                if _shutting_down:
                    continue    # answered as 503 at the loop top
                remaining = deadline - time.time()
                if data or len(extra) > 1 or not alive or remaining <= 0:
                    # If the client hung up between read() and write(), we
                    # would still lose these bytes — push them back on
                    # failure so the next /api/output picks them up
                    # (legacy readers; a cursor reader asks again).
                    body = {
                        "data": base64.b64encode(data).decode("ascii"),
                        "alive": alive,
                        "auth_failed": auth_failed,
                    }
                    body.update(extra)
                    try:
                        self._json(body)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        if cursor is None:
                            session.unread(data)
                        raise
                    return
                session.wait_for_data(self.connection, remaining,
                                      selector=sel)
        finally:
            try:
                sel.close()
            except Exception:
                pass

    @staticmethod
    def _output_shares(entries, selected):
        """Split the raw byte budget equally among backlogged readers.

        Satisfy the smallest requests first, so quiet panes leave their
        share for busy ones. Estimate from offsets only. A PTY may append
        or trim during allocation, so the one read_since per entry below
        is authoritative for the bytes, cursor and any replay gap. Two
        consecutive reads could have a gap between them.
        """
        budget = 1024 * 1024
        if len(entries) == 1:
            return [budget]
        shares = [0] * len(entries)
        requests = []
        for i, (session, _, _) in enumerate(selected):
            if session is None:
                continue
            need = session.available_since(entries[i]["since"])
            if need:
                requests.append((need, i))
        requests.sort()
        for pos, (need, i) in enumerate(requests):
            shares[i] = min(need, budget // (len(requests) - pos))
            budget -= shares[i]
        return shares

    def _output_many(self):
        """One cursor long-poll shared by every pane without an SSE slot.

        Register one private wake socket in ALL sessions before reading
        any of them. Every signal then either precedes its cursor read,
        or leaves a byte for the following select: no lost-wake window,
        and no shared Event to clear under another page's waiting poll.
        Replies are in request order, with a status per session so one
        missing or forbidden pane cannot disconnect its neighbours.
        """
        body = self._json_body()
        if body is None:
            return
        entries = body.get("sessions")
        if not isinstance(entries, list) or not entries:
            self._json({"error": "sessions must be a nonempty list"}, 400)
            return
        # Fit every possible live session without adding a pane limit,
        # but bound error envelopes and repeated replay allocations.
        if len(entries) > max(128, MAX_SESSIONS + MAX_BG_SESSIONS):
            self._json({"error": "too many output sessions"}, 400)
            return
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict) or \
                    not isinstance(entry.get("session_id"), str) or \
                    not isinstance(entry.get("since"), int) or \
                    isinstance(entry["since"], bool) or entry["since"] < 0:
                self._json({"error": "each session needs session_id and since"}, 400)
                return
            if entry["session_id"] in seen:
                self._json({"error": "duplicate output session"}, 400)
                return
            seen.add(entry["session_id"])

        # Validate ownership for every entry before the first read.
        # _require_session writes its reply immediately, so its checks
        # are repeated here to return errors inside the batch instead.
        identity = self._client_identity()
        selected = []
        with sessions_lock:
            for entry in entries:
                sid = entry["session_id"]
                session = sessions.get(sid) if self._valid_sid(sid) else None
                if session is None or isinstance(session, _SessionPlaceholder):
                    selected.append((None, 404, {"error": "session not found"}))
                elif WEBSH_AUTH_HEADER and getattr(session, "owner", "") != identity:
                    selected.append((None, 403, {"error": "forbidden"}))
                    _access_log_emit("authz_denied", self._client_ip(),
                                     sid=sid, auth_user=identity)
                else:
                    selected.append((session, 200, None))

        wake_r = wake_w = sel = None
        registered = []
        try:
            wake_r, wake_w = socket.socketpair()
            wake_r.setblocking(False)
            wake_w.setblocking(False)
            sel = self._build_session_selector(None)
            sel.register(wake_r, selectors.EVENT_READ)
            for session, _, _ in selected:
                if session is not None and session not in registered:
                    with session._waiters_lock:
                        session._waiters.add(wake_w)
                    registered.append(session)
            deadline = time.monotonic() + POLL_TIMEOUT
            while True:
                if self._client_gone():
                    return
                if _shutting_down:
                    self._json({"error": "server restarting",
                                "code": "restarting"}, 503)
                    return
                # Drain BEFORE reading the sessions: data signalled
                # during/after those reads must remain selectable.
                try:
                    while wake_r.recv(4096):
                        pass
                except BlockingIOError:
                    pass
                outputs = []
                ready = False
                shares = self._output_shares(entries, selected)
                for entry, (session, status, error), share in zip(entries, selected, shares):
                    if session is None:
                        outputs.append({"status": status, "payload": error})
                        ready = True
                        continue
                    data, cursor, lost, reset = session.read_since(
                        entry["since"], max_bytes=share)
                    # A stopped child may still have more than its
                    # share buffered. Terminal flags end the client's
                    # loop, so defer them until its cursor drains the
                    # final retained bytes (including auth-failure text).
                    alive, auth_failed = self._output_state(session, cursor)
                    payload = {"data": base64.b64encode(data).decode("ascii"),
                               "cursor": cursor, "alive": alive,
                               "auth_failed": auth_failed}
                    if lost or reset:
                        payload.update({"lost": lost, "reset": reset})
                    outputs.append({"status": 200, "payload": payload})
                    # Completion may have raced an empty read. Reply
                    # immediately in that case as well, so the client
                    # asks for the final bytes at its unchanged cursor.
                    ready = ready or bool(data) or bool(lost) or reset or \
                        not session.alive or session.auth_failed
                remaining = deadline - time.monotonic()
                if _shutting_down:
                    continue
                if ready or remaining <= 0:
                    self._json({"outputs": outputs})
                    return
                sel.select(remaining)
        finally:
            # _signal sends under this same lock. Remove every reference
            # before closing, so it can never send to a recycled fd.
            for session in registered:
                with session._waiters_lock:
                    session._waiters.discard(wake_w)
            if sel is not None:
                sel.close()
            for sock in (wake_r, wake_w):
                if sock is not None:
                    sock.close()

    def _stream(self):
        """SSE: stream output as 'data' events until session dies or client
        disconnects. Each 'data' event carries the same JSON payload as
        /api/output ({data, alive, auth_failed}). On clean termination an
        'end' event is sent. Comment heartbeats keep proxies from idling
        the connection out."""
        params = urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query)
        sid = params.get("session_id", [""])[0]

        if not self._valid_sid(sid):
            self._json({"error": "session not found"}, 404)
            return
        if WEBSH_AUTH_HEADER:
            # Ownership BEFORE the slot-acquisition loop: a non-owner
            # must not be able to (a) momentarily steal the stream slot
            # or (b) learn streaming-vs-idle from a 409-vs-403 split.
            with sessions_lock:
                probe = sessions.get(sid)
            if (probe is not None
                    and not isinstance(probe, _SessionPlaceholder)
                    and getattr(probe, "owner", "")
                        != self._client_identity()):
                _access_log_emit("authz_denied", self._client_ip(),
                                 sid=sid, auth_user=self._client_identity())
                self._json({"error": "forbidden"}, 403)
                return
        # Acquire the per-session stream slot under sessions_lock. A second
        # /api/stream for the same session is the client reconnecting
        # (visibility resume, network blip, EventSource auto-retry), and
        # the NEWEST stream wins: the previous holder may be writing into
        # a connection that died without a FIN (laptop asleep, network
        # switched), which TCP only notices minutes later. It used to keep
        # the slot all that time and every reconnect got a 409 - and the
        # client then gave up on SSE for good. Bump the generation and wake
        # the holder; it steps aside before its next read (output is read
        # by cursor, so nothing is lost) and releases the slot in ms. A
        # holder blocked inside a write can't look; after the deadline a
        # 409 still keeps a truly stuck one from deadlocking the client.
        deadline = time.time() + 2.0
        session = None
        duplicate = False
        bumped_to = None
        bumped_at = 0.0
        my_gen = 0
        while True:
            with sessions_lock:
                session = sessions.get(sid)
                if session is None:
                    break
                # During the connect window the registry entry is a
                # _SessionPlaceholder, whose __slots__ omit _stream_active —
                # dereferencing it would raise AttributeError out of do_GET
                # (500 / crashed worker). Treat a not-yet-real session as
                # not-found so the client (EventSource) simply retries.
                if isinstance(session, _SessionPlaceholder):
                    session = None
                    break
                if not session._stream_active:
                    session._stream_active = True
                    my_gen = getattr(session, "_stream_gen", 0)
                    if bumped_to is not None:
                        session._stream_taken_at = time.time()
                    break
                gen = getattr(session, "_stream_gen", 0)
                # A takeover only once in a while per session: two live
                # tabs on the same session (both restored it from
                # localStorage) would otherwise evict each other every
                # few seconds for ever. The second one gets the 409 and
                # settles on long-poll, as before; a holder that is
                # really dead is taken over on the first try.
                may_take = (time.time() - getattr(session, "_stream_taken_at", 0.0)
                            >= STREAM_TAKEOVER_MIN_GAP)
                if may_take and (bumped_to is None or
                                 # The slot changed hands to someone who
                                 # acquired with our generation (an entrant
                                 # racing us) - ask again, once they have
                                 # had time to step aside.
                                 (gen == bumped_to and
                                  time.time() - bumped_at > 0.3)):
                    session._stream_gen = gen + 1
                    bumped_to = gen + 1
                    bumped_at = time.time()
                    session._signal()
            if time.time() >= deadline:
                duplicate = True
                break
            time.sleep(0.01)
        if duplicate:
            self._json({"error": "stream already active for this session"}, 409)
            return
        if session is None:
            self._json({"error": "session not found"}, 404)
            return

        try:
            self._stream_session(session, self._output_cursor(params),
                                 gen=my_gen)
        finally:
            # Release the per-session stream slot regardless of how the
            # body exited (clean end, BrokenPipe, exception). Done under
            # sessions_lock to keep the acquire/release symmetric and
            # ordered with concurrent _stream entrants.
            with sessions_lock:
                session._stream_active = False

    def _stream_session(self, session, cursor=None, gen=None):
        """Body of /api/stream once the per-session slot is held.

        With a cursor (current clients) output is read with read_since():
        nothing is consumed, every data event carries `cursor` and an SSE
        `id:` of the offset after it, and a write that silently went
        nowhere costs nothing - the next connection asks again from the
        client's own cursor. Without one (older cached clients) the
        original destructive read()/unread() path is used unchanged."""
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache, no-store")
            # We deliberately don't send "Connection: keep-alive": this is
            # HTTP/1.0 and we have no Content-Length. The client signals
            # end-of-stream by seeing the connection close, which the
            # server does naturally once the session dies.
            self.send_header("Connection", "close")
            # Tell nginx and similar proxies not to buffer the response.
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.flush()
            # Two-part priming. First, a comment line — purely human-
            # readable, useful when inspecting the stream with curl or
            # in DevTools' network tab; EventSource itself doesn't fire
            # any event for SSE comments, so this can't disarm the
            # client's first-message timer on its own.
            self.wfile.write(b": ok\n\n")
            # Second, a real (empty) 'data' event. THIS is the actual
            # body-side proof of flushability the client's first-message
            # timer waits for. Buffering proxies hold the body and never
            # let it through (timer fires, fallback to long-poll); a
            # healthy channel delivers it instantly even on a session
            # that has nothing to print yet (idle reconnect, quiet tmux
            # pane, long-running command with no output).
            # On an ended session the first event is the actual tail
            # (or end). A terminal primer would make cached clients
            # close before the tail, a fake live one could trigger Save.
            if session.alive and not session.auth_failed and not _shutting_down:
                primer = {"data": "", "alive": True, "auth_failed": False}
                if cursor is not None:
                    primer["cursor"] = cursor
                self.wfile.write(
                    ("event: data\ndata: " + json.dumps(primer) + "\n\n")
                    .encode("utf-8"))
            self.wfile.flush()
            # Connecting to /api/stream is itself proof of user interest in
            # the session. Without this bump, a quiet pane (idle vim, idle
            # tmux) reconnected from a freshly-foregrounded tab can still
            # be reaped by the SESSION_TIMEOUT idle watchdog 5 minutes
            # later, because last_activity hasn't moved since before the
            # browser froze the tab.
            session.last_activity = time.time()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

        last_send = time.time()
        KEEPALIVE = 15  # seconds between heartbeats when no real data

        # If wfile.write fails after we've already drained bytes, push
        # them back so the next reader (long-poll fallback or a fresh
        # /api/stream) can deliver them. Without this, every transport
        # switch silently loses whatever was in flight. Detection of a
        # half-closed connection (browser closed EventSource, or the
        # PHP proxy aborted) goes via _client_gone() before each read,
        # which catches the case where the write side hasn't yet
        # noticed the peer's FIN.
        data = b""
        sel = self._build_session_selector(session)
        try:
            while True:
                if self._client_gone():
                    if data and cursor is None:
                        session.unread(data)
                    return
                if _shutting_down:
                    # Drop the connection without 'end': the client sees
                    # a broken stream, the restarted server answers 404,
                    # and the pane re-attaches (tmux) or reconnects. Also
                    # before any read - the PTY teardown's terminal reset
                    # must not reach a screen that is about to resume.
                    return
                if gen is not None and getattr(session, "_stream_gen", 0) != gen:
                    # A newer stream for this session asked for the slot:
                    # this connection is the stale one. Nothing was read
                    # this round, so nothing is lost.
                    return
                extra = {}
                if cursor is None:
                    data = session.read()
                else:
                    data, nxt, lost, reset = session.read_since(cursor)
                    if lost or reset:
                        extra = {"lost": lost, "reset": reset}
                    if not data and not extra:
                        nxt = cursor
                alive, auth_failed = self._output_state(
                    session, nxt if cursor is not None else None)
                if _shutting_down:
                    return
                if data or extra:
                    body = {
                        "data": base64.b64encode(data).decode("ascii"),
                        "alive": alive,
                        "auth_failed": auth_failed,
                    }
                    head = "event: data\n"
                    if cursor is not None:
                        body["cursor"] = nxt
                        body.update(extra)
                        # EventSource sends this back as Last-Event-ID on
                        # its automatic reconnect.
                        head = "id: {}\n".format(nxt) + head
                        cursor = nxt
                    self.wfile.write(
                        (head + "data: " + json.dumps(body) + "\n\n")
                        .encode("utf-8"))
                    self.wfile.flush()
                    last_send = time.time()
                    data = b""  # delivered — no need to push back on error
                    # Loop back to drain any further bytes the PTY
                    # produced while we were writing.
                    continue
                if not alive:
                    break
                # No data and session still alive: send keepalive if
                # we've been silent for too long, then park on the
                # cached client-socket selector and the data Event
                # until either the PTY produces more bytes (Event
                # signalled by _read_loop), the peer closes (FIN ->
                # client socket readable), or the keepalive deadline
                # arrives. This replaces the previous 100 Hz
                # time.sleep(POLL_INTERVAL) busy-poll.
                now = time.time()
                if now - last_send > KEEPALIVE:
                    # The comment keeps proxies from idling the stream
                    # out; the named event is what the CLIENT can see
                    # (EventSource hides comments) - its watchdog restarts
                    # a stream that has gone silent. Older clients have
                    # no listener for it and ignore it.
                    self.wfile.write(
                        b": keepalive\n\nevent: ping\ndata: {}\n\n")
                    self.wfile.flush()
                    last_send = now
                next_keepalive = last_send + KEEPALIVE
                timeout = max(0.0, next_keepalive - time.time())
                session.wait_for_data(self.connection, timeout,
                                      selector=sel)

            if _shutting_down:
                return      # see the check at the top of the loop
            # Drain any remaining buffered output before sending 'end'.
            head = "event: data\n"
            tbody = {"alive": False, "auth_failed": session.auth_failed}
            if cursor is None:
                tail = session.read()
            else:
                tail, nxt, lost, reset = session.read_since(cursor)
                tbody["cursor"] = nxt
                if lost or reset:
                    tbody.update({"lost": lost, "reset": reset})
                head = "id: {}\n".format(nxt) + head
            if tail:
                tbody["data"] = base64.b64encode(tail).decode("ascii")
                payload = json.dumps(tbody)
                try:
                    self.wfile.write(
                        (head + "data: " + payload + "\n\n")
                        .encode("utf-8"))
                    # Flush before the closing 'end' so a write failure
                    # on a buffered wfile (Python's default makefile in
                    # some setups) is attributable to *this* payload —
                    # we can unread() the right bytes.
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    if cursor is None:
                        session.unread(tail)
                    return
            end_payload = json.dumps({
                "alive": False,
                "auth_failed": session.auth_failed,
            })
            self.wfile.write(
                ("event: end\ndata: " + end_payload + "\n\n")
                .encode("utf-8"))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            # Client went away — give back any bytes we drained but
            # didn't manage to deliver (legacy readers only: a cursor
            # reader simply asks again from its own cursor).
            if data and cursor is None:
                session.unread(data)
            return
        finally:
            try:
                sel.close()
            except Exception:
                pass

    def _resize(self):
        body = self._json_body()
        if body is None:
            return

        sid = body.get("session_id", "")
        session = self._require_session(sid)
        if session is None:
            return

        cols = clamp(body.get("cols"), MIN_COLS, MAX_COLS, 80)
        rows = clamp(body.get("rows"), MIN_ROWS, MAX_ROWS, 24)
        session.resize(cols, rows)
        self._json({"ok": True})

    # ── Tmux endpoints (capture / options) ──────────────────────────

    def _tmux_capture(self):
        """GET /api/tmux_capture?session_id=...
        Returns the full tmux pane buffer as text/plain; only valid for
        persistent sessions."""
        if self._side_channel_throttled():
            return
        params = urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query)
        sid = params.get("session_id", [""])[0]
        session = self._require_session(sid)
        if session is None:
            return
        data, err = session.tmux_capture()
        if err:
            self._json({"error": err}, 502)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        # Each sealed write becomes a separate encrypted, base64-encoded
        # frame. Bound that temporary storage too, keeping the same plain
        # Content-Length and byte stream.
        view = memoryview(data)
        step = 256 * 1024
        for start in range(0, len(view), step):
            self.wfile.write(view[start:start + step])

    def _mouse_check(self):
        # A distinct route keeps a new browser from accidentally invoking
        # the unconditional cached-client action on an older server.
        self._mouse_reset(stale_only=True)

    def _mouse_reset(self, *, stale_only=False):
        """POST /api/mouse_reset or /api/mouse_check for an owned pane."""
        if self._side_channel_throttled():
            return
        body = self._json_body()
        if body is None:
            return
        session = self._require_session(body.get("session_id", ""))
        if session is None:
            return
        if not session.persistent:
            self._json({"error": "not a persistent session"}, 400)
            return
        if stale_only:
            reset, err = session.reset_mouse_reporting(stale_only=True)
            if err:
                self._json({"error": err}, 502)
            else:
                self._json({"ok": True, "reset": reset})
            return
        ok, err = session.reset_mouse_reporting()
        if not ok:
            self._json({"error": err}, 502)
            return
        self._json({"ok": True})

    def _tmux_options(self):
        """POST /api/tmux_options — push tmux options live into a
        running persistent session via the ControlMaster side-channel.
        Body shape mirrors /api/connect: tmux_set_clipboard /
        tmux_history_limit. Anything else is silently ignored by the
        same allow-list used at connect time."""
        if self._side_channel_throttled():
            return
        body = self._json_body()
        if body is None:
            return
        sid = body.get("session_id", "")
        session = self._require_session(sid)
        if session is None:
            return
        opts = _validate_tmux_options(body)
        ok, err = session.push_tmux_options(opts)
        if not ok:
            self._json({"error": err}, 502)
            return
        self._json({"ok": True, "applied": [k for k, _ in opts]})

    # ── File transfer endpoints (upload / ls / download) ────────────

    def _upload(self):
        """POST /api/upload?session_id=...&path=<rel_name>
        Body = raw file bytes. The file lands at $HOME/<rel_name> on the
        remote host through the ControlMaster side-channel (binary, no
        PTY, no base64). Path is interpreted relative to $HOME so the
        client can't escape the user's account; we still reject `..`."""
        if self._side_channel_throttled():
            return
        params = urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query)
        sid = params.get("session_id", [""])[0]
        rel_path = params.get("path", [""])[0]

        # Order matters (and is pinned by the dispatch tests): sid shape,
        # then path/size validation, then registry existence — so a bad
        # request is called out as bad even when the session is long gone.
        if not self._valid_sid(sid):
            self._json({"error": "session not found"}, 404)
            return
        if _bad_rel_path(rel_path):
            # NUL would survive base64 encoding but bash strips it from
            # variable values, so the file would silently land at a
            # different name than the client asked for. Fail loud instead.
            self._json({"error": "invalid path"}, 400)
            return

        declared = self.headers.get("Content-Length", "")
        try:
            length = int(declared) if re.fullmatch(r"[0-9]+", declared) else -1
        except ValueError:
            length = -1
        body_stream = self.rfile
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0]
        if ctype.strip().lower() == "application/json" and length >= 0:
            # A text piece: {"b64": "<base64>"}, the same bytes a raw
            # piece carries. The client falls back to it when something
            # on the user's machine blocks binary POSTs (an HTTPS-
            # intercepting security product answered every
            # application/octet-stream request itself). Everything after
            # this - offset rules, size cap, reply, access log - sees the
            # decoded bytes, exactly as for a raw piece.
            if length > UPLOAD_TEXT_MAX_BODY:
                self._json({"error": "file too large"}, 413)
                return
            try:
                raw = self.rfile.read(length)
            except socket.timeout:
                raw = b""
            if len(raw) < length:
                # The answer a cut raw piece gets (upload_file's 502).
                self._json({"error": "client sent fewer bytes than "
                                     "Content-Length"}, 502)
                return
            try:
                env = json.loads(raw.decode("utf-8"))
                b64 = env.get("b64") if isinstance(env, dict) else None
                if not isinstance(b64, str):
                    raise ValueError("no b64")
                data = base64.b64decode(b64, validate=True)
            except Exception:
                self._json({"error": "invalid upload body"}, 400)
                return
            body_stream = io.BytesIO(data)
            length = len(data)
        # Only an explicit first piece may create an empty file. Its
        # normal size check and non-truncating write protect existing
        # bytes. Missing lengths and empty legacy overwrites stay errors.
        if length < 0 or (length == 0 and params.get("offset") != ["0"]):
            self._json({"error": "empty body"}, 400)
            return
        # `offset`: this body is one piece of the file, to be appended at
        # that position (see SSHSession.upload_file). Pieces are how an
        # upload survives a network that cuts long or large requests - a
        # corporate proxy, a VPN - and how a dropped piece is retried
        # without resending the file.
        offset = None
        raw_off = params.get("offset", [None])[0]
        if raw_off is not None:
            try:
                offset = int(raw_off)
            except ValueError:
                offset = -1
            if offset < 0 or offset > MAX_UPLOAD_SIZE:
                self._json({"error": "invalid offset"}, 400)
                return
        if length + (offset or 0) > MAX_UPLOAD_SIZE:
            self._json({"error": "file too large"}, 413)
            return

        session = self._require_session(sid)
        if session is None:
            return

        ok, err = session.upload_file(rel_path, body_stream, length,
                                      offset=offset)
        host_for_log = getattr(session, "_host", "")
        if not ok and err.startswith("offset mismatch size="):
            # Not a failure of this request: the client resumes from the
            # size the remote file really has.
            self._json({"error": "offset mismatch",
                        "size": int(err.rsplit("=", 1)[1])}, 409)
            return
        if not ok:
            _log("WARN", "upload failed sid={} path={} err={}".format(
                _audit_id(sid), rel_path, err))
            _access_log_emit("upload", self._client_ip(), sid=sid,
                             target_host=host_for_log, path=rel_path,
                             bytes=length, result="error", error=err)
            self._json({"error": err}, 502)
            return
        session.last_activity = time.time()
        # Audit the transfer (see the matching download emit) so files
        # pushed in through a logged-in session are visible to the access
        # log. The path is sanitized + capped by the access-log layer.
        _access_log_emit("upload", self._client_ip(), sid=sid,
                         target_host=host_for_log, path=rel_path,
                         bytes=length, result="ok")
        reply = {"ok": True, "bytes": length, "path": "$HOME/" + rel_path}
        if offset is not None:
            reply["size"] = offset + length
        self._json(reply)

    def _upload_finalize(self):
        """POST /api/upload_finalize — place $HOME/<tmp> through the
        ControlMaster side channel, without touching terminal input.
        The browser supplies dir for a selected folder, home=true for
        a short-lived pane, or neither for the tmux pane's cwd.

        Body: { session_id, tmp, final, dir?, home? }."""
        if self._side_channel_throttled("upload_finalize"):
            return
        body = self._json_body()
        if body is None:
            return
        sid = body.get("session_id", "")
        tmp = body.get("tmp", "")
        final = body.get("final", "")
        dest_dir = body.get("dir", None)
        home = body.get("home", False)
        # Order pinned by the dispatch tests: sid shape, then tmp/final
        # validation, then registry existence.
        if not self._valid_sid(sid):
            self._json({"error": "session not found"}, 404)
            return
        # tmp uses the same rules as the upload path. final is a basename
        # with no slashes, traversal or NUL. finalize_upload publishes
        # that name in the selected directory.
        if _bad_rel_path(tmp):
            self._json({"error": "invalid tmp"}, 400)
            return
        if (not isinstance(final, str) or not final or len(final) > 4096
                or "/" in final or "\x00" in final or final in ("..", ".")):
            self._json({"error": "invalid final"}, 400)
            return
        # An absolute directory, including the root, with no NUL.
        # A non-string (or a relative path) is a client bug, not a request
        # to fall back to the pane's cwd - reject it rather than guess.
        if self._refuse_undecodable(dest_dir) or self._refuse_undecodable(final):
            return
        if dest_dir is not None and self._bad_dest_dir(dest_dir):
            self._json({"error": "invalid dir"}, 400)
            return
        if not isinstance(home, bool) or (home and "dir" in body):
            self._json({"error": "invalid home"}, 400)
            return
        session = self._require_session(sid)
        if session is None:
            return
        if home:
            ok, msg = session.finalize_upload(tmp, final, home=True)
        else:
            ok, msg = session.finalize_upload(tmp, final, dest_dir)
        if not ok:
            # `non-persistent` is an expected, non-error outcome —
            # surface it with 200 so the client can branch cleanly
            # without inspecting an error string.
            if msg == "non-persistent":
                self._json({"ok": False, "non_persistent": True})
                return
            _access_log_emit("upload_place", self._client_ip(), sid=sid,
                             target_host=getattr(session, "_host", ""),
                             path=dest_dir or "", result="error", error=msg)
            self._json({"error": msg}, _side_channel_status(msg))
            return
        session.last_activity = time.time()
        # Where the bytes ended up. /api/upload logs the staging name in
        # $HOME; without this the audit trail stopped short of the file's
        # real resting place, which the client now gets to choose.
        _access_log_emit("upload_place", self._client_ip(), sid=sid,
                         target_host=getattr(session, "_host", ""),
                         path=msg, result="ok")
        self._json({"ok": True, "path": msg})

    def _upload_cancel(self):
        """POST /api/upload_cancel — best-effort cleanup of a partial
        / staged upload. Removes $HOME/<tmp> via the ControlMaster
        side-channel (keystroke-free, so no risk of poking a running
        editor). Idempotent.

        Body: { session_id, tmp }."""
        if self._side_channel_throttled("upload_cancel"):
            return
        body = self._json_body()
        if body is None:
            return
        sid = body.get("session_id", "")
        tmp = body.get("tmp", "")
        # Order pinned by the dispatch tests: sid shape, then tmp
        # validation, then registry existence.
        if not self._valid_sid(sid):
            self._json({"error": "session not found"}, 404)
            return
        if _bad_rel_path(tmp):
            self._json({"error": "invalid tmp"}, 400)
            return
        session = self._require_session(sid)
        if session is None:
            return
        ok, err = session.remove_remote_tmp(tmp)
        if not ok:
            self._json({"error": err}, 502)
            return
        self._json({"ok": True})

    def _ls(self):
        """GET /api/ls?session_id=<sid>&path=<path>[&cwd=1]
        List a remote directory via ControlMaster. path defaults to ~.
        cwd=1 ignores path and starts from the pane's working directory
        (tmux-backed sessions; $HOME elsewhere)."""
        if self._side_channel_throttled():
            return
        params = urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query)
        sid = params.get("session_id", [""])[0]
        path = params.get("path", ["~"])[0] or "~"
        pane_cwd = params.get("cwd", [""])[0] == "1"

        if "\x00" in path:
            self._json({"error": "invalid path"}, 400)
            return
        session = self._require_session(sid)
        if session is None:
            return

        if not pane_cwd and self._refuse_undecodable(path):
            return
        entries, abs_path, err = session.list_dir(path, pane_cwd=pane_cwd)
        if err:
            self._json({"error": err}, 502)
            return
        session.last_activity = time.time()
        reply = {"path": abs_path, "entries": entries}
        if getattr(entries, "skipped_names", 0):
            reply["skipped_names"] = entries.skipped_names
        self._json(reply)

    def _rm(self):
        """POST /api/rm {session_id, path}
        Delete one remote file, symlink, or empty directory via
        ControlMaster. Non-recursive — see SSHSession.remove_path."""
        if self._side_channel_throttled():
            return
        body = self._json_body()
        if body is None:
            return
        sid = body.get("session_id", "")
        path = body.get("path", "")

        # Absolute-only: the file browser always has a resolved path, and
        # refusing everything else keeps this endpoint from quietly
        # deleting a $HOME-relative name the caller didn't mean.
        if self._bad_abs_path(path):
            self._json({"error": "invalid path"}, 400)
            return
        if self._refuse_undecodable(path):
            return
        session = self._require_session(sid)
        if session is None:
            return

        ok, err = session.remove_path(path)
        gone = ok and err == "already gone"
        # Audited like upload/download: a keystroke-free delete appears in
        # neither the session recording nor the scrollback, so the access
        # log is the only place it can ever be seen.
        _access_log_emit("rm", self._client_ip(), sid=sid,
                         target_host=getattr(session, "_host", ""),
                         path=path,
                         result=("already_gone" if gone else
                                 "ok" if ok else "error"),
                         **({} if ok else {"error": err}))
        if not ok:
            self._json({"error": err}, _side_channel_status(err))
            return
        session.last_activity = time.time()
        self._json({"ok": True, "already_gone": True} if gone else {"ok": True})

    def _refuse_undecodable(self, path):
        """Reject ambiguous paths from cached listings before dispatch."""
        if _ambiguous_file_path(path):
            self._json({"error": _UNADDRESSABLE_NAME, "code": "undecodable_name"}, 400)
            return True
        return False

    @staticmethod
    def _bad_abs_path(path):
        """True when `path` is not usable as an absolute remote path.
        Shared by the mutating side-channel endpoints (rm/mkdir/mv). The
        bare-root rule stops an rm/mv of "/" that could only be a bug."""
        return (not isinstance(path, str) or not path.startswith("/")
                or "\x00" in path or path.rstrip("/") == "")

    @staticmethod
    def _bad_dest_dir(path):
        """True when `path` cannot be an upload destination. Unlike
        _bad_abs_path this accepts "/": root's home is a legitimate place
        to put a file, and the browser can show it."""
        return (not isinstance(path, str) or not path.startswith("/")
                or "\x00" in path or len(path) > 4096)

    @staticmethod
    def _bad_name(name):
        """True when `name` is not a usable bare filename. Rejects the
        path separator (so a rename/mkdir can't escape its directory),
        the . / .. specials, NUL, empty, and anything over 255 bytes
        (the ext4/xfs limit — a longer name can only fail remotely)."""
        return (not isinstance(name, str) or name == "" or "/" in name
                or "\x00" in name or name in (".", "..")
                or len(name.encode("utf-8")) > 255)

    def _mkdir(self):
        """POST /api/mkdir {session_id, path}
        Create one directory (non-recursive) via ControlMaster."""
        if self._side_channel_throttled():
            return
        body = self._json_body()
        if body is None:
            return
        sid = body.get("session_id", "")
        path = body.get("path", "")
        # The new directory's own name must be a real name, not . / ..
        if self._refuse_undecodable(path):
            return
        if self._bad_abs_path(path) or self._bad_name(path.rstrip("/").rsplit("/", 1)[-1]):
            self._json({"error": "invalid path"}, 400)
            return
        session = self._require_session(sid)
        if session is None:
            return

        ok, err = session.make_dir(path)
        _access_log_emit("mkdir", self._client_ip(), sid=sid,
                         target_host=getattr(session, "_host", ""),
                         path=path, result="ok" if ok else "error",
                         **({} if ok else {"error": err}))
        if not ok:
            self._json({"error": err}, _side_channel_status(err))
            return
        session.last_activity = time.time()
        self._json({"ok": True})

    def _mv(self):
        """POST /api/mv {session_id, path, name}
        Rename `path` to a sibling `name` (same directory) via
        ControlMaster. See SSHSession.rename_entry."""
        if self._side_channel_throttled():
            return
        body = self._json_body()
        if body is None:
            return
        sid = body.get("session_id", "")
        path = body.get("path", "")
        name = body.get("name", "")
        if self._bad_abs_path(path):
            self._json({"error": "invalid path"}, 400)
            return
        if self._refuse_undecodable(path) or self._refuse_undecodable(name):
            return
        if self._bad_name(name):
            self._json({"error": "invalid name"}, 400)
            return
        session = self._require_session(sid)
        if session is None:
            return

        ok, err = session.rename_entry(path, name)
        _access_log_emit("mv", self._client_ip(), sid=sid,
                         target_host=getattr(session, "_host", ""),
                         path=path, name=name, result="ok" if ok else "error",
                         **({} if ok else {"error": err}))
        if not ok:
            self._json({"error": err}, _side_channel_status(err))
            return
        session.last_activity = time.time()
        self._json({"ok": True})

    def _download(self):
        """GET /api/download?session_id=<sid>&path=<path>[&framed=1]
        Stream a file via ControlMaster (binary, no base64)."""
        if self._side_channel_throttled():
            return
        params = urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query)
        sid = params.get("session_id", [""])[0]
        path = params.get("path", [""])[0]

        if not path or "\x00" in path:
            self._json({"error": "invalid path"}, 400)
            return
        if self._refuse_undecodable(path):
            return
        session = self._require_session(sid)
        if session is None:
            return

        proc, err = session.download_file(path)
        if err:
            self._json({"error": err}, 502)
            return

        # Read the protocol header ("OK\t<size>\n" or "ERR\t<msg>\n").
        # Byte-at-a-time on the raw fd, each byte gated by poll():
        # Popen's file object would block without bound on a remote
        # that connected but never answers.
        header_line = b""
        try:
            out_fd = proc.stdout.fileno()
            while True:
                if not _wait_fd(out_fd, TRANSFER_IDLE_TIMEOUT):
                    raise TimeoutError("download header timeout")
                c = os.read(out_fd, 1)
                if not c:
                    raise ValueError("incomplete download header")
                if c == b"\n":
                    break
                header_line += c
                if len(header_line) > 4096:
                    raise ValueError("download header too long")
        except TimeoutError:
            _kill_reap(proc)
            _log("WARN", "download header timeout sid={} path={}".format(
                _audit_id(sid), path))
            self._json({"error": "download timeout"}, 504)
            return
        except Exception:
            _kill_reap(proc)
            self._json({"error": "download failed"}, 502)
            return

        parts = header_line.decode("utf-8", "replace").split("\t", 1)
        if not parts or parts[0] != "OK":
            _kill_reap(proc)
            msg = parts[1].strip() if len(parts) > 1 else "download failed"
            self._json({"error": msg}, 404)
            return

        filename = path.rsplit("/", 1)[-1] or "download"
        safe_name = urllib.parse.quote(filename, safe="")
        if len(parts) != 2 or not re.fullmatch(r"-1|[0-9]{1,20}", parts[1]):
            _kill_reap(proc)
            self._json({"error": "invalid download header"}, 502)
            return
        size = int(parts[1])
        content_length = size if size >= 0 else None
        if size > MAX_DOWNLOAD_SIZE or size >= (1 << 64) - 1:
            _kill_reap(proc)
            self._json({"error": "file too large"}, 413)
            return

        # A plain EOF, even at the expected byte count, cannot tell a
        # clean remote exit from a failed cat/ssh. Opt-in clients require
        # an explicit end record after wait(). Keep raw GET for cached
        # clients. The record lengths exclude their own framing bytes.
        framed = params.get("framed") == ["1"]
        sent = 0
        result = "ok"

        def write(data):
            if self.wfile.write(data) != len(data):
                raise OSError("short download write")
            self.wfile.flush()

        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-websh-download-v1"
                             if framed else "application/octet-stream")
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" + safe_name)
            if not framed and content_length is not None:
                self.send_header("Content-Length", str(content_length))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if framed:
                # All ones denotes unknown size, including procfs files.
                write(struct.pack("!Q", size if size >= 0 else (1 << 64) - 1))
            while True:
                if not _wait_fd(out_fd, TRANSFER_IDLE_TIMEOUT):
                    result = "timeout"
                    break
                chunk = os.read(out_fd, 256 * 1024)
                if not chunk:
                    break
                if sent + len(chunk) > MAX_DOWNLOAD_SIZE:
                    result = "over_cap"
                if content_length is not None and sent + len(chunk) > content_length:
                    # File grew after stat. Never overrun a raw HTTP
                    # Content-Length or certify a truncated prefix.
                    if result == "ok":
                        result = "partial"
                    chunk = chunk[:content_length - sent]
                if chunk and sent + len(chunk) <= MAX_DOWNLOAD_SIZE:
                    write(struct.pack("!I", len(chunk)) + chunk if framed else chunk)
                    sent += len(chunk)
                    session.last_activity = time.time()
                if result != "ok":
                    break
            if result == "ok":
                if content_length is not None and sent != content_length:
                    result = "partial"
                elif proc.wait(timeout=5) != 0:
                    result = "ssh_error"
                elif framed:
                    write(struct.pack("!IQ", 0, sent))
        except subprocess.TimeoutExpired:
            result = "timeout"
        except Exception:
            result = "client_gone"
        finally:
            proc.stdout.close()
            if result != "ok":
                _kill_reap(proc)
        session.last_activity = time.time()
        # Audit the transfer so bulk exfiltration through a logged-in
        # session is visible to WEBSH_ACCESS_LOG / fail2ban. `bytes` is the
        # count actually streamed (so an over-cap abort is recorded as a
        # partial). The path is sanitized + capped by the access-log layer.
        _access_log_emit("download", self._client_ip(), sid=sid,
                         target_host=getattr(session, "_host", ""),
                         path=path, bytes=sent, result=result)

    # ── Client diagnostics ──────────────────────────────────────────

    def _client_diag(self):
        """POST /api/client_diag - a page's diagnostics beacon (see
        format_client_diag and websh.js "Diagnostics beacon"). It comes
        from navigator.sendBeacon, which sends a string as text/plain, so
        this one handler reads JSON whatever the media type: all it does
        is write one bounded log line (the Origin check in do_POST still
        applies, and it is rate-limited per IP)."""
        try:
            n = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            n = -1
        if n < 0 or n > CLIENT_DIAG_MAX_BODY:
            self._json({"error": "bad size"}, 413 if n > 0 else 400)
            return
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else None
        except Exception:
            body = None
        if not isinstance(body, dict):
            self._json({"error": "invalid json"}, 400)
            return
        ip = self._client_ip()
        if not _rate_limit_take(_client_diag_limits, _client_diag_lock, ip,
                                CLIENT_DIAG_MAX, CLIENT_DIAG_WINDOW):
            self._json({"error": "rate limited"}, 429)
            return
        level, text = format_client_diag(body)
        _log(level, "client diag from {}: {}".format(ip, text))
        self._json({"ok": True})

    def _client_lat(self):
        """POST /api/client_lat - a page's input-latency report (see
        format_client_lat and websh.js "Input latency"): one bounded log
        line. Like client_diag it reads JSON whatever the media type (the
        report at pagehide is a sendBeacon, text/plain); it is allowed
        inside the sealed channel, where it arrives as JSON."""
        try:
            n = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            n = -1
        if n < 0 or n > CLIENT_DIAG_MAX_BODY:
            self._json({"error": "bad size"}, 413 if n > 0 else 400)
            return
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else None
        except Exception:
            body = None
        if not isinstance(body, dict):
            self._json({"error": "invalid json"}, 400)
            return
        ip = self._client_ip()
        if not _rate_limit_take(_client_lat_limits, _client_lat_lock, ip,
                                CLIENT_LAT_MAX, CLIENT_LAT_WINDOW):
            _access_log_emit("client_lat", ip, result="rate_limited")
            self._json({"error": "rate limited"}, 429)
            return
        level, text = format_client_lat(body)
        _log(level, "client_lat from {}: {}".format(ip, text))
        _access_log_emit("client_lat", ip, result="ok")
        self._json({"ok": True})

    # ── Disconnect ──────────────────────────────────────────────────

    def _disconnect(self):
        body = self._json_body()
        if body is None:
            return

        sid = body.get("session_id", "")
        terminate = bool(body.get("terminate", False))
        # Type check first: a list is unhashable and sessions.get() would
        # raise before the lookup even happens. Disconnect is idempotent -
        # an id that names nothing gets the same {"ok": true} as one that
        # was already gone - so something that isn't a string is answered
        # the same way, not as a 500. (Only the type, not the UUID shape:
        # this endpoint looks the key up as-is, and must keep doing so.)
        if not isinstance(sid, str):
            self._json({"ok": True})
            return
        with sessions_lock:
            session = sessions.get(sid)
            if (session is not None and WEBSH_AUTH_HEADER
                    and getattr(session, "owner", "")
                        != self._client_identity()):
                session = None
                forbidden = True
            else:
                forbidden = False
                sessions.pop(sid, None)
        if forbidden:
            _access_log_emit("authz_denied", self._client_ip(),
                             sid=sid, auth_user=self._client_identity())
            self._json({"error": "forbidden"}, 403)
            return
        if session:
            # Snapshot attacker-relevant state up front: if cleanup
            # raises we still want the access-log entry, with `error`
            # set so the failure is observable.
            # SSHSession stores it as `_host`; the prior `"host"` lookup
            # silently fell through to "" so every disconnect record had
            # empty target_host, breaking fail2ban correlation.
            host_for_log = getattr(session, "_host", "")
            err = None
            try:
                if terminate:
                    session.terminate_remote_tmux()
                session.close()
            except Exception as e:
                err = str(e)
            finally:
                fields = {"sid": sid, "terminate": terminate,
                          "target_host": host_for_log,
                          "auth_user": self._client_identity(),
                          "result": "terminated" if terminate else "closed"}
                if err is not None:
                    fields["error"] = err
                    fields["result"] = "close_error"
                _access_log_emit("disconnect", self._client_ip(), **fields)
        self._json({"ok": True})


_BUSY_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: application/json\r\n"
    b"Content-Length: 17\r\n"
    b"Connection: close\r\n"
    b"\r\n"
    b'{"error":"busy"}\n'
)


class Server(HTTPServer):
    """Threaded HTTP server with a hard cap on concurrent workers.

    Drop-in replacement for socketserver.ThreadingMixIn+HTTPServer. The
    plain mixin spawns a thread per request without limit; under a
    glitchy client that reconnects /api/stream in a tight loop, or a
    coordinated DoS, the thread count would explode before any of the
    session/IP caps trigger.

    We hold a BoundedSemaphore sized to WEBSH_MAX_THREADS (env). The
    semaphore is acquired non-blocking in process_request; if it's
    exhausted the request gets an immediate 503 and the socket is shut
    down — better than queuing, which would create the same back-pressure
    failure mode with a longer fuse. Worker slot is released in a finally
    so a handler exception can't leak it.

    Permit-leak defences:
      - process_request wraps Thread()+start() in try/except so a spawn
        failure (RuntimeError "can't start new thread", MemoryError under
        the OS thread cap) releases the just-acquired permit before
        propagating the error. Without this, repeated spawn failures
        would silently drain capacity to zero — every subsequent request
        would get 503 forever, requiring a restart.
      - _run_under_semaphore makes release() the *last* operation in
        the worker (ordered after shutdown_request) and wraps every
        prior step in its own try/except. Even a misbehaving handler
        or a shutdown_request that throws cannot prevent the permit
        from being returned.
    """

    allow_reuse_address = True
    # listen(2) backlog. socketserver's default is 5, and this server
    # speaks HTTP/1.0 with Connection: close, so every keystroke POST is
    # a fresh TCP connection: with a handful of typists the accept queue
    # overflowed and clients ate 1-3 s SYN-retransmit stalls (measured
    # p99 1.0 s at 32 concurrent connections). The kernel caps this at
    # net.core.somaxconn (4096 on modern Linux, 128 on older ones).
    request_queue_size = 128

    def __init__(self, *args, **kwargs):
        HTTPServer.__init__(self, *args, **kwargs)
        # BoundedSemaphore (not plain Semaphore) so an over-release would
        # raise instead of silently inflating capacity — defends against
        # a refactor accidentally double-releasing on the error path.
        self._req_sem = BoundedSemaphore(MAX_THREADS)

    def process_request(self, request, client_address):
        if not self._req_sem.acquire(blocking=False):
            # The 503 is written here on the accept thread (no worker
            # was spawned). A misbehaving peer that holds its TCP recv
            # window at zero would otherwise pin the accept thread on
            # sendall — single-client slowloris on the busy path.
            # 2 s is short enough that one stuck peer doesn't starve
            # accept and long enough that any healthy client's kernel
            # buffer absorbs the 80 B body well before timeout.
            try:
                request.settimeout(2.0)
            except OSError:
                pass
            try:
                request.sendall(_BUSY_RESPONSE)
            except OSError:
                # Client already gone, or settimeout fired — nothing
                # to report. Both branches end with shutdown_request
                # below; the permit was never taken on this path.
                pass
            self.shutdown_request(request)
            return
        try:
            t = Thread(target=self._run_under_semaphore,
                       args=(request, client_address),
                       daemon=True)
            t.start()
        except BaseException:
            # Thread() construction or .start() failed (OS thread cap,
            # MemoryError, …). Return the permit, close the socket,
            # then re-raise so BaseServer.handle_error can log via the
            # normal path. Without this, the permit would leak and
            # repeated failures would drain capacity to permanent 503.
            self._req_sem.release()
            try:
                self.shutdown_request(request)
            except Exception:
                pass
            raise

    def _run_under_semaphore(self, request, client_address):
        # release() must always run, even if every other step throws.
        # That means: each prior step is in its own try/except, and the
        # release sits in an outer finally so it executes last and
        # unconditionally. handle_error is wrapped too in case stderr
        # itself is unhappy (full disk, closed fd).
        try:
            try:
                self.finish_request(request, client_address)
            except Exception:
                try:
                    self.handle_error(request, client_address)
                except Exception:
                    pass
            try:
                self.shutdown_request(request)
            except Exception:
                pass
        finally:
            self._req_sem.release()


class UnixServer(Server):
    """Server on a Unix socket (WEBSH_SOCKET) instead of loopback TCP.

    On shared hosting every account shares 127.0.0.1: any co-tenant
    could reach a TCP backend directly, past the web server's auth, and
    use the server-side connections in websh.json — or take the port
    while the backend is down and receive the credentials api.php
    forwards. The socket file is created 0600, so only the websh
    account can connect to it; living in that account's directory, only
    that account can create it.
    """

    address_family = socket.AF_UNIX
    # SO_REUSE* mean nothing for a path; stale files are handled below.
    allow_reuse_address = False
    allow_reuse_port = False
    # Set once bind() succeeds; socketserver calls server_close() on a
    # failed bind too, and that must not unlink someone else's file.
    _sock_ino = None

    def server_bind(self):
        self.server_address = _check_socket_dir(self.server_address)
        _clear_stale_socket(self.server_address)
        # umask instead of a chmod after bind(): no window where the
        # socket exists with looser permissions.
        old = os.umask(0o177)
        try:
            # HTTPServer.server_bind would getfqdn() a (host, port) pair.
            socketserver.TCPServer.server_bind(self)
        finally:
            os.umask(old)
        self._sock_ino = os.lstat(self.server_address).st_ino
        self.server_name = "localhost"
        self.server_port = 0

    def server_close(self):
        Server.server_close(self)
        try:
            # Only our own file — never a socket a newer backend bound.
            if os.lstat(self.server_address).st_ino == self._sock_ino:
                os.unlink(self.server_address)
        except OSError:
            pass


def _check_socket_dir(path):
    """Validate the resolved directory chain and return the path to use.

    A private leaf in a renameable ancestor can be swapped just like a
    writable leaf. Resolve aliases once and bind the returned path, so
    an alias in an untrusted directory cannot redirect the later bind.
    """
    d = os.path.realpath(os.path.dirname(path) or os.curdir)
    resolved = os.path.join(d, os.path.basename(path))
    if len(os.fsencode(resolved)) > 107:
        raise OSError(errno.ENAMETOOLONG, "WEBSH_SOCKET path is too long")
    uid = os.geteuid()
    st = os.stat(d)
    if st.st_uid != uid or st.st_mode & 0o022:
        raise OSError(errno.EPERM, "WEBSH_SOCKET directory {} must belong to "
                      "this user and be writable only by it".format(d))
    current = d
    while True:
        st = os.stat(current)
        sticky_root = st.st_uid == 0 and st.st_mode & stat.S_ISVTX
        if st.st_uid not in (0, uid) or (st.st_mode & 0o022 and not sticky_root):
            raise OSError(errno.EPERM, "WEBSH_SOCKET ancestor directory {} "
                          "is not protected from other users".format(current))
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return resolved


def _clear_stale_socket(path):
    """Unlink a socket file left by a backend that died without cleaning
    up, so bind() does not fail with EADDRINUSE. Anything that is not a
    socket, or a socket that still accepts connections, is left alone."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISSOCK(st.st_mode):
        if st.st_uid != os.geteuid():
            raise OSError(errno.EPERM, "WEBSH_SOCKET belongs to another user")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # A full backlog (wedged backend) blocks connect(); count it as
        # in use rather than hang every auto-start attempt.
        probe.settimeout(1)
        try:
            probe.connect(path)
        except ConnectionRefusedError:
            # Another starter may have replaced the stale file while
            # our probe ran. Never unlink its newly bound socket.
            now = os.lstat(path)
            if (now.st_dev, now.st_ino) == (st.st_dev, st.st_ino):
                os.unlink(path)
                return
            raise OSError(errno.EADDRINUSE, "WEBSH_SOCKET changed during startup")
        except OSError:
            pass
        finally:
            probe.close()
    raise OSError(errno.EADDRINUSE,
                  "WEBSH_SOCKET {} is in use or not a socket".format(path))


def _warn_ignored_server_knobs():
    """One WARN per websh.json "server" key that cannot take effect:
    env-only knobs (security: the JSON plane must not flip them) and
    names no knob reads (typos). Silence here cost an operator their
    authentication once."""
    for key in sorted(_SERVER_KNOBS):
        if key in _ENV_ONLY_KNOBS:
            _log("WARN", "websh.json \"server\".{} is IGNORED: this knob is "
                 "env-only (see docs/configuration.md)".format(key))
        elif key not in _KNOWN_KNOBS:
            _log("WARN", "websh.json \"server\".{} is IGNORED: no such "
                 "knob".format(key))


def _warn_per_ip_misconfig():
    """Emit a WARN when MAX_SESSIONS_PER_IP cannot ever trip.

    The per-IP cap only matters when it is strictly tighter than the
    global caps. If it is set to (or above) max(MAX_SESSIONS,
    MAX_BG_SESSIONS), a single IP exhausting the global pool already
    hits the global 429 first — the per-IP gate becomes dead code and
    the operator is paying the inventory cost (the iteration in
    _per_ip_session_count, the per-session client_ip attribute) for
    no benefit. Most likely they intended a smaller value and should
    lower it.

    Module-level WARN lets a one-time misconfiguration surface at
    startup; we deliberately avoid raising or refusing to start since
    the existing default (0 = disabled) and any positive value short of
    the threshold are valid configurations.
    """
    if MAX_SESSIONS_PER_IP <= 0:
        return
    threshold = max(MAX_SESSIONS, MAX_BG_SESSIONS)
    if MAX_SESSIONS_PER_IP >= threshold:
        _log("WARN", ("MAX_SESSIONS_PER_IP={} is >= max(MAX_SESSIONS={}, "
                      "MAX_BG_SESSIONS={}); the per-IP cap will never "
                      "trip — a single client hits the global cap first. "
                      "Lower MAX_SESSIONS_PER_IP to take effect.").format(
            MAX_SESSIONS_PER_IP, MAX_SESSIONS, MAX_BG_SESSIONS))


def _warn_max_threads_misconfig():
    """Emit a WARN when MAX_THREADS is so low it cannot serve the
    configured session caps.

    Each persistent SSE worker holds one permit for the lifetime of
    the stream (sessions can live for hours). If MAX_THREADS is at
    or below the total session ceiling, a real workload can drain
    every permit into long-running streams and leave nothing for
    short requests — including /api/disconnect, locking the operator
    out of cleanup without a restart.

    The threshold here (2 × (MAX_SESSIONS + MAX_BG_SESSIONS)) leaves
    one streaming slot plus one short-request slot per planned
    session, plus the +64 headroom baked into the default. Crossing
    below it is almost always a typo; raising it is harmless.
    """
    threshold = 2 * (MAX_SESSIONS + MAX_BG_SESSIONS)
    if MAX_THREADS < threshold:
        _log("WARN", ("MAX_THREADS={} is below 2 * (MAX_SESSIONS={} + "
                      "MAX_BG_SESSIONS={}) = {}. Each long-running SSE "
                      "worker pins one permit; once {} sessions are "
                      "streaming, every remaining request — including "
                      "/api/disconnect — will 503. Raise MAX_THREADS "
                      "or lower the session caps.").format(
            MAX_THREADS, MAX_SESSIONS, MAX_BG_SESSIONS, threshold,
            MAX_THREADS))


# Set when the server is going down (deploy, systemctl restart). Sessions
# then die only because websh restarts, not because the remote shell
# exited: stream and long-poll readers must not report that as the end of
# the session, or every pane - persistent ones included, whose tmux lives
# on - sits at "Disconnected" after each deploy. See _stream_session/_output.
_shutting_down = False


def _close_all_sessions():
    """Snapshot the session registry under the lock, clear it, then close
    each session OUTSIDE the lock — close() runs SIGTERM/WNOHANG/SIGKILL/
    waitpid, and holding sessions_lock across that batch would stall every
    lock-taking endpoint (same rationale as cleanup()). One wedged teardown
    is isolated so it can't skip the rest. Used by the shutdown path."""
    with sessions_lock:
        victims = list(sessions.values())
        sessions.clear()
    for s in victims:
        try:
            s.close()
        except Exception as e:
            _log("WARN", "shutdown: session {} close failed: {}".format(
                _audit_id(getattr(s, "id", "?")), e))


def main():
    # Header-trust auth and the credential vault are mutually exclusive for
    # now. The vault is keyed by a client-supplied vault_id, NOT by the
    # authenticated identity (see _save_credential / _delete_credential), so
    # with WEBSH_AUTH_HEADER on any authenticated user could enumerate or
    # delete another user's vault entries (host/user/port metadata; the
    # secret itself stays passphrase-protected client-side). Until the vault
    # is scoped per identity, refuse to start the unsafe combination loudly
    # rather than ship a silent cross-user data path.
    if WEBSH_AUTH_HEADER and WEBSH_VAULT_ENABLE:
        _log("ERROR",
             "refusing to start: WEBSH_AUTH_HEADER and WEBSH_VAULT_ENABLE are "
             "both set, but the vault is keyed by client-supplied vault_id, "
             "not by identity — an authenticated user could reach another "
             "user's vault entries. Disable one until the vault is per-user.")
        raise SystemExit(1)
    # Load websh.json once BEFORE binding so a WEBSH_REQUIRE_VAULT
    # rejection is a startup failure the operator sees in `systemctl
    # status`, not a per-request failure behind a green /api/ping.
    load_config()
    if _config_rejected:
        _log("ERROR", "refusing to start: " + _config_rejected)
        raise SystemExit(1)
    if _config_unusable and (WEBSH_CONFIG_REQUIRED or _config_unusable != "file not found"):
        # A config that is named but can't be loaded at startup has no
        # earlier good version to fall back on: say so loudly instead of
        # serving a locked (or, before, a wide-open) proxy.
        _log("ERROR", "refusing to start: WEBSH_CONFIG={} is unusable: {}".format(
            os.environ.get("WEBSH_CONFIG", ""), _config_unusable))
        raise SystemExit(1)
    _warn_ignored_server_knobs()
    _warn_per_ip_misconfig()
    _warn_max_threads_misconfig()
    # Start background cleanup thread
    t = Thread(target=_cleanup_loop, daemon=True)
    t.start()

    where = "unix:" + WEBSH_SOCKET if WEBSH_SOCKET else "{}:{}".format(HOST, PORT)
    try:
        if WEBSH_SOCKET:
            server = UnixServer(WEBSH_SOCKET, Handler)
            where = "unix:" + server.server_address
        else:
            server = Server((HOST, PORT), Handler)
            where = "http://{}:{}".format(HOST, PORT)
    except OSError as e:
        # Preserve a useful startup failure for TCP and Unix sockets.
        _log("ERROR", "cannot bind {}: {}".format(where, e))
        raise SystemExit(1)
    # WEBSH_ACCESS_LOG is a security control: a log that silently is not
    # written is worse than a server that refuses to start. Prove the
    # path is writable now rather than WARN on every event later.
    if ACCESS_LOG_PATH:
        try:
            fd = os.open(ACCESS_LOG_PATH,
                         os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
            os.close(fd)
        except OSError as e:
            _log("ERROR", "refusing to start: WEBSH_ACCESS_LOG={} is not "
                 "writable: {} (under the bundled systemd unit, put it "
                 "under /var/log/websh*)".format(ACCESS_LOG_PATH, e))
            raise SystemExit(1)

    stop_event = Event()

    def _request_stop(signum, frame):
        # Signal handlers run on the main thread. Do the MINIMUM that is
        # safe here — just wake main(). The real teardown (session close(),
        # which runs kill/waitpid/sleep, and server.shutdown(), which MUST
        # run on a thread other than serve_forever() or it self-deadlocks)
        # happens back on the main thread below. The previous version called
        # server.shutdown() directly from here, i.e. from inside the
        # serve_forever() thread, which blocked forever waiting for that same
        # loop to acknowledge the stop — the process only died at the systemd
        # stop-timeout via SIGKILL.
        stop_event.set()

    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)

    # serve_forever() on a daemon thread so the signal handler can return
    # immediately and main() can call server.shutdown() from here — a
    # DIFFERENT thread than the serve loop, which is what BaseServer.shutdown()
    # requires. daemon=True so a wedged accept loop can never block interpreter
    # exit.
    serve_thread = Thread(target=server.serve_forever, daemon=True)
    serve_thread.start()

    _log("INFO", "websh v{} listening on {}".format(__version__, where))
    if ACCESS_LOG_PATH:
        _log("INFO", "access log: {}".format(ACCESS_LOG_PATH))
    if not HAS_CRYPTOGRAPHY:
        _log("INFO", "credential vault: disabled (install cryptography to enable)")
    elif not WEBSH_VAULT_ENABLE:
        _log("INFO", "credential vault: disabled (set WEBSH_VAULT_ENABLE=1 to opt in)")
    else:
        _log("INFO", "credential vault: enabled")
    # The identity is created here on first start, so the fingerprint a
    # browser will pin is in the log before anyone connects.
    if not HAS_SEALED_CRYPTO:
        _log("INFO", "sealed channel: unavailable (install cryptography "
             "to enable)")
    else:
        ident = _sealed_identity(create=True)
        if ident is not None:
            _log("INFO", "sealed channel: identity {}".format(ident[2]))
    if _WEBSH_RECORD_INPUT_REQUESTED:
        _log("WARN", "WEBSH_RECORD_INPUT is set but IGNORED: keystroke/input "
                     "recording is hard-disabled (recording is output-only). "
                     "Unset it to silence this warning.")

    stop_event.wait()
    _log("INFO", "shutting down")
    global _shutting_down
    _shutting_down = True
    _close_all_sessions()
    server.shutdown()
    server.server_close()


if __name__ == "__main__":
    main()
