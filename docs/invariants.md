# Invariants

Behaviour that was broken once, hurt a user, and must not break again.
Each entry says what must hold, why (what happened when it did not),
and what guards it. Before changing code in one of these areas, read
the entry; if a change needs to break one, that is a design decision to
raise, not a refactor.

Find a guard: `scripts/codemap.py <word>` prints matching tests with
their current line numbers. Browser scenarios are in `tests/e2e/`.

## Input

**I1. One `/api/input` per pane is in flight at a time.**
Requests fired without waiting overtake each other (HTTP/2 multiplexes
them, the backend runs one thread per request): typed text arrived
scrambled - "ecoh" for "echo". Keys typed meanwhile form the next batch.
Guard: frontend `input: keystrokes reach the PTY in the order typed`;
e2e `typing`, which holds the first real input POST while additional
chunks are typed, then checks that none overtook it and the shell
received the command exactly once in order.

**I2. A failed input is resent only when the reply proves it never
reached the PTY.** An explicit websh `busy`, `restarting` or
`rate_limited` refusal is before the write and permits a retry. A
502/503/429 status by itself proves nothing: a proxy can lose the
reply after the command executed. Such a reply and a network error
must never resend the batch; later keys still flow in order. A doubled
command (`rm` then Enter, twice) is worse than a lost key.
A reply with `ok: false` can follow a partial write, even on HTTP 200.
Warn the user, discard the unconfirmed batch and its queued suffix
for this session, then accept fresh typing. A suffix sent by itself
can execute a different command. Guard: frontend `input: ok false…`.
Guard: frontend `input: a generic HTTP ... after execution never
repeats a command`, `input: an explicit before-write refusal ...`,
`input: a network error is not retried`.

**I3. Keys are never replayed into a different shell, and never stale.**
Held keys go out only when a *persistent* pane re-attaches to its tmux
session, within `INPUT_HOLD_MS` (20 s). A non-persistent reconnect is a
new shell. A pane nobody is reconnecting drops what is typed at it.
If a sealed outage expires the held prefix of a command, discard the
whole accumulated outage input, including a recent suffix still in the
normal queue for that same session. Expiry is checked before accepting
a new keypress and before waiting on channel backoff: input already
queued at expiry is discarded, then the new keypress starts fresh
input. A held batch belonging to an old session is discarded without
dropping new input for the current one.
Executing the suffix alone can turn `echo filename` into
a different command. The user sees that the input was not sent, and
new typing after recovery works. Guard: frontend `sealed I3: an expired
held prefix drops the whole outage command including its recent suffix`.
Guard: frontend `input: keys for an expired NON-persistent session…`,
`input: typing on a disconnected pane…`, `input: held keys older than…`.

**I4. What is typed on returning to an expired persistent session
arrives.** Four separate ways to lose it were found; each has a test:
the keepalive's 404 landing first, keys wiped while waiting their 10 ms,
keys typed while re-attaching, keys sent before tmux had attached (the
ssh login eats them - hence the input gate).
Guard: frontend `input: keys …` (five tests); e2e `away`, which must
pass repeatedly (`--repeat 10`), since every one of these was a race.

**I5. Measuring input latency changes nothing about input.** The
page times every `/api/input` batch (queue, rtt, echo, paint, total)
and the server its own part (`srv`, `pty`) for the `client_lat` report
and the `input_lat` log line. Measurement only stores timestamps in
bounded lists: no key is delayed, held, reordered or resent because of
it, and a report that fails, is rate-limited (429) or meets an old
server (404: reports stop for the page) is dropped silently - never
retried in a loop, never shown, never opens a sealed channel.
Guard: backend and frontend `client_lat` / `input_lat` tests
(`scripts/codemap.py lat`); I1-I4's guards unchanged.

**I6. Reopening a tmux pane keeps pointer motion out of the shell.** A program
can exit while DEC 1003/1006 remains enabled. Real pointer motion then
sends `ESC[<35;x;yM`; bash displays fragments such as `35;5;2M`. In a
persistent pane this stale state lives inside tmux and can survive a
reconnect. On attach or return to a tab, a pane requesting all pointer
motion can use `mouse_check` if advertised. Only the original shell in
the foreground on the normal screen, outside tmux modes, permits an
automatic reset. Unknown state and live applications keep their modes.
Recheck the active pane, tty, process and modes before writing. Never
fall back to the unconditional `mouse_reset` kept for cached clients.
Both routes disable only mouse modes in the owned persistent pane, without
shell input, history loss, or changes to another pane. Focus and
bracketed-paste modes remain unchanged. An exact-session tmux lookup
needs a trailing colon for pane context: `display-message -t '=session'`
can exit successfully with an empty pane, while `'=session:'` resolves
the intended pane. `send-keys -R` changes display/history and is too broad.
Guards: backend `test_mouse_reset.py` (both routes on private PTYs),
e2e `mouse` (real pointer motion after reload and switching tabs with a
live program and a partially typed shell command).

**I7. Acknowledging a batch means the entire batch reached the PTY.**
A write can stop midway through a UTF-8 character. Continue from that
byte offset. On failure report incomplete input and keep later keys
away from the partial command. A slow paste must leave the PTY free to
resize. Guarded by backend `TestInputReplyCarriesCursor` in
`test_short_write_completes_only_the_remaining_utf8_bytes` and
`test_resize_during_stalled_paste`.

**I8. Confirmed shell exit discards all pending typing.** A delayed 404 for
an old input batch cannot put it back into a new shell after Reconnect.
A tmux slot can be reused by an entirely different shell. On servers
supporting session identification, held input after a transport loss
requires confirmation of the original tmux session and pane. A failed
check drops the held prefix and its queued suffix together. Removing a
pane also cancels its right to reconnect. A delayed input or keepalive
404 once reopened SSH immediately after Terminate. Guarded by frontend
`test_session_exit.js` and browser `tmuxresume`, which checks execution
in a surviving shell and in a new shell in the same slot.

## Output

**O1. Output is read by cursor and never consumed by a reader.** Any
channel may be restarted at any moment from `p.outCursor`; the client
trims what it already has. This is what makes every recovery below
safe. Guard: backend `TestOutputCursor`, `TestLosslessReconnectHTTP`;
frontend `lossless reconnect: …`.

**O2. One output loop per pane.** Starting any channel takes a new
ticket (`p.outGen`); a loop holding an old one stops. Two poll loops
once ran side by side and doubled every request.
Guard: frontend `only one poll loop per pane`.

**O3. A silently dead connection is noticed and the channel restarted.**
No FIN, no error in the browser (Wi-Fi switch, sleep): the pane sent
keys and showed nothing until a reload. Detectors: server `ping` event
(40 s of silence), the output offset in every `/api/input` reply (2 s),
`online` / return from absence / Page Lifecycle `resume` / a jump of the
page clock. Guard: frontend `stalled stream: …`, `input reply ahead of
the pane's cursor…`, `network back (online event)…`; backend
`TestStreamEdges`, `TestInputReplyCarriesCursor`; e2e `silent`.

**O4. SSE is given up only for a reason that lasts.** One failed
stream, or the first-message timer firing late after a sleep, used to
put a pane on long-polling until reload (20 000 requests a day per
client). Long-polling panes probe the stream *next to* the poll loop.
Guard: frontend `SSE refused before its first event…`, `a long-polling
pane tries the stream NEXT TO the poll loop…`, `first-message timer
firing late…`.

**O5. The newest `/api/stream` for a session wins.** The old holder may
be writing into a dead connection for minutes; it steps aside.
Guard: backend `test_stream_takeover_replaces_a_stale_holder`.

**O6. A file goes up in pieces, and a piece can never land twice or
skip bytes.** One long POST was cut mid-body by corporate proxies and
VPNs every time; the owner switched networks to upload anything. The
server appends a piece only at the exact size the file has and reports
the real size otherwise (409), so retries are safe. Overlapping retries
for the same immutable offset must not append the bytes twice. A late
first-piece retry must preserve bytes from later pieces; only legacy
whole-file uploads (`offset=None`) may truncate an existing file. If the
reported size exceeds the selected file, the client must stop or use a
fresh staging name instead of restarting against the occupied path.
Guard: backend `test_upload_in_pieces_appends_at_the_right_offset`,
`test_upload_piece_at_the_wrong_offset_is_refused_with_the_real_size`,
`test_overlapping_upload_retries_never_duplicate_bytes`,
`test_repeated_first_upload_piece_preserves_later_bytes`,
`test_upload_unaligned_offsets_and_legacy_overwrite`;
frontend `upload in pieces: …`; e2e `upload` (two connection resets
under a 12 MB upload, sha256 compared on disk).

**O7b. A proxy that truncates uploads by size/duration must not freeze
the bar or lose the file.** On a corporate network every upload POST
over a size/duration was cut while a couple-of-KB file passed; nginx
logged the first 4 MB piece as 400 "client sent fewer bytes than
Content-Length" (sometimes 499, or a dropped connection), retried ~6×
over minutes, then gave up - the progress bar sat at 0% with no message
for many minutes and the file never arrived (download of the same size
worked) (2026-10). What must hold: a truncation signal - that 400/499,
our own short-body 502, a dropped connection (status 0), or a mid-body
stall - is treated as transient, and the piece size HALVES from the
FIRST cut down to `UPLOAD_CHUNK_MIN`, so a small-enough piece gets
through and the file still lands whole and byte-identical. Forward
progress (a landed piece) resets the try/wall-clock budget but KEEPS the
shrunk size. When it truly cannot get through, the upload fails FAST -
within `UPLOAD_WALLCLOCK_MS` of no forward progress, and ~2 attempts
once shrunk to the floor, not `UPLOAD_CHUNK_TRIES` × the 120 s per-piece
timeout - with a visible banner that names the probable cause ("Upload
blocked or cut short — a proxy or firewall on this network is likely
limiting uploads; a smaller file may still go through"). A genuinely
final reply (413, invalid path) still stops at once with its own
message, never the proxy text; a slow-but-progressing upload is never
killed by the wall-clock cap (onprogress re-arms it). A timeout delivered
one millisecond before the clock deadline must not grant a second whole
stall budget. CI caught a 1500 ms bound taking 3009 ms because the early
callback retried and started a fresh full watchdog. The deterministic
`upload deadline: …` guards cover binary/text early callbacks and genuine
progress over three budgets without duplicating or losing file bytes.
Where binary itself is blocked (an HTTPS-intercepting security product
on the user's machine answers application/octet-stream POSTs itself),
the upload does not give up: a non-websh reply, or cuts at the floor,
switch it to `{"b64": ...}` pieces that continue from the server's size
(the 409 resume), and the browser keeps that for 30 days. A stall (no
reply at all) never switches, and the switch never restarts the
upload's one wall-clock budget: a proxy that holds pieces still ends in
the visible failure within `UPLOAD_WALLCLOCK_MS` (e2e `proxytrunc`). Off that
path every request is what it was.
Guard (text fallback): backend `test_upload_text.py`; frontend
`test_upload_text.js` (`upload text: …`); e2e `uploadblocked` (an
interceptor that answers octet-stream POSTs 503: on the code before the
fallback both uploads failed "server error (HTTP 503)", as the owner's
did 26 times in 12-21 Oct).
Guard: frontend `upload in pieces: a truncated piece shrinks on the next
try`, `a 400 "fewer bytes" truncation … completes whole`, `forward
progress resets the try budget and keeps the shrunk size`, `an
unpassable truncation fails with a proxy/size cause named`, `no forward
progress is stopped fast`, `repeated timeouts give up fast with the
proxy-named banner`, `a stalled body fails fast on the wall-clock
budget`, `a slow but progressing upload is not killed`, `a final 400
(invalid path) stops at once`, `cancel during a shrink stops cleanly`;
e2e `proxytrunc` (a size-limiting middlebox: the upload completes by
shrinking; a stall surfaces a failure within the wall-clock bound).

**O7. A hyperlink a program prints (OSC 8) is a link in the browser,
in a plain pane and in a tmux pane.** Claude Code, `ls --hyperlink`,
gcc print `ESC ] 8 ; ; URL ESC \ text ESC ] 8 ; ; ESC \`; the owner
clicked such words and nothing happened (2026-10). Two layers lost it:
tmux 3.4 re-draws a pane for the outer terminal and drops OSC 8 unless
that terminal has the `hyperlinks` feature, which websh's tmux command
did not set; and xterm.js without a `linkHandler` answers every click
with a confirm() "WARNING" dialog and shows no target. What must hold:
the link survives tmux (new session, re-attached session, any running
tmux server) without the server-wide option growing on every connect,
and a tmux that predates the option still attaches; hovering shows the
real target (the text may differ); a plain, Ctrl or Cmd click opens one
tab at exactly that target, no dialog, no opener; only http(s) open -
javascript:, data:, file: never do. Plain URLs open as before.
The hover box exists to show where a link really goes, so it must show
the host that would open near its start: a target like
`https://github.com:<200 x>@evil.example/` shown raw was cut by the
box's ellipsis after "https://github.com:xxx" (found before release,
2026-10-04). It goes away with its terminal: a pane closed under the
pointer gets no `leave` from xterm, and the box stayed on screen.
Guard: backend `TestTmuxForwardsHyperlinks`, `TestTmuxAttachOnAnyVersion`
(against tmux 3.1c: `scripts/check.sh --full`, leg "tmux 3.1c attach
chain"); frontend `test_links.js`; e2e `links`, `linkbreak`.

**O8. A link at rest looks the way the program printed it - no
underline websh or xterm adds.** The owner (2026-10-05): "remove the
underline under hyperlinks; their colour is enough". xterm.js 5.5 gives
every OSC 8 cell a dashed underline of its own (its `underlineStyle`
answers 5 whenever the cell carries a link id), and the same override
turns a program's own SGR 4 / 4:3 on link text into dashed. Claude Code
prints links as colour only (SGR 94, no SGR 4); tmux 3.4 re-emits them
with no underline either. What must hold: OSC 8 text and plain URLs
show no underline at rest; the hover underline, pointer cursor and
target box appear on hover and go with it; a program's own underline
(4, 4:3, 4:4, 4:5) is drawn in its own style, on a link or not - so no
blanket CSS that hides `xterm-underline-5`. Guard: e2e `linkstyle`
(pixels below the baseline against the same text unlinked, and the
computed decoration of the DOM renderer's spans).

**O9. Output that reached the page is on screen.** Users came back to
a hidden tab, typed, saw nothing; a reload showed it. A beacon caught
one: visible page, output written 5 ms before the reload, no render
for 18 s, and the first guard (timer only, off whenever the page said
hidden) never fired. xterm 5.5 stops drawing for good if anything
throws while it parses (no try/catch in its write loop or event
emitter: the queue is never resumed), or if its renderer stays paused /
its frame never runs. What must hold: the check runs on every write and
from a timer, counts from the first unrendered write (a trickle of
output cannot postpone it; a cursor-blink render while chunks wait
unparsed does not count), treats a focused page as on screen; recovery
resumes a stuck parse (skipping a throwing chunk), refreshes, then
resets the renderer, each with a `console.warn`. A pane coming back on
screen is repainted, refitted only if its box changed (no
`/api/resize` otherwise). Hidden tabs are not watched (U1, U2). A page
leaving with a stuck-looking pane sends one `client_diag` beacon (no
content), logged as one line - except in sealed mode (X7), where it is
not sent at all.
Guard: e2e `wedge` (a parser hook throws once while a plain pane
prints: typed text back on screen in ~0.2 s, output keeps flowing to
its last line, 3 rounds; on the code before the fix the pane froze at
the throw and nothing typed appeared in 15 s; and a 15 s spinner
triggers no `paint:` recovery).

**O10. One page leaves connections available for input.**
Six independent SSE streams on HTTP/1.1 used every Chromium connection:
input did not leave the browser and a seventh pane could not connect.
At most three page-owned SSE streams are kept open. Remaining panes
share one cursor-based `output_many` long-poll; hidden panes are alive,
and a quiet pane wakes the shared poll as soon as it prints. A missing
or forbidden session affects only its own result; cancelling one batch
cannot cancel another reader. A batch reply has a bounded raw output
budget shared fairly by its panes; cursors advance only over delivered
bytes. Redistribute unused shares: one busy pane with 31 quiet
neighbors receives all 512 KiB of retained output in one reply.
An ended or auth-failed session remains nonterminal until its
last retained byte is delivered, including a final append racing the
response. Starting the next shared poll uses a microtask, never a
browser timer that a hidden page can throttle to one second per reply.
The capability `output_batch` lets new
clients keep speaking to old servers, and the old single-session
endpoints remain available. Guard: backend `test_output_many.py`;
frontend `test_output_batch.js` (browser timers frozen);
e2e `connections` on HTTP/1.1, plain and sealed, with EventSource
available and unavailable.

**O11. A complete download has a confirmed end.** The server finishes a
framed reply only after the remote process succeeds and the expected
size, when known, matches the bytes sent. A failed remote read can end
cleanly at the HTTP layer, even at the expected byte count. Both plain
and sealed clients check the reply type, framing, counts and exact end
before offering a file. Legacy raw responses require the advertised
length to match. Without a length the user gets an explicit warning,
including for a bulk download.
Guards include backend `test_transfer_integrity.py` and frontend
`test_download.js`. When the user selects an output file, wait for
each write and verify the end before closing the writer. Cancel or
abort on transfer failure. Selecting a name can already create an empty
file. Warn the user to check that file after an error or cancellation.
Never delete a file the user selected. Guarded in both modes by frontend
`test_download_picker.js`.

**O12. An upload belongs to the session that accepted the first piece.**
A reconnect stops the queue. Cleanup goes to the original session.
Placement and cleanup have separate bounded allowances after pieces
use up the ordinary request quota. An explicit refusal before dispatch
can be retried. When a move may already have run, never repeat it or
delete the staging file. Show both possible locations and the reason
for uncertainty.

Uploads never send keystrokes to the terminal. Even with an empty
input queue and a normal screen, Enter could execute a half-typed
command or submit text to a running program. Resolve the selected
folder, tmux pane directory or remote home folder over the side
channel. If an old server cannot place a short-lived pane's upload,
show the temporary path in the home folder and leave the file there.
Guards include backend `test_transfer_integrity.py`, frontend
`test_upload_placement.js` and `unconfirmed move identifies both possible
locations and explains why`. Concurrent uploads must keep both sets of
bytes and any pre-existing dangling symlink. An empty file is still a
file. Preserve every byte of the destination directory name, including
newlines immediately before the one appended by tmux. Guards include
`TestSideChannelSnippetsExecuted`, `TestUploadTextBody`,
`TestPaneDirectory` and browser `releasefaults`.

**O13. The tmux export bounds memory during capture.** A single long
line can exceed the tail limit. Drain both pipes, retain the newest
bytes and mark any truncation. Slicing a fully buffered reply still
exposes the server to memory exhaustion.
Guarded by backend `TestTmuxCapture`.

## Layout and tabs

**U1. A pane in a hidden tab is never fitted to its hidden box.**
A hidden tab's root is `display:none`, so its panes have a 0x0 box; a
fit there makes a 2x1 terminal and, through `onResize`, a 2x1 PTY -
for tmux, every other client of that session is squashed too. Every
fit path skips such a pane and marks it (`_fitDeferred`): the
ResizeObserver callback, `fitPaneWhenStable` (also between its settle
steps), `applySettings` (zoom, font), `beginSessionIO`, the split drag
and close refits, the drift watchdog. The absence kick still restarts
the output of hidden panes (its `onSettled` runs without the fit).
`showTab()` applies the current display settings, fits every pane of
the tab once, and the PTY is resized only if cols/rows changed
(`flushPaneResize` dedups). On reload each tab is built while its root
is on screen, so panes restored into background tabs connect at a real
size. Guard: frontend `tabs: a hidden tab keeps its output and is never
fitted…`, `tabs: showing a tab fits its panes…`, `tabs: the recovery
after a long absence reaches panes in hidden tabs`, `tabs: a zoom made
while a tab is hidden…`. The e2e scenarios `tabs`/`tabstress` do NOT
guard U1: Chromium's fit addon happens to propose nothing for a
`display:none` box, so with every one of these skips removed they stay
green (checked 2026-10-01). The unit harness proposes 2x1 for a 0-size
box - what the addon does for a box that is laid out but empty - and
that is the guard.

**U2. Hidden tabs are alive.** Streams, keepalive, input queues and
held keys, reconnects and the absence kick apply to every pane, not
only to the tab on screen; nothing in the transport or input code may
filter by the active tab. A pane's state changes reach its tab's dot
whether or not it is the active pane. Guard: frontend `tabs: a hidden
tab keeps its output…`, `tabs: the dot shows the worst pane state…`;
e2e `tabs`.

**U3. A layout saved by an older version still loads.** The manifest
is versioned (`PANES_VERSION`). Version 2 loads as a single tab with
its splits. Version 3 keeps its tabs and active tab. Both versions
preserve destinations. Old inline or pane-number-only credentials
have no verified destination and require re-entry. Two browser tabs
can each have a p1, and the last tab to save the shared layout once
sent the first tab's password to another host on F5.

Reloading the same browser tab keeps its own layout and bound secrets
even after splits, closing a middle pane or a save in another window.
Only the original host, port, user, authentication method and profile
may reuse them. A named Prompt also sends the displayed target for
the server to check in case its definition changed during connect.
Guards: frontend `tabs: a v2 manifest…`, `tabs: a v3 layout…`,
`vault F5: legacy v2 manual…`, `tabs: two browser tabs…`,
`tabs: a changed host…`, `tabs: a Prompt password…`,
`F5 after splits…` and `manual pane F5 with gap…`.

**U4. A lone pane has no bar, and the bar coming or going resizes
the PTY once.** A tab with exactly one pane is `.tab-root.solo`: the
pane bar is hidden, its actions are in the top bar (`#paneTools`, on
the active pane), a transfer's progress moves into the pane's overlay
stack. `renderTab` recomputes this on every call, so any path that
changes a tab's pane count (split, close, dismissed split, restore, and
a move between tabs - which must render BOTH tabs) keeps it right. The
refit is the pane's ResizeObserver: one fit, one debounced, deduped
`/api/resize`; a hidden tab's pane is skipped as in U1. On reload the
solo state is set before the synchronous fit, so a restored lone pane
connects at its full height. Guard: frontend `solo: …`; e2e `tabsolo`
(`stty size` against the terminal after split and close).

**U4b. A delayed PTY resize must preserve the latest pane size.** A
layout pass while a resize is awaiting a reply used to send the same
size twice. Suppress duplicate requests for that session while its
resize is in flight. If a pane goes from 68x40 to 140x41 and back before
the reply arrives, the PTY still needs the return to 68x40 even though
that was the last confirmed size. A late reply for an old connection
must leave the replacement session's confirmed size intact. Guards
include frontend `test_resize_flight.js` in plain and sealed mode, and
browser `tabsolo`, which checks the resize count and actual PTY size
after closing the second pane during continuous output.

**U5. Moving a pane never reconnects it.** Moving a pane to a new
tab, into another tab, or merging a whole tab beside a pane moves the
pane ELEMENT only (`movePaneToNewTab`, `movePaneToTab`, `mergeTabInto`
and the mouse drags that call them). No connect or disconnect, no
stream restart, no `term.reset`/`dispose`/`open`: the session, the
scrollback, the input queue and held keys, and an upload in progress
stay on the pane object, and a tab is only a DOM container (a pane's
tab is read from the DOM, never stored). The move is synchronous up to
`saveSessions()`, so the saved layout never shows half a move and the
ResizeObserver sees only the final boxes: one fit and at most one
`/api/resize` per pane whose size changed; a pane left behind in a tab
that is now hidden is fitted when that tab is shown (U1). Both tabs are
re-rendered, so the solo state is right on each side (U4). Re-parenting
resets the scroll position of xterm's viewport to 0 while xterm keeps
showing the bottom; `_resyncScroll` puts it back (for a hidden pane,
`showTab` does it after the fit, U6). Drags are plain mouse events, never HTML5
drag-and-drop, so a pane or tab drag cannot reach the file-drop
handlers and an OS file drag cannot start a move. A spring-loaded
switch during a drag (resting on another tab) shows that tab without
saving; a drag that drops nothing shows the tab that was in front at
the press again, so the saved layout and active tab are untouched.
The menus ("Move into tab", a pane's "Move to tab") call the same
`mergeTabInto` / `movePaneToTab`. A single-pane tab's custom title
follows its pane through a merge and back out, even after a reload.
The destination keeps its title. Each named pane shows its own name
in the split and recovers it as a tab title whichever pane is pulled
out. Previously, removing the source tab discarded its only copy of
the name. The saved layout keeps each pane's `tabName` and the tab's
`name`. A split can also record which pane supplied its title
(`namePane`). Moving that pane out takes its title with it. Closing it
keeps the existing title on the remaining unnamed sibling. Renaming or
clearing a group leaves both individual names available after a split.
A new unnamed pane taken out gets its automatic title.
A tab's menu goes when its tab goes (closed by
Alt+W, its shell, another menu): it must not float over the strip
offering Rename / Close for nothing. Guard: frontend
`Tabs (step 3)` block, `tab name: …`, `spring: …`, `marker: …`,
`tab menu (break): …`; e2e `tabmove`, `tabback`, `tabbreak`.

**U6. A shown pane's scrollbar is at the bottom it shows.** xterm
5.5's viewport sizes its scroll area from the viewport's offsetHeight
whenever output or a resize arrives; in a hidden tab that height is 0,
so the area comes out one screen short and the scrollbar is clamped a
screen above the bottom. Shown again at a different size (a window
resize while hidden, a merge from another tab) nothing may refresh it
before the first wheel: the notch is eaten or jumps a screen. `showTab`
fits each pane with `onSettled: _resyncScrollSoon`, which re-runs the
viewport's own refresh (`_innerRefresh`) with the pane on screen and
fitted, and once more on the next frame (the renderer takes its new
canvas size on its own frame). It touches only the DOM scroll state: no
fit, no `/api/resize`. Guard: e2e `scrollpos` (intermittent before the
fix: ~1 in 30 for a resize while hidden, up to 1 in 3 for a merge, so
run it with `--repeat`).

**U7. A tab key never reaches the shell; no other Alt key is taken.**
Alt+1..9, Alt+T, Alt+W and Alt+Shift+[ / ] are matched by `e.code`
(Cyrillic layouts, macOS Option symbols) with plain Alt only - not
Ctrl+Alt (AltGr), not Meta. In a terminal they are taken in xterm's
custom key handler (a document listener never sees them: xterm sends
ESC+x and stops the event) and the keydown is prevented, or macOS types
the Option symbol into the shell. Every other Alt combo (readline's
Alt+B/F/./D, Alt+arrows, Alt+[) goes to the shell unchanged. While any
`.ov` dialog is up the keys do nothing. In a text field that is not
xterm's helper textarea (search box, a pane's reconnect password, any
contenteditable) they are not taken at all and nothing is prevented:
every Alt/Option character types there (the tab-name field stops its
keys itself: nothing in it switches, closes or opens a tab). During a tab or pane-bar drag
(from the press to the release) they are taken - prevented, never sent
to the shell - but do nothing, so the release drops exactly where it
would have. `tabKeyHandled()`. Guard:
frontend `tabs keys: …`; e2e `tabkeys` (real key events, Mac platform
included).

**U8. Reconnect is in the pane's bar row and never resizes the
terminal.** A disconnected pane has exactly one Reconnect control
(`[data-reconnect]`: message, password input, button). In a split it
is inside that pane's `.pane-bar`, centred when the centred control
clears the badge/tag and the buttons, otherwise right next to the
buttons - never over a button, the Reconnect button always in view and
clickable; the message gives way first. A lone pane has no bar (U4):
the control sits in `.reconnect-strip`, a bar-high strip drawn over
the top of the terminal (`position:absolute`), so it appearing and
going away is no refit and no `/api/resize`; the overlay stack moves
below it. It is one element moved between bar and strip
(`placeReconnect`, on every `syncTabSolo`), so a pane going split /
lone / to another tab while disconnected keeps the typed password, and
a focused password input gets its focus back (re-parenting drops it to
`<body>`). The owner asked for this place on 2026-10-05 ("in the row
where 'persistent' is written, in the middle"); a card over the
terminal is what it replaced. Guard: frontend `reconnect in the bar:
…`, `reconnect strip: …`, `reconnect strip <-> bar: …`, `status bars
float over the terminal…`; e2e `reconnectbar`, `reconnectbreak`
(geometry: measured in Chromium at several widths, DPR 1.5, font
zoom, tab switches).

**U9. A split or a close moves no other divider.** Splitting a pane
puts the new split where the pane was, with the pane's share of its
parent (`flex`), and halves it; closing a pane gives the sibling the
split's share. Before, a split made the wrapper `flex:1` and a close
cleared the sibling's `flex`: with A | B dragged to 70/30, splitting B
threw A to about 41%, and closing a pane of a nested split moved the
outer divider. The saved layout carries the ratios, so a reload shows
the same. The tab's miniature draws these proportions too (from the
flex values, not by measuring; redrawn only when a box's whole-pixel
size changes). Guard: frontend `divider share: …`, `marker ratio: …`;
e2e `tabback` (a real handle drag, then a split and a close, measured
in pixels).

**U10. An impossible action is not shown; a briefly unavailable one is
disabled.** With one tab there is nowhere to move a pane: every "Move
to tab" button (`[data-act=move-to]`, the top bar of a lone pane and
every pane bar) is hidden, the tab menu has no "Move into tab", and
the only tab cannot be dragged (no dimmed tab, no grabbing cursor; the
release is a click and the next click is not swallowed). They come
back the moment a second tab exists, and go the moment it is gone by
any path: its x, a middle click, Alt+W, its last pane closed, its pane
moved away, a merge by menu or drag; and after a reload. `+` then
Escape, or a failed connect, makes no tab and shows nothing. Upload /
download while disconnected or during a transfer stay visible and
disabled: hiding them would make the bars jump on every drop. The
owner asked on 2026-10-06 ("remove Move to tab when there are no other
tabs"); before, the button opened a menu saying "No other tabs" and
the tab menu showed a greyed item. The tab count is part of
`renderPaneTools`' memo (body `one-tab`): without it, a background
tab closing left the button up. A bar's button set changing also
changes the width the Reconnect control must leave free (U8): its
measurement must follow it. Guard: frontend `hide: …`, `hide (break):
…`; e2e `tabhide` (hit-tested, 560 px), `reconnectbreak` (a second tab
opened while a split pane is disconnected).

**U11. A symlink to a folder is a folder in the file browser.** The
owner (2026-10-23): "I don't see mounted folders" - ~/job/БЮ_ОптРеш, a
symlink into an rclone FUSE mount, was listed as type "l", sorted among
the 128 files of ~/job with a link icon, and a click started a download.
What must hold: an entry `{"type": "l", "dir": true}` (the server marks a
link whose target is a directory) is sorted with the folders, has the
folder icon, is marked as a link, and opens on click at the LINK's path
(".." goes back to the folder holding it); a link to a file and a
dangling link behave as before; Delete and Rename act on the link only,
never on its target. Guard: backend `test_fb_links.py`; frontend
`test_fb_links.js`; e2e `fblinks` (sealed mode off and on).

**U13. Selecting connection details cannot dismiss the form.** A primary
pointer gesture must both begin and end on the backdrop to cancel the
add-session form. Chromium can emit a trusted backdrop `click` when text
selection began inside Host or Username and the mouse was released outside
the card. The click target alone does not establish cancellation intent.
Clipboard edits, focus changes and background terminal output preserve the
form and its values. Escape, Cancel and deliberate backdrop clicks retain
the existing dismissibility rule; an initial form without a pane stays open.
Guard: real-browser `connectform`, including both selection directions,
focus loss, cancelled touch and positive mouse/touch cancellation controls.

**U14. GNU directory listings use bounded metadata batches.**
GNU `stat` avoids one metadata process per entry while preserving filename,
size, timestamp and symlink semantics, including newline-containing names.
Other dialects use the compatibility fallback when raw filename identity
cannot be preserved; uutils can replace invalid UTF-8 bytes in `%n`, so its
lossy filename output must never match metadata to the wrong entry.
A file-browser row and its directory must identify the original path
byte-for-byte. Omit and count ambiguous row names, reject an ambiguous
working directory, and refuse actions against old replacement-decoded paths.
Show the number of skipped names. After a lost delete reply, stop and
report confirmed deletions and the unknown outcome. Preserve the actual
remote error when available. If a directory cannot be renamed safely,
leave the source intact and explain the limitation. Guards include
`TestSideChannelSnippetsExecuted`, `TestDirectoryIdentity`,
`TestTildePaths`, `test_directory_identity.js`
and frontend `file browser: bulk delete stops honestly`.
Listing prefetch is read-only and scoped to one
pane, session and known nonempty OSC 7 directory. With unknown current
directory, every open resolves a fresh listing; background results cannot
safely establish that the shell stayed in the same place. Known directories
reuse one pending request or a short-lived successful result. Across all
panes, at most one speculative listing is in flight, with typed input taking
priority. Background failures do not change the UI or
show errors. Session, directory and mutation changes invalidate it. Cached
rows must never supply another host's destructive targets or block typing.
Closing the browser releases the listing DOM and selection actions.
Reopening a fresh cached directory rebuilds its rows without another
request.
Intentional cancellation of a sealed `GET ls` returns `AbortError` without
invalidating the shared channel. This exception requires an actually aborted
caller signal. Uncancelled corrupt replies still fail closed; an aborted
input POST remains delivery-unknown and is never replayed.
Guards: backend `test_ls_batch.py`, frontend `test_fb_prefetch.js` and
`test_ls_sealed_cancel.js`, plus isolated-browser `fileperf` for measured cold
and prefetched opens and `fileprefetchh1` for input while directory reads are
held.

## Saved connections and workspaces

**V1. Display names do not identify SSH destinations.** Saving a card
for a different host, port or login must keep the original local card and
remote credentials, including when both names were generated by the form.
A new password for the same card still replaces the previous credentials.
A rename uses the card ID after rereading the list. An unreadable list
or a card removed in another window must never turn an edit into an
overwrite. Guards include frontend `browser state: independent vault cards`,
`browser state: editing a vault card` and `vault save: same-name re-save`.

**V2. Clicking a saved card never deletes it.** A temporary key read
failure must be retryable. Even when a key really is gone, only an
explicit delete or sign-out can remove the card from this browser and
the server. Guarded by `browser state: transient key read failure`,
`a stale key cache` and `no-key state: only the Delete button`.

**V3. Saving and signing out update the layout along with the cards.**
A saved pane resumes through the vault and retains its tmux slot after
closing the browser. A signed-out pane can show its disconnected state
until closed, but must leave no empty tab or dangling reference after
reload, even after another layout save. Remaining manual panes keep their
layout. After explicit confirmation, malformed saved data cannot prevent
sign-out. Temporary storage errors leave the key available for Retry.
Guards include `browser state: a just-saved persistent pane`,
`browser state: confirmed sign-out`, `browser state: signing out`
and browser scenario `workspaces`.

**V4. Only a valid config selects the storage namespace.** A proxy
error or an interrupted config fetch must not expose another deployment's
cards or start SSH from its manifest. Explain the problem and retry
configuration first. Guarded by `browser state: config`, `vault
BroadcastChannel name` and browser scenario `workspaces`.

**V5. A stale window cannot drop another window's newer tabs.**
The storage event can arrive after an editor commits. Check the current
shared layout before overwriting it. Preserve this tab's local edits
on F5 even if the shared template changed, and warn the user. A fresh
window can assign different pane and secret IDs, focus another tab or
resize the terminal without changing the workspace. Signing out in one
window must also leave the others able to save their manual panes.
A local password must match the stored login and destination before
use, even when two windows gave the same pane number to different
hosts. Guards include `browser state: stale workspace`,
`browser state: opening a fresh window`, `browser state: a sibling
signing out`, `browser state: reloading a stale workspace` and browser
scenario `workspaces`.

**V6. A reconnect failure belongs to the pane that retried.** A
different connection form can be open at the same time. Keep that
form intact, including keyboard focus. Show the error and Reconnect
in the failed pane, including authentication failures. Guarded by
`browser state: background reconnect` and `reconnect in the bar`.

**V7. A matching bound login survives the upgrade.** The previous shared
manifest format used a per-login identifier and a complete target tuple.
Import a session secret only if the scope, login ID, host, port, user,
profile and authentication method all match. An old pane number alone
cannot identify a login. Guarded by `tabs: migration of a bound login`.

**V8. A concurrent first save must produce one vault.** A new window
can decrypt both records. On sign-out a failed IndexedDB transaction
must leave both the key and ID intact for Retry. Guards include
`vault: two tabs first saving`, `test_signout_retry.js` and `workspaces`.

## Server lifecycle

**S1. A websh restart is not the end of a session.** While shutting
down, streams drop without `end`, long-polls answer 503
`{"code":"restarting"}`; never `alive: false`, which means the remote
shell exited. Otherwise every deploy leaves every pane at Disconnected.
Guard: backend `TestShutdownIsNotSessionEnd`; e2e `restart`.

**S2. A client that went away is not a server error.** BrokenPipe /
ConnectionReset in a handler is an INFO line and no reply.
Guard: backend `TestDispatchClientGone`.

**S3. The ssh child is always reaped**, including on the auth-failure
path that breaks out of the read loop early. Guard: backend
`TestReapChild`.

**S4. Output still in the PTY when a session stops is delivered** before
the session is reported ended. A reconnect after exit must deliver the
last line before an SSE end or a terminal status. An empty primer can
make the browser close early, or trigger a save after a failed login.
If the last bytes arrive during a poll, keep the reader alive until
its cursor catches up. Guard: backend `TestReadLoopDrainsOnStop`,
`TestStreamEdges`, `TestLosslessReconnectHTTP`.

**S5. The final output outlives the session slot.** A completed reader
releases its PTY, key and quota so a new connection can start at once.
An unsuccessful reader startup must also remove the key. Guards:
backend `TestLosslessReconnectHTTP`, `TestFailedSpawnLeavesNothingBehind`.
The last line must survive returning from the alternate screen. A full
terminal reset (RIS) clears it after delivery. Carrying the alternate
cursor into the normal buffer can also place the closure notice on top
of the final line. Guarded by browser `exittail` for normal exits and
several alternate-screen cursor positions.

## Security (see also `docs/security.md`)

**X1. A session never authenticates with the websh host's own keys or
ssh agent.** Guard: backend `TestBuildSshCommand` and the `ssh -G` tests
next to it.

**X2. A broken or unreadable `websh.json` fails closed**: the last good
policy stays, never "no restrictions". One malformed address, list
member or rule invalidates the entire replacement. Missing keys have
defaults, but an explicit null list is invalid. With
`WEBSH_CONFIG_REQUIRED=1`, a missing file or unset path stops startup
before binding. An optional file may still be absent on the first run.
Guards: backend `TestConfigLoading` and `TestParseDeniedHosts`.

**X3. An unreadable credentials file is never rewritten** from an empty
in-memory store. Publish a replacement only after writing every byte.
A short write followed by a full disk must preserve the previous file
and cache. Guard: backend `TestVaultLoad`, `TestVaultWrite`.

**X4. The stored password is typed only at ssh's own login prompt**,
inside a short window; user input disarms it.
Guard: backend `TestPasswordAutoTypeWindow`.

**X5. Side-channel snippets run in `sh`, quoted**, never in the remote
user's login shell. Guard: backend `TestSideChannelSnippetsExecuted`.

**X6. Remote output cannot replace the clipboard by itself** (OSC 52
needs a user gesture). Guard: frontend `CURSOR_HIDE: OSC 52…` and the
clipboard tests around it.

**X7. Sealed mode never downgrades, and what crosses the network says
nothing.** The owner (2026-10): a work laptop behind a TLS-inspecting
proxy, DPI at the ISP - "nobody may read, or even partly understand,
what I type or upload". Written before release (not yet a bug that
reached a user): what must hold once the Options checkbox
"Encrypt traffic inside websh" is on. Every API call but `config` /
`ping` goes as `seal_open` / `sealed&c=<channel>`; no URL, header or
body carries an action, a session id, credentials, keys typed, output,
paths, file names or contents. If the channel cannot be opened, or the
server's identity differs from the pinned one, nothing is sent - not
in clear, not through the unverified key - and the user sees why.
A lost channel may be reopened automatically for a read, including the
read-only POST `output_many`. Cancelling one batch waiter must preserve
the shared channel, the remaining readers and fresh input, without a
mutation uncertainty warning. Guard: frontend `sealed batch output: …`.
A mutation is
never resent after an unverified outer reply, even 410 or a busy 503,
or after a damaged/truncated encrypted reply: a proxy can replace the
reply after execution. Uncertain input drops its sent batch and queued
suffix for that same session, warns the user, and accepts fresh typing.
A late failure for an old session cannot discard a newer session's keys.
Sealed wire 2 binds every reply frame to the request sequence and frame
position, including its header and clean end. Recorded replies cannot
identify another connection, and replayed, reordered or missing frames
cannot become accepted output or an upload success. Older wire versions
are refused with reload guidance; plain API compatibility is unchanged.
Guards: frontend `sealed replies: …`; backend
`test_every_response_frame_is_bound_to_request_and_position`,
`test_old_or_missing_wire_version_is_refused_before_dispatch`, and frontend
`sealed input queue: …`. Keys held locally before submission while the
channel is unusable (key-changed modal or handshake failure) follow
I3: a short blockage delivers them once, in order; older than
`INPUT_HOLD_MS` they are dropped, never delivered late. Through
`api.php` the sealed bytes pass unchanged and unbuffered.
Frames travel as text - requests `application/json` `{"f": base64}`,
replies `text/event-stream`, one `data: <base64>` event per frame -
never as `application/octet-stream`: on the owner's Mac an
endpoint-security product that intercepts HTTPS answered every
octet-stream POST with its own `503 text/html` (nginx: 400/499, 0
bytes), so the first, binary format failed for its only user on the
day it shipped (2026-10-21). A replayed, tampered or unknown-channel
frame executes nothing. Inside, a request means exactly what the plain
URL means (rate limits, access log with the inner action). Upload
pieces of one upload are one size on the wire, the total rounded up
to a size bucket, the file byte-identical. Off means today's requests,
byte for byte. The `client_diag` beacon (O9) is not sent while on.
Guard: backend `test_sealed.py` (a reference client, a wire tap that
looks at the raw bytes, a real PTY shell behind a fake `ssh`); frontend
`test_sealed.js` (a fake server speaking the wire contract, every
request recorded raw and decrypted; `sealed I3: …`); backend
`TestSealedThroughPhpProxy` (php -S or the websh-php-smoke image);
backend `TestSealedThroughNginx` (production's proxy directives);
e2e `sealed`, `sealedtoggle`, `sealedrestart`, `sealedblocked` (a
middlebox that answers octet-stream POSTs 503, as measured),
`sealedprod` (a production-like front: nginx stream + PROXY protocol,
HTTP/2), `sealedurl` (safe against a deployment), and any scenario with
`E2E_SEALED=1` (requests are still counted by their inner action;
`tabstress` there caught the lock badge squeezing the tab strip below
one tab's width at 560 px).

**PHP proxy.** Spool large control and sealed requests before
forwarding them. The digest checks in `tests/php/smoke.sh` verify
complete bodies larger than the PHP heap and enforce the configured
limit even without a declared length.

How the code holds X7: every API call goes through one of three
boundaries - `apiFetch` (fetch), `openEventSource` (the output stream),
`newApiXhr` (upload pieces) - which decide plain or sealed per call
from `settings.sealed`; the call sites are unchanged. A call that
cannot be sealed gets a local `503 {"code":"sealed_unavailable"}` that
was never sent (the output loops retry inside their budget; the input
queue holds the batch in `p.sealHeld`, ahead of later keys, and sends it
when the channel can be tried again), plus a toast and no badge. An
unverified response after submission is a delivery-unknown transport
error, never an API refusal that would permit input retry. Keys are
never delivered late (I3): a sealed
call whose caller gave up while it waited for the channel (the input
stall timer) is not sent, and an `input` that waited for the channel
longer than `INPUT_HOLD_MS` (the "key changed" dialog left open) is
dropped with a toast, never sent; held batches whose oldest key is older
than `INPUT_HOLD_MS` are dropped together with the normal input queue
for the same session, with that toast (never the end of a command
without its start). A held batch for an old session is discarded
without dropping new typing for the current session. Closing a sealed stream cancels its
body quietly - no unhandled rejection in the page. The server runs the inner request through
the same `_dispatch` with only path, headers, body and `wfile` swapped
(`Handler._sealed`), so I1-I4 and O1-O9 hold through it unchanged.

On disk a newly generated sealed identity must survive short writes.
Publish a complete file or leave no key after a disk error. Guarded by
backend `TestSealedKeyWrite`.

**X8. Saving a live pane makes it subject to sign-out.** Once the
vault acknowledges Save, the originating session uses the saved card.
Its pane and browser storage release the manual credentials, and F5
uses the card. Otherwise signing out deletes the card yet leaves the
original connection and password alive. A failed save keeps the manual
session usable. Guards: frontend `vault save: doConnect with iSave…`,
`vault save: failure…` and `sign out: live vault pane…`.

**X9. A log or recording name never grants session access.** The
session UUID authorizes API requests. Use one opaque 16-hex-digit label
for the same session in access records, server messages and recording
filenames, including errors containing a request URL. Other sessions
have distinct labels. Guards: backend `TestAccessLogEmit`,
`TestAccessLogDisconnectEvents`, `TestTransferAccessLog` and
`TestSessionRecording`.

**X10. A saved Prompt keeps the operator's current SSH policy.**
Under `restrict_hosts`, use the authorized profile's host verification
and route even for old cards or stale profile hints. A conflicting
option on the card must not override that policy. On a named login,
verify any `expected_target` against the effective host, port and user
before spawning SSH. An older client can omit it. Guards: backend
`TestApiConnectSaved`, `TestApiConnectSavedLegacyV1`, `TestPromptConnectHTTP`.

**X11. A saved host key cannot silently change.** The first successful
verified connection saves its key. The user can require confirmation on
first use and must approve any replacement. A cancelled dialog, failed
connection, stale tab or server rollback must leave the accepted identity
intact. Concurrent windows accepting the same key can both connect.
Profiles keep their OpenSSH route and trust settings. A permissive
profile still needs the browser check. A trusted host CA can cover
a nonstandard port. Without a CA, negotiate an allowed plain key or
report that none is permitted. Guards include backend
`TestPinnedProfile`, frontend `test_host_key.js` and browser
`hostkeytrust` with a private SSH server and a disposable CA.

## Tests themselves

**T1. A green run means `failed: 0`.** A frontend run that dies prints
no summary; that is a failure. `scripts/check.sh` enforces it.

A Node process can also fail after printing a good summary. Check its
exit status on every run. Guarded by backend `TestCheckExit`.

**T2. Tests wait for a signal, not for time.** Browser pixel and terminal-size
baselines wait for `document.fonts.ready` and settled layout. A late
webfont changed an unlinked control's lowest ink row from 11 to 14 and
its cell height from 15 to 17; it also changed a correctly fitted pane
from 140x47 to 147x41. Comparing later output with the cached fallback
font baseline falsely reported a persistent underline or lost rows.
Guards: `linkstyle` and `tabsolo` retain their exact visual, PTY size and
resize-count assertions after font readiness.

Sealed response fault injection follows the exact decrypted request attached
to that reply by the private harness. A shared request-log tail can include a
concurrent input while a resize is completing and replace the wrong reply.
The input uncertainty guards force this overlap, preserve the resize reply,
and still require the executed prefix once, its queued suffix discarded, and
fresh typing delivered.

The frontend harness
waits on `bootReady`; hand-built windows are closed with `closeDom`.
Fixed sleeps made one run in six fail. In a browser scenario one synthetic
mouse jump straight onto a link, pressed at once, can click before
xterm has let go of the previous link (after output scrolled): `links`
opened nothing 1 run in 10-15 until its click approached in two moves,
waited for the pointer cursor, and its print waited for the prompt
(0 in 15 since). And websh
swallows a click within 400 ms of a drag's release
(`_blockClickAfterDrag`): a scenario waits that out (`tabbreak`'s
`calm`), it does not race it. Link-click scenarios target inert local
JSON (`/api/ping`), never the application root: a popup at the root
restores the saved workspace and can detach the very tmux pane whose
next link is being tested.

The `latency` pagehide scenario waits for the final input POST reply,
not just its echo. SSE can echo Enter before an emulated 100 ms HTTP
reply arrives; navigating then aborts the measurement and made a report
contain 11 batches for 12 requests. The input is not lost. Waiting for
`inputInFlight` and the queue to clear makes the scenario deterministic.

**T3. A fix comes with a test that fails without it.** Check it: put
the old code back and watch the test go red.

**T4. What depends on timing is proven in a real browser, repeatedly.**
Unit tests passed while four input races were live; `tests/e2e/run.mjs
--repeat 10 away` found them.

**T5. CI is part of "green".** The backend failed on every push for
days - one test needed the developer's `TERM` - and nobody looked,
because the local run passed. `scripts/check.sh` now runs the backend
without a terminal, as a runner does; after a push, read the result.
