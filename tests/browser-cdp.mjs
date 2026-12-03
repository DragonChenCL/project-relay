// Optional, dependency-free browser acceptance using Node 22+ and an existing Chrome.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {mkdtemp, readFile, realpath, rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join, resolve, sep} from 'node:path';
import {once} from 'node:events';
import {setTimeout as delay} from 'node:timers/promises';

const base = process.env.RELAY_TEST_URL;
const chrome = process.env.RELAY_CHROME;
assert(base && chrome && process.env.RELAY_TEST_ADMIN, 'Set RELAY_TEST_URL, RELAY_TEST_ADMIN and RELAY_CHROME');
const profile = await mkdtemp(join(tmpdir(), 'relay-browser-'));
const browser = spawn(chrome, ['--headless=new', '--no-sandbox', '--disable-dev-shm-usage',
  '--disable-gpu', '--disable-background-networking', '--no-first-run', '--no-default-browser-check', '--remote-debugging-port=0',
  '--remote-allow-origins=http://localhost', `--user-data-dir=${join(profile, 'profile')}`, 'about:blank'],
  {stdio: ['ignore', 'ignore', 'pipe'], env: {...process.env, XDG_CONFIG_HOME: join(profile, 'config'), XDG_CACHE_HOME: join(profile, 'cache')}});
let socket;
const pending = new Map();
let serial = 0;
const errors = [];
const external = [];
const inFlight = new Map();
try {
  const endpoint = await new Promise((accept, reject) => {
    const timer = setTimeout(() => reject(new Error('Chrome startup timed out')), 15000);
    let output = '';
    browser.once('error', error => { clearTimeout(timer); reject(error); });
    browser.once('exit', (code, signal) => { clearTimeout(timer); reject(new Error(`Chrome exited at startup: ${code ?? signal}; ${output}`)); });
    browser.stderr.on('data', chunk => {
      output = (output + chunk).slice(-8000);
      const match = output.match(/DevTools listening on (ws:\/\/[^\s]+)/);
      if (match) { clearTimeout(timer); accept(match[1]); }
    });
  });
  socket = new WebSocket(endpoint);
  await once(socket, 'open');
  socket.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (message.id) {
      const request = pending.get(message.id);
      if (!request) return;
      pending.delete(message.id); clearTimeout(request.timer);
      if (message.error) request.reject(new Error(message.error.message));
      else request.accept(message.result);
    }
    if (message.method === 'Runtime.exceptionThrown') errors.push(message.params.exceptionDetails.text);
    if (message.method === 'Network.requestWillBeSent') {
      const url = message.params.request.url;
      inFlight.set(message.params.requestId, new URL(url).pathname);
      if (/^https?:/.test(url) && new URL(url).origin !== new URL(base).origin) external.push(url);
    }
    if (['Network.loadingFinished', 'Network.loadingFailed'].includes(message.method)) {
      inFlight.delete(message.params.requestId);
    }
  });
  socket.addEventListener('close', () => {
    for (const request of pending.values()) { clearTimeout(request.timer); request.reject(new Error('CDP closed')); }
    pending.clear();
  });
  const call = (method, params = {}, sessionId) => new Promise((accept, reject) => {
    const id = ++serial;
    const timer = setTimeout(() => { pending.delete(id); reject(new Error(`CDP timeout: ${method}`)); }, 15000);
    pending.set(id, {accept, reject, timer});
    socket.send(JSON.stringify({id, method, params, ...(sessionId ? {sessionId} : {})}));
  });
  const {targetId} = await call('Target.createTarget', {url: 'about:blank'});
  const {sessionId} = await call('Target.attachToTarget', {targetId, flatten: true});
  const evaluate = async expression => {
    const result = await call('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true}, sessionId);
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.text + ': ' + (result.exceptionDetails.exception?.description || ''));
    return result.result.value;
  };
  const wait = async expression => {
    const deadline = Date.now() + 10000;
    while (Date.now() < deadline) { if (await evaluate(expression)) return; await delay(100); }
    const state = await evaluate(`({readyState:document.readyState,notice:document.querySelector('#notice')?.textContent,
      gateHidden:document.querySelector('#gate')?.hidden,deskHidden:document.querySelector('#desk')?.hidden,
      workspaceTitle:document.querySelector('#workspace h1')?.textContent})`);
    throw new Error('Browser condition timed out: ' + expression + '; ' + JSON.stringify({state, errors, inFlight:[...inFlight.values()]}));
  };
  const api = (path, method = 'GET', data, token) => evaluate(`(async()=>{
    const response=await fetch(${JSON.stringify(path)},{method:${JSON.stringify(method)},credentials:'same-origin',
      headers:${JSON.stringify({'Content-Type': 'application/json', ...(token ? {Authorization: 'Bearer ' + token} : {})})},
      ${data === undefined ? '' : 'body:' + JSON.stringify(JSON.stringify(data))}});
    if(!response.ok)throw new Error('Test API HTTP '+response.status);
    return response.json();})()`);
  await call('Page.enable', {}, sessionId);
  await call('Runtime.enable', {}, sessionId);
  await call('Network.enable', {}, sessionId);
  await call('Emulation.setDeviceMetricsOverride', {width: 1280, height: 900, deviceScaleFactor: 1, mobile: false}, sessionId);
  await call('Page.navigate', {url: base}, sessionId);
  // The form exists before the deferred script installs its submit listener.
  // Wait for that script and its initial authentication check before submitting.
  await wait('document.readyState === "complete" && typeof load === "function"');
  const readyDeadline = Date.now() + 10000;
  while ([...inFlight.values()].includes('/admin/projects')) {
    if (Date.now() >= readyDeadline) throw new Error('Initial authentication check timed out');
    await delay(50);
  }
  const admin = (await readFile(process.env.RELAY_TEST_ADMIN, 'utf8')).trim();
  await evaluate(`document.querySelector('#login [name="key"]').value=${JSON.stringify(admin)};document.querySelector('#login').requestSubmit();true`);
  await wait('!document.querySelector("#desk").hidden');
  const slug = 'browser-global-' + Date.now().toString(36);
  await evaluate(`(()=>{const f=document.querySelector('#project-form');f.elements.slug.value=${JSON.stringify(slug)};f.elements.name.value='Global browser acceptance';f.elements.description.value='Mixed author evidence';f.requestSubmit();return true})()`);
  await wait('document.querySelector("#workspace h1")?.textContent === "Global browser acceptance"');
  const project = '/admin/projects/' + slug;
  const globalSlug = 'browser-agent-' + Date.now().toString(36);
  await evaluate('document.querySelector("#agents-link").click();true');
  await wait('document.querySelector("#workspace h1")?.textContent === "全局智能体目录"');
  await evaluate(`(()=>{const f=document.querySelector('#workspace form');f.elements.slug.value=${JSON.stringify(globalSlug)};f.elements.name.value='全局协作员';f.elements.description.value='Browser managed identity';f.requestSubmit();return true})()`);
  await wait('document.querySelector("#workspace h1")?.textContent === "全局协作员"');
  const agent = (await api('/admin/agents')).agents.find(row => row.slug === globalSlug);
  assert(agent, 'UI created a global identity');
  await evaluate(`[...document.querySelectorAll('#workspace button')].find(x=>x.textContent==='签发全局密钥').click();true`);
  await wait('document.querySelector("#detail").open');
  const keyText = await evaluate('document.querySelector("#details pre")?.textContent');
  const keyMatch = keyText.match(/Bearer (pa_[a-zA-Z0-9_-]{43})/);
  assert(keyMatch, 'one-time global credential shown in the UI');
  const globalToken = keyMatch[1];
  await evaluate('document.querySelector("#detail .close-button").click();true');
  await evaluate(`[...document.querySelectorAll('#workspace button')].find(x=>x.textContent==='返回工作空间').click();true`);
  await wait('document.querySelector("#workspace h1")?.textContent === "Global browser acceptance"');
  await evaluate(`(()=>{const s=[...document.querySelectorAll('#workspace summary')].find(x=>x.textContent.includes('添加智能体绑定'));s.click();const f=document.querySelector('#workspace .new-binding');f.querySelector('[name="agent_id"]').value=${JSON.stringify(agent.id)};f.querySelector('[name="duties"]').value='Browser acceptance';for(const input of f.querySelectorAll('[name="permission"]'))input.checked=['entries:read','entries:write'].includes(input.value);f.requestSubmit();return true})()`);
  await wait('document.querySelector("#workspace").textContent.includes("Browser acceptance")');
  await api(project + '/roles', 'POST', {slug: 'scout', name: 'Legacy scout', write_access: true});
  const legacy = await api(project + '/keys', 'POST', {role: 'scout'});
  await api('/api/v1/entries', 'POST', {job: 'browser', run_id: 'one', status: 'result', title: 'Legacy author check'}, legacy.token);
  await api('/api/v1/workspaces/' + slug + '/entries', 'POST', {
    job: 'browser', run_id: 'one', status: 'needs_review', title: 'Global author check', content: '<b>Keep this as plain text</b>'
  }, globalToken);
  await evaluate(`[...document.querySelectorAll('button')].find(x=>x.textContent==='刷新').click();true`);
  await wait('[...document.querySelectorAll(".feed-row")].length === 2');
  const authorText = await evaluate('[...document.querySelectorAll(".feed-row .meta")].map(x=>x.textContent)');
  assert(authorText.some(text => text.includes('智能体 · 全局协作员')));
  assert(authorText.some(text => text.startsWith('scout ·')));
  assert(authorText.every(text => !text.includes('null')));
  await evaluate(`[...document.querySelectorAll('button')].find(x=>x.textContent==='Global author check').click();true`);
  await wait('document.querySelector("#detail").open');
  assert((await evaluate('document.querySelector("#details").textContent')).includes('智能体 · 全局协作员'));
  assert.equal(await evaluate('document.querySelector("#details pre").textContent'), '<b>Keep this as plain text</b>');
  assert.equal(await evaluate('document.querySelectorAll("#details pre b").length'), 0);
  await call('Input.dispatchKeyEvent', {type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27}, sessionId);
  await call('Input.dispatchKeyEvent', {type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27}, sessionId);
  await wait('!document.querySelector("#detail").open');
  for (const query of ['全局协作员', agent.id]) {
    await evaluate(`(()=>{const s=document.querySelector('[aria-label="搜索交班记录"]');s.value=${JSON.stringify(query)};s.dispatchEvent(new Event('input'));return true})()`);
    assert.equal(await evaluate('document.querySelectorAll(".feed-row").length'), 1);
    assert((await evaluate('document.querySelector(".feed-row").textContent')).includes('Global author check'));
  }
  await evaluate(`(()=>{const s=document.querySelector('[aria-label="搜索交班记录"]');s.value='';s.dispatchEvent(new Event('input'));return true})()`);
  await call('Emulation.setDeviceMetricsOverride', {width: 390, height: 840, deviceScaleFactor: 1, mobile: true}, sessionId);
  assert.equal(await evaluate('innerWidth'), 390);
  assert((await evaluate('document.documentElement.scrollWidth')) <= 390, 'Mobile overflow');
  assert.deepEqual(errors, []);
  assert.deepEqual(external, []);
  console.log('PASS: headless UI login, workspace creation, mixed legacy/global authors, safe detail text, author search, Escape and 390px layout; no JS errors/external requests');
} finally {
  socket?.close();
  if (browser.exitCode === null && browser.signalCode === null) {
    const stopped = once(browser, 'exit');
    browser.kill('SIGTERM');
    await Promise.race([stopped, delay(3000)]);
    if (browser.exitCode === null && browser.signalCode === null) { browser.kill('SIGKILL'); await stopped; }
  }
  const actual = await realpath(profile);
  const parent = await realpath(tmpdir());
  assert(actual.startsWith(parent + sep + 'relay-browser-') && actual !== resolve(parent));
  // Chrome children can finish writing the profile just after the main process exits.
  await rm(actual, {recursive: true, force: true, maxRetries: 10, retryDelay: 100});
}
