// Dependency-free, real-UI acceptance using Node 22+ and a disposable Chrome profile.
// Run through tests/run-local.sh (RELAY_CDP_TEST=1), never against a real database.
// RELAY_SCREENSHOT_DIR optionally saves credential-free PNGs for visual review.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {mkdir, mkdtemp, readFile, realpath, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join, resolve, sep} from 'node:path';
import {once} from 'node:events';
import {setTimeout as delay} from 'node:timers/promises';

const base = process.env.RELAY_TEST_URL;
const chrome = process.env.RELAY_CHROME;
assert(base && chrome && process.env.RELAY_TEST_ADMIN, 'Set RELAY_TEST_URL, RELAY_TEST_ADMIN and RELAY_CHROME');
const origin = new URL(base).origin;
const screenshotDir = process.env.RELAY_SCREENSHOT_DIR ? resolve(process.env.RELAY_SCREENSHOT_DIR) : null;
const profile = await mkdtemp(join(tmpdir(), 'relay-browser-'));
const secrets = [];
const redact = value => {
  let text = String(value).replace(/(?:pa|pr)_[A-Za-z0-9_-]{43}/g, '[credential]');
  for (const secret of secrets) if (secret) text = text.split(secret).join('[credential]');
  return text;
};
const browser = spawn(chrome, ['--headless=new', '--no-sandbox', '--disable-dev-shm-usage',
  '--disable-gpu', '--disable-background-networking', '--no-first-run', '--no-default-browser-check', '--remote-debugging-port=0',
  '--remote-allow-origins=http://localhost', `--user-data-dir=${join(profile, 'profile')}`, 'about:blank'],
  {stdio: ['ignore', 'ignore', 'pipe'], env: {...process.env, XDG_CONFIG_HOME: join(profile, 'config'), XDG_CACHE_HOME: join(profile, 'cache')}});
let socket;
const pending = new Map();
let serial = 0, loggedIn = false, initial401 = 0, documentNavigation = 0;
const errors = [], external = [], httpErrors = [], screenshots = [], searchLayouts = [], feedLayouts = [], markdownLayouts = [], readLayouts = [];
const inFlight = new Map(), expectedHttpErrors = new Map();
try {
  const endpoint = await new Promise((accept, reject) => {
    const timer = setTimeout(() => reject(new Error('Chrome startup timed out')), 15000);
    let output = '';
    browser.once('error', error => { clearTimeout(timer); reject(error); });
    browser.once('exit', (code, signal) => { clearTimeout(timer); reject(new Error(`Chrome exited at startup: ${code ?? signal}; ${redact(output)}`)); });
    browser.stderr.on('data', chunk => {
      output = (output + chunk).slice(-8000);
      const match = output.match(/DevTools listening on (ws:\/\/[^\s]+)/);
      if (match) { clearTimeout(timer); accept(match[1]); }
    });
  });
  socket = new WebSocket(endpoint);
  await once(socket, 'open');
  const call = (method, params = {}, sessionId) => new Promise((accept, reject) => {
    const id = ++serial;
    const timer = setTimeout(() => { pending.delete(id); reject(new Error(`CDP timeout: ${method}`)); }, 15000);
    pending.set(id, {accept, reject, timer});
    socket.send(JSON.stringify({id, method, params, ...(sessionId ? {sessionId} : {})}));
  });
  socket.addEventListener('message', event => {
    const message = JSON.parse(event.data), p = message.params;
    if (message.id) {
      const request = pending.get(message.id);
      if (!request) return;
      pending.delete(message.id); clearTimeout(request.timer);
      if (message.error) request.reject(new Error(redact(message.error.message)));
      else request.accept(message.result);
    }
    if (message.method === 'Page.frameNavigated' && !p.frame.parentId) documentNavigation++;
    if (message.method === 'Runtime.exceptionThrown') errors.push(redact(p.exceptionDetails.exception?.description || p.exceptionDetails.text));
    if (message.method === 'Runtime.consoleAPICalled' && p.type === 'error') errors.push(redact(p.args.map(x => x.value ?? x.description ?? '').join(' ')));
    if (message.method === 'Page.javascriptDialogOpening') {
      errors.push('Unexpected native JavaScript dialog: ' + redact(p.type));
      call('Page.handleJavaScriptDialog', {accept: false}, message.sessionId).catch(error => errors.push(redact(error.message)));
    }
    if (message.method === 'Network.requestWillBeSent') {
      const url = new URL(p.request.url);
      inFlight.set(p.requestId, redact(url.pathname));
      if (/^https?:/.test(url.protocol) && url.origin !== origin) external.push(redact(url.href));
    }
    if (message.method === 'Network.responseReceived' && p.response.status >= 400) {
      const path = new URL(p.response.url).pathname, expected = p.response.status + ' ' + redact(path);
      if (expectedHttpErrors.get(expected) > 0) expectedHttpErrors.set(expected, expectedHttpErrors.get(expected) - 1);
      else if (!loggedIn && path === '/admin/projects' && p.response.status === 401 && initial401 === 0) initial401++;
      else httpErrors.push({status: p.response.status, path: redact(path)});
    }
    if (message.method === 'Network.loadingFailed' && !p.canceled) errors.push(redact('Network failure: ' + p.errorText));
    if (['Network.loadingFinished', 'Network.loadingFailed'].includes(message.method)) inFlight.delete(p.requestId);
  });
  socket.addEventListener('close', () => {
    for (const request of pending.values()) { clearTimeout(request.timer); request.reject(new Error('CDP closed')); }
    pending.clear();
  });
  const {targetId} = await call('Target.createTarget', {url: 'about:blank'});
  const {sessionId} = await call('Target.attachToTarget', {targetId, flatten: true});
  const evaluate = async expression => {
    const result = await call('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true}, sessionId);
    if (result.exceptionDetails) throw new Error(redact(result.exceptionDetails.text + ': ' + (result.exceptionDetails.exception?.description || '')));
    return result.result.value;
  };
  const wait = async (expression, label = expression) => {
    const deadline = Date.now() + 15000;
    while (Date.now() < deadline) { if (await evaluate(expression)) return; await delay(80); }
    const state = await evaluate(`({readyState:document.readyState,notice:document.querySelector('#notice')?.textContent,
      gateHidden:document.querySelector('#gate')?.hidden,deskHidden:document.querySelector('#desk')?.hidden,
      workspaceTitle:document.querySelector('#workspace h1')?.textContent,modalTitle:document.querySelector('#modal-title')?.textContent,
      alerts:[...document.querySelectorAll('[role="alert"]')].map(n=>n.textContent)})`);
    throw new Error(redact('Browser condition timed out: ' + label + '; ' + JSON.stringify({state, errors, httpErrors, inFlight:[...inFlight.values()]})));
  };
  const pointerClick = async (expression, label) => {
    const deadline = Date.now() + 15000;
    let point;
    do {
      point = await evaluate(`(async()=>{const n=${expression};if(!n)return {visible:false,reachable:false};n.scrollIntoView({block:'center',inline:'nearest'});await new Promise(requestAnimationFrame);
        const r=n.getBoundingClientRect(),x=n.id==='mobile-backdrop'?innerWidth-2:Math.max(1,Math.min(innerWidth-2,r.left+r.width/2)),y=Math.max(1,Math.min(innerHeight-2,r.top+r.height/2));
        const hit=document.elementFromPoint(x,y);return {x,y,visible:r.width>0&&r.height>0,reachable:hit===n||n.contains(hit),hit:hit?.tagName+'#'+hit?.id};})()`);
      if (point.visible && point.reachable) break;
      await delay(80);
    } while (Date.now() < deadline);
    assert(point.visible && point.reachable, 'Real pointer target must be visible and reachable: ' + label + '; ' + JSON.stringify(point));
    await call('Input.dispatchMouseEvent', {type:'mouseMoved',x:point.x,y:point.y}, sessionId);
    for (const type of ['mousePressed','mouseReleased']) await call('Input.dispatchMouseEvent', {type,x:point.x,y:point.y,button:'left',clickCount:1}, sessionId);
  };
  const click = async selector => {
    const expression = `document.querySelector(${JSON.stringify(selector)})`;
    await wait(`!!${expression} && !${expression}.disabled`, 'clickable ' + selector);
    await pointerClick(expression, selector);
  };
  const clickText = async (selector, text) => {
    const expression = `[...document.querySelectorAll(${JSON.stringify(selector)})].filter(n=>n.textContent.trim()===${JSON.stringify(text)})`;
    await wait(`${expression}.length===1 && !${expression}[0].disabled`, 'unique button: ' + text);
    await pointerClick(`${expression}[0]`, text);
  };
  const setField = (selector, value, event = 'input') => evaluate(`(()=>{const n=document.querySelector(${JSON.stringify(selector)});if(!n)throw Error('Missing field');n.value=${JSON.stringify(value)};n.dispatchEvent(new Event(${JSON.stringify(event)},{bubbles:true}));return true})()`);
  const submit = async selector => {
    assert.equal(await evaluate(`document.querySelector(${JSON.stringify(selector)}).checkValidity()`), true, 'Valid form: ' + selector);
    await click(selector + ' button[type="submit"]');
  };
  const key = async (name, modifiers = 0) => {
    const codes = {Escape:27, Enter:13, ArrowDown:40, ArrowUp:38, k:75};
    for (const type of ['keyDown', 'keyUp']) await call('Input.dispatchKeyEvent', {type, key:name, code:name === 'k' ? 'KeyK' : name, windowsVirtualKeyCode:codes[name], modifiers}, sessionId);
  };
  const viewport = async (width, height = 960) => {
    await call('Emulation.setDeviceMetricsOverride', {width, height, deviceScaleFactor:1, mobile:width < 768}, sessionId);
    await delay(120);
    assert.equal(await evaluate('innerWidth'), width, 'Viewport width');
  };
  const noOverflow = async label => {
    const size = await evaluate(`({width:innerWidth,document:document.documentElement.scrollWidth,body:document.body.scrollWidth})`);
    assert(size.document <= size.width && size.body <= size.width, label + ': horizontal overflow ' + JSON.stringify(size));
  };
  const checkSearchLayout = async () => {
    const layout = await evaluate(`(()=>{const n=document.querySelector('[aria-label="搜索交班记录"]'),box=n.getBoundingClientRect(),parent=n.parentElement,style=getComputedStyle(n),number=v=>parseFloat(v)||0;
      const pseudoRight=part=>{const s=getComputedStyle(parent,part);return number(s.left)+number(s.width)+number(s.borderLeftWidth)+number(s.borderRightWidth);};
      const iconRight=parent.getBoundingClientRect().left+Math.max(pseudoRight('::before'),pseudoRight('::after'));
      const textStart=box.left+number(style.borderLeftWidth)+number(style.paddingLeft);return {width:innerWidth,theme:document.documentElement.dataset.theme,paddingLeft:style.paddingLeft,gap:textStart-iconRight};})()`);
    assert.equal(layout.paddingLeft, '35px', 'Search input preserves icon padding');
    assert(layout.gap >= 4, 'Search placeholder/text clears the icon: ' + JSON.stringify(layout));
    searchLayouts.push(layout);
  };
  const checkFeedLayout = async simpleTitle => {
    const layout = await evaluate(`(()=>{const rows=[...document.querySelectorAll('.feed-row')],simple=rows.find(n=>n.querySelector('.entry-title')?.textContent===${JSON.stringify(simpleTitle)}),bad=[];
      const within=(child,parent)=>{const a=child.getBoundingClientRect(),b=parent.getBoundingClientRect();return a.left>=b.left-1&&a.right<=b.right+1&&a.top>=b.top-1&&a.bottom<=b.bottom+1;};
      for(const [index,row] of rows.entries()){
        const main=row.querySelector('.entry-main'),identity=row.querySelector('.entry-identity'),title=row.querySelector('.entry-title'),meta=row.querySelector('.entry-meta');
        for(const n of [main,identity,title,meta,...identity.children,...meta.children])if(!within(n,n.parentElement)||n.scrollWidth>n.clientWidth+1)bad.push({row:index,part:n.className,overflow:n.scrollWidth-n.clientWidth});
        const items=[...meta.children];for(let i=0;i<items.length;i++)for(let j=i+1;j<items.length;j++){const a=items[i].getBoundingClientRect(),b=items[j].getBoundingClientRect();if(Math.min(a.right,b.right)-Math.max(a.left,b.left)>1&&Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>1)bad.push({row:index,overlap:[items[i].className,items[j].className]});}
        if(identity.getBoundingClientRect().bottom>title.getBoundingClientRect().top+1||title.getBoundingClientRect().bottom>meta.getBoundingClientRect().top+1)bad.push({row:index,order:'identity/title/metadata'});
        if(index&&Math.abs(row.getBoundingClientRect().top-rows[index-1].getBoundingClientRect().bottom)>1)bad.push({row:index,gap:'extra space between rows'});
      }
      if(!simple)return {width:innerWidth,missing:true,bad};const style=getComputedStyle(simple),title=getComputedStyle(simple.querySelector('.entry-title')),author=getComputedStyle(simple.querySelector('.entry-agent-name')),meta=getComputedStyle(simple.querySelector('.entry-meta'));
      return {theme:document.documentElement.dataset.theme,width:innerWidth,rows:rows.length,height:simple.getBoundingClientRect().height,paddingTop:parseFloat(style.paddingTop),paddingBottom:parseFloat(style.paddingBottom),titleSize:parseFloat(title.fontSize),titleLineHeight:parseFloat(title.lineHeight),authorSize:parseFloat(author.fontSize),metaSize:parseFloat(meta.fontSize),bad};})()`);
    assert.equal(layout.missing, undefined, 'Compact reference row is present');
    assert.deepEqual(layout.bad, [], 'Feed author/time and metadata stay within their rows without overlaps: ' + JSON.stringify(layout));
    assert(layout.paddingTop <= 10 && layout.paddingBottom <= 10, 'Compact row vertical padding: ' + JSON.stringify(layout));
    assert(layout.height <= (layout.width < 768 ? 126 : 104), 'Ordinary output remains a dense, readable row: ' + JSON.stringify(layout));
    assert(layout.titleSize >= 14 && layout.titleLineHeight >= layout.titleSize * 1.5 && layout.authorSize >= 13 && layout.metaSize >= 11, 'Density preserves readable text sizes: ' + JSON.stringify(layout));
    feedLayouts.push(layout);
  };
  const checkMarkdownLayout = async () => {
    const layout = await evaluate(`(()=>{const body=document.querySelector('#details .markdown-body'),pre=body.querySelector('pre'),style=getComputedStyle(body),code=getComputedStyle(pre),box=body.getBoundingClientRect(),overflow=[];
      for(const n of body.querySelectorAll('p,h1,h2,h3,ul,ol,blockquote,pre,a')){const r=n.getBoundingClientRect();if(r.left<box.left-1||r.right>box.right+1)overflow.push(n.tagName);}
      const rgb=value=>(value.match(/[\\d.]+/g)||[]).map(Number),over=(front,back)=>{const alpha=front[3]??1;return front.slice(0,3).map((v,i)=>v*alpha+back[i]*(1-alpha));};
      let background=[255,255,255];const ancestors=[];for(let n=body;n;n=n.parentElement)ancestors.unshift(n);for(const n of ancestors)background=over(rgb(getComputedStyle(n).backgroundColor),background);
      const luminance=rgb=>rgb.map(v=>{v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4;}).reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0),ink=luminance(rgb(style.color)),paper=luminance(background);
      return {theme:document.documentElement.dataset.theme,width:innerWidth,fontSize:parseFloat(style.fontSize),lineHeight:parseFloat(style.lineHeight),headingSize:parseFloat(getComputedStyle(body.querySelector('h1')).fontSize),codeSize:parseFloat(code.fontSize),whiteSpace:code.whiteSpace,codeOverflow:code.overflowX,codeScrollable:pre.scrollWidth>pre.clientWidth,bodyOverflow:body.scrollWidth>body.clientWidth+1,contrast:(Math.max(ink,paper)+.05)/(Math.min(ink,paper)+.05),overflow,
        unsafeElements:body.querySelectorAll('script,img,svg,iframe,object,embed,style,[onerror],[onload]').length,unsafeLinks:[...body.querySelectorAll('a')].filter(a=>!/^https?:$/.test(new URL(a.href).protocol)||a.target!=='_blank'||!a.relList.contains('noopener')||!a.relList.contains('noreferrer')).length,executed:!!window.__relayUnsafe};})()`);
    assert(layout.fontSize >= 16 && layout.lineHeight >= layout.fontSize * 1.7 && layout.headingSize > layout.fontSize && layout.codeSize >= 13, 'Drawer Markdown retains reading typography: ' + JSON.stringify(layout));
    assert.equal(layout.bodyOverflow, false, 'Markdown does not widen its drawer');
    assert.deepEqual(layout.overflow, [], 'Markdown blocks and links stay inside the drawer: ' + JSON.stringify(layout));
    assert.equal(layout.whiteSpace, 'pre', 'Fenced code preserves whitespace');
    assert.equal(layout.codeOverflow, 'auto', 'Long code scrolls within its own block');
    assert.equal(layout.codeScrollable, true, 'Long code remains accessible without squeezing body text');
    assert(layout.contrast >= 4.5, 'Markdown body keeps readable theme contrast: ' + JSON.stringify(layout));
    assert.equal(layout.unsafeElements, 0, 'Markdown HTML and executable elements remain escaped');
    assert.equal(layout.unsafeLinks, 0, 'Rendered Markdown links use safe protocols and new-tab isolation');
    assert.equal(layout.executed, false, 'Markdown never executes raw HTML');
    markdownLayouts.push(layout);
  };
  const checkReadDetails = async (entry, {wrapped = false, matrix = false} = {}) => {
    assert(Array.isArray(entry.readers) && Array.isArray(entry.unread_by), 'Entry detail exposes both read-state lists');
    for (const reader of entry.readers) assert.equal(Number.isNaN(Date.parse(reader.read_at)), false, 'Read details use a persisted timestamp');
    const layout = await evaluate(`(()=>{const entry=${JSON.stringify({readers:entry.readers, unread_by:entry.unread_by})},meta=document.querySelector('#details .detail-meta'),readers=meta.querySelector('.entry-readers'),unread=meta.querySelector('.entry-unread-by'),rows=[...meta.querySelectorAll('.entry-readers,.entry-unread-by')],overflow=[];
      const bounds=meta.getBoundingClientRect(),styles=rows.map(n=>{const box=n.getBoundingClientRect(),style=getComputedStyle(n),range=document.createRange();range.selectNodeContents(n);const fragments=[...range.getClientRects()];
        if(n.scrollWidth>n.clientWidth+1||box.left<bounds.left-1||box.right>bounds.right+1||fragments.some(r=>r.left<box.left-1||r.right>box.right+1))overflow.push(n.className);
        return {className:n.className,fontSize:parseFloat(style.fontSize),lineHeight:parseFloat(style.lineHeight),color:style.color,lines:new Set(fragments.map(r=>Math.round(r.top))).size,visible:box.width>0&&box.height>0};});
      return {theme:document.documentElement.dataset.theme,width:innerWidth,readers:readers?.textContent??null,unreadBy:unread?.textContent??null,
        expectedReaders:entry.readers.length?'已读：'+entry.readers.map(r=>(r.name??r.id)+'（'+date(r.read_at)+'）').join('、'):null,expectedUnread:entry.unread_by.length?'未读：'+entry.unread_by.map(r=>r.name??r.id).join('、'):null,
        expectedColor:getComputedStyle(meta.querySelector('span.meta')).color,styles,overflow,metaOverflow:meta.scrollWidth>meta.clientWidth+1,overlap:!!readers&&!!unread&&readers.getBoundingClientRect().bottom>unread.getBoundingClientRect().top+1,
        childElements:rows.reduce((sum,n)=>sum+n.childElementCount,0),executed:!!window.__relayUnsafe};})()`);
    assert.equal(layout.readers, layout.expectedReaders, 'Read row shows every current name or fallback ID with its persisted time, and hides an empty list');
    assert.equal(layout.unreadBy, layout.expectedUnread, 'Unread row shows every current name or fallback ID, and hides an empty list');
    assert.equal(layout.styles.length, Number(entry.readers.length > 0) + Number(entry.unread_by.length > 0), 'Only nonempty read-state rows exist');
    assert(layout.styles.every(row => row.visible && row.fontSize === 11 && row.lineHeight >= row.fontSize * 1.7 && row.color === layout.expectedColor), 'Read state preserves visible meta typography and theme color: ' + JSON.stringify(layout));
    assert.deepEqual(layout.overflow, [], 'Long names and times wrap within the detail metadata: ' + JSON.stringify(layout));
    assert.equal(layout.metaOverflow, false, 'Read state does not widen the metadata');
    assert.equal(layout.overlap, false, 'Read and unread rows never overlap');
    assert.equal(layout.childElements, 0, 'Reader names and timestamps are DOM text, including HTML-like names');
    assert.equal(layout.executed, false, 'Reader names never execute HTML');
    if (wrapped) assert(layout.styles.every(row => row.lines > 1), 'Long read names/times and unread names remain complete across multiple lines: ' + JSON.stringify(layout));
    if (matrix) readLayouts.push(layout);
  };
  const shot = async name => {
    if (!screenshotDir) return;
    assert.equal(await evaluate(`!!document.querySelector('#modal[open] .credential-section') || /(?:pa|pr)_[A-Za-z0-9_-]{43}/.test(document.body.innerText)`), false, 'Never screenshot credentials');
    await mkdir(screenshotDir, {recursive:true});
    await evaluate(`(()=>{if(!document.querySelector('dialog[open]'))window.scrollTo({top:0,left:0,behavior:'instant'});return true})()`);
    await wait('document.querySelectorAll(".toast").length===0', 'toasts finish before visual capture');
    const image = await call('Page.captureScreenshot', {format:'png', captureBeyondViewport:false}, sessionId);
    const filename = join(screenshotDir, name + '.png');
    await writeFile(filename, Buffer.from(image.data, 'base64'));
    screenshots.push(filename);
  };
  const api = (path, method = 'GET', data, token, pathCredential = false) => evaluate(`(async()=>{
    const response=await fetch(${JSON.stringify(path)},{method:${JSON.stringify(method)},credentials:${JSON.stringify(token || pathCredential ? 'omit' : 'same-origin')},
      headers:${JSON.stringify({'Content-Type':'application/json', ...(token ? {Authorization:'Bearer ' + token} : {})})},
      ${data === undefined ? '' : 'body:' + JSON.stringify(JSON.stringify(data))}});
    if(!response.ok)throw new Error('Test API HTTP '+response.status+' at '+new URL(response.url).pathname.replace(/(?:pa|pr)_[A-Za-z0-9_-]{43}/g,'[credential]'));
    return response.json();})()`);
  const apiStatus = async (path, method, data, status, token, pathCredential = false) => {
    const expected = status + ' ' + redact(new URL(path, base).pathname);
    if (status >= 400) expectedHttpErrors.set(expected, (expectedHttpErrors.get(expected) || 0) + 1);
    const result = await evaluate(`(async()=>{const response=await fetch(${JSON.stringify(path)},{method:${JSON.stringify(method)},
      credentials:${JSON.stringify(token || pathCredential ? 'omit' : 'same-origin')},
      headers:${JSON.stringify({'Content-Type':'application/json', ...(token ? {Authorization:'Bearer ' + token} : {})})},
      body:${JSON.stringify(JSON.stringify(data))}});return {status:response.status,body:await response.json()};})()`);
    assert.equal(result.status, status, 'Expected HTTP status for ' + redact(new URL(path, base).pathname));
    return result.body;
  };
  const initializedMcpTokens = new Set();
  let mcpRequestId = 0;
  // Match tests/check.py's stateless JSON-RPC transport; mark_read has no HTTP API route.
  const mcpRequest = async (token, method, params, notification = false) => {
    const message = {jsonrpc:'2.0', method, params, ...(notification ? {} : {id:++mcpRequestId})};
    const response = await evaluate(`(async()=>{const response=await fetch('/mcp',{method:'POST',credentials:'omit',headers:${JSON.stringify({'Content-Type':'application/json',Accept:'application/json, text/event-stream',Authorization:'Bearer ' + token})},body:${JSON.stringify(JSON.stringify(message))}});return {status:response.status,body:response.status===202?null:await response.json()};})()`);
    assert.equal(response.status, notification ? 202 : 200, 'MCP transport accepts ' + method);
    if (notification) return;
    assert.equal(response.body.error, undefined, 'MCP JSON-RPC succeeds: ' + redact(JSON.stringify(response.body.error)));
    return response.body.result;
  };
  const mcpTool = async (token, name, arguments_) => {
    if (!initializedMcpTokens.has(token)) {
      const initialized = await mcpRequest(token, 'initialize', {protocolVersion:'2025-06-18',capabilities:{},clientInfo:{name:'Project-Relay-Browser-CDP',version:'1'}});
      assert.equal(initialized.serverInfo.name, 'project-relay');
      await mcpRequest(token, 'notifications/initialized', {}, true);
      initializedMcpTokens.add(token);
    }
    const result = await mcpRequest(token, 'tools/call', {name,arguments:arguments_});
    assert.equal(Boolean(result.isError), false, 'MCP ' + name + ' succeeds: ' + redact(JSON.stringify(result.content)));
    return result.structuredContent ?? JSON.parse(result.content.filter(item => item.type === 'text').map(item => item.text).join('\n'));
  };
  const rowText = title => evaluate(`([...document.querySelectorAll('.feed-row')].find(n=>n.querySelector('.entry-title')?.textContent===${JSON.stringify(title)}))?.textContent`);
  const claimDetail = async (entry, name) => {
    assert.equal(Number.isNaN(Date.parse(entry.claimed_at)), false, 'Claim stores a real timestamp');
    const detail = await evaluate('document.querySelector("#details .task-claim-details").textContent');
    assert(detail.includes('已领取') && detail.includes(name), 'Dedicated claim details identify the actual claimant');
    assert(detail.includes(await evaluate(`date(${JSON.stringify(entry.claimed_at)})`)), 'Claim details show the persisted claim time');
    assert(detail.includes(entry.claim_source === 'admin' ? '管理员登记' : '成员自行领取'), 'Details distinguish admin registration from self-claim');
    assert.equal(await evaluate('[...document.querySelectorAll("#details button")].some(n=>n.textContent.trim()==="登记领取")'), false, 'Claimed task cannot be registered to another member');
  };
  const workspaceReady = title => wait(`document.querySelector('#workspace h1')?.textContent===${JSON.stringify(title)} && !document.querySelector('#workspace').hasAttribute('aria-busy')`, title);
  const closeModal = async () => { await click('#modal [data-close-modal]'); await wait('!document.querySelector("#modal").open'); };
  const refresh = async () => {
    await click('#refresh[aria-label="刷新工作台"]');
    await wait('!document.querySelector("#refresh").disabled && !document.querySelector("#workspace").hasAttribute("aria-busy")', 'refresh completes');
  };
  const openEntry = async title => {
    await clickText('#workspace .entry-title', title);
    await wait(`document.querySelector('#detail.entry-drawer')?.open && document.querySelector('#details h2')?.textContent===${JSON.stringify(title)}`);
  };
  const filter = async (kind = '', status = '', query = '') => {
    await click(`#workspace [data-kind="${kind}"]`);
    await click(`#workspace [role="tab"][data-status="${status}"]`);
    await setField('[aria-label="搜索交班记录"]', query);
  };
  const shown = () => evaluate('[...document.querySelectorAll(".feed-row .entry-title")].map(n=>n.textContent)');
  const credential = async prefix => {
    await wait('document.querySelector("#modal").open && document.querySelectorAll("#modal pre").length>=3', 'one-time credential modal');
    await wait('!document.querySelector("#workspace").hasAttribute("aria-busy")', 'background credential refresh finishes');
    const blocks = await evaluate('[...document.querySelectorAll("#modal pre")].map(n=>n.textContent)');
    const http = new URL(blocks[0]);
    const match = blocks.slice(1).join('\n').match(new RegExp('Authorization: Bearer (' + prefix + '_[A-Za-z0-9_-]{43})'));
    assert(match, 'Credential appears only in one-time UI');
    secrets.push(match[1]);
    assert.equal(http.origin, origin, 'Credential path remains on test origin');
    assert.equal(http.pathname, '/connect/' + match[1] + '/api/v1', 'First credential pre is the pure HTTP base URL');
    return {token:match[1], http:http.href.replace(/\/$/, '')};
  };

  await call('Page.enable', {}, sessionId);
  await call('Runtime.enable', {}, sessionId);
  await call('Network.enable', {}, sessionId);
  await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-reduced-motion',value:'reduce'}]}, sessionId);
  await viewport(1280);
  await call('Page.navigate', {url:base}, sessionId);
  await wait('document.readyState==="complete" && typeof load==="function"');
  await wait('document.querySelector("#gate") && !document.querySelector("#gate").hidden && document.body.dataset.auth==="false"', 'initial logged-out authentication check');
  const authDeadline = Date.now() + 15000;
  while ([...inFlight.values()].includes('/admin/projects')) {
    if (Date.now() > authDeadline) throw new Error('Initial authentication check timed out');
    await delay(50);
  }
  const admin = (await readFile(process.env.RELAY_TEST_ADMIN, 'utf8')).trim();
  secrets.push(admin);
  await setField('#login [name="key"]', admin);
  await submit('#login');
  await wait('!document.querySelector("#desk").hidden && !document.querySelector("#workspace").hasAttribute("aria-busy")', 'real UI login');
  loggedIn = true;
  assert.equal(await evaluate('document.querySelector("#login [name=key]").value'), '', 'Admin input cleared after login');

  const suffix = Date.now().toString(36);
  const slug = 'browser-ui-' + suffix, projectName = '星曜 · 协作发布中心';
  const project = '/admin/projects/' + slug;
  await click('#create-project-trigger');
  await wait('document.querySelector("#modal").open && !!document.querySelector("#modal #project-form")');
  for (const [name,value] of Object.entries({slug,name:projectName,description:'让研究有据可循，让任务有明确的下一棒。版本 2.0 发布协作与交付记录。'})) await setField(`#modal #project-form [name="${name}"]`, value);
  await submit('#modal #project-form');
  await workspaceReady(projectName);
  await checkSearchLayout();
  await clickText('#workspace .card-head button', '添加角色');
  await wait('document.querySelector("#modal").open && !!document.querySelector("#modal form [name=slug]")');
  const roleDescription = '<em>研究与交付角色简介</em>：整理证据，复核验收标准。';
  const revisedRoleDescription = '<em>研究与交付角色简介</em>：整理证据，承担发布复核与明确交接。';
  await setField('#modal [name="name"]', '研究与交付');
  await setField('#modal [name="slug"]', 'scout');
  await setField('#modal [name="description"]', roleDescription);
  await submit('#modal form');
  await wait('!document.querySelector("#modal").open && document.querySelectorAll("#workspace .role").length===1');
  assert.equal((await api(project)).roles.find(row => row.slug === 'scout').description, roleDescription, 'Role creation persists its description');
  await clickText('#workspace .role button', '编辑描述');
  await wait('document.querySelector("#modal").open && document.querySelector("#modal [name=description]")?.value===' + JSON.stringify(roleDescription));
  await setField('#modal [name="description"]', revisedRoleDescription);
  await clickText('#modal button', '保存描述');
  await wait('!document.querySelector("#modal").open && !document.querySelector("#workspace").hasAttribute("aria-busy")');
  assert.equal((await api(project)).roles.find(row => row.slug === 'scout').description, revisedRoleDescription, 'UI edits the role description');
  assert((await evaluate('document.querySelector("#workspace .role").textContent')).includes(revisedRoleDescription));
  assert.equal(await evaluate('document.querySelectorAll("#workspace .role em").length'), 0, 'Role description is plain DOM text');
  await clickText('#workspace .role button', '签发接入密钥');
  const legacy = await credential('pr');
  await closeModal();

  await click('#agents-link');
  await workspaceReady('智能体目录');
  await clickText('#workspace .top button', '登记智能体');
  await wait('document.querySelector("#modal").open && !!document.querySelector("#modal [name=slug]")');
  const agentSlug = 'atlas-' + suffix, agentName = 'Atlas · 交付协作员';
  const agentDescription = '<em>交付协作员简介</em>：汇总研究证据，跟进任务，为接班人整理行动建议。';
  const agentDuties = '<strong>当前职责</strong>：整理发布证据 · 复核任务验收 · 同步交付进度';
  for (const [name,value] of Object.entries({slug:agentSlug,name:agentName,description:agentDescription})) await setField(`#modal [name="${name}"]`, value);
  await submit('#modal form');
  await workspaceReady(agentName);
  const agent = (await api('/admin/agents')).agents.find(row => row.slug === agentSlug);
  assert(agent, 'UI registered the global identity');
  await clickText('#workspace button', '签发全局密钥');
  const global = await credential('pa');
  await closeModal();
  assert.deepEqual((await api(global.http + '/workspaces', 'GET', undefined, undefined, true)).workspaces, [], 'Global key starts unbound');
  await clickText('#workspace button', '返回工作空间');
  await workspaceReady(projectName);
  await clickText('#workspace .card-head button', '添加绑定');
  await wait('document.querySelector("#modal").open && !!document.querySelector("#modal form.new-binding")');
  await setField('#modal .new-binding [name="agent_id"]', agent.id, 'change');
  await setField('#modal .new-binding [name="duties"]', agentDuties);
  await submit('#modal .new-binding');
  await wait('!document.querySelector("#modal").open && document.querySelectorAll("#workspace .binding-row").length===1');
  assert((await api(project + '/agents')).bindings.some(row => row.agent_id === agent.id && row.permissions.includes('entries:write')), 'UI binding reached the backend');

  // These requests deliberately omit both admin cookies and Authorization headers.
  const discovery = await api(global.http + '/endpoints', 'GET', undefined, undefined, true);
  const discoveryText = JSON.stringify(discovery);
  assert(discoveryText.includes('members') && discoveryText.includes('entries') && discoveryText.includes('assignee_type') && discoveryText.includes('kind'), 'Path HTTP endpoint discovery describes member lookup and task publishing');
  assert((await api(global.http + '/workspaces', 'GET', undefined, undefined, true)).workspaces.some(row => row.slug === slug));
  const members = (await api(global.http + '/workspaces/' + slug + '/members', 'GET', undefined, undefined, true)).members;
  const agentMember = members.find(row => row.type === 'agent' && row.id === agent.id);
  const roleMember = members.find(row => row.type === 'role' && row.id === 'scout');
  assert(agentMember && roleMember, 'Both identity types are active workspace members');
  assert.equal(agentMember.description, agentDescription, 'Members return the real agent description');
  assert.equal(agentMember.duties, agentDuties, 'Members return current binding duties');
  assert.equal(roleMember.description, revisedRoleDescription, 'Members return the edited role description');
  assert.equal(agentMember.write_access, true);
  assert.equal(roleMember.write_access, true);
  const bindingText = await evaluate('document.querySelector("#workspace .binding-row").textContent');
  assert(bindingText.includes(agentDescription) && bindingText.includes(agentDuties), 'Workspace member card shows both profile and current duties');
  assert.equal(await evaluate('document.querySelectorAll("#workspace .binding-row em,#workspace .binding-row p strong").length'), 0, 'Member descriptions and duties remain plain DOM text');
  assert((await api(legacy.http + '/members', 'GET', undefined, undefined, true)).members.some(row => row.id === agent.id && row.description === agentDescription && row.duties === agentDuties), 'Legacy path HTTP member lookup keeps member descriptions');

  const legacyTitle = '研究完成：候选方案与证据已归档';
  const globalTitle = '交付预检：请复核发布清单';
  const pathTaskTitle = '协作任务：补充方案对比与验收说明';
  const plainText = '<b>这是一段原始交班文本，不应作为 HTML 渲染。</b>\n<img src="https://outside.invalid/private.png" onerror="window.__relayUnsafe=true">\n结论：两条关键路径均已核验，请接班人复核。';
  const markdownText = ['# 交付核验清单', '', '阅读 **重点结论**、*边界条件* 和 `const ready = true`。', '', '- 第一份证据', '- 第二份证据', '  - 嵌套的来源核验', '', '3. 先复核证据', '4. 再确认交班', '', '> 保留可追溯的引用与明确的限制。', '', '```js', 'const safe = "<script>literal only</script>";', 'const longLine = "' + 'evidence_'.repeat(50) + '";', '```', '', plainText, '', '<script>window.__relayUnsafe=true</script>', '<svg onload="window.__relayUnsafe=true"></svg>', '', '[可信链接](https://example.com/evidence?scope=relay)', '', '[危险脚本](javascript:window.__relayUnsafe=true) [危险数据](data:text/html,unsafe) [协议相对链接](//outside.invalid/private)'].join('\n');
  const legacyItem = await api('/api/v1/entries', 'POST', {job:'research-v2',run_id:'legacy-evidence',kind:'output',status:'result',title:legacyTitle,content:'已梳理 12 份资料，完成候选方案对比。\n下一步：结合约束条件评估成本，并保留原始来源。',source_url:'https://example.com/evidence',file_name:'evidence.txt',file_base64:Buffer.from('traceable evidence').toString('base64')}, legacy.token);
  const globalItem = await api('/api/v1/workspaces/' + slug + '/entries', 'POST', {job:'release-v2',run_id:'global-review',kind:'output',status:'needs_review',title:globalTitle,content:markdownText}, global.token);
  const longJob = 'delivery-v2/' + 'batch'.repeat(23);
  const pathItem = await api(global.http + '/workspaces/' + slug + '/entries', 'POST', {job:longJob,run_id:'path-task',kind:'task',status:'needs_review',title:pathTaskTitle,content:'请补充方案 A / B 的投入、风险与交付时间，并提交可追溯的验收结论。',assignee_type:'role',assignee_id:'scout',input_ids:[legacyItem.id]}, undefined, true);
  const storedPathTask = await api(global.http + '/workspaces/' + slug + '/entries/' + pathItem.id, 'GET', undefined, undefined, true);
  assert.equal(storedPathTask.kind, 'task');
  assert.equal(storedPathTask.assignee_type, 'role');
  assert.equal(storedPathTask.assignee_id, 'scout');
  assert((await api(global.http + '/workspaces/' + slug + '/entries', 'GET', undefined, undefined, true)).items.some(row => row.id === pathItem.id), 'Path HTTP task write and read');
  await refresh();
  await wait('document.querySelectorAll(".feed-row").length===3');
  const authors = await evaluate(`[...document.querySelectorAll('.feed-row .entry-identity')].map(n=>({name:n.querySelector('.entry-agent-name')?.textContent,kind:n.querySelector('.entry-author-kind')?.textContent,time:n.querySelector('time')?.dateTime,id:n.querySelector('.entry-record-id')?.textContent}))`);
  assert(authors.some(row => row.name === agentName && row.kind.includes('智能体')));
  assert(authors.some(row => row.name === 'scout' && row.kind === '角色'));
  assert(authors.every(row => row.name && !/null|undefined/.test(row.name) && !Number.isNaN(Date.parse(row.time)) && /^#\d+$/.test(row.id)), 'Compact identity retains author, machine-readable time and record ID');
  assert((await rowText(legacyTitle)).includes('1 个附件'), 'Attachment count shares the compact metadata row');
  assert((await rowText(pathTaskTitle)).includes('引用 1 条'), 'Evidence count shares the compact metadata row');
  await openEntry(globalTitle);
  const markdown = await evaluate(`(()=>{const n=document.querySelector('#details .markdown-body');return {text:n.textContent,heading:n.querySelector('h1')?.textContent,strong:n.querySelector('strong')?.textContent,em:n.querySelector('em')?.textContent,inlineCode:n.querySelector('p code')?.textContent,quote:n.querySelector('blockquote')?.textContent,nestedList:!!n.querySelector('ul ul'),orderedStart:n.querySelector('ol')?.start,language:n.querySelector('pre')?.dataset.language,links:[...n.querySelectorAll('a')].map(a=>a.href)};})()`);
  assert(plainText.split('\n').every(line => markdown.text.includes(line)), 'Raw HTML remains readable text inside the rendered Markdown body');
  assert.equal(markdown.heading, '交付核验清单');
  assert.equal(markdown.strong, '重点结论');
  assert.equal(markdown.em, '边界条件');
  assert.equal(markdown.inlineCode, 'const ready = true');
  assert(markdown.quote.includes('可追溯的引用') && markdown.nestedList, 'Quotes and nested lists render as semantic Markdown');
  assert.equal(markdown.orderedStart, 3, 'Ordered list preserves its starting number');
  assert.equal(markdown.language, 'js');
  assert.deepEqual(markdown.links, ['https://example.com/evidence?scope=relay'], 'Unsafe and protocol-relative Markdown URLs stay literal');
  await checkMarkdownLayout();
  const initiallyUnread = await api(project + '/entries/' + globalItem.id);
  assert.deepEqual(initiallyUnread.readers, [], 'Opening a detail never marks a member read');
  assert.deepEqual(initiallyUnread.unread_by.map(member => member.type + ':' + member.id), ['role:scout'], 'Only the non-author member is initially unread');
  await checkReadDetails(initiallyUnread);
  assert((await evaluate('document.querySelector("#details").textContent')).includes('智能体 · ' + agentName));
  await key('Escape');
  await wait('!document.querySelector("#detail").open');
  await pointerClick(`[...document.querySelectorAll('.feed-row')].find(n=>n.querySelector('.entry-title')?.textContent===${JSON.stringify(legacyTitle)}).querySelector('.entry-avatar')`, 'feed row opens details outside its title');
  await wait(`document.querySelector('#detail.entry-drawer')?.open && document.querySelector('#details h2')?.textContent===${JSON.stringify(legacyTitle)}`);
  assert.equal(await evaluate('document.querySelector("#details a[target=_blank]").rel'), 'noopener noreferrer');
  assert.equal(await evaluate('document.querySelector("#details .attachment-link").getAttribute("href")'), project + '/entries/' + legacyItem.id + '/file', 'Compact attachment summary retains the detail download link');
  // A real pointer on the drawer backdrop must dismiss it too.
  const drawerBox = await evaluate('(()=>{const r=document.querySelector("#detail").getBoundingClientRect();return {left:r.left,top:r.top}})()');
  assert(drawerBox.left > 5, 'Desktop drawer leaves a backdrop target');
  for (const type of ['mousePressed','mouseReleased']) await call('Input.dispatchMouseEvent', {type,x:2,y:Math.max(2,drawerBox.top + 10),button:'left',clickCount:1}, sessionId);
  await wait('!document.querySelector("#detail").open', 'drawer outside click');

  const manualOutputTitle = '设计交付：工作台新版交互已完成';
  await clickText('#workspace .top button', '新增动态');
  await wait('document.querySelector("#modal").open && !!document.querySelector("#modal [name=kind]")');
  assert.equal(await evaluate('document.querySelector("#modal [name=kind]").value'), 'output');
  for (const [name,value] of Object.entries({title:manualOutputTitle,role:'scout',job:'design-v2',content:'完成四套主题、命令面板与响应式工作台。\n交付说明：桌面与移动端共享清晰的记录层级，所有关键操作均可追溯。'})) await setField(`#modal [name="${name}"]`, value, name === 'role' ? 'change' : 'input');
  await submit('#modal form');
  await wait('!document.querySelector("#modal").open && document.querySelectorAll(".feed-row").length===4');
  const manualTaskTitle = '发布任务：核验移动端体验并提交结论';
  await clickText('#workspace .top button', '新增动态');
  await wait('document.querySelector("#modal").open && !!document.querySelector("#modal [name=kind]")');
  await setField('#modal [name="kind"]', 'task', 'change');
  assert.equal(await evaluate('document.querySelector("#modal [name=status]").value'), 'needs_review', 'Task defaults to review');
  assert.equal(await evaluate('document.querySelector("#modal [name=assignee]").required'), false, 'Task assignee is optional');
  assert.equal(await evaluate('document.querySelector("#modal [name=assignee]").checkValidity()'), true, 'Empty task assignee remains valid');
  assert((await evaluate('document.querySelector("#modal [name=assignee]").closest("label").textContent')).includes('指定接任务的人（可选）'));
  assert.equal(await evaluate('document.querySelector("#modal [name=assignee] option").textContent'), '不指定，允许成员自行领取');
  assert.deepEqual(new Set(await evaluate('[...document.querySelectorAll("#modal [name=assignee] option")].map(n=>n.value).filter(Boolean)')), new Set(members.filter(row => row.write_access).map(row => row.type + ':' + row.id)), 'Task choices are writable members only');
  for (const [name,value] of Object.entries({title:manualTaskTitle,role:'scout',assignee:'agent:' + agent.id,job:'release-v2',content:'请核验 320–1600px 布局与键盘操作。\n验收标准：无横向溢出；主题重载后保留；交班详情可安全阅读。\n完成后发布结论，并附上待跟进事项。'})) await setField(`#modal [name="${name}"]`, value, ['role','assignee'].includes(name) ? 'change' : 'input');
  await noOverflow('Task form at 1280px');
  await submit('#modal form');
  await wait('!document.querySelector("#modal").open && document.querySelectorAll(".feed-row").length===5');
  const backend = await api(project);
  const manualOutput = backend.items.find(row => row.title === manualOutputTitle), manualTask = backend.items.find(row => row.title === manualTaskTitle);
  assert(manualOutput && manualTask, 'UI output and task persisted');
  assert.equal(manualOutput.kind, 'output');
  assert.equal(manualOutput.role, 'scout');
  assert.equal(manualOutput.assignee_id, null);
  assert.equal(manualTask.kind, 'task');
  assert.equal(manualTask.status, 'needs_review');
  assert.equal(manualTask.role, 'scout');
  assert.equal(manualTask.assignee_type, 'agent');
  assert.equal(manualTask.assignee_id, agent.id);
  for (const entry of [manualTask, storedPathTask]) {
    assert.equal(entry.claimed_by_id, null, 'Publishing a designated task never auto-claims it');
    assert.equal(entry.claimed_at, null);
  }

  const openTaskTitle = '开放任务：自愿领取资料归档与交接';
  await clickText('#workspace .top button', '新增动态');
  await wait('document.querySelector("#modal").open && !!document.querySelector("#modal [name=kind]")');
  await setField('#modal [name="kind"]', 'task', 'change');
  for (const [name,value] of Object.entries({title:openTaskTitle,role:'scout',job:'open-claim-v2',content:'此任务不指定接任务的人；请可写成员自行领取并整理归档依据。'})) await setField(`#modal [name="${name}"]`, value, name === 'role' ? 'change' : 'input');
  assert.equal(await evaluate('document.querySelector("#modal [name=assignee]").value'), '');
  assert.equal(await evaluate('document.querySelector("#modal [name=assignee]").required'), false);
  await shot('task-form');
  await submit('#modal form');
  await wait('!document.querySelector("#modal").open && document.querySelectorAll(".feed-row").length===6');
  const openTask = (await api(project)).items.find(row => row.title === openTaskTitle);
  assert(openTask && openTask.assignee_type === null && openTask.assignee_id === null, 'UI publishes a task without a designated member');
  assert.equal(openTask.claimed_by_id, null, 'Unassigned task starts unclaimed');
  assert((await rowText(openTaskTitle)).includes('待领取'));
  await openEntry(openTaskTitle);
  assert((await evaluate('document.querySelector("#details").textContent')).includes('不指定，允许成员自行领取'));
  await key('Escape');
  await wait('!document.querySelector("#detail").open');
  const selfClaim = await api(global.http + '/workspaces/' + slug + '/entries/' + openTask.id + '/claim', 'POST', {}, undefined, true);
  assert.equal(selfClaim.claimed_by_type, 'agent');
  assert.equal(selfClaim.claimed_by_id, agent.id, 'Path authorization supplies the real self identity');
  assert.equal(selfClaim.claimed_by_name, agentName);
  assert.equal(selfClaim.claim_source, 'self');
  const repeatedSelfClaim = await api(global.http + '/entries/' + openTask.id + '/claim?workspace=' + slug, 'POST', {}, undefined, true);
  assert.equal(repeatedSelfClaim.claimed_at, selfClaim.claimed_at, 'Implicit workspace self-claim is idempotent');
  assert.equal(repeatedSelfClaim.claim_source, 'self');
  await apiStatus(legacy.http + '/entries/' + openTask.id + '/claim', 'POST', {}, 409, undefined, true);
  await refresh();
  assert((await rowText(openTaskTitle)).includes('已领取 · ' + agentName), 'Refresh updates the feed with the actual claimant');
  await openEntry(openTaskTitle);
  await claimDetail(selfClaim, agentName);
  await key('Escape');
  await wait('!document.querySelector("#detail").open');

  // A designated task accepts only its member; publishing did not grant the author a claim.
  await apiStatus(global.http + '/workspaces/' + slug + '/entries/' + pathItem.id + '/claim', 'POST', {}, 403, undefined, true);
  assert.equal((await api(project + '/entries/' + pathItem.id)).claimed_by_id, null);
  const roleClaim = await api(legacy.http + '/entries/' + pathItem.id + '/claim', 'POST', {}, undefined, true);
  assert.equal(roleClaim.claimed_by_type, 'role');
  assert.equal(roleClaim.claimed_by_id, 'scout');
  assert.equal(roleClaim.claimed_by_name, '研究与交付');
  assert.equal(roleClaim.claim_source, 'self');
  await refresh();
  assert((await rowText(pathTaskTitle)).includes('已领取 · 研究与交付'));
  await openEntry(pathTaskTitle);
  await claimDetail(roleClaim, '研究与交付');
  await clickText('#details .evidence button', '#' + legacyItem.id);
  await wait(`document.querySelector('#details h2')?.textContent===${JSON.stringify(legacyTitle)}`);
  assert((await evaluate('document.querySelector("#details .attachment-link").textContent')).includes('evidence.txt'), 'Evidence navigation opens the cited entry with its attachment');
  await key('Escape');
  await wait('!document.querySelector("#detail").open');

  // Admin records a member's claim explicitly; designated identity cannot be changed.
  assert((await rowText(manualTaskTitle)).includes('待领取'));
  assert((await rowText(manualTaskTitle)).includes('指定'));
  await apiStatus(project + '/entries/' + manualTask.id + '/claim', 'POST', {claimant_type:'role',claimant_id:'scout'}, 403);
  assert.equal((await api(project + '/entries/' + manualTask.id)).claimed_by_id, null, 'Admin cannot register a different designated member');
  await openEntry(manualTaskTitle);
  await clickText('#details button', '登记领取');
  await wait('document.querySelector("#modal").open && !!document.querySelector("#modal select[name=claimant]")');
  assert.deepEqual(await evaluate('[...document.querySelectorAll("#modal [name=claimant] option")].map(n=>n.value).filter(Boolean)'), ['agent:' + agent.id], 'Designated task offers only its writable designated member');
  const memberPreview = await evaluate('document.querySelector("#modal .member-preview").textContent');
  assert(memberPreview.includes(agentDescription) && memberPreview.includes(agentDuties), 'Claimant preview includes profile and project duties');
  assert.equal(await evaluate('document.querySelectorAll("#modal .member-preview em,#modal .member-preview p strong").length'), 0, 'Claimant preview is plain text');
  await setField('#modal [name="claimant"]', 'agent:' + agent.id, 'change');
  await clickText('#modal button', '确认登记领取');
  await wait(`!document.querySelector('#modal').open && document.querySelector('#detail').open && document.querySelector('#details h2')?.textContent===${JSON.stringify(manualTaskTitle)}`);
  const adminClaim = await api(project + '/entries/' + manualTask.id);
  assert.equal(adminClaim.claimed_by_type, 'agent');
  assert.equal(adminClaim.claimed_by_id, agent.id);
  assert.equal(adminClaim.claimed_by_name, agentName);
  assert.equal(adminClaim.claim_source, 'admin');
  await claimDetail(adminClaim, agentName);
  await apiStatus(project + '/entries/' + manualTask.id + '/claim', 'POST', {claimant_type:'role',claimant_id:'scout'}, 409);
  assert.equal((await api(project + '/entries/' + manualTask.id)).claimed_by_id, agent.id, 'Admin cannot replace the designated claimant');
  await key('Escape');
  await wait('!document.querySelector("#detail").open');

  await filter('task');
  assert.deepEqual(new Set(await shown()), new Set([manualTaskTitle,pathTaskTitle,openTaskTitle]));
  await filter('output', 'result');
  assert.deepEqual(new Set(await shown()), new Set([legacyTitle,manualOutputTitle]));
  await filter('', 'needs_review');
  assert.equal((await shown()).length, 4);
  for (const query of [agentName,agent.id]) {
    await filter('task', '', query);
    // Open task is authored by scout and has no assignee: its match proves claimant search.
    assert.deepEqual(new Set(await shown()), new Set([manualTaskTitle,pathTaskTitle,openTaskTitle]), 'Search actual claimant, assignee and global author: ' + query);
  }
  await filter('task', '', '研究与交付');
  assert.deepEqual(await shown(), [pathTaskTitle], 'Search role assignee display name');
  await filter('output', '', agentName);
  assert.deepEqual(await shown(), [globalTitle], 'Search global author');
  await filter('', 'failed');
  assert.deepEqual(await shown(), []);
  await filter();

  const reviewBefore = (await api(project)).review_count;
  assert.equal(reviewBefore, 4);
  await openEntry(manualTaskTitle);
  await shot('task-drawer');
  await clickText('#details button', '确认签收此交班');
  await wait('document.querySelector("#detail").open && [...document.querySelectorAll("#details button")].some(n=>n.textContent.trim()==="撤销签收")');
  assert.equal((await api(project)).review_count, reviewBefore - 1, 'Review count decreases on receipt');
  const confirmed = await api(project + '/entries/' + manualTask.id);
  assert(confirmed.confirmed_at);
  assert.equal(confirmed.status, 'needs_review', 'Receipt preserves the original state');
  await key('Escape');
  await filter('', 'confirmed');
  assert.deepEqual(await shown(), [manualTaskTitle]);
  await openEntry(manualTaskTitle);
  await clickText('#details button', '撤销签收');
  await wait('[...document.querySelectorAll("#details button")].some(n=>n.textContent.trim()==="确认签收此交班")');
  assert.equal((await api(project)).review_count, reviewBefore, 'Review count restores after undo');
  assert.equal((await api(project + '/entries/' + manualTask.id)).confirmed_at, null);
  await key('Escape');
  await filter();
  await wait('document.querySelector(".stats .stat:last-child [data-count-target]")?.textContent==="4"');

  // Use real MCP read rows, including an explicitly marked author and a former member.
  const readerName = '历史读者' + 'LongReader'.repeat(3) + '<img src=x onerror="window.__relayUnsafe=true">';
  const unreadName = '未读协作员' + '交接证据与验收记录'.repeat(8) + '<b>纯文本</b>';
  assert(readerName.length <= 90 && unreadName.length <= 90, 'Long-name fixtures fit the public API limits');
  const historicalReader = await api('/admin/agents', 'POST', {slug:'read-history-' + suffix,name:readerName});
  await api(project + '/agents/' + historicalReader.id, 'PUT', {permissions:['entries:read'],duties:'Browser read-state fixture'});
  const readKey = await api('/admin/agents/' + historicalReader.id + '/key', 'POST', {});
  secrets.push(readKey.token);
  assert.deepEqual(await mcpTool(readKey.token, 'mark_read', {entry_ids:[globalItem.id],workspace:slug}), {project:slug,read_ids:[globalItem.id]});
  await mcpTool(legacy.token, 'mark_read', {entry_ids:[globalItem.id],workspace:slug});
  await mcpTool(global.token, 'mark_read', {entry_ids:[globalItem.id],workspace:slug});
  await api(project + '/agents/' + historicalReader.id, 'DELETE', {});
  const unreadAgent = await api('/admin/agents', 'POST', {slug:'unread-browser-' + suffix,name:unreadName});
  await api(project + '/agents/' + unreadAgent.id, 'PUT', {permissions:['entries:read'],duties:'Browser unread-state fixture'});
  const readReceiptDetail = await api(project + '/entries/' + globalItem.id);
  assert.deepEqual(new Set(readReceiptDetail.readers.map(member => member.type + ':' + member.id)), new Set(['role:scout','agent:' + historicalReader.id]), 'Readers retain the former member and exclude the explicitly marked author');
  assert.equal(readReceiptDetail.readers.find(member => member.id === historicalReader.id)?.name, readerName, 'Historical read records resolve the current display name');
  assert.deepEqual(readReceiptDetail.unread_by.map(member => member.type + ':' + member.id), ['agent:' + unreadAgent.id], 'A newly bound read-only member appears as unread');
  await refresh();
  await openEntry(globalTitle);
  await checkReadDetails(readReceiptDetail, {wrapped:true});
  await key('Escape');
  await wait('!document.querySelector("#detail").open');

  // A missing historical identity cannot be created through the public API. Alter
  // only names in one real response to exercise null fallbacks without changing DB rows.
  const fallbackDetail = {...readReceiptDetail,readers:readReceiptDetail.readers.map(member => ({...member,name:null})),unread_by:readReceiptDetail.unread_by.map(member => ({...member,name:null}))};
  await evaluate(`(async()=>{const realApi=api;try{api=async(path,...args)=>{const value=await realApi(path,...args);return path===${JSON.stringify(project + '/entries/' + globalItem.id)}?{...value,readers:value.readers.map(member=>({...member,name:null})),unread_by:value.unread_by.map(member=>({...member,name:null}))}:value;};await detail(${JSON.stringify(globalItem.id)},${JSON.stringify(slug)});}finally{api=realApi;}return true;})()`);
  await checkReadDetails(fallbackDetail);
  await key('Escape');
  await wait('!document.querySelector("#detail").open');

  // All four theme controls must persist through a full document reload.
  for (const theme of ['cyan','amber','light','violet']) {
    await click(`#theme-switcher [data-theme="${theme}"]`);
    assert.equal(await evaluate('document.documentElement.dataset.theme'), theme);
    assert.equal(await evaluate('localStorage.getItem("relay-theme")'), theme);
    assert.equal(await evaluate(`document.querySelector('#theme-switcher [data-theme="${theme}"]').getAttribute('aria-pressed')`), 'true');
    const beforeNavigation = documentNavigation;
    await call('Page.reload', {}, sessionId);
    const reloadDeadline = Date.now() + 15000;
    while (documentNavigation === beforeNavigation) {
      if (Date.now() > reloadDeadline) throw new Error('Document reload did not navigate');
      await delay(50);
    }
    await workspaceReady(projectName);
    assert.equal(await evaluate('document.documentElement.dataset.theme'), theme, 'Theme survives reload: ' + theme);
    assert.equal(await evaluate('localStorage.getItem("relay-theme")'), theme);
    for (const width of [320,390,768,1280,1600]) {
      await viewport(width, width < 768 ? 900 : 1000);
      await noOverflow('Compact workspace ' + theme + ' ' + width + 'px');
      await checkSearchLayout();
      await checkFeedLayout(manualOutputTitle);
      assert.equal(await evaluate(`[...document.querySelectorAll('.entry-job')].some(n=>n.textContent===${JSON.stringify(longJob)})`), true, 'Long batch metadata remains available without truncating its text');
      await openEntry(globalTitle);
      await noOverflow('Markdown drawer ' + theme + ' ' + width + 'px');
      await checkMarkdownLayout();
      await checkReadDetails(readReceiptDetail, {wrapped:true,matrix:true});
      if (theme === 'violet' && [320,1600].includes(width)) {
        await evaluate('(()=>{document.querySelector("#details").scrollTo({top:0,left:0,behavior:"instant"});return true;})()');
        await shot(width === 320 ? 'readers-mobile' : 'readers-desktop');
      }
      await key('Escape');
      await wait('!document.querySelector("#detail").open');
    }
  }
  await viewport(1600, 1000);
  await checkSearchLayout();
  await shot('desktop-violet');
  await click('#theme-switcher [data-theme="light"]');
  await checkSearchLayout();
  await shot('desktop-light');
  await click('#theme-switcher [data-theme="violet"]');
  await viewport(1280);

  await key('k', 2);
  await wait('document.querySelector("#command").open && document.activeElement.id==="command-input"');
  const firstCommand = await evaluate('document.querySelector("#command-input").getAttribute("aria-activedescendant")');
  await key('ArrowDown');
  assert.notEqual(await evaluate('document.querySelector("#command-input").getAttribute("aria-activedescendant")'), firstCommand);
  await key('ArrowUp');
  assert.equal(await evaluate('document.querySelector("#command-input").getAttribute("aria-activedescendant")'), firstCommand);
  await setField('#command-input', '新增项目动态');
  await wait('document.querySelectorAll("#command-list [role=option]").length===1');
  await key('Enter');
  await wait('!document.querySelector("#command").open && document.querySelector("#modal").open && !!document.querySelector("#modal [name=kind]")', 'Enter executes command');
  await key('Escape');
  await wait('!document.querySelector("#modal").open');
  await key('k', 2);
  await wait('document.querySelector("#command").open');
  await key('Escape');
  await wait('!document.querySelector("#command").open');

  for (const width of [320,390,768,1280,1600]) {
    await viewport(width, width === 390 ? 844 : width < 768 ? 900 : 1000);
    await noOverflow('Workspace ' + width + 'px');
    await checkSearchLayout();
    if (width < 1024) {
      await click('#mobile-menu');
      await wait('document.body.dataset.sidebarOpen==="true"');
      assert.equal(await evaluate('document.querySelector("#mobile-menu").getAttribute("aria-expanded")'), 'true');
      assert.equal(await evaluate('document.querySelector("#sidebar").inert'), false);
      await noOverflow('Open mobile navigation ' + width + 'px');
      await key('Escape');
      await wait('document.body.dataset.sidebarOpen==="false"');
      await click('#mobile-menu');
      await click('#mobile-close');
      await wait('document.body.dataset.sidebarOpen==="false"');
      await click('#mobile-menu');
      await click('#mobile-backdrop');
      await wait('document.body.dataset.sidebarOpen==="false"');
      await click('#mobile-menu');
      await click(`#projects [data-project="${slug}"]`);
      await workspaceReady(projectName);
      assert.equal(await evaluate('document.body.dataset.sidebarOpen'), 'false', 'Selecting a mobile project closes navigation');
    }
    await openEntry(manualTaskTitle);
    await noOverflow('Task drawer ' + width + 'px');
    await key('Escape');
    await wait('!document.querySelector("#detail").open');
    await clickText('#workspace .top button', '新增动态');
    await wait('document.querySelector("#modal").open && !!document.querySelector("#modal [name=kind]")');
    await setField('#modal [name="kind"]', 'task', 'change');
    await noOverflow('Task modal ' + width + 'px');
    await key('Escape');
    await wait('!document.querySelector("#modal").open');
    if (width === 390) await shot('mobile-violet');
  }

  // Destructive confirmations use the app modal; cancellation and restoration preserve history.
  await viewport(1280);
  await clickText('#workspace .role button', '删除角色');
  await wait('document.querySelector("#modal").open && document.querySelector("#modal-title").textContent.includes("删除")');
  await clickText('#modal button', '取消');
  assert.equal((await api(project)).roles.length, 1);
  await clickText('#workspace .role button', '删除角色');
  await clickText('#modal button', '移入回收站');
  await wait('!document.querySelector("#modal").open && document.querySelectorAll("#workspace .role").length===0');
  assert.equal((await api(project)).items.length, 6);
  await click('#workspace .trash summary');
  await clickText('#workspace .trash button', '恢复 研究与交付');
  await wait('document.querySelectorAll("#workspace .role").length===1');
  await clickText('#workspace .top button', '删除项目');
  await wait('document.querySelector("#modal").open');
  await clickText('#modal button', '取消');
  await workspaceReady(projectName);
  await clickText('#workspace .top button', '删除项目');
  await clickText('#modal button', '移入回收站');
  await wait(`!document.querySelector('#projects [data-project="${slug}"]') && !!document.querySelector('#project-trash')`);
  await click('#project-trash summary');
  await clickText('#project-trash button', '恢复 ' + projectName);
  await workspaceReady(projectName);
  assert.equal((await api(project)).items.length, 6, 'Archive/restore preserves the complete feed');
  assert.equal((await api(project + '/entries/' + legacyItem.id)).kind, 'output');
  assert.equal((await api(project + '/entries/' + globalItem.id)).agent_id, agent.id);
  const restoredEmptyDetail = await api(project + '/entries/' + manualOutput.id);
  assert.deepEqual(restoredEmptyDetail.readers, [], 'Unmarked output has no explicit non-author readers');
  assert.deepEqual(restoredEmptyDetail.unread_by, [], 'Restored project has only the output author as an active member');
  await openEntry(manualOutputTitle);
  await checkReadDetails(restoredEmptyDetail);
  await key('Escape');
  await wait('!document.querySelector("#detail").open');
  const restoredReadDetail = await api(project + '/entries/' + globalItem.id);
  assert.deepEqual(restoredReadDetail.readers, readReceiptDetail.readers, 'Archiving and restoring retain historical readers and their first read times');
  assert.deepEqual(restoredReadDetail.unread_by, [], 'Revoked bindings no longer appear in unread members');
  await openEntry(globalTitle);
  await checkReadDetails(restoredReadDetail);
  await key('Escape');
  await wait('!document.querySelector("#detail").open');
  await click('#logout');
  await wait('!document.querySelector("#gate").hidden && document.querySelector("#desk").hidden');
  await delay(100);
  assert.deepEqual(errors, [], 'Browser errors');
  assert.deepEqual(external, [], 'External requests');
  assert.deepEqual(httpErrors, [], 'Unexpected HTTP errors (initial login 401 and asserted claim conflicts only)');
  assert([...expectedHttpErrors.values()].every(count => count === 0), 'Every expected claim rejection was observed');
  if (screenshotDir) assert.equal(screenshots.length, 7, 'Keep five existing captures and two read-state detail captures for visual review');
  assert.equal(feedLayouts.length, 20, 'Compact feed covers four themes at all five widths');
  assert.equal(markdownLayouts.length, 21, 'Markdown safety and readability cover the initial drawer plus the full theme/width matrix');
  assert.equal(readLayouts.length, 20, 'Read/unread metadata covers four themes at all five widths');
  console.log('PASS: real UI login/project/role/identity/credentials/binding; safe member descriptions/duties and role-description editing; cookie-free path HTTP discovery, members and task read/write/self-claim; optional designated task publishing without auto-claim; designated claimant 403 and existing claimant 409; idempotent self-claim; admin claim registration UI and persisted claimant/source/time; kind/status/assignee/claimant filters; review/undo counts; four persistent themes; compact row height/padding/spacing, complete author/time and non-overlapping long metadata; attachment/evidence counts and detail navigation; safe semantic Markdown, readable typography/contrast and locally scrolling code across 4 themes x 320/390/768/1280/1600px; real MCP readers/time, historical readers and author exclusion; safe long read/unread names and wrapping across the full theme/width matrix; missing-name ID fallbacks and empty-list hiding; command keyboard; drawer dismissal; custom archive/cancel/restore; browser errors=[]; external requests=[]; unexpected HTTP errors=[]');
  console.log('Compact feed layouts: ' + JSON.stringify(feedLayouts));
  console.log('Markdown layouts: ' + JSON.stringify(markdownLayouts));
  console.log('Read/unread layouts: ' + JSON.stringify(readLayouts));
  console.log('Search icon spacing: ' + JSON.stringify(searchLayouts));
  if (screenshots.length) console.log('Screenshots: ' + screenshots.join(', '));
} catch (error) {
  // An assertion involving a credential must never print the credential in its diagnostic.
  console.error(redact(error.stack || error.message || error));
  process.exitCode = 1;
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
  // The checked target is the exact profile created above, never the application or database.
  await rm(actual, {recursive:true, force:true, maxRetries:10, retryDelay:100});
}
