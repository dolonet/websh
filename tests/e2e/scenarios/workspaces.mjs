// A loopback fixture serves this checkout and records only which destination
// each browser window selected. No SSH or external credentials are involved.
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import {REPO, until} from '../lib.mjs';

export const meta = {
  about: 'scoped config retry, two windows editing a shared layout, saved card after a fresh start',
  local: true, ssh: false
};

const J = JSON.stringify;
const inPage = (b, fn, ...args) => b.ev('(' + fn + ')(' + args.map(J).join(',') + ')');

async function vaultRace(b, t) {
  // The second window has a different JS realm and shares this origin's
  // real IndexedDB; the third window opens from disk after both saves.
  const open = async () => {
    await b.send('Runtime.evaluate', {expression: "window.__vaultTab = window.open(location.href, '_blank'); !!window.__vaultTab",userGesture:true});
    if (await until(() => b.ev("!!window.__vaultTab && typeof window.__vaultTab.encryptCredentials === 'function' && window.__vaultTab._idbScopedKey('K') === '/saved/K'"), 12000) < 0)
      throw Error('second browser tab failed to boot');
  };
  try {
    await open();
    const shared = await inPage(b, async () => {
      const dest = {host:'localhost',port:22,username:'test'};
      const ids = ['A'.repeat(26),'B'.repeat(26)];
      const blobs = await Promise.all([window, window.__vaultTab].map((tab, i) =>
        tab.encryptCredentials({password:'sample-' + i}, ids[i], dest)));
      window.__vaultReadback = {blobs, ids, dest};
      return blobs[0].vault_id === blobs[1].vault_id;
    });
    t.ok(shared, 'concurrent first saves used the same vault');
    await b.ev('window.__vaultTab.close()');
    await open();
    const read = await inPage(b, async () => {
      const {blobs, ids, dest} = window.__vaultReadback;
      return Promise.all(blobs.map(async (blob,i) => {
        try {
          const plain = await window.__vaultTab.decryptCredentials(blob.iv,blob.ct,ids[i],dest);
          return plain.password === 'sample-' + i;
        } catch (_) { return false; }
      }));
    });
    t.ok(read.every(Boolean), 'fresh tab decrypted both credentials');
  } finally { await b.ev('window.__vaultTab?.close()'); }
}

function fixture() {
  const calls = [];
  let configs = 0, saved;
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://localhost');
    const reply = (type, body, status = 200) => {
      res.writeHead(status, {'Content-Type': type, 'Cache-Control': 'no-store'});
      res.end(body);
    };
    const json = body => reply('application/json', JSON.stringify(body));
    if (url.pathname === '/seed') return reply('text/html', '<title>seed</title>');
    if (url.pathname.endsWith('/')) return reply('text/html', fs.readFileSync(path.join(REPO, 'index.html')));
    if (url.pathname.endsWith('/websh.js'))
      return reply('text/javascript', fs.readFileSync(path.join(REPO, 'websh.js')));
    const action = url.searchParams.get('action');
    if (action === 'config') {
      if (url.pathname.startsWith('/team/') && ++configs === 1)
        return reply('text/html', '<h1>Bad gateway</h1>', 502);
      return json({connections: [], restrict_hosts: false, isolate_storage: true, vault_enabled: true});
    }
    if (action === 'stream') {
      // Keep the quiet saved connection alive through the save timer.
      // Other panes release the HTTP/1.1 socket after their first frame.
      res.writeHead(200, {'Content-Type': 'text/event-stream'});
      res.write('event: data\ndata: {"alive":true,"data":""}\n\n');
      if (!url.pathname.startsWith('/saved/')) res.end();
      return;
    }
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const body = raw && JSON.parse(raw);
    if (action === 'connect') {
      calls.push({
        host: body.host,
        wrongPassword: !!body.password && body.password !== 'demo-' + body.host,
        vault: !!(saved && body.conn_id === saved && body.vault_key && body.vault_id && !body.password),
        resumed: body.resume_slot_id === 'fixture-slot'
      });
      return json({session_id: 'session' + calls.length, alive: true,
                   persistent: !!body.persistent, slot_id: body.persistent ? 'fixture-slot' : null});
    }
    if (action === 'save') saved = body.conn_id;
    json({ok: true});
  });
  return {server, calls, configs: () => configs};
}

export async function run({b,t}) {
  const {server, calls, configs} = fixture();
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const origin = 'http://127.0.0.1:' + server.address().port;
  const wait = async (fn, reason) => {
    if (await until(async () => { try { return await fn(); } catch { return false; } }, 12000, 50) < 0)
      throw Error(reason);
  };
  const page = async route => {
    const url = origin + route;
    await b.send('Page.navigate', {url});
    await wait(() => b.ev('location.href === ' + JSON.stringify(url) +
      (route === '/seed' ? ' && document.title === "seed"' : ' && typeof bootReady === "object"')),
      'failed to open ' + route);
    if (route !== '/seed') await b.ev('bootReady.then(() => true)');
  };
  const add = async (host, other = false, save = false) => {
    const w = other ? 'window.peer' : 'window';
    await b.ev(`((w, h) => {
      const field = id => w.document.getElementById(id);
      if (w.document.querySelector('.pane')) field('tabNew').click();
      field('iH').value = h;
      field('iU').value = 'demo';
      field('iPw').value = 'demo-' + h;
      field('iPersistent').checked = field('iSave').checked = ${save};
      w.doConnect();
    })(${w}, ${JSON.stringify(host)})`);
    await wait(async () => await b.ev(`${w}.document.getElementById('ov').classList.contains('h')`) &&
      calls.some(c => c.host === host), 'failed to open ' + host);
  };
  const openPeer = async route => {
    await b.send('Runtime.evaluate', {userGesture: true,
      expression: 'window.peer = window.open(' + JSON.stringify(route) + ', "_blank"); !!peer'});
    await wait(() => b.ev('!!peer && typeof peer.doConnect === "function"'), 'second window did not boot');
  };
  try {
    await page('/seed');
    await b.ev(`(() => {
      const put = (prefix, host) => localStorage.setItem(prefix + 'websh_panes', JSON.stringify({
        version: 3, active: 0, tabs: [{layout: {type: 'leaf', pane: 'p1'}}],
        panes: {p1: {via: 'manual', label: host, host, user: 'demo', port: 22, auth: 'pw'}}
      }));
      put('', 'other.test');
      put('/team/', 'team.test');
    })()`);
    await page('/team/');
    const hosts = () => b.ev('Object.values(panes).map(p => p.host).sort().join()');
    await wait(async () => await hosts() === 'team.test', 'no scoped pane after configuration retry');
    t.ok(configs() >= 2 && calls.length === 0,
         'HTTP 502 followed by valid config restores only the team pane and waits for credentials');

    await page('/saved/');
    await vaultRace(b, t);
    await add('saved.test', false, true);
    await wait(() => b.ev("!!localStorage.getItem('/saved/websh_connections')"), 'saved card did not appear');
    // A window opened by script otherwise receives a copy of sessionStorage.
    await b.ev('sessionStorage.clear()');
    const start = calls.length;
    await openPeer('/saved/');
    await wait(() => calls.length > start, 'new window did not request the saved connection');
    t.ok(calls[start].vault && calls[start].resumed, 'fresh window uses the saved card and original tmux slot');
    await b.ev('peer.close()');

    await page('/shared/');
    await add('a.test');
    await add('b.test');
    await openPeer('/shared/');
    await wait(async () => await b.ev('peer.document.querySelectorAll(".tab").length === 2') &&
      calls.filter(c => c.host === 'b.test').length === 2, 'second window did not restore A and B');
    await b.ev(`peer.addEventListener('storage', e => {
      if (e.key === '/shared/websh_panes' && e.newValue.includes('c.test')) peer.sawC = true;
    })`);
    await add('c.test');
    const kept = () => b.ev("localStorage.getItem('/shared/websh_panes').includes('c.test')");
    t.ok(await kept(), 'opening another window at a different height still lets the first save C');
    await wait(() => b.ev('!!peer.sawC'), 'no cross-window storage event for C');
    await b.ev(`peer.setTabName(peer.document.querySelectorAll('.tab')[1].dataset.tab, 'Edited B')`);
    t.ok(await kept(), 'renaming B in the stale window preserves C');
    await add('d.test', true);
    t.ok(await kept(), 'opening D in the stale window preserves C');
    // Make the first window the last writer on old, unguarded clients too.
    // The second window has D’s password under the pane number C now uses.
    await b.ev("setTabName(document.querySelectorAll('.tab')[2].dataset.tab, 'Edited C')");
    const mark = calls.length;
    await b.ev('peer.location.reload()');
    await wait(() => ['a.test', 'b.test', 'd.test'].every(host =>
      calls.slice(mark).some(c => c.host === host)), 'peer did not reload its own tabs');
    t.ok(calls.slice(mark).every(c => !c.wrongPassword && c.host !== 'c.test'),
         'the peer reloads its own tabs and never sends D credentials to C');
    await b.ev('peer.close()');
  } finally {
    await b.ev('window.peer?.close()').catch(() => {});
    try { await b.open(b.url); }
    finally { server.closeAllConnections(); server.close(); }
  }
}
