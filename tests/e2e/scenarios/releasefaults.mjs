// Regression checks cross the browser, API and disposable SSH target.
// MAX_DOWNLOAD_SIZE applies only to this LocalServer instance.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { until } from '../lib.mjs';

export const meta = {
  about: 'partial PTY input, concurrent uploads, cut download and session replacement',
  ssh: true, local: true, isolatedSsh: true,
  env: { MAX_DOWNLOAD_SIZE: '1024', PYTHONPATH: fileURLToPath(new URL('../fixtures/short_write/', import.meta.url)) }
};
const J = JSON.stringify;
const page = (b, fn, ...args) => b.ev('(' + fn + ')(' + args.map(J).join(',') + ')');

async function uploads(b, t, id, dir) {
  fs.symlinkSync("removed-target",path.join(dir,"report.txt"));
  const replies = await page(b, async (pane, dir) => {
    const sid = panes[pane].sid;
    const upload = async i => {
      const tmp = '.websh-release-' + crypto.randomUUID();
      const url = API + '?action=upload&session_id=' + encodeURIComponent(sid) + '&path=' + tmp;
      const res = await apiFetch(url, {method:'POST',body:new TextEncoder().encode('body-' + i)});
      if (!res.ok) throw Error('failed staging test file: HTTP ' + res.status);
      return tmp;
    };
    const staged = await Promise.all([upload(1),upload(2)]);
    return Promise.all(staged.map(tmp => api('upload_finalize',
      {body:{session_id:sid,tmp,final:'report.txt',dir}})));
  }, id, dir);
  const valid = replies.every(r => !r.error && r.path && path.dirname(r.path) === dir);
  t.ok(valid && replies[0].path !== replies[1].path, 'both uploads reported distinct paths');
  t.ok(fs.lstatSync(path.join(dir,'report.txt')).isSymbolicLink(), 'concurrent uploads preserved the existing link');
  if (valid) t.ok(replies.every((r,i) => fs.readFileSync(r.path,'utf8') === 'body-' + (i + 1)),
    'the two uploaded files contain their original bytes');
}

async function uploadQueue(b, t, i, id, dir) {
  const sink = path.join(dir, 'input');
  const end = path.join(dir, 'end');
  const names = ['one', 'empty', 'three'].map(n => path.basename(dir) + '-' + n);
  const files = names.map(name => path.join(os.homedir(), name));
  // A line reader uses the normal screen and would receive a foreground
  // placement command. The first file open proves the reader is ready.
  await b.type(i, `while IFS= read -r line && [ "$line" != END ]; do echo "$line"; done > ${sink}; touch ${end}\r`);
  if (await until(() => fs.existsSync(sink), 5000) < 0) throw Error('reader failed to start');
  try {
    await page(b, (id, names) => {
      const original = api;
      window.__placement = {original, attempts: [], lost: null};
      api = async (action, opts) => {
        if (action !== 'upload_finalize') return original(action, opts);
        const info = window.__placement;
        info.attempts.push(opts.body.final);
        if (info.attempts.length === 2)
          return {_status: 429, code: 'rate_limited', error: 'rate_limited'};
        const response = await original(action, opts);
        if (response.ok && opts.body.final === names[2]) {
          info.lost = opts.body.tmp;
          throw new TypeError('Failed to fetch');
        }
        return response;
      };
      handleUpload(id, {files: names.map((n,k) => new File(k === 1 ? [] : [n], n)), value: ''});
      return true;
    }, id, names);
    const settled = await until(() => page(b, id => !panes[id].upload || panes[id].upload.cancelled, id), 20000);
    const {attempts, lost, text} = await page(b, id => ({
      attempts: __placement.attempts, lost: __placement.lost,
      text: panes[id].el.querySelector('.upload-progress-text').textContent
    }), id);
    t.ok(settled >= 0 && J(attempts) === J([names[0], names[1], names[1], names[2]]),
      'only the explicit rate refusal retried placement, including the empty file');
    t.ok(files.every((file,k) => fs.existsSync(file) && fs.readFileSync(file, 'utf8') === (k === 1 ? '' : names[k])),
      'all three files arrived intact in the home directory');
    t.ok(lost && !fs.existsSync(path.join(os.homedir(), lost)) && text.includes(lost) &&
      text.includes(names[2]) && !/saved to your home/i.test(text) && /unknown|unconfirmed|check|verify|uncertain/i.test(text),
      'after a move with a lost reply, both names are shown without promising the temporary copy');
  } finally {
    await page(b, id => {
      if (window.__placement) api = __placement.original;
      // The completed upload owns the pane until its result banner closes.
      // Dismiss only a finished transfer, otherwise downloads below would
      // silently return false before requesting even the over-cap file.
      const p = panes[id];
      if (p.upload?.cancelled) p.el.querySelector('.upload-progress-cancel').click();
      return true;
    }, id);
    await b.type(i, 'control\rEND\r');
    for (const file of files) fs.rmSync(file, {force:true});
  }
  t.ok(await until(() => fs.existsSync(end), 5000) >= 0 && fs.readFileSync(sink, 'utf8') === 'control\n',
    'the foreground reader received only the line typed by the user');
}

async function downloads(b, t, pane, dir) {
  const dest = path.join(dir, 'saved');
  fs.mkdirSync(dest);
  await b.send('Browser.setDownloadBehavior', {behavior:'allow',downloadPath:dest});
  const before = b.requests.download || 0;
  const cut = await page(b, async id => {
    // No user gesture: exercise the browser-download fallback.
    return startFastDownload(id, '/proc/cpuinfo', {settleDelay:10});
  }, pane);
  t.ok(b.requests.download === before + 1 && !cut && fs.readdirSync(dest).length === 0,
    'over-cap file with unknown size was requested and never produced a saved download');
  const second = await b.split({persistent:false});
  await page(b, (id, location) => { showFileBrowser(id); loadFbDir(location); return true; }, pane, dir);
  if (await until(() => b.ev("document.querySelector('#fbPath').dataset.path === " + J(dir)), 8000) < 0)
    throw Error('selected folder never opened');
  // Reattach the pane to a real, different SSH session at the first file's
  // completion. Keep the real streaming, saving and queue code in the loop.
  try {
    await page(b, (id,other) => {
      const orig = startFastDownload;
      window.__queue = {orig,finished:0,sid:panes[id].sid,toasts:[],toast:showToast};
      showToast = (s,k) => { __queue.toasts.push(s); __queue.toast(s,k); };
      startFastDownload = async (...args) => {
        __queue.name = args[1].split('/').pop();
        const ok = await orig(...args);
        if (++__queue.finished === 1) panes[id].sid = Object.values(panes)[other].sid;
        return ok;
      };
      for (const row of document.querySelectorAll('#fbList .fb-row')) {
        if (['report(1).txt','report(2).txt'].includes(row.dataset.name)) fbToggleRow(row,false);
      }
      fbBulkDownload();
      return true;
    }, pane, second);
    await until(() => b.ev('window.__queue.toasts.length > 0'), 7000);
    const result = await page(b, id => ({
      completed: __queue.finished, text: __queue.toasts.join(' '), name: __queue.name,
      ready: !panes[id].upload && !panes[id].download && panes[id].sid !== __queue.sid
    }), pane);
    t.ok(result.completed === 1 && /session changed.*downloaded 1 of 2/i.test(result.text),
      'queue reported the session change and count after one saved file: ' + result.text);
    t.ok(result.ready, 'the replacement session is ready for a new transfer');
    const {name} = result;
    t.ok(['report(1).txt', 'report(2).txt'].includes(name) &&
      await until(() => fs.existsSync(path.join(dest, name)), 5000) >= 0 &&
      fs.readFileSync(path.join(dest, name)).equals(fs.readFileSync(path.join(dir, name))),
      'the saved file contains the original bytes');
    t.ok(b.requests.download === before + 2 && fs.readdirSync(dest).length === 1,
      'replacement session supplied no file to the old queue');
  } finally {
    await page(b, id => {
      if (window.__queue) {
        panes[id].sid = __queue.sid; startFastDownload = __queue.orig; showToast = __queue.toast;
      }
      closeFb();
    }, pane);
  }
}

export async function run({b,t}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(),'websh-release-'));
  try {
    const i = await b.connect({persistent:false});
    const pane = await b.ev('Object.keys(panes)[' + i + ']');
    const output = path.join(dir,'pty');
    await b.type(i, 'printf WS_PARTIAL_TEST >> ' + output + '\r');
    t.ok(await until(() => fs.existsSync(output) && fs.readFileSync(output,'utf8') === 'WS_PARTIAL_TEST',5000) >= 0,
      'interrupted first PTY write delivered the full command, exactly once');
    await uploads(b,t,pane,dir);
    await uploadQueue(b,t,i,pane,dir);
    await downloads(b,t,pane,dir);
  } finally { fs.rmSync(dir,{recursive:true,force:true}); }
}
