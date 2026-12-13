"use strict";
const $ = s => document.querySelector(s);
const icons = {
  inbox:'M3 13 6 4h12l3 9v7H3z M3 13h5l2 3h4l2-3h5',
  files:'M4 5h6l3 3h8v12H3V5z M3 10h18',
  globe:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M3 12h18 M12 3q-8 9 0 18 8-9 0-18',
  key:'M14 14a6 6 0 1 0-4-5L3 16v5h5v-3h3v-2z M16 8h.1',
  chart:'M4 4v16h17 M9 15v-5m5 5V5m5 10V8',
  bell:'M5 17h14l-2-4V9a5 5 0 0 0-10 0v4z M10 20q2 2 4 0 M12 2v2',
  done:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M8 12l3 3 5-6',
  clock:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 7v5l3 2',
  ask:'M4 4h16v13H9l-5 4z M9 9q0-4 5-2 2 2-2 4v1 M12 14h.1',
  arrow:'m9 6 6 6-6 6', plus:'M12 5v14M5 12h14',close:'M6 6l12 12M6 18 18 6',
  search:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M15 15l6 6',
  refresh:'M20 10a8 8 0 1 0-1 7M20 4v6h-6',
  copy:'M9 9h12v12H9z M5 15H3V3h12v2',
  down:'M12 3v12m-5-5 5 5 5-5 M4 16v5h16v-5',
  logout:'M9 3H4v18h5M10 12h11m-5-5 5 5-5 5',
  doc:'M6 3h8l5 5v13H5V3z M14 3v6h5M9 13h6M9 17h4',
  run:'M20 12a8 8 0 0 1-16 0M4 12a8 8 0 0 1 8-8M16 5h.1M20 8h.1',
  box:'M3 7l9-5 9 5v10l-9 5-9-5z M3 7l9 5 9-5 M12 12v10'
};
const icon=(key,cls='')=>`<svg class="icon ${cls}" viewBox="0 0 24 24" aria-hidden="true"><path d="${icons[key]}"/></svg>`;
const escapeMap={'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'};
const esc=x=>String(x??'').replace(/[&<>"']/g,c=>escapeMap[c]);
const fmt=t=>t?new Date(typeof t==='number'?t*1000:t).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}):'—';
const bytes=n=>n>=1048576?(n/1048576).toFixed(1)+' MB':n>=1024?(n/1024).toFixed(1)+' KB':n+' B';
const pages={inbox:'任务邮箱',files:'交付中心',globe:'公开网页',key:'授权管理',chart:'运行与统计',bell:'微信通知'};
const phases={pending:'待认领',claimed:'进行中',working:'进行中',revision:'返工中',waiting_input:'待答复',done:'已完成',cancelled:'已取消'};
const events={publish_task:'发布任务',claim_task:'认领任务',ask_question:'提出问题',answer_question:'回复问题',upload_attachment:'添加附件',submit_result:'提交文件',cancel_task:'取消任务',update_progress:'更新进度',request_revision:'请求返工',release_task:'释放认领',assign_claimant:'重新分配',assign_publisher:'恢复发布者'};
const btn=(action,label,ico='',id='',cls='')=>`<button type="button" class="${cls}" data-do="${action}" data-id="${esc(id)}">${ico?icon(ico):''}${esc(label)}</button>`;
const tag=(type,label=phases[type])=>`<span class="tag ${esc(type)}">${esc(label)}</span>`;
const stat=(title,count,ico,tint='')=>`<div class="stat"><div class="spread">${title}<span class="tile ${tint}">${icon(ico)}</span></div><b>${esc(count)}</b></div>`;
const empty=(ico,label)=>`<div class="empty"><div class="tile">${icon(ico)}</div>${label}</div>`;
const title=(caption,action='')=>`<div class="title"><div><h1>${pages[tab]}</h1><p>${esc(caption)}</p></div>${action}</div>`;
const item=(ico,label,meta,actions)=>`<div class="row file"><div class="flex grow"><span class="tile">${icon(ico)}</span><div class="name"><strong title="${esc(label)}">${esc(label)}</strong><small>${esc(meta)}</small></div></div><div class="flex">${actions}</div></div>`;
let data,tab='inbox',filter='all',query='',detail,toastTimer,range=30,loginEpoch=0;
const modal=$('#modal'), drawer=$('#drawer');
function toast(message){
  const box=$('#toast'),parent=modal.open?modal:drawer.open?drawer:document.body;
  parent.append(box);box.textContent=message;box.hidden=false;
  clearTimeout(toastTimer);toastTimer=setTimeout(()=>box.hidden=true,2600);
}
function replace(container,html){
  if(container.contains($('#toast')))document.body.append($('#toast'));
  container.innerHTML=html;
}
function login(){
  loginEpoch++;data=null;detail=null;
  for(const d of [drawer,modal]){d.close();replace(d,'')}
  $('#view').innerHTML='';$('#shell').hidden=true;$('#login').hidden=false;
  $('#code').value='';$('#code').focus();
}
async function api(path,body){
  const res=await fetch('/api/'+path,{cache:'no-store',...(body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})});
  if(res.status===401){login();throw Error('请登录后继续')}
  const out=await res.json().catch(()=>({error:'连接失败，请稍后重试'}));
  if(!res.ok||out.error)throw Error(out.error||'请求未完成');
  return out;
}
const action=(op,args={})=>api('action',{op,...args});
function fail(e){
  const dest=modal.open?$('#modal .errorText'):null;
  if(dest)dest.textContent=e.message;else toast(e.message);
}
async function refresh(){
  const epoch=loginEpoch;
  const result=await api('overview');
  if(epoch!==loginEpoch)return;
  data=result;$('#login').hidden=true;$('#shell').hidden=false;
  render();
}
$('#loginform').onsubmit=async e=>{
  e.preventDefault();const submit=$('#loginform button');submit.disabled=true;
  $('#loginerror').textContent='';
  try{await api('login',{code:$('#code').value});$('#code').value='';await refresh()}
  catch(err){$('#loginerror').textContent=err.message}finally{submit.disabled=false}
};
function render(){
  $('nav').innerHTML=Object.entries(pages).map(([k,v],i)=>(i===0?'<small>工作空间</small>':i===3?'<small>系统管理</small>':'')+btn('tab',v,k,k,k===tab?'active':'')).join('');
  $('.sideOnline').innerHTML=`<i class="dot ${data.online?'':'off'}"></i>微信${data.online?'已连接':'重连中'}<br><small>PostGemini · v2.0.0</small>`;
  $('#crumb').innerHTML=`<span class="muted">工作台</span>${icon('arrow')}${pages[tab]}`;
  $('#top').innerHTML=`<span class="muted hide-sm">更新于 ${fmt(data.now).slice(-5)}</span>${btn('refresh','刷新','refresh','','ghost')}<button class="ghost" data-do="logout" title="退出登录" aria-label="退出登录">${icon('logout')}</button><span class="avatar">我</span>`;
  $('#view').innerHTML=({inbox:inbox,files:deliveries,globe:published,key:grants,chart:analytics,bell:alerts})[tab]();
  if(tab==='inbox') rows();
}
function inbox(){
  const count=s=>data.tasks.filter(t=>t.status===s).length;
  return title('查看发布、认领和交付进度',btn('new','发布任务','plus','','primary'))+
  `<div class="stats">${stat('待认领',count('pending'),'inbox')}${stat('已认领',count('claimed'),'run','blue')}${stat('待答复问题',data.tasks.reduce((n,t)=>n+(t.status==='cancelled'?0:t.open_questions.length),0),'ask','amber')}${stat('已完成',count('done'),'done','green')}</div>
  <section class="card"><div class="bar"><div class="tabs">${Object.entries({all:'全部 '+data.tasks.length,pending:'待认领',claimed:'进行中',waiting_input:'待答复',done:'已完成',cancelled:'已取消'}).map(([k,v])=>btn('filter',v,'',k,k===filter?'active':'')).join('')}</div>
  <div class="search">${icon('search')}<input id="query" type="search" placeholder="搜索标题、人员或 ID" value="${esc(query)}"></div></div>
  <div class="row head"><div>任务名称 / 发布者</div><div>状态</div><div>认领者</div><div>最近更新</div><div></div></div><div id="rows"></div></section>`;
}
function rows(){
  const tasks=data.tasks.filter(t=>(filter==='all'||filter===t.status||(filter==='waiting_input'&&t.open_questions.length&&t.status!=='cancelled'))&&
    [t.title,t.from,t.id,t.claimed_by].join(' ').toLowerCase().includes(query.toLowerCase())).sort((a,b)=>b.updated_at.localeCompare(a.updated_at));
  $('#rows').innerHTML=tasks.map(t=>`<div class="row click" role="button" tabindex="0" data-do="task" data-id="${esc(t.id)}">
  <div class="flex grow"><span class="tile ${t.status==='done'?'green':'neutral'}">${icon(t.status==='done'?'done':'doc')}</span>
  <div class="name"><strong title="${esc(t.title)}">${esc(t.title)}</strong><small class="truncate">${esc(t.from)} · ${t.files.length} 份文件${t.attachments?' · '+t.attachments+' 个附件':''}</small></div></div>
  <div>${t.ready?tag(t.phase):tag('waiting_input','待上传')}${t.status==='claimed'&&t.percent!=null?' '+t.percent+'%':''}</div>
  <div class="truncate who">${esc(t.claimed_by||'—')}</div><div class="when muted">${fmt(t.updated_at)}</div>${icon('arrow','more')}</div>`).join('')||empty('inbox','这里还没有符合条件的任务');
}
document.addEventListener('input',e=>{if(e.target.id==='query'){query=e.target.value;rows()}});
function deliveries(){
  const list=data.tasks.filter(t=>t.files.length||t.version>1);
  return title('查看交付文件、历史版本和交接说明')+'<div class="card">'+(list.map(t=>item('files',t.title,`${t.claimed_by||'待认领'} · 第 ${t.version} 版 · ${t.files.length} 份当前文件`,tag(t.phase)+btn('task','查看交付','arrow',t.id))).join('')||empty('files','暂无交付'))+'</div>';
}
function published(){
  return title(`共 ${data.pages.length} 个网页，${data.pages.filter(p=>p.active).length} 个可访问`)+'<div class="card">'+(data.pages.map(p=>item('globe',p.title||p.slug,`${fmt(p.time)} · ${bytes(p.bytes)} · ${p.expires?fmt(p.expires)+' 到期':'长期有效'}`,
    tag(p.active?'done':'cancelled',p.active?'在线':p.disabled?'已下线':'已到期')+(p.active?`<a class="button" href="${esc(p.url)}" target="_blank" rel="noreferrer">打开</a>`+btn('url','复制','copy',p.slug):'')+btn('page','管理','',p.slug))).join('')||empty('globe','还没有公开网页'))+'</div>';
}
function grants(){
  const clients=[...data.clients].sort((a,b)=>b.until-a.until);
  return title('查看当前有效授权。撤销后，客户端需要重新获得授权。')+'<div class="card">'+(clients.map(c=>item('key',c.name,`${c.id} · ${c.hosts.join(' / ')} · ${c.scopes.join(' / ')||'暂无有效权限'}`,c.until?tag('done','已授权')+btn('revoke','撤销授权','',c.id,'danger'):tag('cancelled','未授权'))).join('')||empty('key','暂无客户端'))+'</div>';
}
function alerts(){
  return title('只发送任务标题、任务 ID 和文件数量。交付内容留在服务器上。')+`<form class="card pad" id="alerts"><h3>发送到我的微信</h3>
  ${Object.entries({done:'任务完成交付',question:'收到新问题',error:'交付文件提交失败'}).map(([k,v])=>`<label class="check"><input type="checkbox" name="events" value="${k}" ${data.alerts.includes(k)?'checked':''}>${v}</label>`).join('')}
  <div class="foot"><button class="primary">保存设置</button></div></form>
  <div class="card pad"><h3>通知队列</h3><p>等待发送 ${data.queued} 条 · 送达待确认 ${data.uncertain} 条</p><small>微信离线时保留队列。送达状态不确定时，请在微信中核对。</small></div>`;
}
function analytics(){
  const now=Date.now(),start=now-range*86400000;
  const tasks=data.tasks.filter(t=>Date.parse(t.published_at)>=start);
  const closed=tasks.filter(t=>t.status==='done');
  const actors=new Map();
  for(const t of tasks){
    const name=t.claimed_by||'未认领',row=actors.get(name)||[0,0,0];
    row[0]+=t.status==='done'?1:0;row[1]+=t.files.length;row[2]+=t.revisions;actors.set(name,row);
  }
  const avg=closed.reduce((n,t)=>n+(Date.parse(t.done_at)-Date.parse(t.published_at)),0)/closed.length;
  const calls=new Map();
  for(const [name,ms,err] of data.metrics){const v=calls.get(name)||[0,0,0];v[0]++;v[1]+=ms;v[2]+=Number(err);calls.set(name,v)}
  const table=(headers,lines)=>`<div class="statline muted">${headers.map(x=>'<span>'+x+'</span>').join('')}</div>`+(lines.map(row=>`<div class="statline">${row.map(x=>'<span>'+esc(x)+'</span>').join('')}</div>`).join('')||'<p>暂无记录</p>');
  const series=Array.from({length:7},(_,i)=>{const d=new Date();d.setDate(d.getDate()-6+i);return [d.getMonth()+1+'/'+d.getDate(),data.tasks.filter(t=>t.done_at&&new Date(t.done_at).toDateString()===d.toDateString()).length]});
  return title('按任务发布时间统计当前交付情况',`<div class="tabs">${[7,30,90].map(n=>btn('range',n+' 天','',n,n===range?'active':'')).join('')}</div>`)+
    `<div class="stats">${stat('已发布',tasks.length,'inbox')}${stat('完成任务',closed.length,'done','green')}${stat('平均交付用时',!closed.length?'—':avg<36e5?Math.ceil(avg/6e4)+' 分钟':(avg/36e5).toFixed(1)+' 小时','clock','blue')}${stat('返工次数',tasks.reduce((n,t)=>n+t.revisions,0),'refresh','amber')}</div>
    <div class="card pad"><h3>最近 7 天完成任务</h3><div class="chart">${series.map(([d,n])=>`<div>${n}<i style="height:${3+105*n/Math.max(1,...series.map(v=>v[1]))}px"></i><small>${d}</small></div>`).join('')}</div></div>
    <div class="card pad"><h3>按认领者统计</h3>${table(['认领者','完成任务','当前文件','返工'],[...actors].map(([n,a])=>[n,...a]))}</div>
    <div class="card pad"><h3>运行状态</h3><p>微信网关${data.online?'已连接':'重连中'} · 剩余空间 ${(data.free/1073741824).toFixed(1)} GB · 服务启动于 ${fmt(data.started)}</p>
    <div class="track"><div style="width:${100*(1-data.free/data.total)}%"></div></div><small>磁盘已用 ${Math.round(100*(1-data.free/data.total))}%</small></div>
    <div class="card pad"><h3>工具调用</h3><p>本次启动以来最近 ${data.metrics.length} 次调用，最多保留 2,000 次。</p>${table(['工具','调用','平均耗时','失败'],[...calls].map(([n,a])=>[n,a[0],Math.round(a[1]/a[0])+' ms',a[2]]))}</div>`;
}
const head=name=>`<div class="bar"><h2>${esc(name)}</h2>${btn('close','关闭','close','','ghost')}</div>`;
function panel(name,html,wide=false){
  modal.classList.toggle('wide',wide);
  replace(modal,head(name)+'<div class="pad">'+html+'</div>');
  if(!modal.open)modal.showModal();
}
function form(name,fields,save,confirm='确定',danger=false){
  panel(name,`<form id="edit">${fields}<div class="errorText" role="alert"></div><div class="foot">${btn('close','取消')}<button class="${danger?'danger':'primary'}">${confirm}</button></div></form>`);
  $('#edit').onsubmit=async e=>{
    e.preventDefault();const f=e.currentTarget,submit=f.querySelector('button:last-child');
    submit.disabled=true;
    try{
      const id=await save(new FormData(f));modal.close();await refresh();
      if(id||drawer.open)await showTask(id||detail.id);
      toast('已保存');
    }catch(err){fail(err)}finally{submit.disabled=false}
  };
}
const memo=(label,key='text')=>`<label>${label}<textarea name="${key}" required maxlength="2000"></textarea></label>`;
const block=(name,body)=>`<div class="block"><h3>${name}</h3>${body}</div>`;
function fileParams(file,version){
  const p=new URLSearchParams({task_id:detail.id,filename:file});
  if(version==='input')p.set('input','1');else p.set('version',version);
  return p;
}
function fileList(files,version){
  return files.map(f=>{
    const params=fileParams(f.filename,version);
    const compare=version!=='input'&&Number(version)>1&&detail.versions[Number(version)-1].some(x=>x.filename===f.filename);
    return item('doc',f.filename,bytes(f.bytes),btn('preview','预览','',params)+(compare?btn('compare','对比','',params):'')+`<a class="button" href="/api/file?${esc(params)}&amp;download=1" download>${icon('down')}下载</a>`);
  }).join('');
}
async function showTask(id){
  const t=await api('task?id='+encodeURIComponent(id));
  if(!data)return;
  detail=t;
  const active=['pending','claimed'].includes(t.status);
  let ops=btn('copy','复制 ID','copy',t.id)+btn('task','刷新','refresh',id);
  if(t.status==='pending')ops+=btn('attach','添加附件');
  if(active&&t.ready)ops+=btn('assign','分配任务');
  if(t.status==='claimed')ops+=btn('release','释放认领');
  if(t.status==='done')ops+=btn('revision','请求返工');
  if(active)ops+=btn('cancel','取消任务','','','danger');
  const versions=Object.entries(t.versions).reverse().map(([v,files])=>files.length?block('交付文件 · 第 '+v+' 版',fileList(files,v)):'').join('');
  const info=`<div class="spread wrap">${tag(t.phase)}<small>${fmt(t.published_at)} 发布</small></div>
    <h2 style="margin:14px 0;overflow-wrap:anywhere">${esc(t.title)}</h2>
    <p>发布者　${esc(t.from)}　<small>${esc(t.publisher_id||'旧版任务')}</small></p>
    <p>认领者　${esc(t.claimed_by||'尚未认领')}　<small>${esc(t.claimant_id)}</small></p>
    ${t.progress?`<div class="bodytext">${esc(t.progress)} ${t.percent??''}${t.percent==null?'':'%'}</div>`:''}
    ${t.feedback?`<div class="bodytext">返工要求　${esc(t.feedback)}</div>`:''}
    <div class="flex wrap" style="margin:16px 0">${ops}</div>`;
  const questions=`<div class="bodytext">${esc(t.questions||'暂无问答')}</div><div class="flex wrap" style="margin-top:10px">${t.status==='cancelled'?'':btn('ask','追加问题')+t.open_questions.map(q=>btn('answer','回复 '+q,'',q)).join('')}</div>`;
  const history=t.history.slice().reverse().map(h=>`<div class="spread"><span>${esc(events[h.action]||h.action)} · ${esc(h.operator)}</span><small>${fmt(h.time)}</small></div>${h.filename||h.feedback||h.reason?`<small>${esc(h.filename||h.feedback||h.reason)}</small>`:''}`).join('');
  replace(drawer,head('任务详情')+`<div class="pad">${info}${versions}
  ${block('任务正文',`<div class="bodytext">${esc(t.task.replace(/^# [^\n]*\n\nPublished by: [^\n]*\nPublished at: [^\n]*\n\n/,''))}</div>`)}
  ${block('输入附件 · '+t.attachments+(t.attachment_count?'/'+t.attachment_count:''),fileList(t.inputs,'input')||'<p>暂无附件</p>')}
  ${block('问题与回复',questions)}${block('操作记录',history)}${block('身份恢复',btn('publisher','重新绑定发布者'))}</div>`);
  if(!drawer.open)drawer.showModal();
  drawer.scrollTop=0;
}
async function readUpload(file){
  if(!file.name||file.size>5242880)throw Error('请选择 5 MiB 以内的文本文件');
  const content=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
  if(content.includes('\u0000'))throw Error('仅支持 UTF-8 文本');
  return {filename:file.name,content};
}
async function operate(k,id,element){
  const t=detail;const tid=t?.id;
  switch(k){
    case 'logout':await api('logout',{});login();return;
    case 'refresh':await refresh();return;
    case 'tab':tab=id;filter='all';query='';render();window.scrollTo(0,0);return;
    case 'filter':filter=id;render();return;
    case 'range':range=Number(id);render();return;
    case 'close':element.closest('dialog').close();return;
    case 'copy':case 'url':await navigator.clipboard.writeText(k==='url'?data.pages.find(p=>p.slug===id).url:id);toast('已复制');return;
    case 'task':await showTask(id);return;
    case 'new':
      form('发布任务',`<label>任务标题<input name="title" required maxlength="300" placeholder="例如：审阅产品方案"></label><label>任务正文<textarea name="content" rows="7" required placeholder="写明背景、要求和交付文件格式"></textarea></label>
      <label>输入附件（可选）<input type="file" name="inputs" multiple></label><small>支持 UTF-8 文本，每份最多 5 MiB。</small>`,async fd=>{
        const picked=fd.getAll('inputs').filter(f=>f.name);
        if(new Set(picked.map(f=>f.name)).size!==picked.length||picked.length>100)throw Error('附件重名或超过 100 个');
        for(const file of picked)await readUpload(file);
        const result=await action('publish_task',{title:fd.get('title'),content:fd.get('content'),attachment_count:picked.length});
        try{for(const file of picked)await action('upload_attachment',{task_id:result.id,...await readUpload(file)})}
        catch(e){modal.close();await refresh();await showTask(result.id);throw Error('任务已创建，请补传剩余附件')}
        return result.id;
      },'发布任务');return;
    case 'attach':form('添加输入附件','<label>UTF-8 文件<input type="file" name="file" required></label>',async f=>{await action('upload_attachment',{task_id:tid,...await readUpload(f.get('file'))})},'上传');return;
    case 'ask':case 'answer':case 'revision':
      form(({ask:'追加问题',answer:'回复问题 '+id,revision:'请求返工'})[k],(k==='revision'?'<p>当前交付文件将归档，原认领者可提交下一版。</p>':'')+memo(k==='revision'?'修改要求':'内容'),async f=>{
        const text=f.get('text');
        if(k==='revision')await action('request_revision',{task_id:tid,feedback:text});
        if(k==='answer')await action('answer_question',{task_id:tid,question_id:id,answer:text});
        if(k==='ask')await action('ask_question',{task_id:tid,question:text});
      });return;
    case 'release':case 'cancel':
      form(k==='release'?'释放认领':'取消任务',`<p>${k==='release'?'任务将回到待认领队列，已有交付文件会归档。':'取消后无法继续认领或提交文件。'} </p><label>原因（可选）<input name="reason" maxlength="1000"></label>`,async f=>{await action(k+'_task',{task_id:tid,reason:f.get('reason')})},'确认',true);return;
    case 'publisher':case 'assign':{
      const clients=data.clients.filter(c=>c.scopes.includes('tasks'));
      if(!clients.length)throw Error('暂时没有拥有任务权限的活跃客户端');
      form(k==='assign'?'分配任务':'重新绑定发布者',`<p>请核对客户端指纹。${k==='assign'?'新认领者将获得提交权限。':'新发布者将获得答复、返工和取消权限。'}</p><label>客户端<select name="client" required><option value="">请选择</option>${clients.map(c=>`<option value="${esc(c.id)}">${esc(c.name)} · ${esc(c.id)}</option>`).join('')}</select></label>`,async f=>{await action('assign',{task_id:tid,client:f.get('client'),role:k==='assign'?'claimant':'publisher'})});return}
    case 'revoke':{
      const c=data.clients.find(c=>c.id===id);
      form('撤销授权',`<p>将撤销 ${esc(c.name)}（${esc(id)}）的授权码、访问令牌和刷新令牌。</p>`,async()=>{await action('revoke',{client:id})},'确认撤销',true);return}
    case 'page':{
      const p=data.pages.find(x=>x.slug===id);
      const d=new Date(p.expires*1000);
      const local=p.expires&&p.expires>data.now?new Date(d-d.getTimezoneOffset()*60000).toISOString().slice(0,16):'';
      form('网页访问设置',`<p class="mono">${esc(p.slug)}</p><label>到期时间（留空则长期有效）<input type="datetime-local" name="until" value="${local}"></label><label class="check"><input type="checkbox" name="disabled" ${p.disabled?'checked':''}>下线此页面</label>`,async f=>{await action('page',{slug:id,expires:f.get('until')?Date.parse(f.get('until'))/1000:0,disabled:f.has('disabled')})},'保存');return}
    case 'preview':case 'compare':{
      const p=new URLSearchParams(id),v=Number(p.get('version')),name=p.get('filename');
      const file=await api('file?'+p);
      if(k==='preview')panel(name,`<pre>${esc(file.text)}</pre>${file.truncated?'<small>仅显示前 20 万个字符，下载可查看全文。</small>':''}`,true);
      else{
        p.set('version',v-1);const prev=await api('file?'+p);
        const lines=[prev.text.split('\n'),file.text.split('\n')];
        panel(name,`<small>按行号标出不同内容${prev.truncated||file.truncated?' · 每版仅显示前 20 万字符':''}</small><div class="compare">${lines.map((list,i)=>`<div><h3>第 ${v-1+i} 版</h3><pre>${list.map((line,j)=>lines[1-i][j]===line?esc(line):'<span class="diff">'+esc(line)+'</span>').join('\n')}</pre></div>`).join('')}</div>`,true);
      }return}
  }
}
document.addEventListener('click',async e=>{
  const b=e.target.closest('[data-do]');if(!b)return;
  try{await operate(b.dataset.do,b.dataset.id,b)}catch(err){fail(err)}
});
document.addEventListener('keydown',e=>{if(e.target.matches('.row.click')&&['Enter',' '].includes(e.key)){e.preventDefault();e.target.click()}});
document.addEventListener('submit',async e=>{
  if(e.target.id!=='alerts')return;e.preventDefault();
  try{await action('alerts',{events:new FormData(e.target).getAll('events')});await refresh();toast('通知设置已保存')}catch(err){fail(err)}
});
setInterval(()=>{if(data&&!document.hidden&&!modal.open&&!drawer.open&&tab==='inbox'&&!$('#query')?.matches(':focus'))refresh().catch(fail)},30000);
refresh().catch(e=>{if(!data){login();if(e.message!=='请登录后继续')$('#loginerror').textContent=e.message}});
