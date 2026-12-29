// A terminal application which exits without disabling DEC 1003 leaves
// tmux forwarding real pointer motion into the next shell prompt. On a
// new page, the saved session must resume safely, including a live app.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {until} from '../lib.mjs';
export const meta = {
  about: 'reopening a tmux pane keeps mouse input in a live app and out of a shell',
  ssh: true, local: true, isolatedSsh: true,
};

export async function run({b,t}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'websh-mouse-'));
  const app = path.join(dir, 'app.py');
  fs.writeFileSync(app, `import os, sys, tty, termios
old = termios.tcgetattr(0)
try:
    tty.setraw(0)
    os.write(1, b'\\x1b[?1003h\\x1b[?1006hLIVE_APP')
    with open(sys.argv[1], 'wb', buffering=0) as f:
        while True:
            data = os.read(0, 1024)
            f.write(data)
            if b'q' in data:
                break
finally:
    termios.tcsetattr(0, termios.TCSANOW, old)
    print('APP_DONE', flush=True)
`);
  const pane = 'Object.values(panes)[0]';
  const idle = () => until(() => b.ev(`(() => { const p = ${pane};
    return !!p?.sid && !p.inputGate && !p.inputInFlight && !p.inputQueue.length;
  })()`), 10000);
  const move = async () => {
    const pos = await b.ev(`(() => { const r = ${pane}.el.querySelector('.xterm-screen').getBoundingClientRect();
      return {x:r.x+32,y:r.y+32}; })()`);
    for (let i=0; i<5; i++)
      await b.send('Input.dispatchMouseEvent', {type:'mouseMoved', x:pos.x+15*i, y:pos.y+15*i, button:'none', buttons:0});
  };
  const reports = /\x1b\[<35;\d+;\d+M/;
  const inputs = [];
  b.onInput(data => inputs.push(data));
  const showTab = async index => {
    const pos = await b.ev(`(() => { const r = document.querySelectorAll('#tabs .tab-label')[${index}].getBoundingClientRect();
      return {x:r.x+r.width/2,y:r.y+r.height/2}; })()`);
    for (const type of ['mousePressed','mouseReleased'])
      await b.send('Input.dispatchMouseEvent', {type, ...pos, button:'left', buttons:type==='mousePressed'?1:0, clickCount:1});
    if (await until(() => b.ev(`document.querySelectorAll('#tabs .tab')[${index}].classList.contains('active')`), 3000)<0)
      throw new Error('could not switch tab');
  };
  const exercise = async (name, reopen) => {
    t.note(name);
    const log = path.join(dir, 'events-'+name), result = path.join(dir, 'result-'+name);
    await b.type(0, `clear; python3 ${app} ${log}\r`);
    if (!t.ok(await until(async () => fs.existsSync(log) && (await b.screen(0)).includes('LIVE_APP'), 5000) >= 0,
              'a live mouse application is running in the saved session')) return;
    await reopen();
    if (!t.ok(await idle() >= 0 && (await b.screen(0)).includes('LIVE_APP'), 'reopened the running application')) return;
    await move();
    t.ok(await until(() => fs.existsSync(log) && reports.test(fs.readFileSync(log,'utf8')), 3000) >= 0,
         'real pointer motion still reaches a live foreground application');
    await b.type(0, 'q');
    if (!t.ok(await until(async () => /APP_DONE[\s\S]*\$\s*$/.test(await b.screen(0)), 5000) >= 0,
              'the application exited to the shell without disabling mouse tracking')) return;
    await b.type(0, 'printf retained');
    await until(async () => (await b.screen(0)).includes('printf retained'), 3000);
    await reopen();
    if (!t.ok(await idle() >= 0 && (await b.screen(0)).trimEnd().endsWith('printf retained'),
              'reopened the same shell with its partially typed command intact')) return;
    inputs.length = 0;
    await move();
    await b.type(0, ` > ${result}`);
    await idle();
    if (!t.ok(await until(async () => (await b.screen(0)).includes(result), 3000) >= 0,
              'subsequent keystrokes echoed in the shell')) return;
    const prompt = (await b.screen(0)).trimEnd().split('\n').at(-1);
    t.ok(!reports.test(inputs.join('')), 'moving the pointer after restore sends no SGR motion reports');
    t.ok(!/35;\d+;\d+M/.test(prompt), 'no coordinate fragments in the prompt: ' + JSON.stringify(prompt));
    t.ok(!fs.existsSync(result), 'the command has not executed before Enter');
    if (reports.test(inputs.join(''))) { await b.type(0, '\x15'); await idle(); return; }
    await b.type(0, '\r');
    t.ok(await until(() => fs.existsSync(result) && fs.readFileSync(result,'utf8')==='retained', 3000) >= 0,
         'the preserved command executes intact after Enter');
  };
  try {
    await b.connect({persistent:true});
    await exercise('reload', () => b.open(b.url));
    await b.ev("document.getElementById('tabNew').click()");
    await b.connect();
    await showTab(0);
    await exercise('tabs', async () => { await showTab(1); await showTab(0); });
  } finally { fs.rmSync(dir,{recursive:true,force:true}); }
}
