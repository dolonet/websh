# Persistent sessions (tmux)

Tick **Persistent session** on the connect form and the remote shell is
wrapped in a tmux session on the target host
(`tmux new-session -A -D -s websh-<slot>`). Close the tab, refresh the
page, or restart `server.py` — the pane re-attaches to the same session
with scrollback and running processes intact.

**Requirements.** `tmux` must be installed on the target host — any
reasonably recent version. Drag-select copy reaches the clipboard
byte-identical to tmux's OSC 52 payload on every version (the
selection is `[start, end)` exclusive throughout). If `tmux` isn't
installed, the connect flow surfaces a popup offering to fall back to
a short-lived (non-persistent) session instead.

## How reattach works

Each browser tab stores its own `websh_panes` manifest in
`sessionStorage`, including slot ids, connection records, tab order,
split layouts and the active tab. A copy in `localStorage` provides
a layout for a fresh tab, where manual and Prompt connections need
credentials again. On refresh the frontend uses the tab's own manifest
and re-attaches each pane with its original slot id once the
[credentials](encryption.md) are available. This includes panes in
background tabs. A manifest written before tabs
existed loads as one tab holding its layout. Slot ids are per pane instance — closing a pane with `[x]`
does not free the slot for reuse.

## Coming back after an absence

The server keeps an ssh process per pane only while the browser is
there: a pane that has not been heard from for `SESSION_TIMEOUT`
(default 300 s - laptop asleep, tab frozen, network gone) is closed on
the websh host. The tmux session on the target is untouched.

When the browser returns, the pane learns that its server session is
gone (any request answers `404 session not found`) and re-attaches to
the same tmux session by its slot id, typically within 2-3 seconds.
No reload, no click.

During automatic recovery the browser holds input while SSH logs in
and tmux redraws the pane. The ordinary tmux queue expires 20 seconds
after the **most recent keystroke**. In sealed mode, if the encrypted
channel could not send the start of a command and that batch is over
20 seconds old, the browser discards the entire queue for that session
so it cannot send the rest of the command on its own.

On attach, tmux records a fresh marker and the active session id,
pane id and original process id in session-local options. It keeps
only the last two attachments.
Before accepting held input the server checks both markers against
the live pane over the SSH ControlMaster connection. The check never
types anything into the terminal and works while an application runs.

The marker describes the active pane at attach time. Switching tmux
windows or panes afterwards can leave another pane active when the
connection drops. In that case the session can still reattach, but
the browser discards held input even though the session name and the
tmux server are unchanged. Check the active pane before typing again.

Reusing a slot name can create a **new shell**. If the pane changed,
another attachment intervened, or the check failed, the browser drops
the held input and its queued continuation and shows a warning. A
confirmed exit clears pending keys immediately, including any late
retry. A manual Reconnect starts with an empty queue. A non-persistent
pane also drops input on disconnect. Older servers without attachment
markers retain the original slot-based recovery on a 404.

The same happens when websh itself is restarted (a deploy): the
server drops its streams without declaring the sessions ended, and
every pane re-attaches on its own.

## Terminating a session

Clicking `[x]` on a persistent pane pops a confirm modal (Cancel /
Terminate session / Terminate and never ask again). "Terminate" sends
`tmux kill-session` on the target before the pane closes. If you just
close the browser tab without terminating, the session stays alive on
the target and you can re-attach later. Closing a whole websh tab (its
`×` or a middle-click) asks once for all of its persistent panes, under
the same "never ask again" setting.

## Idle-TTL watchdog

At session creation, a detached POSIX-sh watchdog is spawned alongside
the shell. It polls tmux and kills the session once it has been
unattached for `WEBSH_TMUX_IDLE_TTL` seconds (default 72 h; `0`
disables). The watchdog reparents to init via `nohup` and survives
`server.py` restarts. Active (attached) sessions refresh the clock
each poll, so long-running work doesn't get reaped just because you
had a brief disconnect.

## Per-connect tmux options

Every persistent connect runs `tmux start-server \; set -g … \; new-session …`
so a small set of tmux options is applied uniformly regardless of what's
on the target host. Mouse mode is baked in unconditionally; two toggles
in the Options panel are user-configurable and also pushed into the
running tmux server the moment you change them:

- **Mouse** (always on, no toggle) — `set -g mouse on`. Wheel scrolls
  tmux scrollback in shell; alt-screen apps (vim, less, htop) get raw
  mouse events. Hold Shift to bypass tmux selection and use the
  browser's native text selection instead.
- **Auto-copy** (toggle) — `set-clipboard on`. tmux copy-mode
  selections are pushed to the system clipboard via OSC52 (xterm.js
  ships them on).
- **Scrollback** (number) — `history-limit` (default 100 000). How
  many lines per pane tmux retains. tmux fixes this when a pane is
  created, so it is set before `new-session`; a change in Options applies
  to sessions created from then on, while an already-open session keeps
  the size it started with (a tmux limitation).

- **Hyperlinks** (always on, no toggle) —
  `set -sq "terminal-features[90]" "xterm*:hyperlinks"`. Without the
  `hyperlinks` feature tmux strips OSC 8 links (Claude Code,
  `ls --hyperlink`) on their way to the browser. It is server-wide, so
  it goes into one fixed slot of the array: running it on every connect
  leaves one copy, where `set -as` would add one per connect to a
  long-lived tmux server. It is set before `new-session` (a client
  takes its features when it attaches), and quietly (`-q`): tmux older
  than 3.2 has no such option, and its error would abort the whole
  command chain, `new-session` included. Such a tmux still attaches,
  just without links.

The server accepts user-configurable options only via a fixed
allow-list (`set-clipboard`, `history-limit` clamped to 100..10 M);
anything else — including a legacy `tmux_mouse` field from older
clients — is silently dropped, so an out-of-date or hostile client
can't inject extra `set -g` lines. Mouse stays on regardless.

The `set -g` lines run after the target's own `~/.tmux.conf` and
therefore override matching options there.

## Hidden tmux status bar

websh runs `set -g status off` on every persistent attach. Multi-pane
is handled by websh's own splits (each pane is a separate SSH
connection), not by tmux windows, so the default status bar — slot-id
session name, empty window list, and a clock — is visual noise that
just steals a row of terminal real estate. To re-enable for a single
session: `Ctrl+B :set -g status on` (resets on next reconnect).

## When pointer movement types characters

If an application exits with all-motion tracking (DEC 1003) enabled,
moving the pointer can insert coordinates like `35;5;2M` at the shell
prompt. tmux can remember that mode across reconnects.

On attach or return to a tab, websh checks panes that request every
pointer movement. It clears mouse reporting only when the original
shell is back in the foreground on the normal screen outside tmux
copy mode. A partial command, history and tmux's own mouse setting
stay intact. A running application keeps receiving mouse events.

If tmux or `ps` cannot confirm the pane state, websh leaves it alone.
Launching and cleanly exiting the affected application can restore
its terminal modes in that case.
