'use strict';
const $=id=>document.getElementById(id), root=$('workspace'), dlg=$('detail');
const states={result:'有产出',no_change:'无变化',failed:'失败',needs_review:'待你确认'};
let project=null, generation=0, dialogTrigger=null, page='workspace';
const viewState=Object.create(null);
const date=s=>s?new Date(s).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}):'从未交班';
function el(tag,text=null,cls=null){const n=document.createElement(tag);if(text!==null)n.textContent=text;if(cls)n.className=cls;return n;}
function button(text,fn,cls='quiet'){const n=el('button',text,cls);n.type='button';n.onclick=()=>action(n,fn);return n;}
function inform(text='',bad=false){const n=$('notice');n.textContent=text;n.hidden=!text;n.classList.toggle('err',bad);}
async function api(path,method='GET',data){
  const opt={method,credentials:'same-origin',headers:{}};
  if(data!==undefined){opt.body=JSON.stringify(data);opt.headers['Content-Type']='application/json';}
  let r;
  try{r=await fetch(path,opt);}catch{throw new Error('网络连接失败，请检查服务后重试。');}
  let result;
  try{result=await r.json();}catch{throw new Error(`服务暂时无法读取响应（HTTP ${r.status}），请稍后重试。`);}
  if(!r.ok){const error=new Error(result.error||`请求失败（HTTP ${r.status}）`);error.status=r.status;throw error;}
  return result;
}
function auth(ok){
  $('gate').hidden=ok;$('desk').hidden=!ok;$('logout').hidden=!ok;
  if(!ok){generation++;project=null;page='workspace';root.replaceChildren();$('projects').replaceChildren();$('agents-link').setAttribute('aria-current','false');$('new-project').parentElement.querySelector('#project-trash')?.remove();if(dlg.open)dlg.close();}
}
async function action(node,fn){node.disabled=true;inform();try{await fn();}catch(e){if(e.status===401&&node.dataset.login!=='yes')auth(false);inform(e.message,true);}finally{node.disabled=false;}}
function submit(form,fn,login=false){form.addEventListener('submit',e=>{e.preventDefault();const b=form.querySelector('button');if(login)b.dataset.login='yes';const fields=new FormData(form);action(b,()=>fn(fields));});}
function pill(value){return el('span',states[value]||'未交班','pill '+(value||''));}
function author(x){return x.agent_id?`智能体 · ${x.agent_name||x.agent_id}`:x.role;}
function card(title){const n=el('section',null,'card');n.append(el('h2',title));return n;}
function code(text){return el('pre',text);}
function dialog(title,children){dialogTrigger=document.activeElement;$('detail-label').textContent=title;$('details').replaceChildren(...children);if(!dlg.open)dlg.showModal();}
$('detail').addEventListener('close',()=>{$('details').replaceChildren();if(dialogTrigger?.isConnected)dialogTrigger.focus();dialogTrigger=null;});
function base(p=project){return '/admin/projects/'+encodeURIComponent(p);}
function validLink(s){try{const u=new URL(s);return ['https:','http:'].includes(u.protocol)?u.href:null;}catch{return null;}}
async function copyText(text){
  if(navigator.clipboard?.writeText){await navigator.clipboard.writeText(text);return;}
  const area=el('textarea');area.value=text;area.setAttribute('readonly','');area.style.position='fixed';area.style.opacity='0';document.body.append(area);area.select();
  const ok=document.execCommand('copy');area.remove();if(!ok)throw new Error('复制不可用，请选中文本后手动复制。');
}
async function detail(id,p=project){
  const x=await api(base(p)+'/entries/'+id);if(project!==p)return;
  const line=el('p',`${date(x.created_at)} · ${author(x)} · ${x.job} / ${x.run_id}`,'meta');
  const parts=[el('h2',x.title),pill(x.status),line,code(x.content||'没有正文')];
  parts.push(button('复制正文',async()=>{try{await copyText(x.content||'');$('detail-copy-status').textContent='正文已复制。';}catch(e){$('detail-copy-status').textContent=e.message;}},'quiet'));
  const feedback=el('span','','copy-status');feedback.id='detail-copy-status';feedback.setAttribute('aria-live','polite');parts.push(feedback);
  if(x.source_url&&validLink(x.source_url)){const a=el('a','打开原始来源');a.href=validLink(x.source_url);a.target='_blank';a.rel='noopener noreferrer';const q=el('p');q.append(a);parts.push(q);}
  const inputIds=x.input_ids||[];
  if(inputIds.length){const e=el('div',null,'evidence');e.append(el('span','引用：'));for(const k of inputIds)e.append(button('#'+k,()=>detail(k,p)));parts.push(e);}
  if(x.file_name){const a=el('a','下载附件 · '+x.file_name);a.href=base(p)+'/entries/'+x.id+'/file';const q=el('p');q.append(a);parts.push(q);}
  dialog('交班详情  #'+x.id,parts);
}
function permissionDependencies(fieldset){
  const controls=Object.fromEntries([...fieldset.querySelectorAll('input[name="permission"]')].map(input=>[input.value,input]));
  controls['entries:write'].addEventListener('change',()=>{if(controls['entries:write'].checked)controls['entries:read'].checked=true;else controls['attachments:write'].checked=false;});
  controls['attachments:read'].addEventListener('change',()=>{if(controls['attachments:read'].checked)controls['entries:read'].checked=true;});
  controls['attachments:write'].addEventListener('change',()=>{if(controls['attachments:write'].checked){controls['entries:write'].checked=true;controls['entries:read'].checked=true;}});
  controls['entries:read'].addEventListener('change',()=>{if(!controls['entries:read'].checked){controls['entries:write'].checked=false;controls['attachments:read'].checked=false;controls['attachments:write'].checked=false;}});
}
function permissionForm(p,binding,revoked=false){
  const form=el('form',null,'binding-form'),duty=el('label','职责说明');
  const text=el('textarea');text.name='duties';text.maxLength=2400;text.value=binding.duties||'';duty.append(text);
  const fieldset=el('fieldset',null,'permission-grid');fieldset.append(el('legend','最小必要权限'));
  const options=[['读取成果','entries:read'],['发布成果','entries:write'],['读取附件','attachments:read'],['上传附件','attachments:write']];
  for(const [label,value] of options){const wrap=el('label',null,'inline permission-option'),check=el('input');check.type='checkbox';check.name='permission';check.value=value;check.checked=(binding.permissions||[]).includes(value);wrap.append(check,document.createTextNode(label));fieldset.append(wrap);}
  permissionDependencies(fieldset);
  const save=el('button',revoked?'保存并恢复绑定':'保存绑定');save.className='primary';form.append(duty,fieldset,save);
  form.addEventListener('submit',e=>{e.preventDefault();action(save,async()=>{const values=new FormData(form);await api(base(p)+'/agents/'+encodeURIComponent(binding.agent_id),'PUT',{duties:values.get('duties'),permissions:values.getAll('permission')});await show(p);inform(revoked?'绑定已恢复。':'绑定权限已更新。');});});
  return form;
}
function workspaceAgentsCard(p,bindings,agents){
  const pane=card('智能体与空间权限'),assigned=new Set(bindings.map(x=>x.agent_id));
  if(!bindings.length)pane.append(el('p','此空间尚无全局智能体绑定。身份登记本身不会授予访问权限。','empty'));
  for(const b of bindings){
    const row=el('div',null,'binding-row'),head=el('div',null,'split'),name=el('strong',`${b.name||b.slug||b.agent_id} · ${b.slug||b.agent_id}`);
    const revoked=Boolean(b.revoked_at),disabled=Boolean(b.disabled_at);
    head.append(name,el('span',revoked?'已撤销':disabled?'身份已停用':'已绑定','pill '+(revoked||disabled?'':'result')));row.append(head);
    row.append(el('p',b.duties||'未填写职责','meta'),el('p',`权限：${(b.permissions||[]).join('、')||'无'}`,'meta'));
    if(!disabled){const editor=el('details');editor.append(el('summary',revoked?'恢复或编辑绑定':'编辑职责与权限'),permissionForm(p,b,revoked));row.append(editor);}
    if(!revoked)row.append(button('撤销此空间绑定',async()=>{if(!confirm(`撤销「${b.name||b.slug}」在此空间的访问？历史成果会保留。`))return;await api(base(p)+'/agents/'+encodeURIComponent(b.agent_id),'DELETE',{});await show(p);inform('空间绑定已撤销。');},'quiet danger'));
    pane.append(row);
  }
  const available=agents.filter(a=>!a.disabled_at&&!assigned.has(a.id));
  const form=el('form',null,'binding-form new-binding'),who=el('label','添加已登记智能体'),select=el('select');select.name='agent_id';select.required=true;
  const empty=el('option',available.length?'选择智能体':'没有可绑定的启用身份');empty.value='';empty.disabled=true;empty.selected=true;select.append(empty);
  for(const a of available){const opt=el('option',`${a.name} · ${a.slug}`);opt.value=a.id;select.append(opt);}who.append(select);
  const duties=el('label','职责说明'),description=el('textarea');description.name='duties';description.maxLength=2400;description.placeholder='描述此智能体在当前空间中的职责';duties.append(description);
  const fieldset=el('fieldset',null,'permission-grid');fieldset.append(el('legend','最小必要权限'));
  for(const [label,value] of [['读取成果','entries:read'],['发布成果','entries:write'],['读取附件','attachments:read'],['上传附件','attachments:write']]){const wrap=el('label',null,'inline permission-option'),check=el('input');check.type='checkbox';check.name='permission';check.value=value;wrap.append(check,document.createTextNode(label));fieldset.append(wrap);}
  permissionDependencies(fieldset);
  const add=el('button',available.length?'创建空间绑定':'暂无可添加的智能体');add.className='primary';add.disabled=!available.length;form.append(who,duties,fieldset,add);
  form.addEventListener('submit',e=>{e.preventDefault();action(add,async()=>{const values=new FormData(form);await api(base(p)+'/agents/'+encodeURIComponent(values.get('agent_id')),'PUT',{duties:values.get('duties'),permissions:values.getAll('permission')});await show(p);inform('空间绑定已创建。');});});
  const details=el('details');details.append(el('summary','＋ 添加智能体绑定'),form);pane.append(details);return pane;
}
function credentialDialog(key){
  const apiText=key.api_url+'\nAuthorization: Bearer '+key.token,mcpText=key.mcp_url+'\nAuthorization: Bearer '+key.token,copyStatus=el('p','','copy-status');copyStatus.setAttribute('aria-live','polite');
  dialog('全局密钥 · 仅此一次显示',[el('p','请立即保存此密钥。页面关闭后无法再次读取；轮换会使之前的全局密钥立即失效。'),el('strong','HTTP API'),code(apiText),button('复制 HTTP API',async()=>{try{await copyText(apiText);copyStatus.textContent='HTTP API 配置已复制。';}catch(e){copyStatus.textContent=e.message;}}),el('strong','MCP · 带请求头'),code(mcpText),button('复制 MCP 配置',async()=>{try{await copyText(mcpText);copyStatus.textContent='MCP 配置已复制。';}catch(e){copyStatus.textContent=e.message;}}),copyStatus]);
}
async function showAgents(agentId=null){
  const mine=++generation;page='agents';$('agents-link').setAttribute('aria-current','true');for(const b of $('projects').children)b.setAttribute('aria-current','false');root.setAttribute('aria-busy','true');root.replaceChildren(card('正在载入智能体目录'));
  try{
    const {agents}=await api('/admin/agents');const detail=agentId?await api('/admin/agents/'+encodeURIComponent(agentId)):null;if(mine!==generation)return;
    const top=el('div',null,'top'),heading=el('div');heading.append(el('p','GLOBAL / AGENTS','eyebrow'),el('h1',detail?detail.agent.name:'全局智能体目录'),el('p','身份只登记一次；必须逐空间绑定最小权限后才能访问数据。','sub'));
    const controls=el('div',null,'actions');controls.append(button('返回工作空间',()=>project?show(project):load()));top.append(heading,controls);
    const columns=el('div',null,'columns'),left=el('div',null,'stack'),right=el('div',null,'stack'),directory=card(`已登记身份 · ${agents.length}`);
    if(!agents.length)directory.append(el('p','尚未登记全局智能体。','empty'));
    for(const a of agents){const row=el('div',null,'agent-row'),line=el('div',null,'split');line.append(button(a.name,()=>showAgents(a.id),''),el('span',a.disabled_at?'已停用':'启用','pill '+(a.disabled_at?'':'result')));row.append(line,el('p',`${a.slug} · ${a.id}`,'meta'),el('p',a.key_expires_at?`密钥有效期至 ${date(a.key_expires_at)}`:'尚无有效密钥','meta'));directory.append(row);}
    left.append(directory);
    const create=card('登记新身份'),form=el('form'),slugField=input('全局标识','slug','researcher'),nameField=input('显示名称','name','情报研究员'),desc=el('label','简介'),descInput=el('textarea');descInput.name='description';descInput.maxLength=1200;desc.append(descInput);slugField.querySelector('input').pattern='[a-z0-9][a-z0-9-]{0,47}';slugField.querySelector('input').title='仅使用小写字母、数字和连字符，且以字母或数字开头。';nameField.querySelector('input').maxLength=90;const createButton=el('button','登记智能体');createButton.className='primary';form.append(slugField,nameField,desc,createButton);
    submit(form,async values=>{const result=await api('/admin/agents','POST',{slug:values.get('slug'),name:values.get('name'),description:values.get('description')});await showAgents(result.id);inform('智能体已登记；请在需要访问的空间单独配置绑定。');});create.append(form);right.append(create);
    if(detail){
      const a=detail.agent,cardDetail=card('身份管理'),activeKey=detail.keys.find(k=>!k.revoked),status=el('p',a.disabled_at?'身份已停用':activeKey?`身份已启用 · 密钥到期 ${date(activeKey.expires_at)}`:'身份已启用 · 尚无有效密钥','sub');
      cardDetail.append(el('p',`${a.slug} · ${a.id}`,'meta'),el('p',a.description||'未填写简介','sub'),status);
      const issueForm=el('form',null,'issue-form'),expires=el('label','密钥有效期（天）'),days=el('select');days.name='expires_in_days';for(const value of [30,90,180,365]){const opt=el('option',String(value));opt.value=String(value);if(value===90)opt.selected=true;days.append(opt);}expires.append(days);const issue=el('button',a.disabled_at?'启用身份后签发密钥':activeKey?'轮换并签发新密钥':'签发全局密钥');issue.className='primary';issue.disabled=Boolean(a.disabled_at);issueForm.append(expires,issue);issueForm.addEventListener('submit',e=>{e.preventDefault();action(issue,async()=>{if(activeKey&&!confirm('轮换密钥会立即撤销旧密钥，是否继续？'))return;const value=await api('/admin/agents/'+encodeURIComponent(a.id)+'/key','POST',{expires_in_days:Number(days.value)});credentialDialog(value);await showAgents(a.id);});});cardDetail.append(issueForm);
      const actions=el('div',null,'actions');actions.append(button(a.disabled_at?'启用身份':'停用身份',async()=>{const operation=a.disabled_at?'enable':'disable';if(operation==='disable'&&!confirm('停用会立即撤销当前密钥，但保留空间绑定。继续？'))return;await api('/admin/agents/'+encodeURIComponent(a.id)+'/'+operation,'POST',{});await showAgents(a.id);inform(operation==='disable'?'智能体已停用。':'智能体已启用；需重新签发密钥。');},a.disabled_at?'primary':'quiet danger'));if(activeKey)actions.append(button('全局撤销密钥',async()=>{if(!confirm('立即撤销此智能体的全局密钥？'))return;await api('/admin/agents/'+encodeURIComponent(a.id)+'/revoke','POST',{});await showAgents(a.id);inform('全局密钥已撤销。');},'quiet danger'));cardDetail.append(actions);
      const bindings=card('工作空间绑定');if(!detail.bindings.length)bindings.append(el('p','尚未绑定任何空间。','empty'));for(const b of detail.bindings){const row=el('div',null,'binding-row');row.append(el('strong',`${b.project} · ${b.revoked_at?'已撤销':'已绑定'}`),el('p',b.duties||'未填写职责','meta'),el('p',`权限：${b.permissions.join('、')||'无'}`,'meta'),button('在此空间管理',()=>show(b.project)));bindings.append(row);}
      const events=card('最近管理事件');for(const event of detail.events.slice(0,8))events.append(el('p',`${event.action} · ${event.project||'全局'} · ${date(event.created_at)}`,'meta'));
      right.append(cardDetail,bindings,events);
    }
    columns.append(left,right);root.replaceChildren(top,columns);
  }catch(e){if(mine!==generation)return;const failed=card('暂时无法载入智能体目录');failed.append(el('p','连接遇到问题，请检查服务后重试。','sub'),button('重试',()=>showAgents(agentId),'primary'));root.replaceChildren(failed);throw e;}
  finally{if(mine===generation)root.removeAttribute('aria-busy');}
}
$('agents-link').onclick=()=>action($('agents-link'),()=>showAgents());
function input(label,name,placeholder=''){const w=el('label',label);const i=el('input');i.name=name;i.required=true;i.placeholder=placeholder;w.append(i);return w;}
function item(x,p){
  const n=el('div',null,'feed-row'),h=el('div',null,'split');
  h.append(button(x.title,()=>detail(x.id,p),''),pill(x.status));n.append(h,el('div',`${author(x)} · ${x.job} · ${date(x.created_at)} · #${x.id}`,'meta'));
  if(x.content)n.append(el('p',x.content.slice(0,140)+(x.content.length>140?'…':'')));
  if(x.file_name||(x.input_ids||[]).length)n.append(el('div',`${x.file_name?'附件 · ':''}${(x.input_ids||[]).length?`引用 ${(x.input_ids||[]).length} 条`:''}`,'meta'));
  return n;
}
function loadingCard(p){const c=card('正在打开项目');c.classList.add('loading-card');c.setAttribute('role','status');c.append(el('p',`正在载入「${p}」的项目动态与角色信息…`,'sub'));return c;}
function errorCard(p){const c=card('暂时无法载入项目');c.append(el('p','连接遇到问题，请检查服务后重试。','sub'),button('重试',()=>show(p),'primary'));return c;}
async function show(p){
  page='workspace';$('agents-link').setAttribute('aria-current','false');
  const mine=++generation;project=p;
  for(const b of $('projects').children)b.setAttribute('aria-current',String(b.dataset.project===p));
  root.setAttribute('aria-busy','true');root.replaceChildren(loadingCard(p));
  try{
    const [data,bindingData,agentData]=await Promise.all([api(base(p)),api(base(p)+'/agents'),api('/admin/agents')]);if(mine!==generation)return;const {roles,items,keys}=data;
    const top=el('div',null,'top'),title=el('div'),controls=el('div',null,'actions');
    title.append(el('p','PROJECT / '+p,'eyebrow'),el('h1',data.project.name));
    if(data.project.description)title.append(el('p',data.project.description,'sub'));
    controls.append(button('刷新',()=>show(p)),button('删除项目',async()=>{if(!confirm(`把「${data.project.name}」移入回收站？项目的所有接入密钥会失效，历史记录和附件会保留。`))return;await api(base(p)+'/archive','POST',{});await load();inform('项目已移入回收站。');},'quiet danger'));
    top.append(title,controls);
    const stats=el('div',null,'stats');
    for(const [n,t] of [[roles.length,'项目角色'],[roles.filter(r=>!r.last_at).length,'从未交班'],[data.review_count,'待确认记录']]){const s=el('div',null,'card stat');s.append(el('strong',n),el('small',t));stats.append(s);}
    const columns=el('div',null,'columns'),left=el('div',null,'stack'),right=el('div',null,'stack');
    const feed=card('项目动态'),state=viewState[p]||(viewState[p]={status:'',query:''}),tools=el('div',null,'feed-tools'),searchWrap=el('label',null,'feed-search'),search=el('input');
    search.type='search';search.placeholder='搜索标题、正文、角色…';search.value=state.query;search.setAttribute('aria-label','搜索交班记录');searchWrap.append(search);
    const filter=el('select');filter.setAttribute('aria-label','筛选状态');
    for(const [k,t] of [['','全部状态'],...Object.entries(states)]){const o=el('option',t);o.value=k;filter.append(o);}filter.value=state.status;
    const stream=el('div'),count=el('p',null,'feed-count');count.setAttribute('aria-live','polite');count.setAttribute('aria-atomic','true');
    function fill(){
      state.status=filter.value;state.query=search.value;
      const q=state.query.trim().toLocaleLowerCase();
      const matched=items.filter(x=>(!filter.value||x.status===filter.value)&&(!q||[x.title,x.content,x.role,x.agent_name,x.agent_id,x.job,x.run_id].some(v=>String(v||'').toLocaleLowerCase().includes(q))));
      count.textContent=`显示 ${matched.length} / ${items.length} 条`;
      stream.replaceChildren(...(matched.length?matched.map(x=>item(x,p)):[el('p',items.length?'没有符合条件的记录。':'暂无交班记录。','empty')]));
    }
    filter.onchange=fill;search.addEventListener('input',fill);fill();
    tools.append(searchWrap,filter);feed.append(tools,count,stream);
    if(data.has_more)feed.append(el('p','这里只搜索和筛选最新 30 条；Agent 可通过 API 分页读取完整历史。','meta'));
    left.append(feed);
    const rcard=card('项目角色');if(!roles.length)rcard.append(el('p','先添加一个角色，再给它创建接入密钥。','empty'));
    for(const r of roles){
      const row=el('div',null,'role'),line=el('div',null,'split');line.append(el('strong',r.name),pill(r.last_status));
      row.append(line,el('div',`${r.slug} · ${r.write_access?'读写':'只读'} · ${date(r.last_at)}`,'meta'));
      row.append(button('签发接入密钥',async()=>{
        const key=await api(base(p)+'/keys','POST',{role:r.slug}),template={mcpServers:{'project-relay':{type:'http',url:key.url_only}}};
        const copyStatus=el('p','','copy-status');copyStatus.setAttribute('aria-live','polite');
        const apiText=key.api_url+'\nAuthorization: Bearer '+key.token,mcpText=key.mcp_url+'\nAuthorization: Bearer '+key.token,mcpConfig=JSON.stringify(template,null,2);
        dialog('接入凭据 · 仅此一次显示',[
          el('p','优先使用 API 或带 Authorization 的 MCP；只收 URL 的平台可以用下方链接。完整链接等同密码，请妥善保管。'),
          el('strong','HTTP API'),code(apiText),button('复制 HTTP API',async()=>{try{await copyText(apiText);copyStatus.textContent='HTTP API 配置已复制。';}catch(e){copyStatus.textContent=e.message;}}),
          el('strong','MCP · 带请求头'),code(mcpText),button('复制 MCP 配置',async()=>{try{await copyText(mcpText);copyStatus.textContent='MCP 配置已复制。';}catch(e){copyStatus.textContent=e.message;}}),
          el('strong','MCP · 只填 URL'),code(mcpConfig),copyStatus
        ]);await show(p);
      }));
      row.append(button('删除角色',async()=>{if(!confirm(`把「${r.name}」移入回收站？此角色的密钥会失效，之前交班的内容仍留在项目里。`))return;await api(base(p)+'/roles/'+encodeURIComponent(r.slug)+'/archive','POST',{});await show(p);inform('角色已移入回收站。');},'quiet danger'));
      rcard.append(row);
    }
    const dead=data.archived_roles||[];if(dead.length)rcard.append(trashList('角色回收站',dead,async x=>{await api(base(p)+'/roles/'+encodeURIComponent(x.slug)+'/restore','POST',{});await show(p);inform('角色已恢复；接入需重新签发密钥。');}));
    const add=el('details');add.append(el('summary','＋ 添加角色'));const rf=el('form'),write=el('label',null,'inline'),cb=el('input');
    cb.type='checkbox';cb.name='write';cb.checked=true;write.append(cb,document.createTextNode('允许上传结果'));
    rf.append(input('角色名称','name','情报员'),input('角色标识','slug','scout'),el('small','仅使用小写字母、数字和连字符；以字母或数字开头。','form-hint'),write,el('button','添加角色'));
    rf.elements.slug.pattern='[a-z0-9][a-z0-9-]{0,47}';rf.elements.slug.title='仅使用小写字母、数字和连字符，且以字母或数字开头。';rf.elements.name.maxLength=90;
    submit(rf,async f=>{await api(base(p)+'/roles','POST',{name:f.get('name'),slug:f.get('slug'),write_access:f.has('write')});await show(p);inform('已添加角色');});add.append(rf);rcard.append(add);right.append(rcard);
    right.append(workspaceAgentsCard(p,bindingData.bindings,agentData.agents));
    const ks=card('接入密钥');if(!keys.length)ks.append(el('p','暂未签发。','empty'));
    for(const k of keys){const row=el('div',null,'key-row'),line=el('div',null,'split'),b=button('撤销',async()=>{if(!confirm(`撤销 ${k.role} 的密钥 ${k.id.slice(0,8)}？`))return;await api(base(p)+'/keys/'+k.id+'/revoke','POST',{});await show(p);inform('已撤销密钥');});line.append(el('span',`${k.role} · ${k.id.slice(0,8)}`),b);row.append(line,el('small',date(k.created_at)));ks.append(row);}right.append(ks);
    columns.append(left,right);root.replaceChildren(top,stats,columns);
  }catch(e){
    if(mine!==generation)return;
    root.replaceChildren(errorCard(p));throw e;
  }finally{if(mine===generation)root.removeAttribute('aria-busy');}
}
function trashList(label,items,restore){
  const group=el('details',null,'trash');group.append(el('summary',`${label}（${items.length}）`));
  if(label==='项目回收站'||label==='角色回收站')group.append(el('p','历史交班保留；旧密钥已失效，恢复后需重新签发。','trash-note'));
  for(const x of items){const row=el('div',null,'key-row split');row.append(el('span',x.name),button('恢复 '+x.name,()=>restore(x)));group.append(row);}return group;
}
async function load(preferred=project){
  try{
    const data=await api('/admin/projects');auth(true);const nav=$('projects');nav.replaceChildren();$('project-trash')?.remove();
    const archived=data.archived_projects||[];
    if(archived.length){const group=trashList('项目回收站',archived,async x=>{await api(base(x.slug)+'/restore','POST',{});await load(x.slug);inform('项目已恢复；接入需重新签发密钥。');});group.id='project-trash';$('new-project').after(group);}
    const p=data.projects.find(x=>x.slug===preferred)||data.projects[0];
    for(const x of data.projects){const b=button(x.name,()=>show(x.slug),'nav');b.dataset.project=x.slug;nav.append(b);}
    if(p)await show(p.slug);else{generation++;project=null;const n=card('从第一个项目开始');n.append(el('p','建一个项目，给智能体分角色。它们每天照常运行，完成后把产出交到这里。'));root.replaceChildren(n);}
  }catch(e){if(e.status===401)auth(false);if(e.status!==401)inform(e.message,true);throw e;}
}
submit($('login'),async f=>{await api('/admin/login','POST',{key:f.get('key')});$('login').reset();await load();},true);
submit($('project-form'),async f=>{const slug=f.get('slug');await api('/admin/projects','POST',{slug,name:f.get('name'),description:f.get('description')});$('project-form').reset();$('new-project').open=false;await load(slug);inform('项目已创建');});
$('logout').onclick=()=>action($('logout'),async()=>{await api('/admin/logout','POST',{});auth(false);});
function editableTarget(node){return node?.matches('input,textarea,select,[contenteditable="true"]');}
document.addEventListener('keydown',e=>{
  if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'&&!$('desk').hidden){e.preventDefault();document.querySelector('[aria-label="搜索交班记录"]')?.focus();}
  if(e.key==='/'&&!e.ctrlKey&&!e.metaKey&&!e.altKey&&!editableTarget(e.target)&&!$('desk').hidden){const search=document.querySelector('[aria-label="搜索交班记录"]');if(search){e.preventDefault();search.focus();}}
});
load().catch(()=>{});
