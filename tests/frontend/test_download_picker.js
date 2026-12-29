// Stream a two-record download-v1 response directly to a user-picked file.
// A writer must never publish a partial transfer.
const assert = require('node:assert/strict');
const {mkEnv, cleanup, until, FakeWebsh} = require('./sealed_harness');
const body = Buffer.from('123456789');
const bytes = Buffer.from('00000000000000090000000331323300000006343536373839000000000000000000000009', 'hex');
let passed = 0, failed = 0;

async function scenario(sealed, kind) {
  const server = await new FakeWebsh().init();
  const config = server.config.bind(server);
  server.config = () => ({...config(),download_framed:true});
  const env = await mkEnv({server,sealed});
  const {win} = env;
  // Shorten only the result banner. Leave network and file operations
  // on the real event loop, including the pending write at cancellation.
  const settle = win.settleTransfer;
  win.settleTransfer = (pane,slot,delay,paint) => settle(pane,slot,1,paint);
  const pane = win.createPane(win.document.getElementById('panes'));
  pane.sid = server.newSession();
  let fetches = 0, writes = [], closed = 0, aborted = 0, removed = 0, saved = [], onWrite;
  let releaseWrite;
  const allowWrite = new Promise(resolve => { releaseWrite = resolve; });
  let wire = Buffer.from(bytes);
  if (kind === 'truncated') wire = wire.subarray(0,-1);
  if (kind === 'wrong byte count') wire[wire.length - 1] ^= 1;
  server.hooks.download = async request => {
    fetches++;
    assert.equal(request.query.framed, '1');
    if (kind === 'fetch failure')
      return {status:502,headers:{'Content-Type':'application/json'},body:Buffer.from('{"error":"read denied"}')};
    return {status:200,headers:{'Content-Type':'application/x-websh-download-v1'},body:wire};
  };
  if (kind === 'read failure') {
    const fetch = win.apiFetch;
    win.apiFetch = async (url,opts) => {
      const response = await fetch(url,opts);
      if (!String(url).includes('action=download')) return response;
      const reader = response.body.getReader();
      let started = false;
      return {ok:true, status:response.status, headers:response.headers, body:{getReader:() => ({
        async read() {
          if (started) { await reader.cancel(); throw Error('transport lost'); }
          started=true;
          const first = await reader.read();
          return {done:false,value:first.value.subarray(0,7)};
        }
      })}};
    };
  }
  Object.defineProperty(win.navigator, 'userActivation', {value: {isActive: true}});
  win.showSaveFilePicker = async () => {
    if (kind === 'picker dismissed') throw new win.DOMException('dismissed', 'AbortError');
    const sink = {
      async write(chunk) {
        writes.push(Buffer.from(chunk));
        if (kind === 'write failure') throw Error('write failed');
        if (['abort failure', 'cancel', 'backpressure'].includes(kind)) {
          if (onWrite) onWrite();
          await allowWrite;
        }
      },
      async close() { if (kind === 'close failure') throw Error('close failed'); closed++; },
      async abort() { aborted++; if (kind === 'abort failure') throw Error('abort failed'); }
    };
    return {
      async createWritable() {
        if (kind === 'open failure') throw Error('open failed');
        return sink;
      },
      async remove() { removed++; }
    };
  };
  win.URL.createObjectURL = blob => { saved.push(blob); return 'blob:fixture'; };
  win.HTMLAnchorElement.prototype.click = () => {};
  try {
    const writing = new Promise(resolve => { onWrite = resolve; });
    let cancel;
    const operation = win.startFastDownload(pane.id,'/report.txt',{settleDelay:1});
    if (['abort failure', 'cancel', 'backpressure'].includes(kind)) {
      assert.ok(await Promise.race([writing.then(()=>true),until(()=>false,1500)]), 'sink began receiving data');
      assert.equal(closed,0);
      assert.equal(writes.length,1,'wait for sink before writing the next frame');
      if (kind !== 'backpressure') cancel = win.cancelDownload(pane.id);
      releaseWrite();
    }
    const success = await operation;
    await cancel;
    const complete = ['success','backpressure'].includes(kind);
    // Choosing a new name can leave an empty file even if the transfer
    // fails before createWritable. Never delete a possible existing file.
    assert.equal(removed,0,'never remove the selected path');
    if (!complete && kind !== 'picker dismissed') {
      const message = pane.el.querySelector('.upload-progress-text').textContent;
      assert.match(message, /(?:check|verify|inspect).*file/i, 'warn about the uncertain file: ' + message);
      assert.doesNotMatch(message, /unchanged|untouched|^cancelled$|download complete/i);
    }
    assert.equal(success,complete, 'result agrees with file publication');
    assert.equal(fetches,kind === 'picker dismissed' ? 0 : 1);
    assert.equal(saved.length,0,'no fallback download after selecting a file');
    if (complete) {
      assert.deepEqual(Buffer.concat(writes),body);
      assert.equal(closed,1);
      assert.equal(aborted,0);
    } else {
      assert.equal(closed,0);
      assert.equal(aborted,['picker dismissed','fetch failure','open failure'].includes(kind) ? 0 : 1);
    }
  } finally { releaseWrite(); cleanup(env); }
}

(async () => {
  for (const sealed of [false,true]) {
    for (const kind of ['success','backpressure','truncated','wrong byte count','write failure','close failure',
                       'read failure','fetch failure','open failure','picker dismissed','cancel','abort failure']) {
      try { await scenario(sealed,kind); passed++; }
      catch (e) { failed++; console.log('FAIL '+(sealed?'sealed ':'plain ')+kind+': '+e.stack); }
    }
  }
  console.log('  passed: '+passed+'   failed: '+failed);
  process.exitCode = failed ? 1 : 0;
})();
