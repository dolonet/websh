// A lost websh process and a lost tmux session both surface as 404. Only
// the former may deliver queued typing to the shell after reattachment.
import { tagOf, until } from '../lib.mjs';
export const meta = {
  about: 'pending keys reach the original tmux shell once and never a replacement in its slot',
  ssh: true, local: true, isolatedSsh: true,
};

export async function run({ b, t }) {
  const i = await b.connect({persistent: true});
  const pane = `Object.values(panes)[${i}]`;
  const tag = tagOf('ORIGINAL');
  const has = line => until(async () => (await b.lines(i)).includes(line), 8000, 50);
  await b.type(i, `WS_TEST=${tag}; echo ready_$WS_TEST\r`);
  if (await has('ready_' + tag) < 0) {
    const tail = (await b.lines(i)).filter(Boolean).slice(-5).map(line => line.slice(-160));
    throw new Error('test shell did not initialize, last lines: ' + JSON.stringify(tail));
  }

  for (const replace of [false, true]) {
    const before = await b.ev(`(async () => {
      const p = ${pane};
      closeStream(p);
      stopKeepalive(p);
      p.polling = false;
      const reply = await api('disconnect', {body: {session_id: p.sid, terminate: ${replace}}});
      if (!reply.ok) throw new Error('failed to expire server session');
      return {sid: p.sid, slot: p.slotId};
    })()`);
    // The pane has not learned of the disconnection yet. Its first
    // batch will receive a real 404 and trigger a reconnect by slot.
    await b.type(i, 'WS_KEYS=${WS_KEYS}x; echo queued_$WS_KEYS\r');
    if (await until(() => b.ev(`(() => {
      const p = ${pane};
      return !!p.sid && p.sid !== ${JSON.stringify(before.sid)} &&
        !p.inputGate && !p.inputInFlight && !p.inputQueue.length;
    })()`), 15000, 50) < 0) throw new Error('reattachment did not settle');
    t.ok(await b.ev(`${pane}.slotId`) === before.slot, 'reconnected to the same named slot');
    if (replace) t.ok(await b.ev(`/tmux/i.test(document.getElementById('toastHost').textContent)`),
      'a warning explains that tmux continuity could not be established');

    // Confirm execution in the shell rather than just counting requests.
    // The seed identifies the old shell and WS_KEYS counts executions.
    await b.type(i, 'echo checked_${WS_TEST}_${WS_KEYS}_end\r');
    const expected = replace ? 'checked___end' : 'checked_' + tag + '_x_end';
    const result = () => b.lines(i).then(lines => lines.find(line => /^checked_.*_end$/.test(line)));
    await until(result, 8000, 50);
    const actual = await result();
    t.ok(actual === expected, (replace ? 'replacement shell saw no held input' :
      'same shell executed held input exactly once') + ' (received ' + actual + ')');
  }
}
