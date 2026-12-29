# Configuration

Tunables for `server.py`. Each knob resolves in this order:

1. `WEBSH_<NAME>` environment variable — the unambiguous alias wins,
   so a bare generic name (`PORT`, `HOST`, `MAX_SESSIONS`, …) set by
   unrelated software in a shared environment can't hijack websh;
2. `<NAME>` environment variable (the names in the table below);
3. the optional `"server"` object in `websh.json` — the only plane a
   shared-hosting deployment can reliably write to (`api.php`'s
   auto-start guarantees only `WEBSH_CONFIG` and `WEBSH_SOCKET`; whether
   anything else survives into the environment depends on the host):

   ```json
   { "server": { "SESSION_TIMEOUT": 600, "MAX_SESSIONS": 20 } }
   ```

4. the built-in default.

The `"server"` object is read once at startup (knobs are
process-lifetime constants). Keys use the same names as the table
below — including the `WEBSH_` prefix where the table has one, e.g.
`{"server": {"WEBSH_VAULT_ENABLE": true}}`. Boolean knobs accept
`1`/`true` (env string or JSON literal).

Env-only exceptions — a writable `websh.json` must not be able to
change these, so a `"server"` key with one of these names is ignored
and logged as a `WARN` at startup (as is any name no knob reads):

- `WEBSH_CONFIG` and `WEBSH_CONFIG_REQUIRED` control where the file lives
  and whether it is mandatory;
- `HOST`, `TRUSTED_PROXIES` — rebinding the loopback-only server to a
  public interface, or taking over X-Forwarded-For trust;
- `WEBSH_SOCKET`: choosing the filesystem path the backend binds and
  removes during Unix-socket startup;
- `WEBSH_AUTH_HEADER` — flipping authentication semantics;
- `WEBSH_ACCESS_LOG`, `WEBSH_CREDS_PATH`, `WEBSH_RECORD_DIR`,
  `WEBSH_SEALED_KEY_FILE` — paths the server writes to (arbitrary-path
  file create/overwrite);
- `WEBSH_RECORD_INPUT` — ignored everywhere, see below.

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8765` | Listen port |
| `HOST` | `127.0.0.1` | Bind address |
| `WEBSH_SOCKET` | *(unset)* | Listen on this Unix socket path instead of `HOST`:`PORT`. The socket is created `0600`, so only the websh user can connect; clients on it are trusted like `TRUSTED_PROXIES`. The resolved parent must belong to that user and have no group or other-user write permission. Every resolved ancestor must belong to that user or root and have no such write permission, except root-owned sticky ancestors such as `/tmp`. The PHP proxy always uses a socket (default `websh.sock` next to `websh.json`); see [`deployment.md`](deployment.md#shared-hosting-php--python). |
| `SESSION_TIMEOUT` | `300` | Idle timeout in seconds |
| `MAX_SESSIONS` | `50` | Max concurrent SSH sessions |
| `MAX_SESSIONS_PER_IP` | `0` | Max concurrent sessions per source IP (`0` disables; counts foreground + background together) |
| `WEBSH_CONFIG` | *(unset)* | Path to `websh.json`. The PHP proxy supplies a default (`../../websh.json`). A missing file at startup is optional by default. An unreadable file or invalid [connection policy](server-side-connections.md) stops startup. A failed reload logs an error and keeps the last good policy, including when a previously loaded file disappears. |
| `WEBSH_CONFIG_REQUIRED` | `0` | **Env-only.** Set to `1` for installations relying on `websh.json` for access control. The server refuses to listen if `WEBSH_CONFIG` is unset or the file is absent. A valid configuration may still permit free-form connections. |
| `WEBSH_VAULT_ENABLE` | `0` | Set to `1` to enable the encrypted credential vault endpoints and saved-credential UI (requires `cryptography`). The bundled `websh.service` and Docker image ship the dependency and a writable creds path, so enabling the vault there is a one-line opt-in. See [`encryption.md`](encryption.md). |
| `WEBSH_CREDS_PATH` | *(sibling of `WEBSH_CONFIG`)* | **Env-only.** Path to the encrypted credential store `websh.creds.json`. See [`encryption.md`](encryption.md). Created lazily on first user save with mode `0600`. |
| `WEBSH_SEALED_KEY_FILE` | `websh.sealed.key` next to the credential store (`WEBSH_CREDS_PATH`'s directory) | **Env-only.** The sealed channel's identity key (ECDSA P-256, PEM). Created with mode `0600` on first start when missing. Publication needs a writable directory with hard link support to preserve an identity created concurrently. Its fingerprint is logged at start (`sealed channel: identity …`) and pinned by browsers on first use, so keep it across reinstalls - a new key makes every browser that pinned the old one ask whether to trust it. An existing file that cannot be read or is not a P-256 key is never overwritten: sealed mode stays unavailable (logged at `ERROR`). Needs `cryptography`; independent of `WEBSH_VAULT_ENABLE`. See [`security.md`](security.md#sealed-traffic). |
| `WEBSH_REQUIRE_VAULT` | `0` | Set to `1` to make legacy plaintext credentials in `websh.json` a fatal startup error (forces migration to the vault) instead of a warning. If the file is edited into that state while the server runs, the last good policy stays in force and the server logs an error. See [`encryption.md`](encryption.md). |
| `TRUSTED_PROXIES` | `127.0.0.1` | Comma-separated IPs to trust `X-Forwarded-For` (and `WEBSH_AUTH_HEADER`) from |
| `WEBSH_AUTH_HEADER` | *(unset)* | **Env-only.** Header-trust authentication: set to a header name (e.g. `Remote-User` from oauth2-proxy/Authelia) and every request except `/api/ping` requires it; sessions are stamped with their creator's identity and cross-user access is `403`. The header is only read from `TRUSTED_PROXIES` peers. Mutually exclusive with `WEBSH_VAULT_ENABLE` — the server refuses to start with both set (the vault is keyed by a client-supplied id, not by identity). See [`security.md`](security.md#header-trust-authentication). |
| `MAX_BG_SESSIONS` | `50` | Max background SSH sessions (file upload/download) |
| `MAX_UPLOAD_SIZE` | `2147483648` (2 GiB) | Hard cap on a single `/api/upload` (bytes) |
| `MAX_DOWNLOAD_SIZE` | `2147483648` (2 GiB) | Hard cap on a single `/api/download` (bytes). The browser also caps downloads at 2 GiB. A single framed download can stream to disk through the browser's save picker. The fallback uses a Blob in memory or on disk. |
| `UPLOAD_TIMEOUT` | `1800` | Seconds before the side-channel ssh for an in-flight upload or final placement is killed |
| `OUTPUT_REPLAY_BYTES` | `524288` (512 KiB) | Per-session replay window for lossless reconnect: a client that reconnects with its output cursor gets everything produced since, as long as it is still within this window (older bytes are reported to it as lost). Min 4096. |
| `TRANSFER_IDLE_TIMEOUT` | `60` | Seconds to wait for the side-channel ssh to produce the download header / next chunk, or to accept the next upload chunk, before the helper is killed (download → `504`, upload → error). Bounds a wedged ControlMaster, which otherwise pinned a worker thread for the life of the session. |
| `MAX_BODY_SIZE` | `8388608` (8 MiB) | Cap on the in-memory request body for control/JSON endpoints (connect, input, resize, save, …); stops a bogus Content-Length from buffering gigabytes into RAM |
| `WEBSH_MAX_THREADS` | `4 × (MAX_SESSIONS + MAX_BG_SESSIONS) + 64` (`464` at defaults) | Hard cap on concurrent HTTP worker threads. New requests past the cap get an immediate `503 {"error":"busy"}`. Values below `1` are clamped to `1` with a startup WARN; there is no "unlimited" mode by design. |
| `RATE_LIMIT_MAX` | `50` | Max `/api/connect` attempts per IP per window |
| `RATE_LIMIT_WINDOW` | `60` | Rate-limit window in seconds |
| `SIDE_CHANNEL_RATE_MAX` | `240` | Max side-channel calls (`ls`/`download`/`upload`/`tmux_capture`) per IP per window; after this, `upload_finalize` and `upload_cancel` each allow up to `min(24, SIDE_CHANNEL_RATE_MAX)` extra calls per IP per window. |
| `SIDE_CHANNEL_RATE_WINDOW` | `60` | Side-channel rate-limit window in seconds. |
| `SCAN_PATTERN_THRESHOLD` | `0` | One IP that probes at least N distinct deny-listed targets in `SCAN_PATTERN_WINDOW` seconds gets `result=scan_pattern` events emitted starting on the Nth probe; `0` disables. ANY successful connect from the same IP clears state, so legitimate users never accumulate. |
| `SCAN_PATTERN_WINDOW` | `300` | Sliding window for scan-pattern detection, in seconds |
| `WEBSH_TMUX_IDLE_TTL` | `259200` | Seconds a detached persistent tmux session may idle on the target before it's reaped (default 72h, `0` disables) |
| `WEBSH_TMUX_WATCHDOG_POLL` | `300` | Seconds between idle-TTL watchdog checks on the target (clamped to a minimum of `5`) |
| `WEBSH_TMUX_CAPTURE_LINES` | `100000` | Max lines `/api/tmux_capture` requests from tmux scrollback (`-S -N`). |
| `WEBSH_TMUX_CAPTURE_BYTES` | `16777216` (16 MiB) | Bytes retained while reading a tmux capture. Longer output keeps the most recent bytes with a marker prepended. Preparing that response takes up to another copy of the retained bytes per concurrent capture. |
| `WEBSH_INPUT_LAT_INTERVAL` | `300` | Length of a window of the server's `input_lat` log lines (one line per session that received input in it, written by the 30 s cleanup tick after the window ends; see [`protocol.md`](protocol.md#post-apiclient_lat)). Meant to be shortened by tests. |
| `WEBSH_ACCESS_LOG` | *(unset)* | **Env-only.** Path to a JSON-line access log; when unset, no access log is written. See [`security.md`](security.md#access-log) for the record format. |
| `WEBSH_RECORD_DIR` | *(unset)* | **Env-only.** Opt-in session recording: directory for one [asciicast v2](https://docs.asciinema.org/manual/asciicast/v2/) `.cast` file per session (created `0600`, named `<timestamp>-<audit-label>.cast`; replayable with `asciinema play`). Output-only — keystrokes are never recorded. Best-effort: a write failure disables recording for that session, never the session itself. Mind retention/privacy — see [`security.md`](security.md#session-recording). |
| `WEBSH_RECORD_INPUT` | *(ignored)* | Keystroke recording is hard-disabled: the `"i"` event is never written, whatever this is set to. Setting it only produces a startup `WARN`. See [`security.md`](security.md#session-recording). |
| `WEBSH_RECORD_MAX_BYTES` | `67108864` (64 MiB) | Per-recording ceiling; hitting it stops that recording with one `WARN` and never touches the session. `0` disables the cap. |

A connecting SSH session reserves capacity through child exit and PTY
cleanup. Its final output remains readable without occupying any
session slot. Cleanup runs every 30 seconds and removes completed
sessions after `SESSION_TIMEOUT` seconds from exit, even if a client
keeps reading. The server retains at most the most recent
`MAX_SESSIONS + MAX_BG_SESSIONS` completed sessions. Older output can
therefore expire sooner during rapid connection churn.

The PHP proxy talks to the backend over `WEBSH_SOCKET` (default
`websh.sock` next to `websh.json`) and starts `server.py` with that
same value, so `PORT` and `HOST` play no part in the shared-hosting
flow. Under systemd the unit's `PORT=` still pins the backend.
