// The cached page can outlive a server rollback. Exercise observable
// requests and persisted trust independently of the SSH process.
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const {mkEnv,cleanup,FakeWebsh,until,storageDump} = require('./sealed_harness');
const addr = {host:'machine.example',port:2202};
const sample = { ...addr, username:'sample',password:'disposable test' };
const bytes = Buffer.alloc(51,3);
const key = 'ssh-ed25519 '+bytes.toString('base64');
const fingerprint = 'SHA256:'+createHash('sha256').update(bytes).digest('base64').replace(/=+$/,'');
const json = (status,obj) => ({status,headers:{'Content-Type':'application/json'},body:Buffer.from(JSON.stringify(obj))});
let passed = 0, failed = 0;

function confirmOption(win, expected, toggle = false) {
  win.openOptions();
  const row = [...win.document.querySelectorAll('#ovOpt .opt-row')].find(r => /SSH/i.test(r.textContent));
  const box = row && row.querySelector('input[type=checkbox]');
  assert.ok(box && !box.disabled,'Options includes a first-use SSH confirmation checkbox');
  assert.equal(box.checked, expected, 'Options remembers the SSH confirmation preference');
  if (toggle) box.click();
  win.closeOptions();
}

async function exercise(kind) {
  const srv = await new FakeWebsh().init();
  const config = srv.config.bind(srv);
  srv.config = () => ({...config(),host_key_pin:true});
  const legacy = [], pinned = [];
  srv.hooks.connect = async request => {
    legacy.push(request);
    return json(200,{session_id:srv.newSession()});
  };
  srv.hooks.connect_pinned = async request => {
    pinned.push(request);
    if (kind === 'rollback') return json(404,{error:'unknown action'});
    if (pinned.length === 1) return json(409,{...addr,key,
      fingerprint: kind === 'bad fingerprint' ? 'SHA256:bad' : fingerprint,code:'host_key_confirmation'});
    if (kind === 'automatic') return json(200,{session_id:'auto-session',host_key_policy:'browser'});
    return json(503,{error:'session opening failed'});
  };
  const manual = kind === 'stale dialog' || kind === 'failed approval';
  let env = await mkEnv({server:srv});
  try {
    if (manual) {
      confirmOption(env.win, false, true);
      const storage = storageDump(env.win);
      cleanup(env);
      env = await mkEnv({server:srv,storage});
      confirmOption(env.win, true);
    }
    const {win} = env;
    const slots = () => win.eval('_idbGet(' + JSON.stringify('ssh-host-key:' + JSON.stringify([addr.host, addr.port])) + ')');
    const ctrl = new win.AbortController();
    const result = win.connectWithHostKey(sample,addr.host,addr.port,true,ctrl.signal);
    if (manual) {
      const shown = await until(()=>!win.document.getElementById('sshHostKeyOv').classList.contains('h'),2000);
      assert.ok(shown,'first contact showed confirmation');
      if (kind === 'stale dialog') ctrl.abort();
      else win.answerSshHostKey(true);
    } else {
      let settled = false;
      result.then(()=>{settled = true;},()=>{settled = true;});
      const dialog = () => !win.document.getElementById('sshHostKeyOv').classList.contains('h');
      assert.ok(await until(()=>settled || dialog(),2000),'connection settled or raised confirmation');
      if (dialog()) { ctrl.abort(); assert.fail('default first contact unexpectedly requested Trust'); }
    }
    const reply = await result;
    assert.equal(legacy.length,0,'protected connection never calls legacy connect');
    if (kind === 'automatic') {
      assert.equal(reply.session_id,'auto-session');
      assert.deepEqual(pinned.map(r=>JSON.parse(Buffer.from(r.body)).host_key_pin), ['',key]);
      assert.equal((await slots()).key,key,'automatic first contact stored the verified key');
      return;
    }
    assert.ok(!reply.session_id,'failed or cancelled handshake must not release a session');
    assert.equal(await slots(),undefined,'unconfirmed or failed handshake left no permanent pin');
    assert.equal(pinned.length,kind==='failed approval' || kind==='failed automatic' ? 2 : 1);
  } finally { cleanup(env); }
}

// Restoring two saved panes may start both first connections before either
// has committed its pin. Both verified the very same key.
async function simultaneousFirstUse() {
  const srv = await new FakeWebsh().init(), config = srv.config.bind(srv);
  srv.config = () => ({...config(),host_key_pin:true});
  const pending = [], dropped = [];
  srv.hooks.connect_pinned = async r => {
    const pin = JSON.parse(Buffer.from(r.body)).host_key_pin;
    if (pin === '') return json(409,{...addr,code:'host_key_confirmation',key,fingerprint});
    assert.equal(pin,key);
    return new Promise(resolve=>pending.push(resolve));
  };
  srv.hooks.disconnect = async r => { dropped.push(JSON.parse(Buffer.from(r.body)).session_id); return json(200,{}); };
  const env = await mkEnv({server:srv});
  const {win} = env;
  const ctrl = new win.AbortController();
  try {
    const attempts = [1,2].map(()=>win.connectWithHostKey(sample,addr.host,addr.port,true,ctrl.signal));
    assert.ok(await until(()=>pending.length === 2,2000),'both panes started pinned connections');
    pending.splice(0).forEach((accept,i)=>accept(json(200,{session_id:'pane-'+i,host_key_policy:'browser'})));
    const replies = await Promise.all(attempts);
    assert.deepEqual(replies.map(r=>r.session_id || r.error).sort(),['pane-0','pane-1'],
      'two first connections to the same host key both stay open');
    assert.deepEqual(dropped,[]);
  } finally {
    ctrl.abort();
    for (const accept of pending) accept(json(503,{error:'cancelled'}));
    cleanup(env);
  }
}

async function olderServer() {
  const srv = await new FakeWebsh().init(), config = srv.config.bind(srv);
  srv.config = () => ({...config(),host_key_pin:false});
  const actions = [];
  srv.hooks.connect = srv.hooks.connect_pinned = async r => {
    actions.push(r.action);
    return json(200,{session_id:'legacy-id'});
  };
  const env = await mkEnv({server:srv});
  const {win} = env;
  const connect = () => win.connectWithHostKey(sample,addr.host,addr.port,true,new win.AbortController().signal);
  try {
    assert.equal((await connect()).session_id,'legacy-id','default still connects to older servers');
    assert.deepEqual(actions,['connect']);
    actions.length = 0;
    confirmOption(win,false,true);
    const reply = await connect();
    assert.deepEqual(actions,[],'requiring first-use confirmation precludes connecting without backend verification');
    assert.ok(reply.error && !reply.session_id,'user sees that confirmation is unavailable');
  } finally { cleanup(env); }
}

async function simultaneousRotation() {
  const shared = new (require('fake-indexeddb').IDBFactory)();
  const slot = 'ssh-host-key:' + JSON.stringify([addr.host, addr.port]);
  const old = Buffer.alloc(51, 4);
  const previous = {version: 3, key: 'ssh-ed25519 ' + old.toString('base64'),
    fingerprint: 'SHA256:' + createHash('sha256').update(old).digest('base64').replace(/=+$/, '')};
  const tabs = [], dropped = [];
  try {
    for (let i = 0; i < 2; i++) {
      const srv = await new FakeWebsh().init(), config = srv.config.bind(srv);
      srv.config = () => ({...config(), host_key_pin:true});
      srv.hooks.connect_pinned = async req => {
        const pin = JSON.parse(Buffer.from(req.body)).host_key_pin;
        if (pin === previous.key) return json(409, {...addr, code:'host_key_confirmation', key, fingerprint});
        assert.equal(pin, key);
        return json(200, {session_id:'renewed-' + i, host_key_policy:'browser'});
      };
      srv.hooks.disconnect = async r => { dropped.push(JSON.parse(Buffer.from(r.body)).session_id); return json(200,{}); };
      const env = await mkEnv({server:srv, beforeBoot:win => { win.indexedDB = shared; }});
      const {win} = env, ctrl = new win.AbortController();
      const tab = {env, ctrl};
      tabs.push(tab);
      if (i === 0) await win._idbPut(slot, previous);
      tab.pending = win.connectWithHostKey(sample, addr.host, addr.port, true, ctrl.signal);
      assert.ok(await until(() => !win.document.getElementById('sshHostKeyOv').classList.contains('h')),
        'each window asks before replacing the old key');
    }
    for (const {env} of tabs) env.win.answerSshHostKey(true);
    const replies = await Promise.all(tabs.map(tab => tab.pending));
    assert.deepEqual(replies.map(r => r.session_id || r.error), ['renewed-0', 'renewed-1'],
      'both tabs confirmed the same rotation');
    assert.deepEqual(dropped, []);
    const stored = await tabs[0].env.win._idbGet(slot);
    assert.equal(stored.key, key);
    assert.equal(stored.version, previous.version + 1, 'one rotation recorded');
  } finally { for (const tab of tabs) { tab.ctrl.abort(); cleanup(tab.env); } }
}

async function noWebCrypto() {
  const srv = await new FakeWebsh().init(), config = srv.config.bind(srv);
  srv.config = () => ({...config(), host_key_pin:true});
  const env = await mkEnv({server:srv});
  try {
    const {win} = env;
    Object.defineProperty(win.crypto, 'subtle', {value:undefined});
    const pins = [];
    srv.hooks.connect_pinned = async req => {
      pins.push(JSON.parse(Buffer.from(req.body)).host_key_pin);
      return json(409, {...addr, code:'host_key_confirmation', key, fingerprint});
    };
    const connect = saved => win.connectWithHostKey(sample, addr.host, addr.port, saved, new win.AbortController().signal);
    const reply = await connect(true);
    assert.match(reply.error, /HTTPS/i, 'insecure origin explains how to restore fingerprint verification');
    assert.deepEqual(pins, [''], 'no retry with an unverified key');
    srv.hooks.connect_pinned = () => json(200, {session_id:'native', host_key_policy:'operator'});
    assert.equal((await connect(true)).session_id, 'native');
    srv.hooks.connect = () => json(200, {session_id:'manual'});
    assert.equal((await connect(false)).session_id, 'manual');
  } finally { cleanup(env); }
}

async function conflictingTabDecisions() {
  const shared = new (require('fake-indexeddb').IDBFactory)();
  const tabs = [];
  const dropped = [];
  try {
    for (let i = 0; i < 2; i++) {
      const srv = await new FakeWebsh().init(), config = srv.config.bind(srv);
      srv.config = () => ({...config(),host_key_pin:true});
      const material = Buffer.alloc(51,i + 1);
      const currentKey = 'ssh-ed25519 '+material.toString('base64');
      const fp = 'SHA256:'+createHash('sha256').update(material).digest('base64').replace(/=+$/,'');
      let calls = 0;
      srv.hooks.connect_pinned = async () => ++calls === 1
        ? json(409,{...addr,code:'host_key_confirmation',key:currentKey,fingerprint:fp})
        : json(200,{session_id:'session-'+i,host_key_policy:'browser'});
      srv.hooks.disconnect = async r => { dropped.push(JSON.parse(Buffer.from(r.body)).session_id); return json(200,{}); };
      const env = await mkEnv({server:srv,beforeBoot:win=>{win.indexedDB=shared;}});
      const {win} = env;
      const tab = {env,currentKey};
      tabs.push(tab);
      confirmOption(win,false,true);
      tab.pending=win.connectWithHostKey(sample,addr.host,addr.port,true,new win.AbortController().signal);
      assert.ok(await until(()=>!win.document.getElementById('sshHostKeyOv').classList.contains('h'),2000));
    }
    tabs[0].env.win.answerSshHostKey(true);
    assert.equal((await tabs[0].pending).session_id,'session-0');
    tabs[1].env.win.answerSshHostKey(true);
    assert.ok(!(await tabs[1].pending).session_id,'stale tab cannot replace accepted host identity');
    assert.ok(await until(()=>dropped.includes('session-1'),1000),'stale unused session was closed');
    const slot='ssh-host-key:'+JSON.stringify([addr.host,addr.port]);
    const final=await tabs[0].env.win.eval('_idbGet('+JSON.stringify(slot)+')');
    assert.equal(final.key,tabs[0].currentKey);
  } finally { for(const t of tabs) cleanup(t.env); }
}

(async () => {
  for (const kind of ['automatic','bad fingerprint','failed automatic','rollback','failed approval','stale dialog']) {
    try { await exercise(kind); passed++; }
    catch (e) { failed++; console.log('FAIL '+kind+': '+e.message); }
  }
  for (const probe of [simultaneousRotation, noWebCrypto]) {
    try { await probe(); passed++; }
    catch (e) { failed++; console.log('FAIL ' + probe.name + ': ' + e.message); }
  }
  try { await conflictingTabDecisions(); passed++; }
  catch (e) { failed++; console.log('FAIL conflicting tabs: '+e.message); }
  try { await simultaneousFirstUse(); passed++; }
  catch (e) { failed++; console.log('FAIL simultaneous first use: '+e.message); }
  try { await olderServer(); passed++; }
  catch (e) { failed++; console.log('FAIL older server: '+e.message); }
  console.log('  passed: '+passed+'   failed: '+failed);
  process.exitCode=failed?1:0;
})();
