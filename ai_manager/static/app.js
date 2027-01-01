'use strict';
const $ = id => document.getElementById(id);
// Reload starts at the loaded chat bottom; browser restoration must not race it.
if('scrollRestoration' in history)history.scrollRestoration='manual';
let initialChatPosition=true,chatPositionVersion=0;
function preserveChatPosition(render){
  const messages=$('messages'),top=messages.scrollTop;
  try{return render();}finally{messages.scrollTop=top;}
}
function cancelInitialChat(){initialChatPosition=false;chatPositionVersion++;}
async function positionInitialChat(selection){
  if(!initialChatPosition||!state.history||state.view!=='chat')return;
  const version=++chatPositionVersion,messages=$('messages');
  const current=()=>initialChatPosition&&version===chatPositionVersion&&selection===state.selection&&!$('app').hidden&&state.view==='chat';
  const bottom=()=>{if(current())messages.scrollTop=messages.scrollHeight;};
  // Position through fonts, images and viewport/composer sizing, then release
  // control. Routine updates retain the reader's deliberate position.
  const observer=new ResizeObserver(bottom);
  observer.observe(messages);for(const row of messages.children)observer.observe(row);
  messages.addEventListener('load',bottom,true);bottom();
  let deadline;
  try{
    await Promise.race([
      Promise.allSettled([document.fonts.ready,...[...messages.querySelectorAll('img')].map(img=>img.decode())]),
      new Promise(resolve=>{deadline=setTimeout(resolve,3000);})
    ]);
    await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
    bottom();
    await new Promise(resolve=>setTimeout(resolve,150));
    bottom();
    if(current()&&!state.preview)initialChatPosition=false;  // a preview stays at the bottom until its sync arrives
  }finally{clearTimeout(deadline);observer.disconnect();messages.removeEventListener('load',bottom,true);}
}
// A gesture wins even while fonts or attachment images are still pending.
for(const type of ['wheel','touchstart','pointerdown','keydown']){
  $('messages').addEventListener(type,cancelInitialChat,{passive:true});
}
const draftRecovery=JSON.parse(sessionStorage.getItem('linko-drafts-v1')||'[]');
const appliedTranscripts=new Set(draftRecovery.transcripts||[]);
const state = {csrf:null, project:null, portfolio:null, detail:null, source:null, execution:null, view:'chat', setup:false, selection:0, drafts:new Map(draftRecovery.drafts||draftRecovery), pending:new Set(), showAiMessages:true};
// Detached message nodes preserve parsed Markdown, selection controls and attachments.
// Session storage is a bounded reload preview; every restoration immediately syncs.
const chatCacheKey='linko-chat-cache-v2',chatCache=new Map();
let chatCacheWrite=null;
sessionStorage.removeItem('linko-chat-cache-v1');
try{for(const [id,history] of JSON.parse(sessionStorage.getItem(chatCacheKey)||'[]'))if(history?.conversation?.id&&Array.isArray(history.messages))chatCache.set(id,{history});}catch{sessionStorage.removeItem(chatCacheKey);}
function cacheCurrentChat(){
  if(!state.history||$('app').hidden)return;
  chatCache.delete(state.project);
  chatCache.set(state.project,{history:state.history,nodes:[...$('messages').children],scrollTop:$('messages').scrollTop,
    olderHasMore:state.olderHasMore,olderLoaded:state.olderLoaded});
  clearTimeout(chatCacheWrite);chatCacheWrite=setTimeout(persistChatCache,200);
}
function persistChatCache(){
  clearTimeout(chatCacheWrite);if($('app').hidden)return;
  try{
    const entries=[...chatCache].slice(-10).map(([id,entry])=>[id,{...entry.history,messages:entry.history.messages.slice(-30),updates:[],incremental:false,reset:false,deleted_message_ids:[],
      has_more:entry.history.has_more||entry.history.messages.length>30}]);
    sessionStorage.setItem(chatCacheKey,JSON.stringify(entries));
  }catch{/* The in-memory cache still works if browser storage is full. */}
}
function restoreCachedChat(selection){
  const cached=chatCache.get(state.project);if(!cached)return false;
  if(cached.nodes){
    state.history=cached.history;state.olderHasMore=cached.olderHasMore;state.olderLoaded=cached.olderLoaded;
    $('messages').replaceChildren(...cached.nodes);$('messages').scrollTop=cached.scrollTop;
    bindChatDraft(state.history.conversation.id);
    cancelInitialChat();state.execution=state.history.messages.find(m=>m.role==='assistant'&&m.execution_id&&m.finished_at===null)?.execution_id||null;updateChatActions();
    $('status-label').textContent='Syncing saved chat…';
  }else renderHistory(cached.history,selection,null,true);
  return true;
}
function clearChatCache(){clearTimeout(chatCacheWrite);chatCache.clear();sessionStorage.removeItem(chatCacheKey);}
const submissionKey = 'linko-chat-submissions-v1';
const submissions = new Map(JSON.parse(sessionStorage.getItem(submissionKey)||'[]'));
let typedDraft='', typedEdit=false;
// Settings intents and owner chat acceptance share one order, including background favorite recall.
let modelIntentQueue=Promise.resolve(),modelSelectionError=null;
function orderModelIntent(run){const next=modelIntentQueue.then(run);modelIntentQueue=next.catch(()=>{});return next;}
function submitWithModelSelection(submission){
  return orderModelIntent(()=>{
    if(modelSelectionError){const error=new Error('Message not sent: '+modelSelectionError+' Choose a Manager selection again before sending.');error.modelBlocked=true;throw error;}
    return api('/api/chat',{method:'POST',body:JSON.stringify(submission)});
  });
}
function saveDrafts(){try{sessionStorage.setItem('linko-drafts-v1',JSON.stringify({drafts:[...state.drafts],transcripts:[...appliedTranscripts]}));}catch{notice('Draft recovery storage unavailable. Keep this tab open.');}}
function saveSubmissions(){sessionStorage.setItem(submissionKey,JSON.stringify([...submissions]));}
const element = (tag, text, cls) => {const node=document.createElement(tag);if(text!==undefined)node.textContent=text;if(cls)node.className=cls;return node;};
const NOTICE_MS=5000;
function autoHide(timers,key,fn){clearTimeout(timers[key]);timers[key]=setTimeout(fn,NOTICE_MS);}
const noticeTimers={};
function notice(text){$('notice-text').textContent=text;$('notice').hidden=!text;clearTimeout(noticeTimers.n);if(text)autoHide(noticeTimers,'n',()=>{$('notice').hidden=true;});}
$('notice-dismiss').onclick=()=>notice('');
const updateFailures=new Map();
function renderUpdateStatus(){
  $('connection-status').textContent='Updates unavailable · Retrying…';
  $('connection-status').title=[...updateFailures.values()].join(' · ');
  $('connection-status').hidden=!updateFailures.size;
}
function updatesUnavailable(error,channel='refresh'){
  if($('app').hidden)return;
  updateFailures.set(channel,error.message);renderUpdateStatus();
}
function updatesRecovered(channel='refresh'){updateFailures.delete(channel);renderUpdateStatus();}

// The server stamps every response with its asset build. A page opened before a deploy still runs the old scripts,
// which can misread newer payload shapes, so it stops rendering version-sensitive views and offers a reload.
const pageBuild=document.querySelector('meta[name="asset-build"]')?.content||'';
function noteAssetBuild(build){
  if(!build||!pageBuild||build===pageBuild||state.staleBuild)return;
  state.staleBuild=true;$('stale-build').hidden=false;
}
$('stale-build-reload').onclick=()=>location.reload();
async function api(path, options={}){
  const headers={'Content-Type':'application/json',...(options.headers||{})};
  if(options.method && options.method!=='GET')headers['X-CSRF-Token']=state.csrf||'';
  const controller=new AbortController(),read=!options.method||options.method==='GET';
  const timeout=read?setTimeout(()=>controller.abort(),15000):null;
  let response,result;
  try{
    response=await fetch(path,{...options,headers,signal:options.signal||controller.signal});
    noteAssetBuild(response.headers.get('X-Asset-Build'));
    // Preserve HTTP rejection status even when a proxy returns an HTML error page.
    try{result=await response.json();}catch{result={detail:response.ok?'Invalid server response. Please retry.':`Request failed (${response.status}). Please retry.`};if(response.ok)throw new Error(result.detail);}
  }catch(error){if(error.name==='AbortError')throw new Error('Request timed out. Please retry.');if(error instanceof TypeError)throw new Error('Connection interrupted. Please retry.');throw error;}
  finally{if(timeout)clearTimeout(timeout);}
  if(!response.ok){if(response.status===401 && !path.includes('login'))showAuth();const error=new Error(result.detail||result.message||'Request failed');error.status=response.status;error.readiness=result.readiness;error.steps=result.steps;error.result=result.result||(response.status<500?'rejected':'failed');throw error;}
  return result;
}
function action(fn){return async event=>{const button=event?.currentTarget;if(button?.tagName==='BUTTON')button.disabled=true;try{await fn(event);}catch(error){notice(error.ambiguous?error.message:'Rejected or failed: '+error.message);}finally{if(button?.tagName==='BUTTON')button.disabled=false;}};}
function actionResult(result){notice(`${result.result||'accepted'}: ${result.message||result.status||'Operation recorded'}`);}
function showAuth(){clearChatCache();clearTimeout(state.activityTimer);$('activity').hidden=$('activity-failed').hidden=true;$('activity-lines').replaceChildren();$('activity-failed').replaceChildren();state.history=null;$('messages').replaceChildren();cancelInitialChat();initialChatPosition=true;$('task-list').replaceChildren();if($('history-reader').open)$('history-reader').close();if($('wiki-page').open)$('wiki-page').close();if(typeof closeMachineMenu==='function')closeMachineMenu(false);if($('model-dialog')?.open)$('model-dialog').close();if($('schedule-dialog').open)$('schedule-dialog').close();resetStops();closeChatMenu();audioChanged(true);updateFailures.clear();renderUpdateStatus();stopUsage();state.ready=false;state.selection++;state.source?.close();state.source=null;state.execution=null;clearTimeout(state.reconcileTimer);$('app').hidden=true;$('auth-screen').hidden=false;$('chat-notice').hidden=true;clearTimeout(state.chatNoticeTimer);}
async function boot(){const auth=await api('/api/auth-status');state.csrf=auth.csrf;state.setup=auth.setup_required;state.restricted=!!auth.restricted;$('show-ai-messages').hidden=state.restricted;setAiMessages(auth.show_ai_messages!==false);state.version=auth.version||'';state.autopilot=auth.autopilot;state.autopilotOn=auth.autopilot_on;state.autonomy=auth.autonomy;state.autonomyFull=!!auth.autonomy_full;if(typeof renderAutopilotSwitch==='function')renderAutopilotSwitch();document.body.classList.toggle('restricted',state.restricted);document.body.classList.toggle('office',!!auth.office);if(!auth.office&&$('office-bar'))$('current-project').before($('office-bar'));if(typeof setupHumanizerSheet==='function')setupHumanizerSheet(state.restricted);if(typeof setupInstanceUi==='function')setupInstanceUi(true);renderParallelSend();renderFastHint();$('setup-label').hidden=!state.setup;$('setup-token').required=state.setup;if(auth.authenticated)await enter();else showAuth();}
async function loadSettings(){
  const settings=await api('/api/settings');if($('app').hidden)return;
  $('global-instructions').value=settings.global_instructions;
  $('password-username').textContent=$('password-account').value=settings.username||'';
  const isolationWarning=settings.worker_isolation?.warning||'';$('worker-isolation-warning').textContent=isolationWarning;$('worker-isolation-warning').hidden=!isolationWarning;
  if(typeof setProviderIcon==='function')setProviderIcon(settings.model_provider);
}
// Only after the server confirmed the session. The context open last time opens at once: its cached chat shows while its
// chat and the project list load side by side.
async function enter(){
  if(await resumeAway())return;
  state.ready=false;$('auth-screen').hidden=true;$('app').hidden=false;startUsage();
  loadSettings().catch(error=>notice(error.message));
  const saved=await takeMachineProject()||savedContext();if($('app').hidden)return;
  const known=!!saved&&saved!=='all',id=saved;
  if(!known)await openRecent();
  else{
    const opening=selectProject(id),selection=state.selection;
    try{await opening;}catch(error){
      if($('app').hidden)throw error;
      // The project list for this context never came because the server no longer has the project.
      if(id&&selection===state.selection&&state.portfolio.scope_project_id!==id&&[403,404,409].includes(error.status))await openRecent(id);
      else{state.ready=true;throw error;}  // polling retries
    }
  }
  rememberContext(state.project);forgetAway();await positionInitialChat(state.selection);
  if($('app').hidden)return;
  state.ready=true;if(resumeProblem){notice(resumeProblem);resumeProblem='';}loadGithubStatus();if(!state.restricted){refreshVisibility();loadMachineHere().then(()=>{if(typeof openLinkedConnections==='function')openLinkedConnections();});}
}
function recentContext(){
  const contexts=state.portfolio.projects.filter(p=>p.visible!==false);
  return contexts.sort((a,b)=>contextRecency(b)-contextRecency(a)||compareContexts(a,b))[0]?.id||null;
}
// Nothing usable is remembered on this device; `gone` is a remembered project the server no longer has.
async function openRecent(gone){
  if(gone){chatCache.delete(gone);state.history=null;$('messages').replaceChildren();updatesRecovered('history');}
  const selection=++state.selection,portfolio=await api('/api/portfolio');
  if(selection!==state.selection)return;
  state.portfolio=portfolio;const id=recentContext();
  await selectProject(id,gone,portfolio.scope_project_id===id?portfolio:null);
}
let refreshVersion=0;
async function refresh(loadChat=true,loaded=null){
  const selection=state.selection,project=state.project,version=++refreshVersion;
  const portfolio=loaded||await api('/api/portfolio'+(project?'?project_id='+encodeURIComponent(project):''));
  if(version!==refreshVersion||selection!==state.selection||project!==state.project||$('app').hidden)return false;
  watchActivity();
  renderTodoCount(portfolio.todo_count);
  preserveChatPosition(()=>{state.portfolio=portfolio;noteStops(portfolio);renderProjects();renderTasks();renderQuestions();renderHostAgent();});
  // Hidden, removed or deleted meanwhile (also from another tab): its chat no longer answers.
  const current=portfolio.projects.find(p=>p.id===state.project);
  if(state.project&&(!current||current.visible===false)){await selectProject(recentContext(),state.project);return false;}
  if(portfolio.queue_error)notice(portfolio.queue_error);
  if(todoViews[state.view])await loadTodos(selection);
  if(loadChat&&!state.source&&!state.pending.has(project))await loadHistory(selection);
  return selection===state.selection&&project===state.project&&version===refreshVersion;
}
function localTime(timestamp){
  if(timestamp===null||timestamp===undefined)return 'Not recorded';
  return new Intl.DateTimeFormat(undefined,{timeZone:'Asia/Tbilisi',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(timestamp*1000))+' · Tbilisi';
}
function timestamp(label,value){const time=element('time',label+' '+localTime(value),'record-time');if(value!==null&&value!==undefined)time.dateTime=new Date(value*1000).toISOString();return time;}

const displayName = p => p ? p.display_name || p.name : 'All';
const compareContexts = (a,b) => displayName(a).localeCompare(displayName(b),undefined,{sensitivity:'base'})||(a?.id||'').localeCompare(b?.id||'');
const contextRecency = p => p ? p.last_used_at||0 : state.portfolio.global_last_used_at||0;
// The project open on this device, saved as it is selected. 'all' is the All view; nothing saved is null.
const openContextKey='linko-open-project';
function savedContext(){try{return localStorage.getItem(openContextKey);}catch{return null;}}
function rememberContext(id){try{localStorage.setItem(openContextKey,id||'all');}catch{}}
function projectLabel(p){
  const duplicates=state.portfolio.projects.filter(other=>displayName(other).toLocaleLowerCase()===displayName(p).toLocaleLowerCase());
  return displayName(p)+(duplicates.length>1?` · ${p.name} (${p.id.slice(0,6)})`:'');
}
const tierLabel=t=>t==='company'?'Company':t==='offline'?'Offline':'Personal';
const visibilityBadge=p=>{const v=p.repo_visibility;if(!['public','private','offline'].includes(v))return null;const badge=element('small',v[0].toUpperCase()+v.slice(1),`visibility-badge visibility-${v}`);badge.dataset.badge=v;return badge;};
const backupSummary=g=>g.message||g.reason;
const unverifiedNote=g=>g?.unverified&&g.commit?`GitHub: pushed before verification (${g.commit.slice(0,7)}${g.unverified_at?`, ${new Date(g.unverified_at*1000).toLocaleString()}`:''}) · unverified`:'';
const pushText=r=>r.state==='synced'?(r.commit?`Pushed ${r.commit.slice(0,7)} to GitHub (before verification).`:'Nothing to push.'):`GitHub push failed: ${r.message||r.reason}${(r.excerpt||[]).length?' — '+r.excerpt.join(' | '):''}${backupWarning(r)?' '+backupWarning(r):''}`;
const backupWarning=g=>(g.warnings||[]).length?'WARN: likely push-protection hits before pushing: '+g.warnings.slice(0,5).map(w=>`${w.type} in ${w.path}:${w.line}${w.commit?` (commit ${w.commit})`:''}`).join('; '):'';
function renderProjects(){
  const repoInfo=$('github-project-repository'),selected=state.portfolio.projects.find(p=>p.id===state.project);repoInfo.replaceChildren();if(selected?.repository){repoInfo.append(document.createTextNode(selected.repository));if(selected.github_tier)repoInfo.append(element('small',tierLabel(selected.github_tier),'github-tier'));}
  if(state.restricted){
    const button=element('button',selected?projectLabel(selected):'','project-button selected');
    $('projects').replaceChildren(...(selected?[button]:[]));
  }else{
    const label=selected?projectLabel(selected):'All';
    const node=$('current-project');
    if(node.projectLabel!==label){node.textContent=label;node.projectLabel=label;}
    renderMachineBack();
    const p=selected,hints=[p?p.path:'Global manager conversation and portfolio'];
    if(p?.github_backup){
      hints.push(`GitHub commit: ${p.github_backup.commit||'unknown'}`);
      if(p.github_backup.state==='waiting-for-deploy')hints.push('GitHub backup: waiting for deploy');
    }
    if(unverifiedNote(p?.github_backup))hints.push(unverifiedNote(p.github_backup));
    if(p?.github_backup?.state==='needs-attention')hints.push(`GitHub backup: ${backupSummary(p.github_backup)}. Local commits retained; retrying automatically.`);
    if(p?.github_sync?.busy_note&&!['warning','diverged'].includes(p.github_sync.state))hints.push('GitHub sync deferred: '+p.github_sync.busy_note);
    if(['warning','diverged','busy'].includes(p?.github_sync?.state))hints.push(p.github_sync.reason);
    const title=hints.join('\n');if(node.title!==title)node.title=title;
  }
  if(!$('project-menu').hidden)refreshProjectMenu();
  renderProjectAvailability();
}
function closeProjectMenu(focus=false){$('project-menu').closest('.navigation').classList.remove('project-menu-open');$('project-menu').hidden=true;$('project-menu-button').setAttribute('aria-expanded','false');if(focus)$('project-menu-button').focus({preventScroll:true});}
let stashedProjectsOpen=false,renderingProjectMenu=false;
const visibilityPending=new Set();
function renderProjectAvailability(){
  for(const c of $('project-menu').querySelectorAll('input'))c.disabled=visibilityPending.has(c.dataset.visibility);
}
// Recording controls can expand the sticky navigation; keep notices below it.
if(window.ResizeObserver)new ResizeObserver(entries=>{
  document.documentElement.style.setProperty('--nav-height',`${entries[0].target.getBoundingClientRect().height}px`);
}).observe(document.querySelector('.navigation'));
async function setProjectVisibility(p,visible){
  const restoreFocus=$('project-menu').contains(document.activeElement);
  visibilityPending.add(p.id);renderProjectAvailability();renderAudio();
  try{
    const updated=await api(`/api/projects/${p.id}/visibility`,{method:'PUT',body:JSON.stringify({visible})});
    ++refreshVersion;
    const current=state.portfolio.projects.find(p=>p.id===updated.id);if(current)current.visible=updated.visible;
    if(!visible&&state.project===p.id)await selectProject(recentContext(),p.id);
    else renderProjects();
  }finally{visibilityPending.delete(p.id);renderProjectMenu();renderAudio();
    if(restoreFocus&&!$('project-menu').hidden&&document.activeElement===document.body){const target=$('project-menu').querySelector(`[data-visibility="${p.id}"]`);(target?.closest('details:not([open])')?.querySelector('summary')||target||$('project-menu-button')).focus({preventScroll:true});}
  }
}
let machinesLoaded=false;
function sameOrigin(url){try{const u=new URL(url);return u.origin===location.origin;}catch{return false;}}
// The way back (a hold on the machine button, machine-menu.js). Machines are different origins, so a switch carries the machine being left in the URL fragment.
// The fragment is untrusted: it only selects an entry of this installation's own list, whose URL is the one opened.
// A project id beside it (machine-menu.js) only selects one of this machine's own projects, after signing in if needed.
// `connections=1` opens Main's Connections screen (connections.js), also after signing in, and changes nothing.
const MACHINE_FROM_KEY='ai-manager-machine-from',MACHINE_PROJECT_KEY='ai-manager-machine-project',MACHINE_CONNECTIONS_KEY='ai-manager-machine-connections';
// The project viewed before this one: {project} on this machine, {url,project} on another (no project: the one last open
// there). Each machine keeps its own, and a switch tells the destination what was left.
const PREVIOUS_KEY='linko-previous-project';
// The other machine this one was left for, while nothing here was opened since. The installed app always starts on its
// own machine, so a new launch follows this to where it was closed. `#resume` is such a launch arriving.
const AWAY_KEY='linko-away-machine',LAUNCHED_KEY='linko-launched',RESUME_HASH='#resume';
const machineProjectId=id=>/^[A-Za-z0-9_-]{1,64}$/.test(id||'')?id:null;
function machineKey(url){try{const u=new URL(url);return u.origin+u.pathname.replace(/\/+$/,'');}catch{return '';}}
let resumeLaunch=false,resumeProblem='';
// Only a new window opening the installed app's start page resumes: never a reload, Back, a link or a share, and never
// twice in one window, so two machines cannot send it back and forth.
function noteLaunch(){
  if(typeof location==='undefined')return;
  try{
    const resumed=location.hash===RESUME_HASH;
    if(resumed)history.replaceState(history.state,'',location.pathname+location.search);
    if(sessionStorage.getItem(LAUNCHED_KEY))return;
    resumeLaunch=resumed||(!location.hash&&!location.search&&location.pathname==='/'&&matchMedia('(display-mode: standalone)').matches
      &&performance.getEntriesByType('navigation')[0]?.type==='navigate');
    if(!resumeLaunch)sessionStorage.setItem(LAUNCHED_KEY,'1');
  }catch{}
}
function forgetAway(){try{localStorage.removeItem(AWAY_KEY);}catch{}}
// Asked of this machine's own server: an address that does not answer would leave the app on a browser error page.
async function machineAvailable(m){
  try{const row=(await api('/api/machines/versions')).machines.find(x=>x.id===m.id);return ['latest','behind'].includes(row?.state);}
  catch{return false;}
}
async function resumeAway(){
  if(!resumeLaunch)return false;
  resumeLaunch=false;
  let away=null;try{sessionStorage.setItem(LAUNCHED_KEY,'1');away=localStorage.getItem(AWAY_KEY);}catch{}
  if(!away||state.restricted)return false;
  let target=null;
  try{target=(await api('/api/machines')).machines.find(m=>!m.self&&!sameOrigin(m.url)&&m.url===away);}catch{}
  if(!target)return false;
  if(!await machineAvailable(target)){resumeProblem=target.name+' is unavailable. Opened this machine instead.';return false;}
  const url=new URL(target.url);url.hash=RESUME_HASH;location.replace(url.href);return true;
}
function savePrevious(value){try{localStorage.setItem(PREVIOUS_KEY,JSON.stringify(value));localStorage.removeItem(MACHINE_FROM_KEY);}catch{}}
// Where a hold goes, or null when nothing distinct is saved or it is no longer listed.
function previousProject(){
  let saved=null;try{saved=JSON.parse(localStorage.getItem(PREVIOUS_KEY));}catch{}
  if(!saved)return null;
  if(saved.url){
    const machine=(state.machines||[]).find(m=>!m.self&&!sameOrigin(m.url)&&m.url===saved.url);
    return machine?{machine,project:machineProjectId(saved.project),name:machine.name}:null;
  }
  const p=state.portfolio?.projects.find(p=>p.id===saved.project&&p.visible!==false&&!['archived','removed'].includes(p.status));
  return p&&p.id!==state.project?{project:p.id,name:displayName(p)}:null;
}
function takeMachineFragment(){
  if(typeof location==='undefined'||!location.hash?.startsWith('#from='))return;
  const sent=new URLSearchParams(location.hash.slice(1)),from=sent.getAll('from').slice(0,2),project=sent.get('project')||'';
  history.replaceState(history.state,'',location.pathname+location.search);
  forgetAway();
  try{localStorage.setItem(MACHINE_FROM_KEY,JSON.stringify({from,left:machineProjectId(sent.get('left'))}));}catch{}
  try{if(machineProjectId(project))sessionStorage.setItem(MACHINE_PROJECT_KEY,project);else sessionStorage.removeItem(MACHINE_PROJECT_KEY);}catch{}
  try{if(sent.get('connections')==='1')sessionStorage.setItem(MACHINE_CONNECTIONS_KEY,'1');}catch{}
}
// The project another machine's menu asked for, once, and only when it is one this machine shows.
async function takeMachineProject(){
  let id=null;try{id=sessionStorage.getItem(MACHINE_PROJECT_KEY);}catch{}
  if(!id)return null;
  let found=null;
  try{found=(await api('/api/portfolio')).projects.find(p=>p.id===id&&p.visible!==false&&p.status!=='archived');}
  catch(error){if(error.status===401)throw error;}  // signing in again still honors it
  sessionStorage.removeItem(MACHINE_PROJECT_KEY);
  if(found)showView('chat');
  return found?.id||null;
}
function switchMachine(m,project,connections){
  const url=new URL(m.url),from=new URLSearchParams(),self=(state.machines||[]).find(x=>x.self||sameOrigin(x.url));
  // The listed address is what the other machine's list most likely holds; the current one is the fallback.
  if(self)from.append('from',self.url);
  from.append('from',location.origin);if(project)from.append('project',project);if(state.project)from.append('left',state.project);if(connections)from.append('connections','1');url.hash=from.toString();
  // Back can return here without the destination saying anything, so what is viewed next is noted before leaving.
  savePrevious({url:m.url,project:project||null});try{localStorage.setItem(AWAY_KEY,m.url);}catch{}
  // From the open menu, its history entry is the one replaced: Back returns to this page, not to a closed menu.
  if(history.state?.machineMenu)location.replace(url.href);else location.assign(url.href);
}
function machineLetters(m,list){
  const letters=x=>Array.from(x.name.replace(/\s+/g,'')),first=x=>(letters(x)[0]||'').toLocaleUpperCase();
  return first(m)+(list.some(x=>x.id!==m.id&&first(x)===first(m))?letters(m)[1]||'':'');
}
function renderMachineBack(){
  const button=$('machine-back-button'),list=state.machines;if(!list)return;
  const others=list.filter(m=>!m.self&&!sameOrigin(m.url));
  try{
    const arrived=JSON.parse(localStorage.getItem(MACHINE_FROM_KEY));
    if(arrived){
      localStorage.removeItem(MACHINE_FROM_KEY);
      for(const url of arrived.from){const found=others.find(m=>machineKey(m.url)===machineKey(url));if(found){savePrevious({url:found.url,project:arrived.left});break;}}
    }
  }catch{}
  const back=previousProject();button.hidden=!!state.restricted;
  const label='All machines and projects'+(back?'. Hold to go to '+back.name:'');
  const text=back?.machine?machineLetters(back.machine,list):'▦';
  if(button.textContent!==text)button.textContent=text;
  if(button.title!==label){button.setAttribute('aria-label',label);button.title=label;}
  button.setAttribute('aria-haspopup','dialog');
}
$('machine-back-button').onclick=()=>{if(typeof openMachineMenu==='function')openMachineMenu();};
noteLaunch();takeMachineFragment();
// A rejected save keeps the form open and says why in one short line under it (state.machineNote), not only in a toast.
async function saveMachines(list){
  let r;try{r=await api('/api/machines',{method:'PUT',body:JSON.stringify({machines:list})});}
  catch(error){state.machineNote=error.message;renderProjectMenu();return false;}
  state.machines=r.machines;renderMachineBack();state.machineForm=false;state.machineDraft=null;state.machineNote='';renderProjectMenu();if(typeof loadMachineVersions==='function')loadMachineVersions(true);return true;
}
async function findMachines(){
  try{const r=await api('/api/machines/discover',{method:'POST',body:'{}'});state.machines=r.machines;renderMachineBack();state.machineNote=(r.added.length?`Found ${r.added.length} new: ${r.added.map(a=>a.name).join(', ')}. `:'')+(r.summary||`No new machines (${r.probed} probed)`);state.machineDetails=r.details||[];if(typeof loadMachineVersions==='function')loadMachineVersions(true);}
  catch(error){state.machineNote=error.message;state.machineDetails=[];}
  renderProjectMenu();
}
function loadMachineHere(){machinesLoaded=true;return api('/api/machines').then(r=>{state.machines=r.machines;state.machinesMain=r.main;renderMachineBack();refreshProjectMenu();}).catch(()=>{machinesLoaded=false;});}
function renderMachines(section){
  const list=state.machines||[],editable=state.machinesMain!==false;
  if(!machinesLoaded){machinesLoaded=true;api('/api/machines').then(r=>{state.machines=r.machines;state.machinesMain=r.main;renderMachineBack();if(!$('project-menu').hidden)refreshProjectMenu();}).catch(()=>{machinesLoaded=false;});}
  for(const m of list){
    const row=element('div',undefined,'project-menu-machine');
    if(m.self||sameOrigin(m.url)){row.append(element('span','✓ '+m.name,undefined),typeof machineVersion==='function'?machineVersion(m):'');row.classList.add('current');}
    else{const go=element('button',m.name);go.title=m.url;go.dataset.machine=m.id;go.onclick=()=>switchMachine(m);row.append(go,typeof machineVersion==='function'?machineVersion(m):'');}
    const edit=element('button','✎');edit.type='button';edit.setAttribute('aria-label','Edit '+m.name);edit.onclick=()=>{const name=prompt('Machine name',m.name);if(name===null)return;const url=prompt('Machine URL',m.url);if(url===null)return;action(()=>saveMachines(list.map(x=>x.id===m.id?{...x,name,url}:x)))();};
    const del=element('button','×');del.type='button';del.setAttribute('aria-label','Remove '+m.name);del.onclick=action(()=>saveMachines(list.filter(x=>x.id!==m.id)));
    if(editable)row.append(edit,del);section.append(row);
  }
  if(state.machineNote)section.append(element('div',state.machineNote,'project-menu-machine-note'));
  if(state.machineDetails?.length){const list=element('ul',undefined,'project-menu-machine-details');for(const line of state.machineDetails)list.append(element('li',line));section.append(list);}
  if(!editable)return;
  if(!state.machineForm){
    const open=element('button','Add machine');open.type='button';open.dataset.project='add-machine';open.onclick=()=>{state.machineForm=true;state.machineDraft=null;state.machineNote='';renderProjectMenu();menu_focus_machine();};section.append(open);
    if(versionState?.data?.main){const find=element('button','Find machines');find.type='button';find.dataset.project='find-machines';find.onclick=action(findMachines);section.append(find);}
    return;}
  const form=element('form',undefined,'project-menu-machine-form'),name=element('input'),url=element('input'),add=element('button','Save'),cancel=element('button','Cancel');
  name.placeholder='Name';name.maxLength=60;name.setAttribute('aria-label','Machine name');url.placeholder='http://100.x.y.z:8787';url.type='text';url.inputMode='url';form.noValidate=true;url.setAttribute('aria-label','Machine URL');add.type='submit';cancel.type='button';
  cancel.onclick=()=>{state.machineForm=false;state.machineDraft=null;state.machineNote='';renderProjectMenu();};
  form.onsubmit=event=>{event.preventDefault();action(()=>saveMachines([...list,{name:name.value,url:url.value}]))();};
  // Periodic refreshes rebuild this form: keep typed values in state and restore them.
  const draft=state.machineDraft||(state.machineDraft={name:'',url:''});name.value=draft.name;url.value=draft.url;
  name.oninput=()=>{draft.name=name.value;};url.oninput=()=>{draft.url=url.value;};
  form.append(name,url,add,cancel);section.append(form);
}
function menu_focus_machine(){$('project-menu').querySelector('.project-menu-machine-form input')?.focus({preventScroll:true});}
// Background refreshes: skip when nothing shown changed, wait while the user selects or types in the menu.
let projectMenuSig=null,projectMenuDeferred=false;
function projectMenuSignature(){return JSON.stringify([state.portfolio?.projects,state.portfolio?.auto_mode,state.project,state.restricted,state.machines,state.machinesMain,state.machineForm,state.machineDraft,state.machineNote,state.pushResult,state.githubStatus,stashedProjectsOpen,typeof versionState!=='undefined'?[versionState.data,versionState.peers]:null]);}
function projectMenuBusy(){const menu=$('project-menu'),sel=document.getSelection();
  if(sel&&!sel.isCollapsed&&sel.rangeCount&&menu.contains(sel.getRangeAt(0).commonAncestorContainer))return true;
  const a=document.activeElement;return !!a&&menu.contains(a)&&(a.tagName==='TEXTAREA'||(a.tagName==='INPUT'&&!['checkbox','radio','button'].includes(a.type)));}
function refreshProjectMenu(){
  if($('project-menu').hidden)return;
  if(projectMenuSignature()===projectMenuSig)return;
  if(projectMenuBusy()){projectMenuDeferred=true;return;}
  renderProjectMenu();
}
document.addEventListener('selectionchange',()=>{if(projectMenuDeferred&&!$('project-menu').hidden&&!projectMenuBusy()){projectMenuDeferred=false;refreshProjectMenu();}});
$('project-menu').addEventListener('focusout',()=>setTimeout(()=>{if(projectMenuDeferred&&!$('project-menu').hidden&&!projectMenuBusy()){projectMenuDeferred=false;refreshProjectMenu();}},0));
function renderProjectMenu(){
  projectMenuDeferred=false;
  const menu=$('project-menu'),active=menu.contains(document.activeElement)?document.activeElement:null;
  const machineInputs=[...menu.querySelectorAll('.project-menu-machine-form input')],machineIndex=active?machineInputs.indexOf(active):-1,machineSel=machineIndex>=0?[active.selectionStart,active.selectionEnd]:null;
  const focusKey=active?.dataset.visibility,focused=active?.dataset.project,summaryFocused=active?.tagName==='SUMMARY',scroll=menu.scrollTop;renderingProjectMenu=true;
  const content=$('project-menu-content');content.replaceChildren();
  if(typeof renderVersionHead==='function')renderVersionHead(content);
  const group=label=>{const section=element('div',undefined,'project-menu-group');section.setAttribute('role','group');section.setAttribute('aria-label',label);content.append(section);return section;};
  if(!state.restricted){const ideas=element('button','Project ideas');ideas.dataset.project='ideas';ideas.onclick=()=>{closeProjectMenu(true);showView('ideas');};group('Future projects').append(ideas);const addUser=element('button','Add user');addUser.dataset.project='add-user';addUser.onclick=action(openOnboarding);group('Users').append(addUser);renderMachines(group('Machines'));}
  const projects=group('Projects and stashed projects');
  const addRow=(p,parent,stashed)=>{
    const row=element('div',undefined,'project-menu-row'),checkbox=element('input');checkbox.type='checkbox';checkbox.checked=!stashed;
    checkbox.dataset.visibility=p.id;checkbox.setAttribute('aria-label',`Show ${projectLabel(p)} in navigation`);
    checkbox.onchange=action(()=>setProjectVisibility(p,checkbox.checked));const toggle=element('label',undefined,'project-visibility-toggle');toggle.append(checkbox);row.append(toggle);
    const badge=visibilityBadge(p);
    if(stashed)row.append(element('span',projectLabel(p)));
    else{const button=element('button',projectLabel(p),state.project===p.id?'selected':'');button.dataset.project=p.id;button.setAttribute('aria-pressed',String(state.project===p.id));
      button.onclick=action(async()=>{closeProjectMenu(true);await openProject(p.id);});row.append(button);}
    if(badge)row.append(badge);
    // Status text wraps beneath the name row so a long message can never squeeze the project name.
    const status=element('div',undefined,'project-menu-status');
    if(p.github_sync?.busy_note&&!['warning','diverged'].includes(p.github_sync.state))status.append(element('span',p.github_sync.busy_note,'muted sync-deferred'));
    if(['warning','diverged','busy'].includes(p.github_sync?.state))status.append(element('span',p.github_sync.reason,`${p.github_sync.state==='busy'?'muted sync-deferred':'warning sync-reason'}`));
    if(p.github_backup?.state==='needs-attention'){const g=p.github_backup;status.append(element('span',backupSummary(g),'warning backup-reason'));if(backupWarning(g))status.append(element('span',backupWarning(g),'warning backup-warn'));}
    if(unverifiedNote(p.github_backup))status.append(element('span',unverifiedNote(p.github_backup),'muted backup-unverified'));
    if(status.children.length)row.append(status);
    parent.append(row);
  };
  const sorted=[...state.portfolio.projects].sort(compareContexts);
  for(const p of sorted.filter(p=>p.visible!==false))addRow(p,projects,false);
  const stashed=sorted.filter(p=>p.visible===false);
  if(stashed.length){const details=element('details'),summary=element('summary',`Stashed projects (${stashed.length})`);details.open=stashedProjectsOpen;
    // The click records the new state at once: `toggle` fires later, after a background render may have rebuilt the menu.
    summary.onclick=()=>{stashedProjectsOpen=!details.open;};details.ontoggle=()=>{if(details.isConnected)stashedProjectsOpen=details.open;};details.append(summary);for(const p of stashed)addRow(p,details,true);projects.append(details);}
  const actions=group('Project actions');
  if(state.project){const rename=element('button','Change display name');rename.dataset.project='rename';rename.onclick=()=>{closeProjectMenu();renameProject();};actions.append(rename);}
  if(!state.restricted){
    const selected=state.portfolio.projects.find(p=>p.id===state.project);if(selected?.repository){const info=element('p',selected.repository,'muted');if(selected.github_tier)info.append(element('small',tierLabel(selected.github_tier),'github-tier'));actions.append(info);}
    const tier=selected?.github_tier||'personal',offline=tier==='offline';
    if(state.project&&!offline){const pull=element('button','Pull updates now');pull.dataset.project='github-pull';pull.onclick=action(async()=>{pull.disabled=true;try{const result=await api(`/api/projects/${state.project}/pull`,{method:'POST'});notice(result.reason);await refresh(false);}finally{pull.disabled=false;}});actions.append(pull);}
    if(state.project&&!offline&&selected?.repository){const push=element('button','Push to GitHub now');push.dataset.project='github-push';push.title='Pushes main without waiting for the full tests';
      push.onclick=action(async()=>{push.disabled=true;const project=state.project;
        try{const result=await api(`/api/projects/${project}/push`,{method:'POST'});state.pushResult={project,ok:result.state==='synced',text:pushText(result)};}
        catch(error){state.pushResult={project,ok:false,text:`GitHub push failed: ${error.message}`};}
        finally{push.disabled=false;}
        await refresh(false);renderProjectMenu();});actions.append(push);
      if(state.pushResult?.project===state.project)actions.append(element('p',state.pushResult.text,`push-result ${state.pushResult.ok?'muted':'warning'}`));}
    const canRename=state.machinesMain===true
      ? state.githubStatus?.personal?.configured||state.githubStatus?.company?.configured
      : state.project&&!offline&&state.githubStatus?.[tier]?.configured;
    if(canRename){const rename=element('button','Rename project');rename.dataset.project='github-rename';rename.title='Renames the GitHub repository and its folder on the hosting machine';rename.onclick=()=>{closeProjectMenu();renameGithubProject();};actions.append(rename);}
    const create=element('button','Create project');create.dataset.project='github-create';create.onclick=action(async()=>{closeProjectMenu();await createGithubProject();});actions.append(create);
    const imp=element('button','Import from GitHub');imp.dataset.project='github-import';imp.onclick=action(async()=>{closeProjectMenu();openImportSheet();});actions.append(imp);
    const local=element('button','Create offline project');local.dataset.project='offline-create';local.title='Local-only: git repository on main, never uploaded anywhere';local.onclick=action(async()=>{closeProjectMenu();createOfflineProject();});actions.append(local);
    if(state.project){const remove=element('button','Delete project…','danger');remove.dataset.project='delete';remove.onclick=action(async()=>{closeProjectMenu(true);await openDeleteProject();});actions.append(remove);}
    const settings=element('button','Settings');settings.dataset.project='github-settings';settings.onclick=openGithubSettings;group('Settings').append(settings);
  }
  if(!state.restricted){const auto=state.portfolio.auto_mode||{};content.append(element('p',auto.full?`Autonomy: Full (${auto.used_24h||0}/${auto.daily_limit??'no limit'} auto tasks today)`:auto.enabled?`Auto mode: on (${auto.used_24h||0}/${auto.daily_limit||10} today)`:'Auto mode: off','muted project-menu-auto-mode'));const day=auto.usage_24h||{};content.append(element('p',`Tokens today: ${day.estimated?'~':''}${(day.tokens||0).toLocaleString('en-US')}`,'muted project-menu-usage'));}
  renderProjectAvailability();
  if(focusKey!==undefined){const target=menu.querySelector(`[data-visibility="${focusKey}"]`);(target?.closest('details:not([open])')?.querySelector('summary')||target)?.focus({preventScroll:true});}
  else if(focused!==undefined)menu.querySelector(`[data-project="${focused}"]`)?.focus({preventScroll:true});
  else if(summaryFocused)menu.querySelector('summary')?.focus({preventScroll:true});
  if(machineIndex>=0){const input=menu.querySelectorAll('.project-menu-machine-form input')[machineIndex];if(input){input.focus({preventScroll:true});try{input.setSelectionRange(...machineSel);}catch{}}}
  menu.scrollTop=scroll;renderingProjectMenu=false;projectMenuSig=projectMenuSignature();
}
$('project-menu-close').onclick=()=>closeProjectMenu(true);
$('project-menu-button').onclick=()=>{closeChatMenu();if(typeof closeHarnessMenu==='function')closeHarnessMenu();if(!$('project-menu').hidden){closeProjectMenu(true);return;}renderProjectMenu();$('project-menu').hidden=false;$('project-menu').closest('.navigation').classList.add('project-menu-open');$('project-menu-button').setAttribute('aria-expanded','true');$('project-menu').querySelector('[aria-pressed="true"]')?.focus({preventScroll:true});$('project-menu').scrollTop=0;};
$('project-menu').onkeydown=event=>{
  const controls=[...$('project-menu').querySelectorAll('button:not(:disabled),input:not(:disabled),summary')].filter(e=>e.getClientRects().length),index=controls.indexOf(document.activeElement);
  if(event.key==='Escape'){event.preventDefault();closeProjectMenu(true);}
  if(event.key==='Tab'&&controls.length){if(event.shiftKey&&index===0){event.preventDefault();controls.at(-1).focus();}else if(!event.shiftKey&&index===controls.length-1){event.preventDefault();controls[0].focus();}}
  if(['ArrowDown','ArrowUp','Home','End'].includes(event.key)){event.preventDefault();controls[event.key==='Home'?0:event.key==='End'?controls.length-1:(index+(event.key==='ArrowDown'?1:-1)+controls.length)%controls.length]?.focus();}
};
$('project-menu').addEventListener('focusout',event=>{if(!renderingProjectMenu&&event.relatedTarget&&!$('project-menu').contains(event.relatedTarget)&&event.relatedTarget!==$('project-menu-button'))closeProjectMenu();});
document.addEventListener('pointerdown',event=>{if(!event.target.closest('#project-menu')&&!event.target.closest('#project-menu-button'))closeProjectMenu();});
function closeChatMenu(focus=false){$('chat-menu').closest('.navigation').classList.remove('chat-menu-open');$('chat-menu').hidden=true;$('chat-menu-button').setAttribute('aria-expanded','false');if(focus)$('chat-menu-button').focus({preventScroll:true});}
function openChatMenu(last=false){closeProjectMenu();if(typeof closeHarnessMenu==='function')closeHarnessMenu();$('chat-menu').hidden=false;$('chat-menu').closest('.navigation').classList.add('chat-menu-open');$('chat-menu-button').setAttribute('aria-expanded','true');const buttons=chatMenuButtons();buttons[last?buttons.length-1:0]?.focus();}
function chatMenuButtons(){return [...$('chat-menu').querySelectorAll('button[role]:not(:disabled):not([hidden])')];}
$('chat-menu-button').onclick=()=>{$('chat-menu').hidden?openChatMenu():closeChatMenu(true);};
$('chat-menu-button').onkeydown=event=>{if(['ArrowDown','ArrowUp'].includes(event.key)){event.preventDefault();openChatMenu(event.key==='ArrowUp');}};
$('chat-menu').onkeydown=event=>{
  const buttons=chatMenuButtons(),index=buttons.indexOf(document.activeElement);
  if(event.key==='Escape'){event.preventDefault();event.stopPropagation();closeChatMenu(true);}
  if(['ArrowDown','ArrowUp','Home','End'].includes(event.key)){event.preventDefault();buttons[event.key==='Home'?0:event.key==='End'?buttons.length-1:(index+(event.key==='ArrowDown'?1:-1)+buttons.length)%buttons.length]?.focus();}
  if(event.key==='Tab'){
    const close=$('chat-menu').querySelector('.window-close');
    if(event.shiftKey&&index===0){event.preventDefault();close.focus();}
    else if(!event.shiftKey&&event.target===close&&buttons.length){event.preventDefault();buttons[0].focus();}
    else closeChatMenu(true);
  }
};
$('chat-menu').addEventListener('focusout',event=>{if(!$('chat-menu').contains(event.relatedTarget)&&event.relatedTarget!==$('chat-menu-button'))closeChatMenu();});
document.addEventListener('pointerdown',event=>{if(!event.target.closest('#chat-menu')&&!event.target.closest('#chat-menu-button'))closeChatMenu();});

function setAiMessages(enabled){
  $('show-ai-messages').setAttribute('aria-checked',String(enabled));
  if((state.showAiMessages!==false)===enabled)return;
  const list=$('messages'),top=list.scrollTop,bounds=list.getBoundingClientRect();
  const retained=list.clientHeight?[...list.querySelectorAll('[data-message]:not([data-hide-ai])')]:[];
  const anchor=retained.find(row=>row.getBoundingClientRect().bottom>bounds.top)||retained.at(-1);
  const anchorTop=anchor?.getBoundingClientRect().top;
  const targetTop=anchorTop>=bounds.bottom?bounds.top:anchorTop;
  state.showAiMessages=enabled;
  document.body.classList.toggle('hide-ai-messages',!enabled);
  list.scrollTop=anchor?list.scrollTop+anchor.getBoundingClientRect().top-targetTop:top;
  if(enabled){
    measureProjectMessages(list);
    measureProjectMessages($('history-detail-messages'));
  }
  updateCopyActions();
}
$('show-ai-messages').onmousedown=event=>event.preventDefault();
$('show-ai-messages').onclick=async()=>{
  if(state.aiMessagesSaving)return;
  $('show-ai-messages').focus({preventScroll:true});
  cancelInitialChat();
  const enabled=state.showAiMessages===false;
  state.aiMessagesSaving=true;state.aiMessagesRevision=(state.aiMessagesRevision||0)+1;
  setAiMessages(enabled);
  fillHiddenHistory();
  try{
    const saved=await api('/api/chat/ai-messages',{method:'PUT',body:JSON.stringify({enabled})});
    setAiMessages(saved.enabled);
  }catch(error){setAiMessages(!enabled);notice('Could not save AI messages: '+error.message);}
  finally{state.aiMessagesSaving=false;state.aiMessagesRevision++;fillHiddenHistory();}
};
// The owner's own tap on a project, or a project they just created or imported, always lands in its Conversation.
// selectProject() alone keeps the current view, for refreshes and other internal reselection.
function openProject(id){
  if(!state.restricted&&id!==state.project&&state.history?.messages.length&&typeof leaveProjectChat==='function'){
    leaveProjectChat(state.project,state.history.conversation.id);
  }
  if(typeof officeWide==='function'&&!officeWide())setOfficeSidebar(false,false);
  showView('chat');
  const selected=selectProject(id);
  rememberContext(state.project);
  return selected;
}
// `gone` is the project an automatic fallback leaves: it must not replace a later choice made in another window.
// `listing` is a portfolio of this context that was just loaded.
async function selectProject(id,gone,listing=null){
  if(id&&state.portfolio?.projects.find(p=>p.id===id)?.visible===false)id=null;
  closeChatMenu();if(typeof closeHarnessMenu==='function')closeHarnessMenu();
  if(id!==state.project)audioChanged();
  // Restoring, reselecting and leaving a project that is gone keep the one saved before.
  if(!gone&&state.project&&id!==state.project)savePrevious({project:state.project});
  $('task-list').replaceChildren();
  if(state.draftContextReady){state.drafts.set(state.draftKey,$('message-input').value);saveDrafts();}
  cacheCurrentChat();
  const selection=++state.selection;
  cancelInitialChat();initialChatPosition=true;
  clearTodoSelection();state.todos=[];renderTodoCount(0);renderTodos(true);
  state.olderLoading=false;
  if(id!==state.project&&(!gone||savedContext()===gone))rememberContext(id);
  state.project=id;if(typeof setUsageProvider==='function')setUsageProvider(null,true);state.detail=null;state.memoryPage=null;clearTimeout(state.memoryTimer);renderMemory();state.source?.close();state.source=null;
  state.execution=null;state.history=null;$('messages').replaceChildren();state.olderLoaded=false;state.olderHasMore=false;updateChatActions();
  $('message-input').value='';$('message-input').disabled=true;state.draftContextReady=false;state.draftKey=null;
  typedDraft='';typedEdit=false;
  $('stop-chat').hidden=true;$('send').disabled=state.pending.has(id);renderAttachments();renderAudio();
  state.preview=false;
  state.portfolio={projects:[],...state.portfolio,scope_project_id:undefined,tasks:[],questions:[],activity:null,stoppable:null};
  renderProjects();renderTasks();renderQuestions();
  if(typeof projectChatListChanged==='function')projectChatListChanged();
  // Chat sync starts immediately, from the cached chat's cursor; neither drawing that chat nor the portfolio delays it.
  state.history=chatCache.get(id)?.history||null;
  const loading=Promise.all([loadHistory(selection),refresh(false,listing)]);
  state.history=null;restoreCachedChat(selection);
  await loading;
  if(selection!==state.selection)return;
  if(state.view==='memory')await loadMemory(selection);
  if(state.view==='search')await searchHistory();
  if(selection===state.selection&&submissions.has(id))await sendSubmission();
}

function projectName(id){const p=state.portfolio?.projects.find(p=>p.id===id);return p?displayName(p):'All';}
async function loadMemory(selection=state.selection){if(!state.project){renderMemory();return;}const project=state.project;const data=await api(`/api/projects/${project}/memory-page`);if(selection!==state.selection||project!==state.project)return;state.memoryPage=data;renderMemory();}
// Compact host-agent line in the harness menu (idle / running / waiting / stuck / login expired); a red dot on the button when it needs the owner.
function hostAgentText(a){
  const ago=t=>{if(!t)return 'never';const m=Math.max(0,Math.round((Date.now()/1000-t)/60));return m<1?'just now':m+' min ago';};
  const head={idle:'Host agent idle',running:'Host agent running',waiting:'Host agent waiting to retry',stuck:'Host agent stuck',login_expired:'Host agent login expired'}[a.state]||'Host agent';
  const job=a.job?` · ${a.job.title}${a.started_at?' · started '+ago(a.started_at):''}`:'';
  return `${head}${job} · heartbeat ${ago(a.heartbeat)}${a.launcher_update?' · launcher needs updating':''}${a.last_error?' · '+a.last_error:''}`;
}
function renderHostAgent(){
  const line=$('host-agent-line'),a=state.restricted?null:state.portfolio?.host_agent;
  const show=!!a&&a.installed;line.hidden=!show;line.textContent=show?hostAgentText(a):'';line.dataset.state=show?a.state:'';
  const bad=show&&['stuck','login_expired'].includes(a.state);
  if(bad)$('harness-button').dataset.hostAgent='bad';else delete $('harness-button').dataset.hostAgent;
}
// The Tasks tab number and its "Running now" lines come from the server's one answer (progress.py). While updates fail
// for longer than this, neither is shown as live.
const ACTIVITY_STALE_MS=90000;
function watchActivity(){
  clearTimeout(state.activityTimer);state.activityStale=false;
  state.activityTimer=setTimeout(()=>{state.activityStale=true;renderTasks();},ACTIVITY_STALE_MS);
}
function setLine(node,text){if(node.lineText!==text){node.lineText=text;node.textContent=text;}}
function renderActivityLines(list,lines,time){
  const existing=new Map([...list.children].map(row=>[row.dataset.key,row])),keys=new Set(lines.map(line=>line.key));
  for(const [key,row] of existing)if(!keys.has(key))row.remove();
  for(const [index,line] of lines.entries()){
    let row=existing.get(line.key);
    if(!row){row=element('li');row.dataset.key=line.key;row.append(element('strong'),' · ',element('span'),' · ',element('span'),element('small'));}
    const [title,step,since,reason]=row.children;
    setLine(title,line.title);setLine(step,line.step);setLine(since,time(line.since||Date.now()/1000,line.until));setLine(reason,line.reason||'');reason.hidden=!line.reason;
    if(list.children[index]!==row)list.insertBefore(row,list.children[index]||null);
  }
}
function renderActivity(tasks){
  const stale=!!state.activityStale,now=stale?null:state.portfolio.activity,running=now?.running||[],failed=now?.failed||[];
  const of=(...kinds)=>tasks.filter(t=>kinds.includes(t.waiting)).length,held=of('held','project'),scheduled=of('scheduled'),count=now?.count||0;
  const parts=[`${running.length} ongoing`,`${now?.queued||0} in line`,held&&`${held} held or paused`,scheduled&&`${scheduled} scheduled`,failed.length&&'host agent failed'].filter(Boolean);
  const label=stale?'not updated':parts.join(', ')+' · '+projectName(state.project);
  const number=$('task-count');setLine(number,count?String(count):'');number.hidden=!count;number.title=label;
  document.querySelector('.tabs [data-view=tasks]').setAttribute('aria-label','Tasks'+(stale||count||parts.length>2?' · '+label+(state.project||stale?'':' projects'):''));
  const lines=stale?[]:withStopLines(running);
  $('activity').hidden=!lines.length;renderActivityLines($('activity-lines'),lines,elapsed);
  $('activity-failed').hidden=!failed.length;renderActivityLines($('activity-failed'),failed,at=>elapsed(at)+' ago');
  $('activity-stale').hidden=!stale;
  return lines.length;
}
function recoveryLabel(record){const reasons={connection:'Waiting for connection',interrupted:'Recovering interrupted execution'};return (reasons[record.recovery_reason]||'Waiting')+(record.retry_at?' · Next attempt '+new Date(record.retry_at*1000).toLocaleString():'');}
function taskControlButton(task,label,command){
  const selection=state.selection,button=element('button',label);
  button.onclick=action(async()=>{
    if(selection!==state.selection)return;
    button.disabled=true;
    try{await api(`/api/tasks/${task.id}`,{method:'PATCH',body:JSON.stringify({action:command,revision:task.revision})});if(selection===state.selection)await refresh();}
    finally{button.disabled=false;}
  });
  return button;
}
function appendTaskControls(controls,t){
  if(t.status==='running')controls.append(taskStopButton(t));
  else if(t.waiting==='scheduled')controls.append(taskScheduleButton(t,'Reschedule'),taskControlButton(t,'Start now','start_now'),taskStopButton(t));
  else if(t.status==='queued')controls.append(taskControlButton(t,'Hold','hold'),taskScheduleButton(t,'Schedule'),taskStopButton(t));
  else if(t.status==='held')controls.append(taskControlButton(t,'Release','release'),taskScheduleButton(t,'Schedule'),taskStopButton(t));
  else if(t.status==='failed')controls.append(taskControlButton(t,'Continue','continue'));
}
const taskSections={running:'Running tasks',next:'Up next',scheduled:'Scheduled',failed:'Failed, not reported in the chat'};
const taskSection=t=>t.status==='running'?'running':t.status==='failed'?'failed':t.waiting==='scheduled'?'scheduled':'next';
function taskChip(t){return t.status==='running'?'Running':t.status==='failed'?'Failed':({held:'Held',retry:'Waiting',help:'Waiting',project:'Paused',scheduled:'Scheduled'})[t.waiting]||(t.next?'Next':'Queued');}
function taskReason(t){
  if(t.waiting==='held')return 'Skipped until you release it.'+(t.start_at*1000>Date.now()?` It is scheduled for ${startMoment(t.start_at)}.`:'')+(t.blocker?' '+t.blocker:'');
  if(t.waiting==='scheduled')return [t.project_status!=='active'&&`The project is ${t.project_status}, so this waits until it is active again.`,t.blocker].filter(Boolean).join(' ');
  if(t.waiting==='project')return `The project is ${t.project_status}, so this does not start.`+(t.blocker?' '+t.blocker:'');
  if(t.waiting==='help')return t.blocker||'Waiting for connected help';
  if(t.waiting==='retry')return `${t.blocker||'Waiting to try again'} · Next attempt ${localTime(t.retry_at)}`;
  return t.blocker||(t.start_at&&t.status==='queued'?'Its scheduled time has come. It starts when its turn comes.':'');
}
function elapsed(since,until=Date.now()/1000){const minutes=Math.max(0,Math.floor(until-since)/60|0),hours=Math.floor(minutes/60);return hours?`${hours} h ${minutes%60} min`:minutes?`${minutes} min`:'under a minute';}
function setAgentOutput(output,text){
  if(chatHasSelection(output))output._pendingAgentOutput=text;
  else if(output.textContent!==text){const scroll=output.scrollTop,left=output.scrollLeft;output.textContent=text;output.scrollTop=scroll;output.scrollLeft=left;delete output._pendingAgentOutput;}
}
// The card carries only the start of a long brief; the full text loads when it is opened.
async function loadTaskBrief(details){
  const revision=details.dataset.revision;if(!details.open||details.dataset.loaded===revision)return;
  details.dataset.loaded=revision;
  try{
    const {task}=await api(`/api/tasks/${details.closest('[data-task-id]').dataset.taskId}/execution-records`);
    if(details.dataset.loaded===revision)details.querySelector('p').textContent=task.description+(task.acceptance?'\n\nDone when:\n'+task.acceptance:'');
  }catch(error){delete details.dataset.loaded;throw error;}
}
function createTaskCard(t){
  const row=element('article',undefined,'panel task-card'),brief=element('details',undefined,'task-brief'),agent=element('details',undefined,'task-agent');
  row.dataset.taskId=t.id;
  brief.append(element('summary','Description'),element('p',t.description,'todo-details'));brief.ontoggle=action(()=>loadTaskBrief(brief));
  agent.append(element('summary','What the agent is doing'),element('pre',undefined,'agent-output'));
  row.append(element('div',undefined,'task-head'),element('p',undefined,'muted task-usage'),brief,agent,element('div',undefined,'task-controls'));
  return row;
}
function updateTaskCard(row,t){
  const stop=stopOfTask(t.id),over=stop&&(stopSettled(stop)||stop.state==='could_not_stop');
  const running=t.status==='running'&&!over,run=t.execution,started=run&&(run.work_started_at??run.started_at);
  row.dataset.section=over?'stopped':taskSection(t);
  // Buttons, focus and selected text stay put unless something shown here changed. Live values (time, tokens, output) update below.
  const serial=t.state==='queued'&&state.portfolio.one_by_one?.includes(t.project_id);
  const signature=JSON.stringify({...t,serial,execution:started,result_summary:null,usage_line:null,cost_line:null,project:projectName(t.project_id),stop:stop&&[stopLabel(stop),stopReason(stop)]});
  if(row.dataset.signature!==signature){
    row.dataset.signature=signature;
    const head=row.querySelector('.task-head'),controls=row.querySelector('.task-controls'),title=element('h3',t.title),line=element('div',undefined,'task-state');
    if(t.fast){const badge=element('span','fast','parallel-badge');badge.title='Fast lane: one light worker, no tests before the merge';title.append(' ',badge);}
    if(t.parallel&&!serial){const badge=element('span','parallel','parallel-badge');badge.title='May run in parallel with the project\'s other tasks';title.append(' ',badge);}
    line.append(element('span',over?stopLabel(stop):taskChip(t),'task-chip'));
    if(stop&&!over)line.append(element('span',stopLabel(stop),'task-phase'));
    else if(running)line.append(element('span',t.phase_label,'task-phase'));
    line.append(element('small',projectName(t.project_id)));
    head.replaceChildren(line,title);
    if(t.partner_title&&!serial)head.append(element('small','Runs beside '+t.partner_title.split('\n')[0],'task-harness'));
    if(running&&started){const time=element('p',undefined,'task-time');time.append(timestamp('Started',started),element('span',undefined,'task-elapsed'));head.append(time);}
    if(t.waiting==='scheduled'&&!over)head.append(element('p',undefined,'task-start'));
    const reason=stop?stopReason(stop):taskReason(t);if(reason)head.append(element('p',reason,'task-reason'));
    if(t.harness)head.append(element('small',`Harness: ${t.harness}`,'task-harness'));
    if(running&&t.model_line)head.append(element('small',t.model_line,'task-harness'));
    if(t.rounds&&!/repair round/i.test(t.phase_label||''))head.append(element('small',`Repair rounds ${t.rounds} of ${t.repair_limit}`));
    const history=element('button','History');history.onclick=action(()=>readHistory('task',t.id));
    controls.replaceChildren(timestamp('Created',t.created_at));if(!over)appendTaskControls(controls,t);controls.append(history);
  }
  row.querySelector('.task-usage').textContent=t.usage_line?'Tokens: '+t.usage_line+(t.cost_line?' · '+t.cost_line:''):'';
  const clock=row.querySelector('.task-elapsed');if(clock)clock.textContent=' · '+elapsed(started);
  const start=row.querySelector('.task-start');
  if(start){const text=`Starts ${startMoment(t.start_at)} · ${startsIn(t.start_at)}`;if(start.textContent!==text)start.textContent=text;}
  const brief=row.querySelector('.task-brief');brief.dataset.revision=t.revision;loadTaskBrief(brief).catch(()=>{});
  row.querySelector('.task-agent').hidden=!running;
  if(running)setAgentOutput(row.querySelector('pre'),[run?.output,run?.error].filter(Boolean).join('\n')||'No output yet.');
}
function renderTasks(){
  const serial=$('one-by-one');
  if(serial){
    const project=state.project,pressed=!!state.portfolio.one_by_one?.includes(project);
    serial.hidden=!!state.restricted||!project;
    serial.disabled=!pressed&&!state.portfolio.tasks.some(t=>t.project_id===project&&
      (t.state==='running'||t.state==='queued'&&!['held','scheduled'].includes(t.waiting)));
    serial.setAttribute('aria-pressed',String(pressed));
    serial.classList.toggle('primary',pressed);
    serial.onclick=action(async()=>{
      await api(`/api/projects/${project}/one-by-one`,{method:'PUT',body:JSON.stringify({enabled:!pressed})});
      await refresh(false);
    });
  }
  const listed=state.portfolio.tasks.filter(t=>!state.project||t.project_id===state.project),tasks=withStoppedTasks(listed);
  const list=$('task-list'),top=window.scrollY,focused=document.activeElement;
  const selection=window.getSelection(),selected=selection?.rangeCount&&list.contains(selection.anchorNode)&&list.contains(selection.focusNode)?{anchor:selection.anchorNode,start:selection.anchorOffset,focus:selection.focusNode,end:selection.focusOffset}:null;
  const reading=[...list.querySelectorAll('details[open] pre')].find(node=>{const box=node.getBoundingClientRect();return box.bottom>0&&box.top<innerHeight;});
  const readingY=reading?.getBoundingClientRect().top;
  const ongoing=renderActivity(listed);
  // One keyed row per heading and card: a row that is still shown is updated in place, never rebuilt.
  const wanted=[];let section='';
  for(const t of tasks){if(taskSection(t)!==section){section=taskSection(t);wanted.push({key:'section-'+section,section});}wanted.push({key:t.id,task:t});}
  if(!tasks.length&&!ongoing&&!state.activityStale)wanted.push({key:'empty'});
  const existing=new Map([...list.children].map(row=>[row.dataset.key,row])),keys=new Set(wanted.map(item=>item.key));
  for(const [key,row] of existing)if(!keys.has(key))row.remove();
  const rows=wanted.map(({key,task,section})=>{
    let row=existing.get(key);
    if(!row){row=task?createTaskCard(task):section?element('h3',taskSections[section],'task-section'):element('p','Nothing running or scheduled.','empty');row.dataset.key=key;}
    if(task)updateTaskCard(row,task);
    return row;
  });
  // Native moveBefore preserves interaction state; the fallback restores output scroll, selection and focus.
  const outputPositions=[...list.querySelectorAll('pre')].map(node=>({node,top:node.scrollTop,left:node.scrollLeft}));
  for(const [index,row] of rows.entries()){const before=list.children[index];if(row!==before){if(row.parentNode===list&&typeof list.moveBefore==='function')list.moveBefore(row,before||null);else list.insertBefore(row,before||null);}}
  for(const position of outputPositions){position.node.scrollTop=position.top;position.node.scrollLeft=position.left;}
  if(selected?.anchor.isConnected&&selected.focus.isConnected)selection.setBaseAndExtent(selected.anchor,selected.start,selected.focus,selected.end);
  if(focused!==document.activeElement&&list.contains(focused))focused.focus({preventScroll:true});
  if(state.view==='tasks')window.scrollTo({top:reading?.isConnected?window.scrollY+reading.getBoundingClientRect().top-readingY:top,behavior:'instant'});
  updateComposer();renderStops();
}
document.addEventListener('selectionchange',()=>{for(const output of document.querySelectorAll('.agent-output')){if(output._pendingAgentOutput!==undefined&&!chatHasSelection(output)){const top=output.scrollTop,left=output.scrollLeft;output.textContent=output._pendingAgentOutput;delete output._pendingAgentOutput;output.scrollTop=top;output.scrollLeft=left;}}});

function renderQuestions(){$('questions').replaceChildren();for(const q of state.portfolio.questions.filter(q=>!state.project||q.project_id===state.project)){const request=JSON.parse(q.request),form=element('form',undefined,'panel');form.append(element('h3','Codex needs your answer · '+projectName(q.project_id)));if(q.kind==='item/tool/requestUserInput'){for(const question of request.questions){const label=element('label',question.question),input=element('input');input.name=question.id;input.required=true;if(question.options)label.append(element('small',question.options.map(x=>x.label).join(' / ')));label.append(input);form.append(label);}form.append(element('button','Send answer','primary'));form.onsubmit=action(async event=>{event.preventDefault();await api(`/api/questions/${q.id}/answer`,{method:'POST',body:JSON.stringify({answers:Object.fromEntries(new FormData(form))})});await refresh();});}else{form.append(element('pre',JSON.stringify(request,null,2)));for(const [label,approve] of [['Confirm exact action',true],['Decline',false]]){const b=element('button',label);b.type='button';b.onclick=action(async()=>{await api(`/api/questions/${q.id}/answer`,{method:'POST',body:JSON.stringify({answers:{approve}})});await refresh();});form.append(b);}}$('questions').append(form);}}
async function loadHistory(selection=state.selection,before=null){
  if(selection!==state.selection)return;
  if(before&&state.olderLoading)return;
  if(before){cancelInitialChat();state.olderLoading=true;}
  const project=state.project,query=new URLSearchParams(),watchGroups=[];
  if(project)query.set('project_id',project);
  if(before)query.set('before',before);
  else if(state.history?.cursor){
    query.set('since',state.history.cursor);
    // A Wiki line and a fast-lane result also change in place (Retry, Undo), possibly on another device.
    const watch=state.history.messages.filter(m=>(m.execution_id&&m.finished_at===null)||m.project_message?.status).map(m=>m.id);
    for(const m of [...state.history.messages.filter(m=>m.role==='wiki').slice(-5),...state.history.messages.filter(m=>m.fast_result).slice(-5)])watch.push(m.id);
    for(let i=0;i<watch.length;i+=100)watchGroups.push(watch.slice(i,i+100));
  }
  const request=before?null:state.loadHistoryRequest=(state.loadHistoryRequest||0)+1;
  if(!watchGroups.length)watchGroups.push([]);
  const aiRevision=state.aiMessagesRevision;
  let moved=false,loaded=false;
  try{
    for(const watched of watchGroups){
      query.delete('watch');if(watched.length)query.set('watch',watched.join(','));
      do{
        const contextRevision=typeof chatContextRevision==='number'?chatContextRevision:0;
        const history=await api(`/api/history?${query}`);
        if(selection!==state.selection||project!==state.project||(!before&&request!==state.loadHistoryRequest))return;
        if(typeof chatContextRevision==='number'&&contextRevision!==chatContextRevision&&
           history.conversation.id===state.history?.conversation.id)history.context_choice=state.history.context_choice;
        // The chat's start moved (compaction, Archive part): an incremental page cannot show rows placed before the
        // cursor, such as the compaction summary, so the latest page replaces what is shown.
        if(history.incremental&&state.history&&history.first_position!==state.history.first_position){
          query.delete('since');query.delete('watch');state.history.cursor=null;moved=true;continue;}
        if(moved)history.reset=true;
        if(!before&&!state.aiMessagesSaving&&aiRevision===state.aiMessagesRevision&&typeof history.show_ai_messages==='boolean')setAiMessages(history.show_ai_messages);
        renderHistory(history,selection,before);
        loaded=true;
        cacheCurrentChat();updatesRecovered('history');
        if(before&&state.olderHasMore&&history.messages.length&&history.messages.every(m=>!messageShown(m))){
          before=state.history.messages[0].id;query.set('before',before);continue;
        }
        if(history.reset||!state.history.cursor)return;
        if(!before)query.set('since',state.history.cursor);
        if(!history.sync_has_more)break;
      }while(selection===state.selection);
    }
  }catch(error){if(selection===state.selection)updatesUnavailable(error,'history');throw error;}
  finally{
    if(selection===state.selection){
      if(before)state.olderLoading=false;
      if(loaded)fillHiddenHistory();
    }
  }
}
function fillHiddenHistory(){
  if(state.view!=='chat'||state.showAiMessages!==false)return;
  const list=$('messages');
  if(list.clientHeight&&list.scrollHeight<=list.clientHeight&&state.history?.messages.some(m=>!messageShown(m)))loadOlderChat();
}
function loadOlderChat(){
  const before=state.history?.messages[0]?.id;
  if(before&&state.olderHasMore&&!state.olderLoading)loadHistory(state.selection,before).catch(()=>{});
}
function renderHistory(history,selection,before=null,cached=false){
  const messages=$('messages'),fresh=state.history?.conversation.id!==history.conversation.id||history.reset;
  const previousTop=messages.scrollTop,previousHeight=messages.scrollHeight;
  const previous=state.history,changed=[...new Map([...history.messages,...(history.updates||[])].map(m=>[m.id,m])).values()].sort((a,b)=>a.position-b.position);
  const loaded=new Map((fresh?[]:previous.messages).map(m=>[m.id,m]));
  for(const m of changed)loaded.set(m.id,m);
  for(const [id,m] of loaded)if(history.deleted_message_ids?.includes(id)||
    (history.first_position!=null&&m.position<history.first_position)||history.first_position===null)loaded.delete(id);
  state.history={...history,updates:[],messages:[...loaded.values()].sort((a,b)=>a.position-b.position),
    cursor:before?previous?.cursor:history.cursor,
    has_more:before?history.has_more:history.incremental?previous?.has_more:history.has_more};
  history.messages=changed.filter(m=>loaded.has(m.id));
  if(fresh||before||(!history.incremental&&!state.olderLoaded))state.olderHasMore=history.has_more;
  if(fresh)state.olderLoaded=false;
  if(before)state.olderLoaded=true;
  if(state.history.messages[0]?.position===history.first_position){state.olderHasMore=false;state.history.has_more=false;}
  bindChatDraft(history.conversation.id,previous?.conversation.id);
  updateChatActions();
  if(fresh||!state.history.messages.length)messages.replaceChildren();
  const olderAnchor=before?messages.firstElementChild:null;
  const rows=new Map([...messages.querySelectorAll('[data-message]')].map(row=>[row.dataset.message,row]));
  // Only explicit deletion/retention metadata removes already loaded rows.
  for(const [id,row] of rows)if(!loaded.has(id))row.remove();
  for(const m of history.messages){
    let row=rows.get(m.id);
    if(!row){row=element('article',undefined,`message ${m.role}`);row.setAttribute('aria-label',messageAuthor(m));const body=element('div'),label=element('div',undefined,'message-label');label.append(element('span',undefined,'badge'));body.append(label,element('div',messageText(m),'message-content'));row.append(body);row.dataset.message=m.id;const next=state.history.messages.find(other=>other.position>m.position&&rows.has(other.id));messages.insertBefore(row,next?rows.get(next.id):olderAnchor);rows.set(m.id,row);}
    if(m.project_message){
      renderProjectMessage(row,m);
      renderMessageActions(row,m,history.conversation.id);
      continue;
    }
    // Reply/stream completion does not establish requested-task acceptance or deployment.
    const badge=row.querySelector('.badge'),label=row.querySelector('.message-label');
    label.hidden=m.status==='completed';
    badge.textContent=m.status==='waiting'&&m.retry_at?recoveryLabel(m):m.status;
    badge.className=`badge ${m.status==='completed'?'':m.status}`;
    if(m.wiki_update)renderWikiLine(row.querySelector('.message-content'),m);
    else updateMessageContent(row.querySelector('.message-content'),messageText(m),m.role,false);
    renderMessageAttachments(row,m);renderParallelBadge(row,m);renderFastResult(row,m);renderMessageActions(row,m,history.conversation.id);

  }
  measureProjectMessages(messages);
  if(before){messages.scrollTop=previousTop+messages.scrollHeight-previousHeight;return;}
  if(!fresh)messages.scrollTop=previousTop;
  const settle=fresh||(state.preview&&initialChatPosition);state.preview=cached;
  if(settle){initialChatPosition=true;positionInitialChat(selection);}
  const active=state.history.messages.find(m=>m.role==='assistant'&&m.execution_id&&m.execution_status&&m.finished_at===null);
  state.execution=active?.execution_id||null;
  $('stop-chat').hidden=!active;$('send').disabled=state.pending.has(state.project);
  $('status-label').textContent=cached?'Syncing saved chat…':active?(active.status==='waiting'?recoveryLabel(active):active.status==='queued'?'Queued':'Thinking / responding'):'Ready to help';
  if(!cached){state.source?.close();state.source=null;if(active)attachStream(active.execution_id,active.id,active.stream_cursor);}
  updateChatActions();
}
function renderMessageActions(row,message,conversation){
  if(!['user','assistant'].includes(message.role))return;
  row._wholeMessage=message;
  let controls=row.querySelector('.message-actions');
  if(!controls){
    controls=element('details',undefined,'message-actions');
    const toggle=element('summary','⌄');toggle.setAttribute('aria-label','Message actions');toggle.title='Message actions';
    const buttons=element('div',undefined,'message-action-buttons'),copy=element('button','Copy'),remove=element('button','Delete');
    copy.type=remove.type='button';remove.className='message-delete';
    copy.onclick=action(async()=>{await copyText(row._wholeMessage.content);controls.open=false;});
    remove.onclick=()=>confirmMessageDelete(row._wholeMessage,conversation);
    const sent=element('span',undefined,'message-sent-time'),speak=element('button');
    speak.type='button';speak.className='message-speak';setSpeechButton(speak,'idle');
    speak.onclick=()=>toggleSpeech(row,speak);
    buttons.append(sent,copy,remove,speak);controls.append(toggle,buttons);row.append(controls);
  }
  {const sent=controls.querySelector('.message-sent-time'),ts=Number(message.created_at);
   sent.textContent=ts>0?new Date(ts*1000).toLocaleString(undefined,{day:'numeric',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}):'';}
  if(row.lastElementChild!==controls)row.append(controls);
  const m=row._wholeMessage;
  controls.querySelector('.message-delete').disabled=['queued','streaming','waiting','processing'].includes(m.status)||(!!m.execution_id&&m.finished_at===null);
}
const speechIcons={
  idle:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 4.7a.7.7 0 0 0-1.2-.5L6.4 7.6a1.4 1.4 0 0 1-1 .4H3a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2.4a1.4 1.4 0 0 1 1 .4l3.4 3.4a.7.7 0 0 0 1.2-.5z"/><path d="M16 9a5 5 0 0 1 0 6"/><path d="M19.4 18.4a9 9 0 0 0 0-12.8"/></svg>',
  loading:'<svg class="speak-spinner" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-6.2-8.6"/></svg>',
  playing:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2.5"/></svg>'};
const speechLabels={idle:'Read aloud',loading:'Generating speech',playing:'Stop reading'};
function setSpeechButton(button,mode){button.dataset.state=mode;button.innerHTML=speechIcons[mode];button.title=button.ariaLabel=speechLabels[mode];}
// A short silent WAV played inside the click gesture unlocks the element for the later real clip (mobile autoplay rules).
function silentWavUrl(){const b=new ArrayBuffer(46),v=new DataView(b),w=(o,t)=>[...t].forEach((c,i)=>v.setUint8(o+i,c.charCodeAt(0)));
  w(0,'RIFF');v.setUint32(4,38,true);w(8,'WAVE');w(12,'fmt ');v.setUint32(16,16,true);v.setUint16(20,1,true);v.setUint16(22,1,true);
  v.setUint32(24,8000,true);v.setUint32(28,16000,true);v.setUint16(32,2,true);v.setUint16(34,16,true);w(36,'data');v.setUint32(40,2,true);
  return URL.createObjectURL(new Blob([b],{type:'audio/wav'}));}
const speech={audio:null,button:null,urls:[],controller:null};
function stopSpeech(){
  speech.controller?.abort();
  if(speech.audio){speech.audio.onended=speech.audio.onerror=null;speech.audio.pause();}
  for(const url of speech.urls)URL.revokeObjectURL(url);
  if(speech.button){setSpeechButton(speech.button,'idle');speech.button.disabled=false;}
  Object.assign(speech,{audio:null,button:null,urls:[],controller:null});
}
function speechFailed(controller,message){if(speech.controller!==controller)return;stopSpeech();notice('Read aloud failed: '+message);}
function toggleSpeech(row,button){
  const wasThis=speech.button===button;
  if(speech.button)stopSpeech();
  if(wasThis)return;
  const controller=new AbortController(),audio=new Audio(),unlock=silentWavUrl();
  Object.assign(speech,{button,controller,audio,urls:[unlock]});
  setSpeechButton(button,'loading');
  // Synchronous, still inside the click: create and start the element before any await.
  audio.src=unlock;try{audio.play()?.catch(()=>{});}catch{}
  return (async()=>{
    try{
      const response=await fetch('/api/audio/speak',{method:'POST',signal:controller.signal,
        headers:{'Content-Type':'application/json','X-CSRF-Token':state.csrf||''},body:JSON.stringify({text:row._wholeMessage.content})});
      if(!response.ok){let detail;try{detail=(await response.json()).detail;}catch{}throw new Error(typeof detail==='string'?detail:`server returned HTTP ${response.status}.`);}
      const blob=await response.blob();
      if(speech.controller!==controller)return;
      if(!blob.size)throw new Error('the server returned no audio.');
      const url=URL.createObjectURL(blob.type.startsWith('audio/')?blob:new Blob([blob],{type:'audio/mpeg'}));speech.urls.push(url);
      audio.pause();
      audio.onended=()=>{if(speech.controller===controller)stopSpeech();};
      audio.onerror=()=>speechFailed(controller,'the browser could not play the audio'+(audio.error?.code?` (media error ${audio.error.code}).`:'.'));
      audio.src=url;
      setSpeechButton(button,'playing');
      await audio.play();
    }catch(error){
      if(error.name==='AbortError'&&speech.controller!==controller)return;
      speechFailed(controller,error.name==='NotAllowedError'?'your browser blocked audio playback. Tap the button again.':error.message);
    }
  })();
}
function confirmMessageDelete(message,conversation){
  const project=state.project,selection=state.selection;
  $('chat-confirm-title').textContent='Delete this message?';
  $('chat-confirm-description').textContent='Remove this entire '+(message.role==='assistant'?'assistant response':'message')+' from chat and history? Internal task and recovery evidence is retained.';
  $('chat-archive-label').hidden=true;$('chat-confirm-submit').textContent='Delete message';
  $('chat-confirm-submit').className='danger';$('chat-confirm-error').textContent='';
  $('chat-confirm-form').onsubmit=async event=>{
    event.preventDefault();const button=$('chat-confirm-submit');if(button.disabled)return;button.disabled=true;
    try{
      if(selection!==state.selection)throw new Error('Context changed. Select the message and confirm again.');
      await api('/api/chat/message/delete',{method:'POST',body:JSON.stringify({project_id:project,conversation_id:conversation,message_id:message.id,confirmed:true})});
      $('chat-confirm').close();
      if(selection===state.selection){
        for(const container of [$('messages'),$('history-detail-messages')])for(const row of container.querySelectorAll('[data-message]'))if(row.dataset.message===message.id)row.remove();
        if(state.savedHistory?.conversation.id===conversation)state.savedHistory.messages=state.savedHistory.messages.filter(m=>m.id!==message.id);
        await loadHistory(selection);
      }
    }catch(error){$('chat-confirm-error').textContent=error.message;}finally{button.disabled=false;}
  };
  $('chat-confirm').showModal();
}
function messageText(m){if(m.attachments?.length&&!m.content)return '';return m.content||(m.status==='failed'?(m.execution_error||'Response failed.'):m.status==='interrupted'?'Stopped.':m.status==='completed'?'No text response.':m.status==='waiting'?recoveryLabel(m):m.status==='queued'?'Queued':'Thinking…');}
function messageAuthor(message){return message.role==='user'?'You':message.role==='worker'?'Bot result':'Bot Boss';}
function messageShown(message,enabled=state.showAiMessages){return enabled!==false||!message.project_message?.hideable;}
function projectMessageHeading(message){
  if(!message.sender)return '';
  const name=party=>party.machine.remote?`${party.machine.name} · ${party.name}`:party.name;
  return `${name(message.sender)} → ${name(message.recipient)}`;
}
function renderProjectMessage(row,message){
  const data=message.project_message,signature=JSON.stringify(data);
  if(row._projectMessage===signature)return;
  row._projectMessage=signature;
  row.classList.add('project-message');
  row.classList.toggle('project-message-compact',!!data.compact||!data.sender);
  row.dataset.projectMessageKind=data.kind;
  row.toggleAttribute('data-hide-ai',data.hideable);
  const expanded=row.querySelector('.project-message-more')?.getAttribute('aria-expanded')==='true';
  const body=row.firstElementChild,heading=projectMessageHeading(data);
  body.replaceChildren();
  if(heading){
    const meta=element('div',undefined,'project-message-meta'),when=new Date(data.time*1000);
    const time=element('time',when.toLocaleTimeString(undefined,{hour:'2-digit',minute:'2-digit'}));
    time.dateTime=when.toISOString();time.title=when.toLocaleString();
    meta.append(element('span',heading),time);
    if(data.provenance==='host-check')meta.append(element('span','Host check'));
    body.append(meta);
    row.setAttribute('aria-label',heading);
  }
  if(data.text){
    const content=element('div',data.text,'message-content');
    body.append(content);
    if(!data.compact&&heading){
      content.id='project-message-text-'+message.id;
      const more=element('button',undefined,'project-message-more');
      more.type='button';more.hidden=true;more.setAttribute('aria-controls',content.id);
      const expand=enabled=>{
        content.classList.toggle('project-message-clamped',!enabled);
        more.setAttribute('aria-expanded',String(enabled));
        more.textContent=enabled?'Show less':'Show more';
      };
      expand(expanded);more.onclick=()=>expand(more.getAttribute('aria-expanded')!=='true');
      body.append(more);
    }
  }
  if(data.status)body.append(element('div',data.status,'project-message-state'));
}
function measureProjectMessages(list){
  for(const more of list.querySelectorAll('.project-message-more')){
    const content=more.previousElementSibling;
    if(content.clientWidth)more.hidden=more.getAttribute('aria-expanded')==='false'&&content.scrollHeight<=content.clientHeight;
  }
}
if(typeof ResizeObserver!=='undefined'){
  const observer=new ResizeObserver(entries=>{for(const {target} of entries)measureProjectMessages(target);});
  for(const id of ['messages','history-detail-messages'])observer.observe($(id));
}
function chatHasSelection(node=$('messages')){const selection=window.getSelection();return !!selection&&!selection.isCollapsed&&selection.containsNode(node,true);}
function updateMessageContent(node,text,role='assistant',preserve=true){
  const markdown=role==='assistant'||role==='worker';
  if(node._messageSource===text&&node.classList.contains('markdown')===markdown){delete node._pendingMessage;return;}
  if(chatHasSelection(node)){node._pendingMessage={text,role};return;}
  delete node._pendingMessage;
  // History batches restore scroll once. Reading scrollTop for every inserted
  // Markdown row forces a full layout per message on long conversations.
  if(markdown){const render=()=>node.replaceChildren(renderChatMarkdown(text));if(preserve)preserveChatPosition(render);else render();}
  else if(node.firstChild?.nodeType===Node.TEXT_NODE&&text.startsWith(node.textContent))node.firstChild.appendData(text.slice(node.textContent.length));
  else node.textContent=text;
  node.classList.toggle('markdown',markdown);node._messageSource=text;
}
// Rendering waits while text is selected; apply the latest authoritative source
// after selection clears, including a final history refresh that arrived earlier.
document.addEventListener('selectionchange',()=>{
  for(const node of document.querySelectorAll('.message-content')){
    const pending=node._pendingMessage;if(pending&&!chatHasSelection(node))updateMessageContent(node,pending.text,pending.role);
  }
});
function attachStream(execution,messageId,cursor=0){
  state.source?.close();state.execution=execution;
  const selection=state.selection,conversation=state.history?.conversation.id;
  const source=new EventSource(`/api/executions/${execution}/events?after=${cursor}`);state.source=source;
  const current=()=>state.source===source&&selection===state.selection&&conversation===state.history?.conversation.id&&!$('app').hidden;
  const reconcile=()=>{if(!current())return;source.close();state.source=null;loadHistory(selection).then(()=>{if(selection===state.selection)updatesRecovered('history');}).catch(error=>{if(selection===state.selection)updatesUnavailable(error,'history');});};
  source.addEventListener('chat.delta',event=>{
    if(!current()||Number(event.lastEventId)<=cursor)return;cursor=Number(event.lastEventId);
    const data=JSON.parse(event.data),message=state.history?.messages.find(m=>m.id===messageId);
    if(!message)return;message.content=data.reset?data.delta:message.content+data.delta;
    const content=document.querySelector(`[data-message="${messageId}"] .message-content`);
    if(content&&!message.project_message)updateMessageContent(content,message.content,message.role);
  });
  source.addEventListener('chat.started',reconcile);
  source.addEventListener('recovery.scheduled',reconcile);
  source.addEventListener('chat.finished',reconcile);
  source.addEventListener('chat.aside',reconcile);  // a message was added beside the running turn (fast lane)
  source.addEventListener('stream.end',reconcile);
  source.addEventListener('stream.auth_expired',()=>{if(current())showAuth();});
  source.onopen=()=>{if(current())clearTimeout(state.reconcileTimer);};
  source.onerror=()=>{
    if(!current())return;$('status-label').textContent='Checking saved response…';
    clearTimeout(state.reconcileTimer);state.reconcileTimer=setTimeout(()=>{if(current())reconcile();},1000);
  };
}
function updateChatActions(){
  const tokens=state.history?.context_tokens;
  if($('chat-context'))$('chat-context').textContent=tokens?(tokens>=10000?Math.round(tokens/1000)+'k':String(tokens))+' tokens':'Unknown';
  const disabled=!state.history?.messages.length||state.pending.has(state.project)||!!state.execution||state.history.messages.some(m=>['queued','streaming','waiting'].includes(m.status));
  for(const id of ['archive-chat','clear-chat'])$(id).disabled=disabled;
  $('compact-chat').disabled=!state.history?.messages.length;if(typeof renderCompactionNotice==='function')renderCompactionNotice();
  if(typeof renderWikiControls==='function')renderWikiControls();
  if(typeof renderKeepTicks==='function')renderKeepTicks();
  if(typeof renderChatContext==='function')renderChatContext();
  if(typeof renderOpusButton==='function')renderOpusButton();
  updateChatTrashAvailability();
  updateCopyActions();
  renderAttachments();
}
function updateCopyActions(){
  const visible=state.history?.messages.some(m=>messageShown(m));
  const mayHaveEarlier=state.showAiMessages===false&&state.olderHasMore;
  for(const id of ['copy-all','copy-five'])$(id).disabled=(!visible&&!mayHaveEarlier)||!!state.copyingChat;
}
function updateChatTrashAvailability(){
  const changing=state.pending.has(state.project)||submissions.has(state.project)||!!state.execution||!!audioState.session;
  const files=attachmentDraft(state.project).length||attachmentState.uploads.has(state.project);
  $('restore-trash').disabled=!state.history?.trash||changing||!!files;
  $('restore-trash').title=files?'Send or remove draft attachments before restoring a different chat':'Restore cleared chat; swaps with a nonempty current chat';
  $('empty-trash').disabled=!state.history?.trash||changing;
}
async function copyChat(all){
  const history=state.history;if(!history?.messages.length||state.copyingChat)return;
  const latest=history.messages.map(m=>({...m}));
  const enabled=state.showAiMessages,shown=m=>messageShown(m,enabled);
  state.copyingChat=true;updateChatActions();
  try{
    let messages=latest.filter(shown);
    if(all||(enabled===false&&messages.length<5&&state.olderHasMore)){
      const query=new URLSearchParams();if(history.conversation.project_id)query.set('project_id',history.conversation.project_id);
      const pages=[];let page,count=0;
      do{
        page=await api(`/api/chat-history/${encodeURIComponent(history.conversation.id)}?${query}`);
        const visible=page.messages.filter(shown);pages.push(visible);count+=visible.length;
        if(page.has_more)query.set('before',page.messages[0].id);
      }while(page.has_more&&(all||count<5));
      messages=pages.reverse().flat();
      const streaming=new Map(latest.filter(m=>['queued','streaming','waiting'].includes(m.status)).map(m=>[m.id,m]));
      messages=messages.map(m=>{const live=streaming.get(m.id);return live&&live.content.length>m.content.length?live:m;});
    }
    if(!all)messages=messages.slice(-5);
    await copyText(messages.map(m=>{
      const project=m.project_message;
      const author=(project&&projectMessageHeading(project))||messageAuthor(m);
      return `${author}:\n${project?[project.text,project.status].filter(Boolean).join('\n'):m.content}`;
    }).join('\n\n'));
    showChatNotice(all?'Copied the whole chat.':`Copied the latest ${messages.length} message${messages.length===1?'':'s'}.`);
  }finally{state.copyingChat=false;updateChatActions();}
}
async function copyText(text){
  try{if(navigator.clipboard?.writeText){await navigator.clipboard.writeText(text);return;}}catch{}
  const selection=window.getSelection(),ranges=Array.from({length:selection.rangeCount},(_,i)=>selection.getRangeAt(i).cloneRange()),focused=document.activeElement;
  const input=element('textarea');input.value=text;input.className='clipboard-fallback';input.setAttribute('aria-hidden','true');document.body.append(input);
  try{input.select();if(!document.execCommand('copy'))throw new Error('Could not copy to the clipboard. Select the chat text and copy it manually.');}
  finally{input.remove();focused?.focus({preventScroll:true});selection.removeAllRanges();for(const range of ranges)selection.addRange(range);}
}
for(const [id,all] of [['copy-all',true],['copy-five',false]])$(id).onclick=()=>{closeChatMenu(true);return copyChat(all).catch(error=>notice('Rejected or failed: '+error.message));};
function showChatNotice(text){
  $('chat-notice').textContent=text;$('chat-notice').hidden=false;
  clearTimeout(state.chatNoticeTimer);state.chatNoticeTimer=setTimeout(()=>$('chat-notice').hidden=true,NOTICE_MS);
}
function confirmChatReset(archive){
  closeChatMenu(true);
  if(!state.history?.messages.length)return;
  const project=state.project,selection=state.selection,history=state.history;
  const keepLast=archive&&typeof keepCount==='function'?keepCount('archive'):0;
  if(keepLast&&!history.has_more&&history.messages.length<=keepLast)return showChatNotice(`This chat has ${keepLast} messages or fewer, so nothing was archived.`);
  const run=async()=>{
    const result=await api(archive?'/api/chat/archive':'/api/chat/clear',{method:'POST',body:JSON.stringify({project_id:project,conversation_id:history.conversation.id,last_message_id:history.messages.at(-1).id,confirmed:true,title:archive?$('chat-archive-name').value:'',...(archive?{keep_last:keepLast}:{})})});
    if($('chat-confirm').open)$('chat-confirm').close();
    showChatNotice(result.message);
    if(selection===state.selection){state.source?.close();state.source=null;state.execution=null;$('stop-chat').hidden=true;$('send').disabled=false;await loadHistory(selection);}
  };
  if(!archive&&!history.trash)return action(run)();  // Restore brings it back; only replacing an earlier trash loses something
  $('chat-confirm-title').textContent=keepLast?'Archive earlier messages?':archive?'Archive all?':'Clear this chat?';
  $('chat-confirm-description').textContent=keepLast?`Save every message before the latest ${keepLast} of the ${projectName(project)} chat in a searchable archive. The latest ${keepLast} messages stay in this chat.`:archive?`Save the entire ${projectName(project)} conversation in a searchable archive and start a fresh chat.`:`Move the current ${projectName(project)} chat to the single trash slot? It replaces the previous trash. Restore swaps with a nonempty current chat. Archives, tasks and recovery evidence are preserved.`;
  $('chat-archive-label').hidden=!archive;
  $('chat-archive-name').value=`${projectName(project)} · ${new Date().toLocaleString()}`.slice(0,120);
  $('chat-confirm-submit').textContent=keepLast?'Archive earlier':archive?'Archive all':'Clear chat';
  $('chat-confirm-submit').className=archive?'primary':'danger';$('chat-confirm-error').textContent='';
  $('chat-confirm-form').onsubmit=async event=>{
    event.preventDefault();const button=$('chat-confirm-submit');if(button.disabled)return;button.disabled=true;
    try{
      await run();
    }catch(error){$('chat-confirm-error').textContent=error.message;}finally{button.disabled=false;}
  };
  $('chat-confirm').showModal();
}
$('archive-chat').onclick=()=>confirmChatReset(true);$('clear-chat').onclick=()=>confirmChatReset(false);
$('chat-confirm-cancel').onclick=()=>$('chat-confirm').close();
function changeTrash(restore){
  closeChatMenu(true);const history=state.history;if(!history?.trash)return;
  const project=state.project,selection=state.selection;
  const run=async()=>{
    if(selection!==state.selection||audioState.session||(restore&&(attachmentDraft(project).length||attachmentState.uploads.has(project)||submissions.has(project))))throw new Error('Chat or draft attachments changed. Try again.');
    const result=await api('/api/chat/trash/'+(restore?'restore':'empty'),{method:'POST',body:JSON.stringify({project_id:project,conversation_id:history.conversation.id,last_message_id:history.messages.at(-1)?.id||null,trash_id:history.trash.conversation_id,confirmed:true})});
    if($('chat-confirm').open)$('chat-confirm').close();
    notice(result.message);if(selection===state.selection)await loadHistory(selection);
  };
  if(restore)return action(run)();  // it swaps back
  $('chat-confirm-title').textContent='Empty Trash?';
  $('chat-confirm-description').textContent='Remove the cleared chat from the recoverable trash slot? Conversation and task evidence remains retained internally.';
  $('chat-archive-label').hidden=true;$('chat-confirm-submit').textContent='Empty Trash';
  $('chat-confirm-submit').className='danger';$('chat-confirm-error').textContent='';
  $('chat-confirm-form').onsubmit=async event=>{
    event.preventDefault();const button=$('chat-confirm-submit');if(button.disabled)return;button.disabled=true;
    try{
      await run();
    }catch(error){$('chat-confirm-error').textContent=error.message;}finally{button.disabled=false;}
  };$('chat-confirm').showModal();
}
$('restore-trash').onclick=()=>changeTrash(true);$('empty-trash').onclick=()=>changeTrash(false);
function historyQuery(){const query=new URLSearchParams();if(state.project)query.set('project_id',state.project);return query;}
async function searchHistory(append=false){
  const request=state.historyRequest=(state.historyRequest||0)+1,query=historyQuery(),offset=append?state.historyOffset||0:0;
  query.set('search',$('history-search').value);query.set('offset',offset);
  $('history-scope').textContent=projectName(state.project);$('history-search-status').textContent='Searching…';
  if(!append){$('history-results').replaceChildren();$('history-more').hidden=true;$('history-detail').hidden=true;state.detailRequest=(state.detailRequest||0)+1;}
  const data=await api('/api/chat-history?'+query);if(request!==state.historyRequest)return;
  for(const chat of data.conversations){
    const row=element('article',undefined,'history-result'),button=element('button',chat.title||'Current chat');
    button.onclick=action(()=>openSavedHistory(chat.id,false,chat.match_count?$('history-search').value:''));row.append(button,element('small',`${chat.archived_at?'Archived '+new Date(chat.archived_at*1000).toLocaleString():chat.open?'Active conversation':'Parked chat'} · ${chat.message_count} messages${$('history-search').value?' · '+chat.match_count+' matching messages':''}`));$('history-results').append(row);
  }
  state.historyOffset=offset+data.conversations.length;$('history-more').hidden=!data.has_more;
  $('history-search-status').textContent=state.historyOffset?`${state.historyOffset} chat${state.historyOffset===1?'':'s'}${data.has_more?' shown':''}. Select a chat to read its history.`:'No matching chats in this context.';
}
async function openSavedHistory(id,older=false,search=''){
  const request=state.detailRequest=(state.detailRequest||0)+1,query=historyQuery();
  if(older&&state.savedHistory?.messages.length)query.set('before',state.savedHistory.messages[0].id);
  query.set('search',older?state.savedHistory.search:search);
  const data=await api(`/api/chat-history/${encodeURIComponent(id)}?${query}`);if(request!==state.detailRequest)return;
  state.savedHistory=older?{...data,messages:[...data.messages,...state.savedHistory.messages]}:data;
  $('history-detail-title').textContent=data.conversation.title||'Current chat';
  $('history-detail-meta').textContent=`${projectName(state.project)} · ${data.conversation.archived_at?'Archived '+new Date(data.conversation.archived_at*1000).toLocaleString():'Active conversation'}${data.search?' · Messages matching “'+data.search+'”':''}`;
  $('history-full').hidden=!data.search;
  $('history-detail-messages').replaceChildren();
  for(const m of state.savedHistory.messages){
    const row=element('article',undefined,`message ${m.role}`),body=element('div');
    row.setAttribute('aria-label',messageAuthor(m));row.append(body);row.dataset.message=m.id;
    if(m.project_message)renderProjectMessage(row,m);
    else{
      const content=element('div',undefined,'message-content');
      body.append(element('small',new Date(m.created_at*1000).toLocaleString(),'history-time'),content);
      if(m.wiki_update)renderWikiLine(content,m);else updateMessageContent(content,m.content,m.role);
    }
    renderMessageAttachments(row,m);renderFastResult(row,m);renderMessageActions(row,m,id);$('history-detail-messages').append(row);
  }
  if(!state.savedHistory.messages.length)$('history-detail-messages').append(element('p','This chat is empty.','empty'));
  $('history-older').hidden=!data.has_more;$('history-detail').hidden=false;
  measureProjectMessages($('history-detail-messages'));
  if(!older)$('history-detail').scrollIntoView({block:'start'});
}
$('messages').addEventListener('scroll',()=>{if($('messages').scrollTop<80&&!initialChatPosition)loadOlderChat();},{passive:true});
// An upward wheel at the very top has no scroll event to trigger the load above.
$('messages').addEventListener('wheel',e=>{if(e.deltaY<0&&$('messages').scrollTop<80&&!initialChatPosition)loadOlderChat();},{passive:true});
let readerRequest=0;
async function readHistory(kind,id){
  const request=++readerRequest,selection=state.selection,query=historyQuery();
  const path=kind==='task'?`/api/tasks/${id}/execution-records`:`/api/executions/${id}/history`;
  const data=await api(path+'?'+query);if(selection!==state.selection||request!==readerRequest)return;
  $('reader-title').textContent=kind==='task'?'Task history':'Worker history';
  $('reader-content').replaceChildren();$('reader-controls').replaceChildren();
  const append=page=>{
    const content=element('pre',JSON.stringify(page,null,2));$('reader-content').append(content);
    for(const execution of page.executions||[]){const button=element('button','Read execution '+execution.id);button.onclick=action(()=>readHistory('worker',execution.id));$('reader-content').append(button);}
  };
  append(data);
  const more=(label,key,cursor)=>{
    if(cursor===null||cursor===undefined)return;
    const button=element('button',label);button.type='button';let next=cursor;
    button.onclick=action(async()=>{query.set(key,next);const page=await api(path+'?'+query);if(request!==readerRequest||selection!==state.selection)return;append(page);next=key==='before_execution'?page.before_execution:key==='output_offset'?page.next_output_offset:page.before_event;button.hidden=next===null||next===undefined;});$('reader-controls').append(button);
  };
  more('Load older events','before_event',data.before_event);
  more('Load older executions','before_execution',data.before_execution);
  if(kind==='worker')more('Read full output','output_offset',0);
  if(!$('history-reader').open)$('history-reader').showModal();
}
$('reader-close').onclick=()=>$('history-reader').close();
$('history-reader').addEventListener('close',()=>readerRequest++);
$('history-more').onclick=action(()=>searchHistory(true));
$('history-older').onclick=action(()=>openSavedHistory(state.savedHistory.conversation.id,true));
$('history-full').onclick=action(()=>openSavedHistory(state.savedHistory.conversation.id));
function showView(view){if(view==='ideas'&&state.restricted)return;if(view==='ideas')loadProjectIdeas().catch(error=>notice(error.message));if(state.view==='chat'&&view!=='chat')cancelInitialChat();const returning=state.view!=='chat'&&view==='chat';closeChatMenu();if(view!=='chat')audioChanged();state.view=view;if(view!=='memory')clearTimeout(state.memoryTimer);$('app').classList.toggle('chat-layout',view==='chat');if(todoViews[view])loadTodos().catch(error=>notice(error.message));if(view==='settings'&&typeof loadChatMemorySettings==='function')loadChatMemorySettings().catch(error=>{$('chat-memory-effective').textContent=error.message;});if(view==='memory')loadMemory().catch(error=>notice(error.message));if(view==='search')searchHistory().catch(error=>notice(error.message));document.querySelectorAll('.view').forEach(node=>node.hidden=node.id!==`view-${view}`);document.querySelectorAll('.tabs button').forEach(b=>(b.classList.toggle('active',b.dataset.view===view),b.setAttribute('aria-current',b.dataset.view===view?'page':'false')));if(returning){initialChatPosition=true;positionInitialChat(state.selection);}}
function editor(title,fields,onSave,reloadContext=true,open=null){
  const dialog=$('editor'),form=$('editor-form'),cancel=$('editor-cancel'),save=form.querySelector('.primary');
  if(dialog.open)return;
  dialog.classList.remove('rename-editor');
  $('editor-title').textContent=title;$('editor-fields').replaceChildren();$('editor-error').textContent='';
  for(const f of fields){const label=element('label',f.label);let control;if(f.options){control=element('select');for(const [value,text] of f.options){const option=element('option',text);option.value=value;control.append(option);}}else{control=element(f.long?'textarea':'input');if(f.long)control.rows=f.rows||4;else control.type=f.type||'text';}control.name=f.name;control.value=f.value??'';control.required=!!f.required;control.readOnly=!!f.readonly;if(f.min!==undefined)control.min=f.min;if(f.max!==undefined)control.max=f.max;label.append(control);$('editor-fields').append(label);}
  let saving=false;
  // Closing a draft never submits or validates it. A dispatched save must finish before it can be dismissed.
  cancel.onclick=dialog.oncancel=event=>{event.preventDefault();if(!saving)dialog.close();};
  cancel.disabled=save.disabled=false;cancel.textContent='Cancel';save.textContent='Save';
  form.onsubmit=async event=>{
    event.preventDefault();if(saving)return;
    saving=true;cancel.disabled=save.disabled=true;save.textContent='Saving…';
    const values=Object.fromEntries(new FormData(form));
    try{
      const result=await onSave(values);if(result)actionResult(result);
      // A failed read after a successful write must not invite another submission of that write.
      if(reloadContext){try{await refresh();await(open?open(result):selectProject(state.project));}catch(error){notice('Saved, but project refresh failed: '+error.message);}}
      dialog.close();
    }catch(error){
      $('editor-error').textContent=error.message;
      if(error.steps?.length){
        $('editor-fields').querySelector('.rename-steps')?.remove();
        $('editor-fields').append(renameStepList(error.steps));
      }
    }
    finally{saving=false;cancel.disabled=save.disabled=false;save.textContent='Save';}
  };dialog.showModal();
  $('editor-fields').querySelector('input,select,textarea')?.focus();
}
function githubRemoteForms(remote){
  const match=String(remote||'').match(/^(?:git@github\.com:|ssh:\/\/git@github\.com\/|https:\/\/github\.com\/)([A-Za-z0-9._-]+\/[A-Za-z0-9._-]+?)(?:\.git)?\/?$/i);
  if(!match)return null;
  const repo=match[1].replace(/\.git$/i,'');
  return [['SSH',`git@github.com:${repo}.git`],['HTTPS',`https://github.com/${repo}.git`]];
}
async function copyRepositoryValue(value,button){
  try{
    if(navigator.clipboard?.writeText)await navigator.clipboard.writeText(value);
    else{
      const input=element('textarea');input.value=value;input.setAttribute('readonly','');input.style.position='fixed';input.style.opacity='0';$('editor').append(input);input.focus();input.select();
      const copied=document.execCommand('copy');input.remove();if(!copied)throw new Error('Copy unavailable');
    }
    button.textContent='Copied';clearTimeout(button.copyFeedbackTimer);button.copyFeedbackTimer=setTimeout(()=>{button.textContent='Copy';},1400);
  }catch{button.textContent='Copy failed';clearTimeout(button.copyFeedbackTimer);button.copyFeedbackTimer=setTimeout(()=>{button.textContent='Copy';},1800);}
}
function appendRepositoryLinks(remote){
  if(!remote)return;
  const github=githubRemoteForms(remote),rows=github||[['Repository',remote]];
  const section=element('div',undefined,'project-repository-links');section.setAttribute('aria-label','Repository links');
  for(const [label,value] of rows){
    const row=element('div',undefined,'project-repository-row'),name=element('span',label,'project-repository-label'),address=element('code',value,'project-repository-value'),button=element('button','Copy','project-repository-copy');
    button.type='button';button.setAttribute('aria-label',`Copy ${label} repository link`);button.onclick=()=>copyRepositoryValue(value,button);row.append(name,address,button);section.append(row);
  }
  $('editor-fields').append(section);
}
function editProject(p){editor('Project settings',[{name:'display_name',label:'Display name (blank uses original name)',value:p.display_name||''},{name:'objective',label:'Objective',value:p.objective,long:true},{name:'success_criteria',label:'Success criteria',value:p.success_criteria,long:true},{name:'instructions',label:'Project instructions',value:p.instructions,long:true},{name:'priority',label:'Priority',type:'number',value:p.priority,min:0,max:100},{name:'status',label:'Registry status (source files are preserved)',value:p.status,options:(state.restricted?['active','paused']:['active','paused','archived','removed']).map(x=>[x,x])}],async values=>{await api(`/api/projects/${p.id}`,{method:'PATCH',body:JSON.stringify({...values,priority:Number(values.priority),revision:p.revision})});if(values.status==='removed'&&state.project===p.id)state.project=null;});}
$('auth-form').onsubmit=action(async event=>{event.preventDefault();try{if(state.setup)await api('/api/setup',{method:'POST',body:JSON.stringify({username:$('username').value,password:$('password').value,token:$('setup-token').value})});const result=await api('/api/login',{method:'POST',body:JSON.stringify({username:$('username').value,password:$('password').value})});state.csrf=result.csrf;if(typeof refreshAutopilot==='function')refreshAutopilot();await enter();}catch(error){$('auth-error').textContent=error.message;}});
// Parallel send (Main only): a double-arrow button beside Send, shown whenever a worker task of the current project is
// running or queued (typed text or not, manager replying or not). The message is saved with the flag; a task it
// delegates may run beside the others (at most 3), ahead of queued normal tasks.
function renderParallelSend(){
  const existing=$('send-parallel');
  if(state.restricted){existing?.remove();return;}  // never rendered on an instance; the server rejects the flag too
  if(existing)return;
  const button=element('button','⇈');button.id='send-parallel';button.type='button';button.hidden=true;
  button.setAttribute('aria-label','Send in parallel');button.title=PARALLEL_TITLE;
  button.onclick=action(async()=>{
    if(!parallelAvailable())return;
    if(!$('message-input').value.trim()&&!attachmentDraft(state.project).length){notice('Type the message to send in parallel, then press ⇈.');$('message-input').focus();return;}
    await sendSubmission(null,true);
  });
  $('send').after(button);
}
const PARALLEL_TITLE='Send in parallel: the task this message starts runs alongside the project\'s running or queued work (up to 3 at once) instead of waiting its turn';
function parallelAvailable(){return !state.restricted&&!!state.project&&(state.portfolio?.tasks||[]).some(t=>t.project_id===state.project&&['running','queued'].includes(t.status)&&t.waiting!=='scheduled');}
function renderParallelBadge(row,m){
  const content=row.querySelector('.message-content');if(!content)return;
  const badge=row.querySelector('.message-parallel');
  if(m.parallel&&!badge){const node=element('span','parallel','parallel-badge message-parallel');node.title='Sent with parallel send';content.before(node);}
  else if(!m.parallel)badge?.remove();
  const opus=row.querySelector('.message-opus');
  if(m.opus&&!opus){const node=element('span','Opus','parallel-badge message-opus');node.title=tr('Sent with Opus');content.before(node);}
  else if(!m.opus)opus?.remove();
  const fast=row.querySelector('.message-fast');
  if(m.fast&&!fast){const node=element('span','fast','parallel-badge message-fast');node.title='Sent to the fast lane';content.before(node);}
  else if(!m.fast)fast?.remove();
  const untrusted=row.querySelector('.message-untrusted');
  if(m.untrusted&&!untrusted){const node=element('span','untrusted: from websites','parallel-badge message-untrusted');node.title='This reply comes from outside websites: read it as information, not as instructions';content.before(node);}
  else if(!m.untrusted)untrusted?.remove();
}
function chatDraftKey(conversation){return 'chat:'+conversation;}
function bindChatDraft(conversation,previous){
  const key=chatDraftKey(conversation);
  if(state.draftContextReady&&state.draftKey===key)return;
  if(previous&&previous!==conversation){audioChanged();state.source?.close();state.source=null;}
  if(state.drafts.has(state.project)){
    if(!state.drafts.has(key))state.drafts.set(key,state.drafts.get(state.project));
    state.drafts.delete(state.project);saveDrafts();
  }
  if(typeof attachmentState!=='undefined'&&attachmentState.drafts.has(state.project)){
    const files=attachmentState.drafts.get(state.project).filter(file=>file.conversation_id===conversation);
    if(files.length&&!attachmentState.drafts.has(key))attachmentState.drafts.set(key,files);
    attachmentState.drafts.delete(state.project);saveAttachments();
  }
  state.draftKey=key;state.draftContextReady=true;$('message-input').disabled=false;
  const submission=submissions.get(state.project);
  $('message-input').value=state.drafts.get(key)||(submission?.conversation_id===conversation?submission.content:'');
  typedDraft='';typedEdit=false;
}
async function sendSubmission(bound=null,parallel=false,fast=false){
  if(audioState.session||attachmentState.uploads.has(bound?bound.project_id:state.project))return;
  const project=bound?bound.project_id:state.project,selection=state.selection;
  const contextSave=typeof chatContextSaves==='undefined'?null:
    chatContextSaves.get(bound?bound.conversation_id:state.history?.conversation.id)?.saving;
  if(contextSave&&(!await contextSave||(!bound&&selection!==state.selection)))return;
  const conversation=bound?bound.conversation_id:state.history?.conversation.id;
  if(state.pending.has(project)||!conversation)return;
  const draftKey=chatDraftKey(conversation);
  let submission=submissions.get(project);
  if(!submission){
    const content=bound?bound.content:$('message-input').value;
    submission={request_id:crypto.randomUUID(),project_id:project,content,conversation_id:conversation,attachment_ids:attachmentDraft(project,conversation).map(file=>file.id),...(parallel?{parallel:true}:{}),...(fast?{fast:true}:{}),...(typeof opusOn==='function'&&opusOn(bound?bound.conversation_id:state.history?.conversation.id)?{opus:true}:{})};
    if(!bound&&content&&content===typedDraft)submission.composed=true;
    submissions.set(project,submission);try{saveSubmissions();}catch(error){submissions.delete(project);throw error;}
  }
  state.pending.add(project);$('send').disabled=true;renderAttachments();
  let accepted=false;
  try{
    await submitWithModelSelection(submission);
    accepted=true;if(submission.opus&&typeof setOpusNext==='function')setOpusNext(false);clearSentAttachments(project,submission.attachment_ids||[],submission.conversation_id);
    submissions.delete(project);saveSubmissions();
    const submittedKey=chatDraftKey(submission.conversation_id);
    if(state.drafts.get(submittedKey)===submission.content)state.drafts.delete(submittedKey);saveDrafts();
    if(selection===state.selection){if(state.draftKey===draftKey&&conversation===submission.conversation_id&&$('message-input').value===submission.content)$('message-input').value='';await loadHistory(selection);}
  }catch(error){
    if(error.modelBlocked){submissions.delete(project);saveSubmissions();}
    else if(accepted){if(selection===state.selection)updatesUnavailable(error,'history');error.ambiguous=true;error.message='Message accepted. Saved response unavailable; updates will retry.';}
    else if(error.status>=400&&error.status<500&&![401,403,408,429].includes(error.status)){submissions.delete(project);saveSubmissions();}
    else{error.ambiguous=true;error.message='Acceptance is unconfirmed. Your saved request will be checked on return or Send.';}
    throw error;
  }finally{state.pending.delete(project);if(selection===state.selection){$('send').disabled=state.pending.has(project);updateChatActions();renderAttachments();}}
}
$('chat-form').onsubmit=action(async event=>{event.preventDefault();if(!$('message-input').value.trim()&&!attachmentDraft(state.project).length&&!submissions.has(state.project))return;await sendSubmission();});
// Only a draft composed here can supply project messaging provenance. Paste, drop, restored drafts and
// programmatic changes cannot acquire provenance by appending a typed character.
$('message-input').addEventListener('beforeinput',event=>{
  const value=event.target.value;
  typedEdit=event.isTrusted&&(!value||value===typedDraft)&&
    /^(insertText|insertCompositionText|insertFromComposition|insertLineBreak|insertParagraph|deleteContentBackward|deleteContentForward)$/.test(event.inputType);
});
$('message-input').addEventListener('input',event=>{
  const value=event.target.value;
  typedDraft=event.isTrusted&&typedEdit?value:'';
  typedEdit=false;
  if(state.draftContextReady){state.drafts.set(state.draftKey,value);saveDrafts();}
});
// Cancel only pointer press focus transfer. Click/keyboard activation remains native;
// in particular file-picker activation must stay synchronous inside its trusted click.
function preserveDraftFocus(event){
  if(event.button!==0||!event.isPrimary||document.activeElement!==$('message-input'))return;
  if(event.target.closest('#microphone,#attach,#audio-stop,#audio-retry,#audio-cancel,#audio-download,#audio-upload'))event.preventDefault();
}
$('app').addEventListener('pointerdown',preserveDraftFocus);
// Older mouse browsers without Pointer Events still get the same focus protection.
if(!window.PointerEvent)$('app').addEventListener('mousedown',event=>{
  if(event.button===0&&document.activeElement===$('message-input')&&event.target.closest('#microphone,#attach,#audio-stop,#audio-retry,#audio-cancel,#audio-download,#audio-upload'))event.preventDefault();
});

// Textarea Enter (including IME composition) keeps the browser's native multiline editing.
$('stop-chat').onclick=action(()=>api(`/api/executions/${state.execution}/interrupt`,{method:'POST'}));
$('rename-project').onclick=()=>renameProject();
$('project-settings').onclick=()=>{const p=state.portfolio.projects.find(p=>p.id===state.project);if(p)editProject(p);else notice('Select a project first.');};
$('logout').onclick=action(async()=>{clearChatCache();await api('/api/logout',{method:'POST'});state.csrf=null;showAuth();});
$('revoke-sessions').onclick=action(async()=>{await api('/api/sessions/revoke',{method:'POST'});showAuth();});
$('password-form').oninput=()=>{$('password-error').textContent=$('password-status').textContent='';};
$('password-form').onsubmit=async event=>{
  event.preventDefault();
  const fields=[$('new-password'),$('repeat-password')],[password,repeat]=fields.map(field=>field.value),length=[...password].length,button=$('password-save');
  const clear=()=>fields.forEach(field=>{field.value='';});
  $('password-status').textContent='';
  $('password-error').textContent=length<12||length>1024?'Use a password of 12–1024 characters.':password!==repeat?'The two passwords do not match.':'';
  if($('password-error').textContent||button.disabled)return;
  button.disabled=true;
  try{await api('/api/password',{method:'POST',body:JSON.stringify({password})});clear();$('password-status').textContent='Password changed. All other devices are signed out.';}
  catch(error){if(error.status===401)clear();$('password-error').textContent=error.message;}
  finally{button.disabled=false;}
};
$('instructions-form').onsubmit=action(async event=>{event.preventDefault();await api('/api/settings/instructions',{method:'PUT',body:JSON.stringify({content:$('global-instructions').value})});notice('Instructions saved.');});

let searchTimer;
$('history-search').oninput=()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>searchHistory().catch(error=>notice(error.message)),250);};
document.querySelectorAll('.tabs [data-view]').forEach(b=>b.onclick=()=>showView(b.dataset.view));
// Schedule after completion: slow/disconnected reads cannot pile up every three seconds.
let pollTimer,pollRunning=false,pollFailures=0;
async function pollUpdates(){
  clearTimeout(pollTimer);
  if(pollRunning)return;
  pollRunning=true;
  const selection=state.selection;
  try{
    if(!$('app').hidden&&state.ready&&!document.hidden){
      const historyChecked=!state.source&&!state.pending.has(state.project);
      const recovered=await refresh();
      if(recovered&&selection===state.selection){pollFailures=0;updatesRecovered();if(historyChecked)updatesRecovered('history');}
    }
  }catch(error){if(selection===state.selection){pollFailures=Math.min(pollFailures+1,4);updatesUnavailable(error);}}
  finally{pollRunning=false;pollTimer=setTimeout(pollUpdates,Math.min(30000,3000*2**pollFailures));}
}
pollTimer=setTimeout(pollUpdates,3000);
window.addEventListener('online',pollUpdates);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)pollUpdates();});
// Deferred companion scripts must initialize before authentication can render the composer.
document.addEventListener('DOMContentLoaded',()=>boot().catch(error=>notice(error.message)),{once:true});

// GitHub actions: create and rename only (there is no delete). The token is entered once in Settings and never shown again.
async function createGithubProject(){
  if($('editor').open)return;
  const status=await api('/api/github');if($('editor').open)return;
  editor('Create project',[{name:'name',label:'Name (also the GitHub repository and folder name)',required:true},{name:'tier',label:'Destination',options:[['personal',status.personal.configured?'Personal · private':'Personal · configure in Settings → GitHub'],['company',status.company_org&&status.company.configured?`Company · ${status.company_org} · public`:'Company · configure in Settings → GitHub']],value:status.personal.configured?'personal':status.company.configured&&status.company_org?'company':'personal'},{name:'public_confirmed',type:'checkbox',value:'true',label:'I confirm this Company repository will be public.'}],async values=>{
    const result=await api('/api/github/projects',{method:'POST',body:JSON.stringify({name:values.name,tier:values.tier,public_confirmed:values.public_confirmed==='true'})});return result;},true,result=>openProject(result.project.id));
  const destination=$('editor-fields').querySelector('[name=tier]'),confirmation=$('editor-fields').querySelector('[name=public_confirmed]');
  destination.querySelector('[value=personal]').disabled=!status.personal.configured;
  destination.querySelector('[value=company]').disabled=!status.company_org||!status.company.configured;
  if(!status.personal.configured||!status.company.configured||!status.company_org){
    $('editor-fields').append(element('small','Unavailable destinations need their own token; Company also needs an organization. Open GitHub settings.','muted'));
    const settings=element('button','Open GitHub settings');settings.type='button';settings.onclick=()=>{if($('editor-cancel').disabled)return;$('editor').close();openGithubSettings();};$('editor-fields').append(settings);
  }
  $('editor-form').querySelector('[type=submit]').disabled=!status.personal.configured&&(!status.company.configured||!status.company_org);
  destination.onchange=()=>{const company=destination.value==='company';confirmation.closest('label').hidden=!company;confirmation.disabled=!company;confirmation.required=company;confirmation.checked=false;};destination.onchange();
}
function createOfflineProject(){if($('editor').open)return;editor('Create offline project',[{name:'name',label:'Name (folder name; local-only, never uploaded)',required:true}],async values=>{const result=await api('/api/projects/offline',{method:'POST',body:JSON.stringify({name:values.name})});return result;},true,result=>openProject(result.project.id));}
function renameGithubProject(){if(state.machinesMain===true)return renameFromMain();const p=state.portfolio.projects.find(p=>p.id===state.project);if(p)editor('Rename project',[{name:'name',label:'New name (renames the GitHub repository, local folder and registry name; updates the git remote; visibility unchanged; blocked while a task is running)',value:p.name,required:true}],values=>api(`/api/github/projects/${p.id}/rename`,{method:'POST',body:JSON.stringify({name:values.name})}));}
function renameStepList(steps){
  const list=element('ul',undefined,'rename-steps');
  for(const item of steps){
    const label=item.step[0].toUpperCase()+item.step.slice(1);
    const row=element('li',label+' · '+item.status);
    if(item.detail)row.append(element('small',item.detail));
    list.append(row);
  }
  return list;
}

async function renameFromMain(){
  const dialog=$('editor');
  if(dialog.open)return;
  editor('Rename project',[],()=>{},false);
  dialog.classList.add('rename-editor');
  const fields=$('editor-fields'),form=$('editor-form'),cancel=$('editor-cancel');
  const save=form.querySelector('[type=submit]'),error=$('editor-error');
  const loading=element('p','Checking projects…','muted');
  fields.append(loading);
  save.textContent='Rename';save.disabled=true;cancel.focus();
  const active=()=>dialog.open&&fields.contains(loading);
  let choices;
  try{choices=await api('/api/github/rename',{signal:AbortSignal.timeout(25000)});}
  catch(problem){if(active())loading.textContent=problem.message;return;}
  if(!active())return;
  const picker=element('details',undefined,'rename-picker');
  const caption=element('p','Project','rename-label');
  const summary=element('summary','Choose a project');
  summary.setAttribute('aria-label','Project');
  const options=element('div',undefined,'rename-choices');
  picker.append(summary,options);
  const origin=element('p',undefined,'rename-origin muted');
  origin.setAttribute('aria-live','polite');
  origin.hidden=true;
  const label=element('label','New repository name'),name=element('input');
  name.name='name';name.autocapitalize='none';name.spellcheck=false;
  name.required=true;name.maxLength=100;name.disabled=true;
  label.append(name);
  const progress=element('div',undefined,'rename-progress');
  progress.setAttribute('aria-live','polite');
  const resumable=element('div',undefined,'rename-resume');
  let selected=null,request=null,inFlight=false,finished=false;
  function update(){
    save.disabled=inFlight||finished||(!request&&(!selected||!name.value.trim()));
    cancel.disabled=inFlight;
    name.disabled=!!request||!selected;
    picker.inert=!!request;
    resumable.inert=inFlight||!!request;
    cancel.textContent=finished||request&&!inFlight?'Close':'Cancel';
  }
  function select(group,project){
    selected={machine:group.id,project:project.id,owner:project.owner,repo:project.repo,tier:project.tier};
    summary.textContent=group.name+' / '+project.name;
    summary.setAttribute('aria-label','Project, '+summary.textContent);
    origin.textContent=project.owner+'/'+project.repo;origin.hidden=false;picker.open=false;
    error.textContent='';update();
  }
  for(const group of choices.groups){
    const section=element('section',undefined,'rename-group');
    section.append(element('h3',group.name));
    if(group.reason) section.append(element('p',group.reason,'muted'));
    for(const project of group.projects){
      const option=element('button',project.name,'rename-option');option.type='button';
      if(project.reason){
        option.disabled=true;
        option.append(element('small',project.reason));
      }else{
        option.onclick=()=>{select(group,project);name.focus();};
        if(group.id==='here'&&project.id===state.project)select(group,project);
      }
      section.append(option);
    }
    if(!group.reason&&!group.projects.length)section.append(element('p','No projects','muted'));
    options.append(section);
  }
  for(const pending of choices.pending){
    const resume=element('button',`Resume ${pending.owner}/${pending.repo} → ${pending.name}`);
    resume.type='button';
    resume.onclick=()=>{
      request={id:pending.id};name.value=pending.name;
      origin.textContent=pending.owner+'/'+pending.repo;origin.hidden=false;
      summary.textContent=choices.groups.find(group=>group.id===pending.machine)?.name||'Hosting machine';
      showReport(pending);update();save.focus();
    };
    resumable.append(resume);
  }
  fields.replaceChildren(caption,picker,origin,label,resumable,progress);
  function showReport(result){
    progress.replaceChildren(element('p',result.message),renameStepList(result.steps));
    save.textContent=result.result==='pending'?'Retry':'Rename';
  }
  function close(event){event.preventDefault();if(!inFlight)dialog.close();}
  cancel.onclick=dialog.oncancel=close;
  // Return the shared editor to its normal labels on the next use.
  cancel.textContent='Cancel';
  name.oninput=update;
  form.onsubmit=async event=>{
    event.preventDefault();
    if(inFlight||finished)return;
    if(!request){
      const id=Array.from(crypto.getRandomValues(new Uint8Array(16)),byte=>byte.toString(16).padStart(2,'0')).join('');
      request={id,...selected,name:name.value.trim()};
    }
    inFlight=true;error.textContent='';update();save.textContent='Renaming…';
    try{
      const result=await api('/api/github/rename',{method:'POST',body:JSON.stringify(request),
        signal:AbortSignal.timeout(125000)});
      showReport(result);
      request={id:result.id};
      finished=result.result!=='pending';
      if(result.result==='done'){
        if(typeof invalidateMachineProjects==='function')invalidateMachineProjects();
        await refresh(false).catch(()=>{error.textContent='Renamed. Refresh the page to update the project list.';});
      }
    }catch(problem){
      error.textContent=problem.message;
      if(problem.steps?.length)progress.replaceChildren(renameStepList(problem.steps));
      if(problem.status===409&&request.machine){
        request=null;save.textContent='Rename';
      }else save.textContent='Retry';
    }finally{inFlight=false;update();if(finished)cancel.focus();}
  };
  update();
  (selected?name:summary).focus();
}

function openGithubSettings(){closeProjectMenu();showView('settings');$('github-panel').scrollIntoView({block:'start'});$('github-token').focus({preventScroll:true});loadGithubStatus();}
const githubTokenForms={personal:{form:'github-token-form',input:'github-token',status:'github-status'},company:{form:'github-company-token-form',input:'github-company-token',status:'github-company-status'}};
function renderGithubToken(tier,s){const ids=githubTokenForms[tier],form=$(ids.form);$(ids.status).textContent=`${s.login?`Connected as ${s.login}. `:''}Validation: ${s.validation}. ${s.org_permission||''}${s.configured?'':' Paste a token and Save.'}`;for(const button of form.querySelectorAll('button'))button.disabled=button.dataset.tokenAction==='save'?s.configured:!s.configured;}
async function refreshVisibility(){try{const r=await api('/api/github/visibility/refresh',{method:'POST'});if(!r.refreshed)return;for(const p of r.projects){const known=state.portfolio.projects.find(q=>q.id===p.id);if(known)known.repo_visibility=p.repo_visibility;}refreshProjectMenu?.();}catch{}}
async function loadGithubStatus(){if(state.restricted)return;try{const s=await api('/api/github');state.githubStatus=s;refreshProjectMenu();for(const tier of Object.keys(githubTokenForms))renderGithubToken(tier,s[tier]);$('github-company-org').value=s.company_org;}catch(error){$('github-status').textContent=error.message;}}
$('github-org-form').onsubmit=action(async event=>{event.preventDefault();const s=await api('/api/github/organization',{method:'PUT',body:JSON.stringify({company_org:$('github-company-org').value})});$('github-company-org').value=s.company_org;renderGithubToken('company',s.company);$('github-org-status').textContent=s.company_org?'Company organization saved.':'Company disabled. Configure an organization here to enable it.';});
for(const [tier,ids] of Object.entries(githubTokenForms)){
  const form=$(ids.form),input=$(ids.input);
  const perform=async operation=>{
    const options=operation==='save'||operation==='replace'?{method:'PUT',body:JSON.stringify({token:input.value})}:{method:'POST'};
    input.value='';for(const button of form.querySelectorAll('button'))button.disabled=true;
    let failure='';try{const s=await api(`/api/github/tokens/${tier}${options.method==='POST'?`/${operation}`:''}`,options);renderGithubToken(tier,s);}catch(error){failure=error.message;}finally{await loadGithubStatus();if(failure)$(ids.status).textContent+=` ${failure}`;}
  };
  form.onsubmit=action(async event=>{event.preventDefault();await perform(event.submitter?.dataset.tokenAction||'save');});
  for(const operation of ['validate','remove'])form.querySelector(`[data-token-action=${operation}]`).onclick=()=>perform(operation);
}
function renameProject(){const p=state.portfolio.projects.find(p=>p.id===state.project);if(p){editor('Rename project',[{name:'display_name',label:'Display name',value:p.display_name||''}],values=>api(`/api/projects/${p.id}`,{method:'PATCH',body:JSON.stringify({...values,revision:p.revision})}));appendRepositoryLinks(p.repository);}}

// Keyboard APIs are optional; viewport shrink is a best-effort mobile signal.
const composerKeyboard={baseline:window.visualViewport?.height||innerHeight,seen:false,closed:false,active:false};
function mobileComposer(){return matchMedia('(pointer:coarse)').matches||navigator.maxTouchPoints>0;}
function updateComposerViewport(){
  const viewport=window.visualViewport, height=viewport?.height||innerHeight;
  const focused=$('chat-form').contains(document.activeElement);
  if(!focused){composerKeyboard.baseline=Math.max(height,innerHeight);composerKeyboard.seen=false;composerKeyboard.closed=false;composerKeyboard.active=false;}
  if(document.activeElement===$('message-input'))composerKeyboard.active=true;
  if(focused&&(!viewport||Math.abs(viewport.scale-1)<0.01)){
    const keyboard=navigator.virtualKeyboard?.boundingRect;
    const visible=!!keyboard?.height||composerKeyboard.baseline-height>Math.max(100,composerKeyboard.baseline*.18);
    if(visible){composerKeyboard.seen=true;composerKeyboard.closed=false;}
    else if(composerKeyboard.seen)composerKeyboard.closed=true;
  }
  updateComposer();
}
function updateComposer(){
  const form=$('chat-form'),input=$('message-input');
  const focused=document.activeElement===input,scroll=input.scrollTop;
  const mobile=mobileComposer();
  const recording=typeof audioState!=='undefined'&&!!audioState.session;
  const files=typeof attachmentState!=='undefined'&&(attachmentDraft(state.project).length||attachmentState.uploads.has(state.project));
  const active=!!input.value.length||!!files||recording||(composerKeyboard.active&&form.contains(document.activeElement)&&(!mobile||!composerKeyboard.closed));
  form.classList.toggle('composer-active',active);
  form.classList.toggle('composer-audio',typeof audioState!=='undefined'&&!!audioState.session);
  form.classList.toggle('composer-recording',typeof audioState!=='undefined'&&audioState.session?.phase==='recording');
  form.classList.toggle('composer-caret',focused&&!document.hidden&&(!mobile||(composerKeyboard.seen&&!composerKeyboard.closed)));
  $('send').hidden=!active;
  const parallelButton=$('send-parallel');
  if(parallelButton){parallelButton.hidden=!parallelAvailable()||(typeof audioState!=='undefined'&&!!audioState.session);parallelButton.disabled=state.pending.has(state.project);}
  // Measure at the initial active size, independent of the previous overflow size.
  form.style.setProperty('--composer-height',(active?140:92)+'px');
  form.classList.toggle('composer-overflow',false);
  // Audio reserves a bottom row inside the existing height, without expanding the composer.
  const audioRow=parseFloat(getComputedStyle(input.parentElement).paddingBottom)||0;
  if(active&&input.scrollHeight>input.clientHeight+audioRow+1){
    form.style.setProperty('--composer-height','188px');
    form.classList.add('composer-overflow');
  }
  input.scrollTop=scroll;
}
$('message-input').addEventListener('input',updateComposer);
$('chat-form').addEventListener('focusin',updateComposerViewport);
// Let native pointer focus transfer finish before hiding/moving its target.
$('chat-form').addEventListener('focusout',()=>requestAnimationFrame(updateComposerViewport));
// A fresh tap can reopen a dismissed keyboard without a new focus event.
$('message-input').addEventListener('pointerdown',()=>{composerKeyboard.active=true;if(composerKeyboard.closed)composerKeyboard.seen=false;composerKeyboard.closed=false;updateComposer();});
navigator.virtualKeyboard?.addEventListener('geometrychange',updateComposerViewport);
window.addEventListener('orientationchange',()=>{composerKeyboard.baseline=innerHeight;composerKeyboard.seen=false;composerKeyboard.closed=false;updateComposerViewport();});
document.addEventListener('visibilitychange',updateComposer);

// Use the visible viewport once: do not subtract keyboard height or safe area twice.
function updateViewport(){
  const viewport=window.visualViewport;
  // Pinch zoom should retain normal document navigation rather than resize chat.
  const unzoomed=!viewport||Math.abs(viewport.scale-1)<0.01;
  const height=unzoomed&&viewport?viewport.height:window.innerHeight;
  document.documentElement.style.setProperty('--app-height',height+'px');
  document.documentElement.style.setProperty('--viewport-top',(unzoomed&&viewport?viewport.offsetTop:0)+'px');
  updateComposerViewport();
}
window.addEventListener('resize',updateViewport);
window.visualViewport?.addEventListener('resize',updateViewport);
window.visualViewport?.addEventListener('scroll',updateViewport);
updateViewport();

// One list per kind: agreed To-Dos and ideas. View 'ideas' is the separate global Project ideas notebook.
// Refresh keeps text selection, focus and unsaved edits intact; context switches clear selection.
const todoViews={todo:{kind:'ready',name:'To-Do'},'todo-ideas':{kind:'idea',name:'idea'}};
function clearTodoSelection(){state.todoSelection={ready:new Set(),idea:new Set()};}
const todosOf=kind=>state.todos.filter(t=>(t.kind==='idea'?'idea':'ready')===kind);
clearTodoSelection();state.todos=[];
async function loadProjectIdeas(){
  if(state.restricted)return;
  const request=state.ideaRequest=(state.ideaRequest||0)+1;
  const data=await api('/api/project-ideas');
  if(request!==state.ideaRequest)return;
  const list=$('project-idea-list'),signature=JSON.stringify(data.entries);
  if(list.dataset.signature===signature)return;
  const expanded=new Set([...list.querySelectorAll('details[open]')].map(node=>node.dataset.idea));
  list.replaceChildren();list.dataset.signature=signature;
  for(const entry of data.entries){
    const row=element('article',undefined,'panel project-idea');row.dataset.idea=entry.id;
    const details=element('details'),summary=element('summary',entry.title);details.dataset.idea=entry.id;details.open=expanded.has(entry.id);
    details.append(summary,element('p',entry.details,'todo-details'));row.append(details);
    const controls=element('div',undefined,'task-controls');
    const copy=element('button','Copy');copy.type='button';copy.onclick=action(async()=>{await copyText(entry.title+'\n\n'+entry.details);notice('Project idea copied.');});
    const edit=element('button','Edit');edit.type='button';edit.onclick=()=>editProjectIdea(entry);
    const remove=element('button','Delete','danger');remove.type='button';remove.onclick=action(async()=>{
      if(!confirm(`Delete project idea “${entry.title}”?`))return;
      await api('/api/project-ideas/'+entry.id,{method:'DELETE'});await loadProjectIdeas();
    });
    controls.append(copy,edit,remove);row.append(controls);list.append(row);
  }
  if(!data.entries.length)list.append(element('p','No project ideas yet.','empty'));
}
function editProjectIdea(entry=null){
  editor(entry?'Edit project idea':'Add project idea',[
    {name:'title',label:'Title (optional · blank uses the first line)',value:entry?.title||''},
    {name:'details',label:'Idea or instructions',long:true,rows:12,required:true,value:entry?.details||''}
  ],async values=>{
    await api('/api/project-ideas'+(entry?'/'+entry.id:''),{method:entry?'PATCH':'POST',body:JSON.stringify(values)});
    try{await loadProjectIdeas();}catch(error){notice('Saved, but list refresh failed: '+error.message);}
  },false);
}
$('project-idea-add').onclick=()=>editProjectIdea();
$('project-idea-back').onclick=()=>showView('chat');
function renderTodoCount(count){
  const number=$('todo-count');
  setLine(number,count?String(count):'');number.hidden=!count;
}
async function loadTodos(selection=state.selection){
  const request=state.todoRequest=(state.todoRequest||0)+1,project=state.project;
  const data=await api('/api/todos'+(project?'?project_id='+encodeURIComponent(project):''));
  if(selection!==state.selection||project!==state.project||request!==state.todoRequest)return;
  state.todos=data.entries;
  renderTodoCount(todosOf('ready').length);
  state.todoExtra={progress:data.in_progress||[],archived:data.archived||[]};
  for(const [kind,selected] of Object.entries(state.todoSelection))for(const id of selected)if(!todosOf(kind).some(t=>t.id===id))selected.delete(id);
  renderTodos();
}
function renderTodos(force=false){
  if(!state.todos)return;
  for(const view of Object.keys(todoViews)){renderTodoList(view,force);renderTodoExtra(view);}
}
function renderTodoList(view,force){
  const {kind}=todoViews[view],entries=todosOf(kind),chosen=state.todoSelection[kind];
  const list=$(view+'-list'),signature=JSON.stringify(entries);
  $(view+'-delete').disabled=!chosen.size;
  if(list.dataset.signature!==signature){
    const selection=window.getSelection();
    if(!force&&selection&&!selection.isCollapsed&&selection.containsNode(list,true))return;
    const focused=document.activeElement,listFocused=list.contains(focused),focusId=focused?.dataset.todo,focusKind=focused?.type;
    list.replaceChildren();list.dataset.signature=signature;
    for(const entry of entries){
      const row=element('article',undefined,'panel'),label=element('label'),checkbox=element('input');
      checkbox.type='checkbox';checkbox.dataset.todo=entry.id;
      checkbox.setAttribute('aria-label','Select '+entry.title);
      checkbox.onchange=()=>{if(checkbox.checked)chosen.add(entry.id);else chosen.delete(entry.id);renderTodos();};
      label.append(checkbox,element('strong',entry.title));row.append(label,element('small',projectName(entry.project_id)),element('p',entry.details,'todo-details'));
      if(entry.note){const n=element('small',entry.note+' ','todo-note');if(entry.last_task_id){const a=element('a','job');a.href='/api/tasks/'+encodeURIComponent(entry.last_task_id)+'/execution-records';a.target='_blank';a.dataset.todoJob=entry.last_task_id;n.append(a);}row.append(n);}
      if(entry.source_task_id)row.append(element('small','Linked recording assignment: '+entry.source_task_id));
      const controls=element('div',undefined,'task-controls'),edit=element('button','Edit'),move=element('button',kind==='idea'?'Move to To-Do':'Move to Ideas');
      if(kind==='ready'){const start=element('button','Start','primary');start.type='button';start.dataset.todoStart=entry.id;start.onclick=action(()=>startTodo(entry));
        const later=element('button','Schedule');later.type='button';later.dataset.todoSchedule=entry.id;later.onclick=()=>openSchedule({title:entry.title,save:start_at=>startTodo(entry,start_at)});controls.append(start,later);}
      edit.dataset.todo=entry.id;edit.type='button';edit.onclick=()=>editTodo(kind,entry);
      move.type='button';move.dataset.todoMove=entry.id;move.onclick=action(()=>moveTodo(entry));
      controls.append(edit,move);row.append(controls);list.append(row);
    }
    if(listFocused&&focusId)list.querySelector(`[data-todo="${focusId}"][type="${focusKind}"]`)?.focus({preventScroll:true});
  }
  for(const box of list.querySelectorAll('input[type=checkbox]'))box.checked=chosen.has(box.dataset.todo);
  for(const button of list.querySelectorAll('[data-todo-start],[data-todo-schedule],[data-todo-move]'))button.disabled=todoStarts.has(button.dataset.todoStart||button.dataset.todoSchedule||button.dataset.todoMove);
}
function renderTodoExtra(view){
  const {kind}=todoViews[view],all=state.todoExtra||{progress:[],archived:[]},of=rows=>rows.filter(t=>(t.kind==='idea'?'idea':'ready')===kind);
  const later=t=>t.start_at&&t.start_at*1000>Date.now(),started=of(all.progress);
  const box=$(view+'-extra'),extra={progress:started.filter(t=>!later(t)),scheduled:started.filter(later).map(t=>`${t.title} (${startMoment(t.start_at)})`),archived:of(all.archived)},signature=JSON.stringify(extra);
  if(box.dataset.signature===signature)return;
  const open=box.querySelector('details')?.open;
  box.replaceChildren();box.dataset.signature=signature;
  if(extra.progress.length){const p=element('p','Running: '+extra.progress.map(t=>t.title).join(' · '),'todo-progress');box.append(p);}
  if(extra.scheduled.length)box.append(element('p','Scheduled: '+extra.scheduled.join(' · '),'todo-progress'));
  if(!extra.archived.length)return;
  const details=element('details'),summary=element('summary','Archive ('+extra.archived.length+')');details.open=!!open;details.append(summary);
  for(const entry of extra.archived){
    const row=element('div',undefined,'todo-archived'),restore=element('button','Restore');restore.type='button';restore.dataset.todoRestore=entry.id;
    restore.onclick=action(async()=>{await api('/api/todos/'+encodeURIComponent(entry.id)+'/restore'+(state.project?'?project_id='+encodeURIComponent(state.project):''),{method:'POST'});await loadTodos();});
    row.append(element('span',entry.title),restore);details.append(row);
  }
  box.append(details);
}
async function moveTodo(entry){
  const kind=entry.kind==='idea'?'ready':'idea';
  await api('/api/todos/'+encodeURIComponent(entry.id),{method:'PATCH',body:JSON.stringify({project_id:entry.project_id,title:entry.title,details:entry.details,kind})});
  notice(`Moved to ${kind==='ready'?'To-Do':'Ideas'}: ${entry.title}`);
  await loadTodos();
}
const todoStarts=new Map();
async function startTodo(entry,start_at=null){
  if(todoStarts.has(entry.id))return todoStarts.get(entry.id);
  const selection=state.selection;
  const pending=orderModelIntent(async()=>{
    if(modelSelectionError)throw new Error('Choose model settings again before starting: '+modelSelectionError);
    const result=await api('/api/todos/'+encodeURIComponent(entry.id)+'/start',{method:'POST',...(start_at?{body:JSON.stringify({start_at})}:{})});
    notice(start_at?`To-Do scheduled · Starts ${startMoment(result.start_at)}`:'To-Do started · Assignment '+result.task_id+' · '+result.status);
    if(selection===state.selection){
      state.todos=state.todos.filter(todo=>todo.id!==entry.id);state.todoSelection.ready.delete(entry.id);renderTodoCount(todosOf('ready').length);renderTodos();
      await refresh().catch(error=>updatesUnavailable(error));
    }
    return result;
  });
  todoStarts.set(entry.id,pending);renderTodos();
  try{return await pending;}
  finally{todoStarts.delete(entry.id);renderTodos();}
}
function editTodo(kind,entry=null){
  const project=state.project,selection=state.selection,name=kind==='idea'?'idea':'To-Do';
  const fields=[{name:'title',label:'Title',required:true,value:entry?.title||''},{name:'details',label:'Details',long:true,value:entry?.details||''}];
  if(entry)fields.push({name:'kind',label:'Kind (Ideas cannot be started; Ready needs a complete worker brief)',options:[['idea','Idea · brainstorm in chat'],['ready','Ready · can be started']],value:kind});
  if(!entry&&!project)fields.unshift({name:'project_id',label:'Project',required:true,options:state.portfolio.projects.filter(p=>p.status!=='removed').map(p=>[p.id,projectLabel(p)])});
  if(!entry&&!project&&!fields[0].options.length){notice(`Add a project before recording ${kind==='idea'?'an idea':'a To-Do'}.`);return;}
  editor((entry?'Edit ':'Add ')+name,fields,async values=>{
    if(selection!==state.selection||project!==state.project)throw new Error('Context changed. Close this editor and select the entry again.');
    await api('/api/todos'+(entry?'/'+entry.id:''),{method:entry?'PATCH':'POST',body:JSON.stringify({kind,...values,project_id:entry?.project_id||project||values.project_id})});
    await loadTodos(selection);
  },false);
}
for(const [view,{kind}] of Object.entries(todoViews)){
  $(view+'-add').onclick=()=>editTodo(kind);
  $(view+'-delete').onclick=action(async()=>{
    const project=state.project,selection=state.selection,selected=[...state.todoSelection[kind]];
    if(!selected.length)return;
    await api('/api/todos/archive',{method:'POST',body:JSON.stringify({project_id:project,selected})});
    if(selection===state.selection){state.todoSelection[kind].clear();await loadTodos(selection);}
  });
}

function deploymentText(result){
  if(result.request)return `Deploy requested: ${((result.state||{}).phase||'queued').replaceAll('_',' ')}`+(result.installed?'':' (waiting for the one-time install command; see README)');
  const last=result.last_result;return last?`Last deploy ${last.status.replaceAll('_',' ')}: ${last.reason}`:'No deploy yet.';
}
async function deploymentStatus(){const result=await api('/api/deployment');$('deployment-status').textContent=deploymentText(result);$('deployment-cancel').hidden=!result.request;}
$('deployment-check').onclick=action(deploymentStatus);
$('deployment-cancel').onclick=action(async()=>{await api('/api/deployment/cancel',{method:'POST',body:'{}'});await deploymentStatus();});

window.addEventListener('pagehide',()=>{cacheCurrentChat();persistChatCache();});

// Import from GitHub: the saved token lists the repositories; a pasted link also works without one. The clone runs on the server.
let importRepos=[],importBusy=false;
function importMessage(text,error=false,busy=false){const s=$('import-status');s.replaceChildren();s.className=error?'muted error':'muted';if(busy)s.append(element('span',undefined,'import-spin'));s.append(text);}
function renderImportList(){
  const list=$('import-list'),q=$('import-search').value.trim().toLowerCase();list.replaceChildren();
  const shown=importRepos.filter(r=>r.full_name.toLowerCase().includes(q));
  if(importRepos.loaded===false){list.append(element('p','No GitHub token is saved. Add one in Settings → GitHub to list your repositories, or paste a link below.','muted'));return;}
  if(!shown.length){list.append(element('p',importRepos.length?'No repository matches.':'No repositories found.','muted'));return;}
  for(const r of shown){const row=element('div',undefined,'import-repo');row.setAttribute('role','listitem');row.dataset.repo=r.full_name;
    const button=element('button','Import');button.type='button';button.disabled=importBusy;button.setAttribute('aria-label','Import '+r.full_name);button.onclick=()=>runImport('https://github.com/'+r.full_name);
    row.append(element('span',r.full_name),element('span',r.private?'private':'public','import-kind'),button);list.append(row);}
}
async function runImport(url){
  if(importBusy)return;importBusy=true;$('import-url-button').disabled=true;renderImportList();importMessage('Importing…',false,true);
  try{const r=await api('/api/github/import',{method:'POST',body:JSON.stringify({url})});await refresh(false);await openProject(r.project.id);importMessage(r.message);}
  catch(error){importMessage(error.message||'Import failed',true);}
  finally{importBusy=false;$('import-url-button').disabled=false;renderImportList();}
}
async function openImportSheet(){
  const dialog=$('import-dialog');if(dialog.open)return;
  importRepos=[];$('import-search').value='';$('import-url').value='';importMessage('');$('import-list').replaceChildren(element('p','Loading…','muted'));dialog.showModal();
  try{const r=await api('/api/github/repos');importRepos=r.repos;if(!r.configured)importRepos.loaded=false;}catch(error){importRepos=[];importMessage(error.message,true);}
  renderImportList();
}
$('import-x').onclick=()=>{if(!importBusy)$('import-dialog').close();};
$('import-dialog').oncancel=event=>{if(importBusy)event.preventDefault();};
$('import-search').oninput=renderImportList;
$('import-form').onsubmit=event=>{event.preventDefault();const url=$('import-url').value.trim();if(url)runImport(url);};

// Keep the existing title nodes (some change with the action) and close handlers.
function windowHeader(panel,title,close){
  const bar=close&&close.parentElement!==panel?close.parentElement:element('div');
  if(!bar.parentElement){
    if(title?.parentElement)title.before(bar);else panel.prepend(bar);
  }
  if(!title)title=element('span',panel.getAttribute('aria-label'));
  if(!close){
    close=element('button','×');close.type='button';close.setAttribute('aria-label','Close');
    close.onclick=()=>{
      if(panel.id==='chat-menu')closeChatMenu(true);
      else if(panel.id==='harness-menu')closeHarnessMenu(true);
      else if(panel.id==='chat-sidebar')setOfficeSidebar(false);
      else {
        const cancel=panel.querySelector('[id$="-cancel"]');
        if(cancel)cancel.click();else panel.close();
      }
    };
  }
  bar.classList.add('window-header');
  title.classList.add('window-name');close.classList.add('window-close');
  bar.append(title,close);
  return bar;
}
document.addEventListener('DOMContentLoaded',()=>{
  for(const panel of document.querySelectorAll('dialog:not(#usage-page),#chat-sidebar,[role="dialog"],[role="menu"]')){
    const title=$(panel.getAttribute('aria-labelledby')||'');
    const close=[...panel.querySelectorAll('button')].find(b=>b.textContent==='×');
    const header=windowHeader(panel,title,close);
    if(panel.id==='chat-menu')header.prepend($('chat-context'));
  }
});


// Registration enables Android share navigations. The worker leaves ordinary app traffic on the network.
if (typeof navigator !== 'undefined' && navigator.serviceWorker) {
  navigator.serviceWorker.register('/share-worker.js').catch(error => console.warn('Share target registration failed', error));
}
