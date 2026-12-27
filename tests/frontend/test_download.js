// Independent download-v1 wire examples over both browser transports.
const {mkEnv, connect, cleanup, FakeWebsh} = require('./sealed_harness');

let passed = 0, failed = 0;
function ok(value, message) {
  if (value) passed++;
  else { failed++; console.error('FAIL: ' + message); }
}
const word = n => { const b = Buffer.alloc(4); b.writeUInt32BE(n); return b; };
const size = n => n === -1 ? Buffer.alloc(8, 255) : Buffer.concat([word(0), word(n)]);
const raw = 'application/octet-stream', framed = 'application/x-websh-download-v1';
const bytes = Buffer.from([0, 0xff, 0x80, 1]);
const chunks = Buffer.concat([word(1), bytes.subarray(0, 1), word(3), bytes.subarray(1)]);
const file = (length = 4, count = 4) => Buffer.concat([size(length), chunks, word(0), size(count)]);

async function downloads(sealed, modern) {
  const srv = await new FakeWebsh().init();
  const config = srv.config.bind(srv);
  if (modern) srv.config = () => ({...config(), download_framed: true});
  const env = await mkEnv({server: srv, sealed});
  try {
    const {win} = env, pane = await connect(env);
    if (!pane) throw new Error('test connection failed');
    if (sealed) srv.replyChunkSize = 3; // split every length and the trailer across sealed records
    let blob, clicks;
    win.URL.createObjectURL = b => { blob = b; return 'blob:fixture'; };
    win.HTMLAnchorElement.prototype.click = () => { clicks++; };
    async function check(name, body, expected, opts = {}) {
      const label = (sealed ? 'sealed ' : 'plain ') + name;
      blob = null; clicks = 0;
      const requests = [];
      const headers = {'Content-Type': opts.type || (modern ? framed : raw)};
      if (opts.length !== undefined) headers['Content-Length'] = String(opts.length);
      srv.hooks.download = req => {
        requests.push(req);
        return {status: opts.status || 200, headers, body, truncate: opts.truncate};
      };
      let warnings = 0;
      const result = await win.startFastDownload(pane.id, '/a.bin', {
        settleDelay: 1, unverified: () => { warnings++; }
      });
      const msg = pane.el.querySelector('.upload-progress-text').textContent;
      ok(requests.length === 1 && requests[0].sealed === sealed &&
         requests[0].query.framed === (modern ? '1' : undefined), label + ' negotiates the transport');
      if (expected === null) {
        ok(result === false && !blob && !clicks && !/Download complete/i.test(msg),
           label + ' refuses to save or announce success');
      } else {
        ok(result === true && clicks === 1 && blob && Buffer.from(await blob.arrayBuffer()).equals(expected),
           label + ' saves the exact payload once');
        if (opts.warning) {
          ok(warnings === 1 && /incomplete/i.test(msg) && !/Download complete/i.test(msg),
             label + ' warns the user and the queue about missing size information');
        } else {
          ok(!warnings && /Download complete/i.test(msg), label + ' reports success');
        }
      }
    }

    if (modern) {
      await check('known size', file(), bytes);
      await check('unknown size', file(-1), bytes);
      await check('empty', Buffer.alloc(20), Buffer.alloc(0));
      await check('short header', file().subarray(0, 6), null);
      await check('short chunk', file().subarray(0, 19), null);
      await check('missing end at exact size', file().subarray(0, -12), null);
      await check('unknown size, missing end', file(-1).subarray(0, -12), null);
      await check('short trailer', file().subarray(0, -1), null);
      await check('wrong final count', file(-1, 3), null);
      await check('file shrank', file(5), null);
      await check('file grew', file(3), null);
      await check('trailing data', Buffer.concat([file(), word(0)]), null);
      await check('unexpected raw reply', bytes, null, {type: raw});
      await check('partial HTTP reply', file(), null, {status: 206});
      if (sealed) await check('missing outer end', file(), null, {truncate: true});
      else {
        const n = 262145;
        await check('oversize chunk', Buffer.concat([size(n), word(n), Buffer.alloc(n), word(0), size(n)]), null);
      }
    } else {
      await check('legacy known size', bytes, bytes, {length: 4});
      await check('legacy unknown size', bytes, bytes, {warning: true});
      await check('legacy short', bytes, null, {length: 5});
      await check('legacy long', bytes, null, {length: 3});
      await check('legacy malformed length', bytes, null, {length: '4x'});
      await check('legacy proxy error page', bytes, null, {type: 'text/html'});
    }
  } finally { cleanup(env); }
}

(async () => {
  for (const sealed of [false, true]) {
    for (const modern of [true, false]) await downloads(sealed, modern);
  }
  console.log('  passed: ' + passed + '   failed: ' + failed);
  if (failed) process.exitCode = 1;
})().catch(err => { console.error(err); process.exitCode = 1; });
