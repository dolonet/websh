// Pending input and keepalive callbacks can outlive a shell or the entire pane.
const assert = require('node:assert/strict');
const {mkEnv, cleanup, until} = require('./sealed_harness');

async function scenario(run) {
  const env = await mkEnv({eventSource: 'live'});
  const {win, srv} = env;
  try {
    const p = win.createPane(win.document.getElementById('panes'));
    win.activatePane(p.id);
    const sid = srv.newSession();
    Object.assign(p, {sid, host: 'h', user: 'u', password: 'p', persistent: true,
                      slotId: '0123456789abcdef', polling: true});
    const requests = [];
    let release;
    const api = win.api;
    win.api = (action, opts) => {
      requests.push({action, body: opts && opts.body});
      if (action === 'input' && opts.body.session_id === sid)
        return new Promise(resolve => {
          release = () => resolve({_status: 404, error: 'session not found'});
        });
      return api(action, opts);
    };
    const delayed = async () => {
      assert.ok(await until(() => release), 'the old request is in flight');
      return async () => {
        release();
        // Drain the reply's promise chain before inspecting subsequent requests.
        await new Promise(resolve => setImmediate(resolve));
      };
    };
    await run({p, win, sid, requests, srv, delayed});
  } finally { cleanup(env); }
}

async function reconnect({p, win, sid, requests, srv, delayed}, inFlight) {
  p.term.paste('echo obsolete\r');
  const reply = inFlight ? await delayed() : null;
  win.handleOutputPayload(p, {data: '', alive: false}, sid);
  assert.ok(!p.sid, 'confirmed exit disconnects the pane');
  win.reconnectPane(p.id);
  assert.ok(await until(() => p.sid && p.sid !== sid), 'fresh session connects');
  if (reply) await reply();
  srv.emit(p.sid, '\x1b[?1049h$ ');
  assert.ok(await until(() => !p.inputGate), 'terminal ready');
  p.term.paste('echo fresh\r');
  assert.ok(await until(() => srv.sessions[p.sid].input.includes('echo fresh\r')));
  assert.equal(srv.sessions[p.sid].input, 'echo fresh\r', 'new shell sees only fresh input');
  if (!inFlight) assert.ok(!requests.some(r => r.action === 'input' && r.body.session_id === sid));
}

async function terminate({p, win, sid, requests, delayed}, keepalive) {
  if (keepalive) {
    const original = win.setInterval;
    let tick;
    win.setInterval = fn => { tick = fn; return 1; };
    try { win.startKeepalive(p); } finally { win.setInterval = original; }
    tick();
  } else p.term.paste('echo pending\r');
  const reply = await delayed();
  win._destroyPane(p.id, true);
  assert.ok(!win.panes[p.id], 'pane removed');
  await reply();
  const stops = requests.filter(r => r.action === 'disconnect');
  assert.deepEqual(stops.map(r => [r.body.session_id, r.body.terminate]), [[sid, true]]);
  assert.ok(!requests.some(r => /^connect/.test(r.action)), 'a late 404 started a new SSH session');
}

async function changedTmux({p, win, sid, srv, delayed}, upgraded) {
  const previous = 'a'.repeat(32);
  p.tmuxAttach = previous;
  const api = win.api;
  let deny;
  const attempts = [];
  win.api = async (action, opts) => {
    if (action === 'input' && opts.body.session_id !== sid) {
      attempts.push(opts.body);
      if (attempts.length === 1 && upgraded) {
        return new Promise(resolve => {
          deny = () => resolve({_status: 409, code: 'tmux_changed', error: 'cannot verify pane'});
        });
      }
    }
    const result = await api(action, opts);
    if (action === 'connect' && upgraded) result.tmux_attach = 'b'.repeat(32);
    return result;
  };
  p.term.paste('echo obsolete');
  const reply = await delayed();
  await reply();
  assert.ok(await until(() => p.sid && p.sid !== sid), 'reattached after 404');
  srv.emit(p.sid, '\x1b[?1049h$ ');
  assert.ok(await until(() => !p.inputGate), 'terminal ready');
  if (upgraded) {
    assert.ok(deny, 'held input sent for continuity verification');
    assert.equal(attempts[0].resume_tmux, previous, 'verify the original attachment');
    p.term.paste(' suffix\r'); // queued while waiting on the identity check
    deny();
    assert.ok(await until(() => !p.inputInFlight));
  } else assert.equal(attempts.length, 0, 'cannot downgrade to unverified input');
  assert.match(win.document.getElementById('toastHost').textContent, /tmux/i);
  p.term.paste('echo fresh\r');
  assert.ok(await until(() => srv.sessions[p.sid].input.includes('echo fresh\r')));
  assert.equal(srv.sessions[p.sid].input, 'echo fresh\r', 'no queued suffix reaches the replacement');
  assert.equal(attempts.at(-1).resume_tmux, undefined, 'fresh typing is independent');
}

(async () => {
  let passed = 0, failed = 0;
  for (const [name, run] of [
    ['confirmed exit drops unsent input', context => reconnect(context, false)],
    ['a late 404 cannot restore input after confirmed exit', context => reconnect(context, true)],
    ['terminate with pending input', context => terminate(context, false)],
    ['terminate with pending keepalive', context => terminate(context, true)],
    ['tmux_changed drops the prefix and its queued suffix', context => changedTmux(context, true)],
    ['a server downgrade cannot bypass tmux verification', context => changedTmux(context, false)],
  ]) {
    console.log('\n=== ' + name + ' ===');
    try { await scenario(run); passed++; }
    catch (error) { failed++; console.error('  FAIL: ' + error.stack); }
  }
  console.log('  passed: ' + passed + '   failed: ' + failed);
  if (failed) process.exitCode = 1;
})().catch(error => { console.error(error); process.exitCode = 1; });
