// A separate disposable sshd rotates its own key while the websh server
// and browser stay up. Its authentication log is independent of the UI.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import net from 'node:net';
import { execFileSync } from 'node:child_process';
import { cfg, sudo, until } from '../lib.mjs';

export const meta = {
  about:'saved SSH host key auto-pins once, prompts on rotation and allows first-use confirmation',
  ssh:true, local:true, isolatedSsh:true, sudo:true
};

async function freePort() {
  const socket = net.createServer();
  await new Promise((resolve,reject) => {socket.once('error',reject);socket.listen(0,'127.0.0.1',resolve);});
  const port = socket.address().port;
  await new Promise(resolve => socket.close(resolve));
  return port;
}

export async function run({b,t,server}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(),'websh-hostkey-'));
  const pidfile = path.join(dir,'sshd.pid');
  let port = await freePort();
  let log, pid, profile;
  async function start(label, ca) {
    const key = path.join(dir,label);
    execFileSync('ssh-keygen',['-q','-N','','-t','ed25519','-f',key]);
    if (ca) execFileSync('ssh-keygen',['-q','-s',ca,'-I','fixture','-h','-n','127.0.0.1',
      '-V','-1m:+10m',key+'.pub']);
    const fingerprint = execFileSync('ssh-keygen',['-lf',key + '.pub'],{encoding:'utf8'}).split(/\s+/)[1];
    log = path.join(dir,label + '.log');
    fs.writeFileSync(log,'');
    const conf = path.join(dir,'config');
    fs.writeFileSync(conf,[
      'ListenAddress 127.0.0.1','Port '+port,'PidFile '+pidfile,'HostKey '+key,
      ...(ca ? ['HostCertificate '+key+'-cert.pub'] : []),
      'PasswordAuthentication yes','KbdInteractiveAuthentication no','PermitRootLogin no',
      'AllowUsers '+cfg.user,'UsePAM no','AllowAgentForwarding no','AllowTcpForwarding no',
      'LogLevel VERBOSE'
    ].join('\n')+'\n');
    sudo(['/usr/sbin/sshd','-f',conf,'-E',log]);
    if (await until(()=>fs.existsSync(pidfile),3000)<0) throw Error('fixture sshd failed to start');
    pid = Number(fs.readFileSync(pidfile,'utf8').trim());
    return fingerprint;
  }
  async function stop() {
    if (!pid) return;
    sudo(['kill','-TERM',String(pid)]);
    if (await until(()=>!fs.existsSync(pidfile),3000)<0) throw Error('fixture sshd did not stop');
    pid = null;
  }
  const accepted = () => (fs.readFileSync(log,'utf8').match(/Accepted password/g)||[]).length;
  const authenticated = () => /(?:Failed|Accepted) (?:password|publickey)/.test(fs.readFileSync(log,'utf8'));
  const closeSession = async () => b.ev("(async()=>{if(window.__pinReply?.session_id)await api('disconnect',{body:{session_id:window.__pinReply.session_id}});window.__pinReply=null;return true;})()");
  const attempt = async (saved=true) => {
    // Same entry point as a saved card. The modal is answered through
    // its ordinary buttons; its first POST must not expose a session.
    const body = {host:'127.0.0.1',port,username:cfg.user,password:cfg.password,cols:80,rows:24};
    if (profile) body.connection = profile;
    await b.ev(`(() => { window.__pinReply=null; connectWithHostKey(${JSON.stringify(body)},'127.0.0.1',${port},${saved},new AbortController().signal).then(r=>{window.__pinReply=r;});return true;})()`);
    const ready = await until(()=>b.ev("!!window.__pinReply || !document.getElementById('sshHostKeyOv').classList.contains('h')"),10000);
    if (ready<0) throw Error('SSH verification timed out');
  };
  const modal = () => b.ev("!document.getElementById('sshHostKeyOv').classList.contains('h')");
  const act = async action => {
    const click = action === 'cancel' ? '#sshHostCancel' : '#sshHostKeyOv button:not(#sshHostCancel)';
    await b.ev('document.querySelector('+JSON.stringify(click)+').click()');
    if (await until(()=>b.ev('!!window.__pinReply'),12000)<0) throw Error('confirmation did not settle');
    return b.ev('({sid:!!__pinReply.session_id,policy:__pinReply.host_key_policy})');
  };
  try {
    const old = await start('first');
    await attempt(false);
    if (!t.ok(!await modal() && await b.ev('!!__pinReply.session_id') &&
      await until(()=>accepted()===1,5000)>=0, 'manual login before saving works')) return;
    await closeSession();
    await attempt();
    if (!t.ok(!await modal() && await b.ev("!!__pinReply.session_id && __pinReply.host_key_policy==='browser'"),
      'default first connection pins the key without prompting')) return;
    t.ok(await until(()=>accepted()===2,5000)>=0,'saving after manual login still authenticates');
    await closeSession();
    await attempt();
    t.ok(!await modal() && await b.ev('!!__pinReply.session_id'),'unchanged host reconnects without a second prompt');
    await closeSession(); await stop();

    const newer = await start('second');
    await attempt();
    if (!t.ok(await modal(),'key rotation presents a new consent dialog')) return;
    const info = await b.ev("[document.getElementById('sshHostPrevious').textContent,document.getElementById('sshHostCurrent').textContent]");
    t.ok(info[0].includes(old) && info[1].includes(newer),'rotation shows both independently measured fingerprints');
    t.ok(!authenticated(),'changed endpoint received no credentials before consent');
    t.ok(!(await act('cancel')).sid && !authenticated(),'cancel leaves rotated SSH server unauthenticated');
    await attempt();
    if (!t.ok(await modal(),'cancel leaves the previous trust decision intact')) return;
    t.ok((await act('accept')).sid && await until(()=>accepted()===1,5000)>=0,
      'authentication resumes only after accepting the replacement key');
    await closeSession();

    // A different port is a first contact even on the same host.
    const freshPort = await freePort();
    await stop();
    port = freshPort;
    const fresh = await start('manual');
    // Keep the new profiles and their CA outside the repository. The
    // private websh instance is the only process that reads this file.
    const certPort = await freePort();
    const ca = path.join(dir,'ca');
    const known = path.join(dir,'known_hosts');
    const config = path.join(dir,'websh.json');
    execFileSync('ssh-keygen',['-q','-N','','-t','ed25519','-f',ca]);
    fs.writeFileSync(known,'@cert-authority 127.0.0.1 '+fs.readFileSync(ca+'.pub','utf8'));
    fs.writeFileSync(config,JSON.stringify({connections:[
      {name:'explicit',host:'127.0.0.1',port,
       ssh_options:{StrictHostKeyChecking:'no',UserKnownHostsFile:'/dev/null'}},
      {name:'trustedCA',host:'127.0.0.1',port:certPort,
       ssh_options:{StrictHostKeyChecking:'yes',UserKnownHostsFile:known,GlobalKnownHostsFile:'/dev/null'}},
      {name:'noCA',host:'127.0.0.1',port:certPort,
       ssh_options:{UserKnownHostsFile:'/dev/null',GlobalKnownHostsFile:'/dev/null'}}
    ]}));
    server.env = {...server.env, WEBSH_CONFIG:config};
    await server.restart();
    await b.open(server.url);
    profile = 'explicit';
    const enabled = await b.ev(`(() => {
      openOptions();
      const row = [...document.querySelectorAll('#ovOpt .opt-row')].find(r => /SSH/i.test(r.textContent));
      const box = row && row.querySelector('input[type=checkbox]');
      if (!box || box.checked) return false;
      box.click();
      closeOptions();
      return box.checked;
    })()`);
    if (!t.ok(enabled, 'Options lets the user require first-use SSH confirmation')) return;
    await attempt();
    if (!t.ok(await modal(),'opt-in first connection requires explicit confirmation')) return;
    t.ok((await b.ev("document.getElementById('sshHostCurrent').textContent")).includes(fresh),'first fingerprint matches independent ssh-keygen output');
    t.ok(!authenticated(),'first challenge used no user authentication');
    const first = await act('accept');
    t.ok(first.sid && first.policy==='browser','approval starts strictly verified session');
    t.ok(await until(()=>accepted()===1,5000)>=0,'fixture saw actual password authentication after consent');
    await closeSession(); await stop();

    const rotated = await start('profile-rotated');
    await attempt();
    if (!t.ok(await modal(),'explicit no and /dev/null still require approval after rotation')) return;
    t.ok((await b.ev("document.getElementById('sshHostCurrent').textContent")).includes(rotated),
      'the profile shows the replacement fingerprint');
    t.ok(!(await act('cancel')).sid && !authenticated(),'cancel prevents authentication for the profile');
    await stop();

    port = certPort;
    await start('certified',ca);
    profile = 'trustedCA';
    await attempt();
    if (!t.ok(!await modal() && await b.ev("!!__pinReply.session_id && __pinReply.host_key_policy==='operator'") &&
       await until(()=>accepted()===1,5000)>=0,
       'OpenSSH verifies the host certificate via its CA on a nonstandard port')) return;
    await closeSession();

    profile = 'noCA';
    await attempt();
    if (!t.ok(await modal() && accepted()===1, 'without a CA the browser must verify the server first')) return;
    const consent = await act('accept');
    t.ok(consent.sid && consent.policy==='browser' && await until(()=>accepted()===2,5000)>=0,
      'the host key accepted without a CA actually permits SSH authentication');
  } finally {
    await closeSession();
    await stop();
    fs.rmSync(dir,{recursive:true,force:true});
  }
}
