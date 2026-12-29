# Deployment

## Shared hosting (PHP + Python)

**No SSH access required.** Upload files via FTP, open in browser.

A typical shared-hosting directory layout:

```
/home/user/
  example.com/              <- site root
    websh.json              <- config (OUTSIDE www — not accessible via HTTP)
    websh.sock              <- backend socket (created by server.py)
    www/                    <- web root (public)
      console/
        index.html          <- frontend
        websh.js            <- frontend logic
        api.php             <- PHP proxy
        server.py           <- backend (auto-started by api.php)
        assets/             <- brand SVG (logo)
```

**Steps:**

1. Create a folder in your web root (e.g. `www/console/`).
2. Upload `index.html`, `websh.js`, `api.php`, `server.py`, and the `assets/` folder there.
3. Open `https://your-host/console/` in a browser.

That's it. `api.php` starts `server.py` automatically on the first request.

The backend listens on a Unix socket, `websh.sock`, next to `websh.json`,
not on a TCP port. On shared hosting `127.0.0.1` is shared by every account
on the server, so a port would let other customers reach the backend
around your web server's authentication. The socket is created with
owner-only permissions, so only your account can connect to it — provided
PHP runs as your account (suPHP, per-user PHP-FPM pools, LSAPI: the usual
shared-hosting setup). Override the path with `WEBSH_SOCKET`: under 108
bytes after resolving symlinks, in a directory that belongs to your
account and has no group or other-user write permission. Every resolved
ancestor must belong to your account or root and have no group or
other-user write permission, except root-owned sticky directories such
as `/tmp`. A private account-owned subdirectory under `/tmp` is allowed;
placing the socket directly in `/tmp` is not. Both `api.php` and
`server.py` validate this chain and use the resolved path.

PHP must be able to determine its worker's uid through `posix_geteuid()`
or by creating a temporary file and reading its owner. The script's
owner is not a substitute. If both methods are unavailable, the proxy
refuses to forward requests. Enable the POSIX function or configure an
accessible PHP temporary directory, including any `open_basedir` rules.

The chain check also needs PHP to inspect every resolved ancestor,
including `/`. An `open_basedir` policy that blocks that inspection
prevents this PHP proxy from running. Moving `WEBSH_SOCKET` elsewhere
inside the same restricted home directory does not solve it. Ask the
host to permit the required checks, or use the
[Python-only layout](#python-only-no-php) behind a reverse proxy on a
machine you control.

> **Path details:** `api.php` looks for `websh.json` two directories up from itself
> (i.e. the site root, above `www/`). This works for most hosting providers.
> If your layout is different, set the `WEBSH_CONFIG` environment variable
> or edit the `$WEBSH_CONFIG` default near the top of `api.php`.

For manual control (e.g. custom config path), start it on the socket
`api.php` connects to:

```bash
WEBSH_CONFIG=/path/to/websh.json WEBSH_SOCKET=/path/to/websh.sock nohup python3 server.py &
```

PHP tries the requested operation directly. Only a failed connection
before sending any data triggers a locked auto-start. HTTP errors,
timeouts and lost replies never cause the proxy to replay a request.

For JSON requests PHP checks the declared length and caps the actual
read. The limit in bytes comes from `WEBSH_MAX_BODY_SIZE`, then
`MAX_BODY_SIZE`, then `server.MAX_BODY_SIZE` in `websh.json` (8 MiB
by default). Sealed requests have extra room for base64 and upload
pieces, matching Python. Plain uploads stream separately, including
the text fallback. Set request limits at the web server and in PHP
too. They may buffer a body before the script runs. The proxy uses a
temporary stream for the checked JSON body and passes it directly to
curl. Requests above 64 KiB need writable PHP temporary storage with
enough space for concurrent requests. If you run Python separately,
keep the limits in sync and restart it after changes.
For installations that require the config file, set
`WEBSH_CONFIG_REQUIRED=1` in PHP's environment. The proxy passes
that setting to the backend it starts.

### Keep PHP patched

In this layout PHP is part of websh's attack surface: every API call —
connect credentials, keystrokes, terminal output — passes through it, and
`server.py` runs as the same OS user PHP does (on most shared hosts, the
account that also owns `websh.json` and the frontend files). Code execution
in PHP can read server-side connection secrets and replace the backend or
the frontend to capture the passwords users type.

Interpreter bugs can fire while PHP is still parsing the request — before
`api.php` runs a single line — so nothing in the proxy, `ini_set()` or
`.user.ini` can defend against them. The fix is the interpreter itself:

- Run a branch listed on [php.net/supported-versions](https://www.php.net/supported-versions.php),
  kept on its latest patch release, or a hosting/distribution package that
  backports security fixes to an older branch.
- On distribution packages the version number alone doesn't tell you —
  fixes are backported without changing it — so ask your host.
- If you can't get a patched PHP, take websh off that account (remove
  `api.php`, `server.py` and `websh.json`) and run the
  [Python only](#python-only-no-php) layout on a machine you control, behind
  a [reverse proxy](#https-via-reverse-proxy).

### Troubleshooting

**"Backend unavailable" or blank page:**
- Check that Python 3 is installed: `python3 --version`
- Check that `ssh` is available: `which ssh`
- Some shared hosts disable `exec()` in PHP — ask your hosting provider or check `phpinfo()`

**Config not loading:**
- Verify `websh.json` path — `api.php` looks two directories up by default
- Set `WEBSH_CONFIG=/full/path/to/websh.json` environment variable if your layout differs
- Check JSON syntax: `python3 -c "import json; json.load(open('websh.json'))"`

**Upgrading from a version that listened on a TCP port:**
- The old backend keeps running on `127.0.0.1:8765` (or your
  `WEBSH_PORT`), reachable by anyone on the server, until it is stopped.
  Identify the process belonging to this deployment by its full script
  path and listening port, then stop only that PID with `kill <PID>`.
  The next request starts the new backend. If you cannot identify it
  safely, ask your host to stop that deployment's process. Do not stop
  other applications that happen to have a file named `server.py`.

**An error about the backend socket or its directory:**
- The directory holding `websh.sock` (by default the one with `websh.json`)
  must belong to your account and have no group or other-user write
  permission. Its resolved ancestors must also satisfy the checks above.
  PHP must be able to inspect the full chain, including `/`; see the
  `open_basedir` limitation above. A different `WEBSH_SOCKET` helps only
  when the selected path itself is unsafe, not when ancestor inspection
  is prohibited by the host.
- A stale `websh.sock` left by a crashed backend is replaced automatically;
  a regular file at that path is not — remove it.

## Python only (no PHP)

The backend can serve the frontend directly — no PHP or separate web server needed:

```bash
python3 server.py
```

Open `http://127.0.0.1:8765/` in a browser. The backend serves the static
files (`index.html`, `websh.js`, `assets/*.svg`) from the same directory as
`server.py`, and handles API requests on the same port. See
[HTTPS via reverse proxy](#https-via-reverse-proxy) below.

Do not expose the Python server directly on the public Internet without
an authentication layer. If you need remote access, keep websh bound to
`127.0.0.1` and put nginx, Caddy, Cloudflare Access, Tailscale, or another
auth/TLS layer in front. Only set `HOST=0.0.0.0` on a trusted private
network or behind such a proxy.

## Docker

```bash
docker build -t websh .
docker run -d -p 127.0.0.1:8765:8765 websh
```

The image ships the vault dependency but leaves it **off** by default. To
enable it, add `-e WEBSH_VAULT_ENABLE=1`; the encrypted store lives under
the `/data` volume. Mount a named volume to persist it across container
replacement:

```bash
docker run -d -p 127.0.0.1:8765:8765 -e WEBSH_VAULT_ENABLE=1 -v websh-data:/data websh
```

Open `http://localhost:8765/` — the backend serves the frontend directly.
The container still listens on `0.0.0.0` internally so Docker port
publishing works, but the command above binds the published host port to
localhost only. Use a reverse proxy with TLS and authentication before
publishing it externally.

## systemd

For a **new** installation, use a trusted, reviewed release in a
directory controlled by the administrator. Both layouts below use a
dedicated service account. Run the provisioning commands as root.
Keep the code, unit, drop-ins and installer root-owned in directories
the service cannot replace or write. Never run a script as root from
the service account's checkout.

```bash
useradd -r -U -s /bin/false websh
install -m 0644 websh.service /etc/systemd/system/websh.service
# Optional, on Debian/Ubuntu, if you want the vault or sealed traffic
apt install python3-cryptography
```

Choose one of the following two layouts. Review the
[service settings](#service-settings) before starting the service,
especially if a configuration file must be present.

### Copy-only installation

No Git or deployment script is needed. The supplied unit uses this
path by default. Keep a separate trusted copy of the previous release
for manual rollback. When updating, stop the service before replacing
the files and start it again once all files are in place.

```bash
install -d -m 0755 /opt/websh /opt/websh/assets
install -m 0644 server.py index.html websh.js /opt/websh/
install -m 0644 assets/websh-logo.svg /opt/websh/assets/
systemctl daemon-reload
systemctl enable --now websh
```

### Managed releases and rollback

`scripts/deploy.sh` supports only the single `websh.service` in this
layout. It never adopts a checkout or a copy-only installation, reads
rollback data from the service's state directory, or replaces the
installed unit. Existing systems need a planned migration. Keep the
old files, unit, configuration and data backed up, review the new
unit and overrides, and arrange a way back before changing paths.
The first managed release has no managed predecessor. Legacy
`WEBSH_APP_DIR`, `WEBSH_STATE_DIR` and `WEBSH_UNIT` overrides are
refused to avoid updating the wrong installation.

For a new installation, set `TRUSTED_ORIGIN` to the reviewed Git
remote. Use a separate account for fetching and reading Git objects.
Protect its home, repository and credentials from the service user.
The installer requires Bash, Git, curl, runuser, flock and GNU coreutils.

```bash
useradd -r -U -d /var/lib/websh-deploy -s /bin/false websh-deploy
install -d -m 0700 -o websh-deploy -g websh-deploy /var/lib/websh-deploy
install -d -m 0755 /opt/websh-managed /etc/systemd/system/websh.service.d
install -m 0700 scripts/deploy.sh /usr/local/sbin/websh-deploy
(cd / && umask 077 && runuser -u websh-deploy -- git clone --bare \
  "${TRUSTED_ORIGIN:?set the trusted remote first}" /var/lib/websh-deploy/repo.git)
cat >/etc/systemd/system/websh.service.d/release.conf <<'EOF'
[Service]
ExecStart=
ExecStart=/usr/bin/python3 /opt/websh-managed/current/server.py
EOF
systemctl daemon-reload
```

Set `EXPECTED_SHA` to the **full 40-character commit ID** approved for
release, obtained independently of the server's checkout. The installer
requires an exact match to the fetched `origin/main`. It checks the
four runtime files against their Git blobs, records SHA-256 checksums
under `/opt/websh-managed/<commit>/`, then switches `current` atomically
and restarts the service. Changes to the installer, unit or drop-ins
always require separate review and installation by the administrator.

```bash
/usr/local/sbin/websh-deploy "${EXPECTED_SHA:?set the approved commit first}"
systemctl enable websh   # after the first successful deployment
```

By default the probe uses loopback port 8765. Set `WEBSH_PORT` for
a different port or `WEBSH_SOCKET` for an absolute Unix socket path.
When using header authentication pass the header **name** in
`WEBSH_AUTH_HEADER`. The probe expects HTTP 401 without an identity,
then uses a synthetic identity to check the served files. These
variables configure the probe only. Match the unit's settings and use
the same variables for rollback. For example, on a socket with header
authentication, a rollback would be

```bash
WEBSH_SOCKET=/var/lib/websh/websh.sock WEBSH_AUTH_HEADER=Remote-User \
  /usr/local/sbin/websh-deploy rollback
```

A failed readiness check leaves the selected release in place.
Inspect the journal locally. To revert, run
`/usr/local/sbin/websh-deploy rollback` with the same probe settings.
It verifies the protected `previous` release against its checksums and
switches back without fetching. This only reverts code. If a switch
is interrupted, inspect `current` before choosing a command. The next
invocation repairs the rollback link under the deployment lock before
processing that command. If `current` already points to the intended
release, another rollback would select the release you just left.
Review old releases periodically for disk usage and keep both `current` and
`previous` targets intact.

### Service settings

Unlike the PHP path — where `api.php` computes a config path and passes it
to the backend — `server.py` under systemd does **not** auto-detect
`websh.json`: it loads a config only when `WEBSH_CONFIG` is set. Without
it the server still runs, but server-side connections silently don't
load. To define connections, point the unit at a config file (kept
outside any web root):

```bash
mkdir -p /etc/websh        # then create /etc/websh/websh.json
systemctl edit websh       # add, under [Service]:
#   Environment=WEBSH_CONFIG=/etc/websh/websh.json
#   Environment=WEBSH_CONFIG_REQUIRED=1    # refuse startup without the file
systemctl restart websh    # only if already installed and running
```

The bundled unit also pins `PORT`/`HOST`; change them there (or via
`systemctl edit`) rather than relying on the in-code defaults.

The unit pre-provisions a writable `/var/lib/websh` via
`StateDirectory=websh`, but leaves the encrypted credential vault **off**
by default. With `cryptography` installed (the optional step above),
enabling it is one line — add `Environment=WEBSH_VAULT_ENABLE=1` in the
same `systemctl edit` override; saved credentials then persist (encrypted)
under `/var/lib/websh/websh.creds.json`. See
[`encryption.md`](encryption.md).

The unit is hardened with `ProtectSystem=strict`: the only writable
paths are `/var/lib/websh` (`StateDirectory=`, the credential vault)
and `/var/log/websh` (`LogsDirectory=`). Put `WEBSH_ACCESS_LOG` and
`WEBSH_RECORD_DIR` under one of those, e.g.
`Environment=WEBSH_ACCESS_LOG=/var/log/websh/access.log` — anywhere
else the server refuses to start (access log) or disables recording
per session. `StrictHostKeyChecking=yes` profiles need the host keys
in `/etc/ssh/ssh_known_hosts`: the service user has no writable
`~/.ssh` under `ProtectHome=read-only`.

### Multiple instances

Install the application files as in the copy-only layout. Skip starting
the single service if you only need the template.
The template uses the copy-only path and keeps the original shared
`websh` account for compatibility. Separate ports and data paths alone
do **not** prevent one instance from reading another's data. For teams
with different trust levels, provision separate users and groups
**before first start**. For example, the following creates a drop-in
for each new instance. Use simple instance names valid in account names.

```bash
install -m 0644 websh@.service /etc/systemd/system/websh@.service
install -d -m 0755 /etc/websh
for name in staging lab; do
    useradd -r -U -s /bin/false "websh-$name"
    dir="/etc/systemd/system/websh@$name.service.d"
    install -d -m 0755 "$dir"
    printf '[Service]\nUser=websh-%s\nGroup=websh-%s\nStateDirectoryMode=0700\nLogsDirectoryMode=0700\n' \
        "$name" "$name" >"$dir/identity.conf"
done
(umask 077
 printf 'PORT=8766\n' >/etc/websh/staging.env
 printf 'PORT=8767\n' >/etc/websh/lab.env)
systemctl daemon-reload
systemctl enable --now websh@staging websh@lab
```

Each instance requires its own root-controlled `/etc/websh/<name>.env`
and a distinct port or Unix socket. See
[`configuration.md`](configuration.md) for the available settings.
The writable paths are `/var/lib/websh-<name>` and
`/var/log/websh-<name>`. Keep any `WEBSH_CONFIG` file root-owned
and readable only by the intended instance's group (mode 0640).
Separate users do not protect a loopback TCP port from local clients.
On hosts with untrusted local users, use private per-user sockets and
a trusted proxy that can connect under the corresponding account.

For existing instances, review state, log, key and configuration file
ownership and plan a maintenance window before changing identities.
systemd may change ownership of existing state and log trees on start.

## HTTPS via reverse proxy

Put nginx or Caddy in front for TLS termination:

```nginx
server {
    listen 443 ssl;
    server_name ssh.example.com;

    # nginx caps request bodies at 1m by default, which 413s any file
    # upload larger than that before it ever reaches websh. Raise it to
    # the largest upload you want to allow — up to the backend's
    # MAX_UPLOAD_SIZE (2 GiB default); the server still enforces its own
    # limit, so this is just the proxy ceiling. On a public / multi-user
    # relay prefer a bounded value (e.g. 200m) over 2g, so one client
    # can't push multi-gigabyte requests through you.
    client_max_body_size 2g;

    location / {
        proxy_pass http://127.0.0.1:8765;
        # REQUIRED: forward the browser-facing host. websh refuses a
        # POST/DELETE whose Origin names a different host than the one
        # the request was addressed to (CSRF protection). Without this
        # line nginx sends "Host: 127.0.0.1:8765", every browser request
        # looks cross-site, and connect / input / resize all get 403
        # "cross-site request refused".
        proxy_set_header Host $host;
        # Covers the SSE/long-poll idle gaps AND large uploads: with
        # request buffering on (nginx default) the proxy waits on this
        # timeout while websh streams a buffered upload to the remote and
        # replies. 60s is enough for SSE but cuts off large/slow uploads
        # with a 504; 300s leaves headroom.
        proxy_read_timeout 300s;

        # OVERWRITE the client-IP header with the real peer. Do not
        # append — a client can pre-populate X-Forwarded-For and bypass
        # per-IP rate limiting and the per-IP session cap if you
        # `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`
        # (which appends). websh trusts only the first token.
        proxy_set_header X-Forwarded-For $remote_addr;
    }
}
```

`proxy_read_timeout` must comfortably exceed the long-poll window (10 s),
the SSE keep-alive interval (15 s), and — usually the binding constraint —
the time websh needs to stream a large upload to the remote host before
it replies. With request buffering on (nginx's default) the proxy holds
the connection on this timeout for the whole upload-and-respond phase, so
a value sized only for SSE (e.g. 60 s) silently cuts large or slow uploads
off with a `504`. 300 s covers both; raise it further if you allow very
large files over slow links. The backend sets `X-Accel-Buffering: no` on
the SSE response, so nginx flushes each event immediately without further
configuration.

`client_max_body_size` must be at least as large as the files you intend
to upload. nginx defaults to `1m` and rejects anything bigger with
`413 Request Entity Too Large` before the request reaches websh, so a
proxy that omits this directive silently breaks uploads of ordinary files
(PDFs, images, archives). The backend independently caps uploads at
`MAX_UPLOAD_SIZE` (2 GiB default, specified in bytes — not nginx-style
size suffixes), so the proxy value only needs to not be the bottleneck.
On a single-user deployment `2g` (matching the backend cap) is the
simplest choice; on a public or multi-user relay set a bounded ceiling
(e.g. `200m`) instead, so one client can't tie up bandwidth and a
request-body temp file with a multi-gigabyte push. Caddy v2 has no default
body-size limit, so no equivalent setting is required there.

If the proxy runs on a different host, add its IP to `TRUSTED_PROXIES`
so rate limiting uses the real client IP — see
[Rate limiting & proxies](security.md#rate-limiting--proxies).
