// A failed local wipe preserves both IndexedDB records and the option to retry.
const assert = require('node:assert/strict');
const {IDBObjectStore} = require('fake-indexeddb');
const {mkEnv, cleanup} = require('./sealed_harness');

(async () => {
  const env = await mkEnv();
  const win = env.win;
  const original = IDBObjectStore.prototype.delete;
  try {
    const id = await win.ensureVaultId();
    await win.ensureVaultKey();
    await win._idbPut('neighbor', 'keep');
    win.saveSaved([{name: 'profile', conn_id: 'A'.repeat(26)}]);
    win.openSignOutModal();
    const field = win.document.getElementById('signOutInput');
    field.value = 'DELETE';
    field.dispatchEvent(new win.Event('input'));
    IDBObjectStore.prototype.delete = function(key) {
      if (String(key).endsWith('vault_id')) {
        this.transaction.abort();
        throw new Error('simulated local storage failure');
      }
      return original.call(this, key);
    };
    await win.confirmSignOut();
    assert.ok(await win._idbGet('K'), 'key survived the aborted transaction');
    assert.equal(await win._idbGet('vault_id'), id);
    assert.equal(win.loadSaved().length, 1);
    assert.equal(win.document.getElementById('signOutConfirm').disabled, false);
    assert.match(win.document.getElementById('signOutStatus').textContent, /fail|retry|try again|could not/i);
    IDBObjectStore.prototype.delete = original;
    await win.confirmSignOut();
    assert.equal(await win._idbGet('vault_id'), undefined);
    assert.equal(await win._idbGet('K'), undefined);
    assert.equal(await win._idbGet('neighbor'), 'keep');
    assert.equal(win.loadSaved().length, 0);
    console.log('  passed: 1   failed: 0');
  } finally { IDBObjectStore.prototype.delete = original; cleanup(env); }
})().catch(error => { console.error(error); process.exitCode = 1; });
