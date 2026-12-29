// While a PTY resize is awaiting acknowledgement, a settled layout can
// request the very same size again. Exercise both browser transports.
const assert = require('node:assert/strict');
const {mkEnv, cleanup, until, dec, connect} = require('./sealed_harness');

async function scenario(sealed, change) {
  const env = await mkEnv({sealed, beforeBoot(win) {
    const Base = win.Terminal;
    win.Terminal = class extends Base {
      onResize(handler) { this.triggerResize = handler; return {dispose() {}}; }
    };
  }});
  const {win, srv} = env;
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  try {
    const p = win.createPane(win.document.getElementById('panes'));
    const fit = () => new Promise(resolve => win.fitPaneWhenStable(p, {onSettled: resolve}));
    await fit();
    const sid = p.sid = srv.newSession();
    p.lastSentCols = 68;
    p.lastSentRows = 40;

    const received = [], replies = [];
    srv.hooks.resize = async req => {
      const {session_id, cols, rows} = JSON.parse(dec.decode(req.body));
      received.push([session_id === sid ? 'original' : 'different', cols, rows, req.sealed]);
      if (received.length === 1) await gate;
    };
    const api = win.api;
    win.api = (action, opts) => {
      const response = api(action, opts);
      if (action === 'resize') replies.push(response);
      return response;
    };

    // xterm emits the new size after the split closes. Hold the reply
    // beyond the next fit, as on a slow channel while output floods.
    const resize = (cols, rows) => {
      Object.assign(p.term, {cols, rows});
      p.term.triggerResize({cols, rows});
    };
    resize(140, 41);
    assert.ok(await until(() => received.length === 1), 'first resize reached the server');
    if (change === 'reconnect') {
      // The new connection has already confirmed its initial size.
      p.sid = srv.newSession();
      p.lastSentCols = p.term.cols = 132;
      p.lastSentRows = p.term.rows = 35;
    } else {
      if (change === 'restore') resize(68, 40);
      await fit();
      assert.ok(await until(() => !p.resizeTimer), 'layout settled before the reply');
    }
    const beforeAck = replies.length;
    release();
    await Promise.all(replies);
    const expected = [['original', 140, 41, sealed]];
    if (change === 'restore') {
      // The old acknowledgement of 68x40 predates the 140x41 request.
      // Once that request lands, the PTY needs a real resize back.
      expected.push(['original', 68, 40, sealed]);
      await until(() => received.length >= 2);
      await Promise.all(replies);
    }
    assert.deepEqual(received, expected,
      beforeAck + ' requests before acknowledgement: ' + JSON.stringify(received));
    assert.deepEqual([p.lastSentCols, p.lastSentRows], [p.term.cols, p.term.rows],
      'the last confirmed geometry belongs to the current session');
  } finally { release(); cleanup(env); }
}

async function newConnection(sealed, changeSize) {
  const env = await mkEnv({sealed, eventSource: 'live', beforeBoot(win) {
    const Base = win.Terminal;
    win.Terminal = class extends Base {
      constructor(options) { super(options); this.cols = 140; this.rows = 41; }
    };
  }});
  const {win, srv} = env;
  try {
    const p = await connect(env);
    assert.ok(p && p.sid, 'initial shell connected');
    const fit = () => new Promise(resolve => win.fitPaneWhenStable(p, {onSettled: resolve}));
    await fit();
    const old = p.sid;
    assert.ok(await until(() => p.lastSentCols === 140 && p.lastSentRows === 41 && !p.resizeInFlight),
      'initial PTY size settled');
    const connected = [], resized = [];
    srv.hooks.connect = req => {
      const {cols, rows} = JSON.parse(dec.decode(req.body));
      connected.push([cols, rows, req.sealed]);
      if (changeSize) Object.assign(p.term, {cols: 132, rows: 35});
    };
    srv.hooks.resize = req => {
      const {session_id, cols, rows} = JSON.parse(dec.decode(req.body));
      resized.push([session_id === old ? 'old' : session_id === p.sid ? 'new' : 'other', cols, rows]);
    };
    win.handleOutputPayload(p, {data: '', alive: false}, old);
    assert.ok(!p.sid, 'old shell exited');
    win.reconnectPane(p.id);
    assert.ok(await until(() => p.sid && p.sid !== old && p.polling), 'new shell connected');
    await fit();
    assert.ok(await until(() => !p.resizeInFlight && !p.resizeTimer), 'pending resize settled');
    assert.deepEqual(connected, [[140, 41, sealed]]);
    assert.deepEqual(resized, changeSize ? [['new', 132, 35]] : [],
      'connect ' + JSON.stringify(connected) + ', resize ' + JSON.stringify(resized));
    assert.deepEqual([p.lastSentCols, p.lastSentRows], [p.term.cols, p.term.rows]);
  } finally { cleanup(env); }
}

(async () => {
  let passed = 0, failed = 0;
  for (const sealed of [false, true]) for (const action of ['refit', 'restore', 'reconnect']) {
    console.log('=== resize: ' + action + ' before acknowledgement, sealed=' + sealed + ' ===');
    try { await scenario(sealed, action); ++passed; }
    catch (error) { ++failed; console.error('  FAIL: ' + error.stack); }
  }
  for (const sealed of [false, true]) for (const changed of [false, true]) {
    console.log('=== resize: successful Reconnect, size changed=' + changed + ', sealed=' + sealed + ' ===');
    try { await newConnection(sealed, changed); ++passed; }
    catch (error) { ++failed; console.error('  FAIL: ' + error.stack); }
  }
  console.log('  passed: ' + passed + '   failed: ' + failed);
  if (failed) process.exitCode = 1;
})().catch(error => { console.error(error); process.exitCode = 1; });
