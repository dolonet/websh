// The file browser explains omitted entries on both current and cached replies.
const assert = require('node:assert/strict');
const {mkEnv, cleanup} = require('./sealed_harness');
(async () => {
  const env = await mkEnv();
  try {
    const win = env.win;
    const safe = {name: 'visible', type: 'f', size: 1, mtime: 0};
    for (const legacy of [false, true]) {
      const entries = legacy ? [safe, {...safe, name: 'bad-\ufffd'}] : [safe];
      win.renderFbEntries(entries, '/tmp', legacy ? 0 : 1);
      const list = win.document.getElementById('fbList');
      assert.match(list.textContent, /visible/);
      assert.doesNotMatch(list.textContent, /bad-\ufffd/);
      assert.match(list.textContent, /1.*(?:hidden|skipped|omitted)/i);
    }
    console.log('  passed: 2   failed: 0');
  } finally { cleanup(env); }
})().catch(error => { console.error(error); process.exitCode = 1; });
