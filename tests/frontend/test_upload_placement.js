// The bytes in a staging file belong to the session that accepted them.
const {mkEnv, cleanup, until, enc, dec} = require('./sealed_harness');

let passed = 0, failed = 0;
const json = (status, data) => ({status, headers: {'Content-Type': 'application/json'},
                                 body: enc.encode(JSON.stringify(data))});

async function scenario(sealed, kind) {
  const env = await mkEnv({sealed});
  const {srv, win} = env;
  const sid = srv.newSession(), pane = win.createPane(win.document.getElementById('panes'));
  pane.sid = sid; pane.host = 'fixture'; pane.persistent = true;
  const pieces = [], moves = [], cancels = [];
  // A sealed cancellation may still be encrypting when its banner is
  // painted. Count attempts at dispatch as well as requests received.
  const api = win.api;
  let cleanupAttempts = 0;
  win.api = (action, opts) => {
    if (action === 'upload_cancel') cleanupAttempts++;
    return api(action, opts);
  };
  const banner = () => pane.el.querySelector('.upload-progress-text').textContent;
  function ok(value, message) {
    if (value) passed++;
    else { failed++; console.error('FAIL:', sealed ? 'sealed' : 'plain', kind, message, banner()); }
  }
  win.UPLOAD_RETRY_BASE_MS = 1;
  win.UPLOAD_CHUNK_BYTES = 256 * 1024;
  srv.hooks.upload = req => {
    pieces.push(req.query);
    if (pieces.length === 1 && (kind === 'reconnect' || kind === 'cancel')) {
      pane.sid = srv.newSession();
      if (kind === 'cancel') win.cancelTransfer(pane.id);
    }
  };
  srv.hooks.upload_cancel = req => { cancels.push(JSON.parse(dec.decode(req.body))); };
  srv.hooks.upload_finalize = req => {
    moves.push(JSON.parse(dec.decode(req.body)));
    if (kind === 'retry') {
      if (moves.length === 1) return json(429, {error: 'rate_limited', code: 'rate_limited'});
      if (moves.length === 2) return json(503, {error: 'server busy', code: 'busy'});
    }
    if (kind === 'unknown') return json(503, {error: 'gateway interrupted'});
    if (kind === 'placing') win.cancelTransfer(pane.id);
  };
  const payload = new Uint8Array(256 * 1024 + 19);
  payload[0] = 123; payload[payload.length - 1] = 231;
  try {
    win.handleUpload(pane.id, {files: [new win.File([payload], 'a.bin')], value: ''});
    const done = await until(() => kind === 'cancel' ? cancels.length > 0 : pane.upload?.cancelled, 4000);
    ok(done && pieces.length && pieces.every(q => q.session_id === sid), 'all pieces use the original session');
    const tmp = pieces[0]?.path;
    if (kind === 'cancel') {
      ok(!moves.length && cleanupAttempts === 1 && cancels.length === 1 && cancels[0].session_id === sid && cancels[0].tmp === tmp,
         'only the original host receives cleanup');
    } else if (kind === 'reconnect') {
      ok(!moves.length && pieces.length === 1 && /session changed/i.test(banner()) && banner().includes(tmp),
         'reconnect stops the queue and identifies the original staging name');
    } else if (kind === 'retry') {
      ok(moves.length === 3 && moves.every(m => m.session_id === sid && m.tmp === tmp && m.final === 'a.bin'),
         'explicit pre-dispatch refusals retry the same placement');
      const file = srv.files['/final/a.bin'];
      ok(file && Buffer.from(file).equals(Buffer.from(payload)) && /Saved to/.test(banner()), 'exact final bytes');
    } else {
      ok(moves.length === 1 && !cleanupAttempts && !cancels.length, 'never repeat or delete during an uncertain move');
      ok(/Move unconfirmed/i.test(banner()) && banner().includes(tmp) && !/saved to/i.test(banner()),
         'uncertainty stays visible');
    }
  } finally { cleanup(env); }
}

// No input in flight does not imply an empty shell prompt. The terminal
// has acknowledged this line, but the user has not pressed Enter.
async function unfinishedLine(sealed, target) {
  const env = await mkEnv({sealed});
  const {srv, win} = env;
  const pane = win.createPane(win.document.getElementById('panes'));
  pane.sid = srv.newSession(); pane.host = 'fixture'; pane.persistent = target === 'tmux';
  const session = srv.sessions[pane.sid], partial = 'echo unfinished';
  const requests = [];
  const home = target === 'home' || target === 'legacy';
  srv.hooks.upload_finalize = req => {
    requests.push(JSON.parse(dec.decode(req.body)));
    if (target === 'legacy') return json(200, {ok: false, non_persistent: true});
  };
  function ok(value, message) {
    if (value) passed++;
    else { failed++; console.error('  FAIL:', sealed ? 'sealed' : 'plain', target, message); }
  }
  try {
    win.queueInput(pane, partial);
    const drained = await until(() => session.input === partial && !pane.inputInFlight &&
                               !pane.inputQueue.length, 2000);
    ok(drained, 'the unfinished line was acknowledged before upload');
    const before = session.inputCalls;
    const file = new win.File(['payload'], 'report(final)');
    win.startUploadFiles(pane.id, [file], target === 'dir' ? {destDir: '/chosen'} : {});
    ok(await until(() => pane.upload?.cancelled, 4000), 'upload reaches a visible outcome');
    const msg = pane.el.querySelector('.upload-progress-text').textContent;
    const req = requests[0], tmp = srv.uploads[0]?.name;
    ok(session.inputCalls === before && session.input === partial && !pane.inputQueue.length,
       'no move command or Enter was typed into the terminal');
    ok(requests.length === 1 && req.session_id === pane.sid && req.tmp === tmp &&
       req.final === file.name && req.home === (home ? true : undefined) &&
       req.dir === (target === 'dir' ? '/chosen' : undefined), 'one side-channel request to the right destination');
    if (target === 'legacy') {
      ok(msg.includes(tmp) && /home/i.test(msg) && !/upload complete/i.test(msg),
         'old server leaves a recoverable staging name: ' + msg);
      ok(srv.files[tmp] && dec.decode(srv.files[tmp]) === 'payload', 'staging file intact');
    } else {
      const expected = (target === 'dir' ? '/chosen/' : '/home/u/') + file.name;
      ok(msg.includes(expected) && srv.files['/final/' + file.name] &&
         dec.decode(srv.files['/final/' + file.name]) === 'payload', 'confirmed path and exact bytes: ' + msg);
    }
  } finally { cleanup(env); }
}

(async () => {
  for (const sealed of [false, true]) {
    for (const target of ['home', 'legacy', 'dir', 'tmux']) await unfinishedLine(sealed, target);
    for (const kind of ['retry', 'unknown', 'reconnect', 'cancel', 'placing']) await scenario(sealed, kind);
  }
  console.log('  passed: ' + passed + '   failed: ' + failed);
  if (failed) process.exitCode = 1;
})().catch(err => { console.error(err); process.exitCode = 1; });
