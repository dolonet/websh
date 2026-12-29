// The terminal must retain the last line even if EventSource reopens after exit.
import { tagOf, until } from '../lib.mjs';
export const meta = {
  about: 'last line visible exactly once after the SSH child exits while SSE is closed',
  ssh: true, local: true,
};

export async function run({ b, t }) {
  const plain = await b.connect();
  const alternate = await b.split();
  await checkExit(b, t, plain, false);
  await checkExit(b, t, alternate, true);
  // OpenSSH may print one more line on the alternate screen on exit.
  // Exercise both cursor positions that can put the closure notice
  // directly over the final line on the normal screen.
  for (const row of [4, 5]) await checkExit(b, t, alternate, true, row);
}

async function checkExit(b, t, i, alternate, row) {
  const tag = tagOf('LAST');
  if (!t.ok(await until(async () => (await b.state())[i].sse, 5000) >= 0,
    'connected over SSE')) return;
  const modes = "\\033[?1003h\\033[?2004h\\033[?1h\\033=";
  const enter = alternate ? "\\033[?1049h\\033[H\\033[2J" + modes : '';
  let command = "printf '%s%s\\n' FINAL_ " + tag + "; " +
    (alternate ? "printf '" + enter + "alternate only'; " : '') + "exit\r";
  if (row) {
    t.note('normal output on row 6, alternate cursor on row ' + row);
    // exec keeps the interactive shell from printing its own exit line.
    command = "exec printf '\\033[H\\033[2J\\033[6;1H%s%s\\n" +
      enter + "\\033[" + row + ";1Halternate only' FINAL_ " + tag + "\r";
  }
  const result = await b.ev(`(async () => {
    const p = Object.values(panes)[${i}];
    p.polling = false;
    closeStream(p);
    const sid = p.sid;
    let cursor = p.outCursor, tail = '';
    await api('input', {body: {session_id: sid, data: ${JSON.stringify(command)}}});
    // Observe the child stopping without changing the pane's own cursor.
    for (;;) {
      const r = await api('output', {query: '&session_id=' + sid + '&since=' + cursor});
      if (r.error) throw new Error(r.error);
      tail += atob(r.data || '');
      cursor = r.cursor;
      if (!r.alive) break;
    }
    const writes = window.exitWrites = [];
    const write = p.term.write.bind(p.term);
    window.restoreExitWrite = () => { p.term.write = write; };
    p.term.write = (data, cb) => {
      writes.push(typeof data === 'string' ? data : new TextDecoder().decode(data));
      return write(data, cb);
    };
    p.polling = true;
    startOutput(p);
    return tail.includes('FINAL_${tag}');
  })()`);
  t.ok(result, 'server retained the final line');
  t.ok(await until(async () => (await b.screen(i)).includes('connection closed'), 8000) >= 0,
    'terminal displayed the closure notification');
  const writes = await b.ev("restoreExitWrite(); exitWrites.join('')");
  t.ok(writes.split('FINAL_' + tag).length === 2, 'SSE delivers the final line to xterm exactly once');
  if (alternate) {
    t.ok(writes.includes('\x1b[?1049h'), 'the remote process switched to the alternate screen');
    t.ok(await b.ev(`Object.values(panes)[${i}].term.buffer.active.type`) === 'normal',
      'the terminal restored the normal screen');
  }
  t.ok((await b.lines(i)).filter(line => line === 'FINAL_' + tag).length === 1,
    'the last line stays on screen after the terminal state is reset');
  if (alternate) {
    // Capture the reset synchronously, before the next shell can enable
    // bracketed paste in its own prompt.
    const states = await b.ev(`(() => {
      const p = Object.values(panes)[${i}];
      const modes = () => {
        const m = p.term.modes;
        return [m.mouseTrackingMode, m.bracketedPasteMode, m.applicationCursorKeysMode,
                m.applicationKeypadMode];
      };
      const closed = modes();
      p.el.querySelector('[data-reconnect] button').click();
      return {closed, reconnected:modes()};
    })()`);
    t.note('modes at exit and immediately after Reconnect: ' + JSON.stringify(states));
    t.ok(JSON.stringify(states.reconnected) === JSON.stringify(['none', false, false, false]),
      'the new SSH connection inherits no application mouse, paste, cursor or keypad modes');
    t.ok(await until(async () => (await b.state())[i].sid &&
      /[$#]\s*$/.test(await b.screen(i)), 10000) >= 0, 'Reconnect reached a new shell prompt');
  }
}
