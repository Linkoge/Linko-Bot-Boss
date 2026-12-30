'use strict';
// Chat menu: the 10 and 20 ticks beside Archive and Compact, and Compact itself. Compact starts the compaction in the background at once (no dialog); the server applies it itself, the
// notice under the chat says it is running, then "Chat compacted" or why it failed. Also the Chat memory settings
// panel (model shown = saved = used).
const compaction={timers:{}};
// Each tick is one saved setting. Tapping it only switches it; the newest choice wins and Compact waits for `saving`.
const keepTicks={wanted:new Map(),saving:null};
function keepTicked(menu,keep){return keepTicks.wanted.get(`${menu}:${keep}`)??!!state.history?.keep_ticks?.[menu]?.includes(keep);}
// With both ticked, 20 applies.
function keepCount(menu){return [20,10].find(keep=>keepTicked(menu,keep))||0;}
function renderKeepTicks(){
  const empty=!state.history?.messages.length;
  for(const tick of document.querySelectorAll('#chat-menu [data-keep]')){
    tick.disabled=empty;tick.setAttribute('aria-checked',String(keepTicked(tick.dataset.tick,Number(tick.dataset.keep))));
  }
}
async function saveKeepTicks(){
  try{
    while(keepTicks.wanted.size){
      const [key,enabled]=keepTicks.wanted.entries().next().value,[menu,keep]=key.split(':');
      const saved=await api('/api/chat/keep',{method:'PUT',body:JSON.stringify({action:menu,keep:Number(keep),enabled})});
      if(state.history)state.history.keep_ticks=saved.keep_ticks;
      if(keepTicks.wanted.get(key)===enabled)keepTicks.wanted.delete(key);
    }
  }catch(error){keepTicks.wanted.clear();notice(`The tick was not saved: ${error.message}`);}
  finally{keepTicks.saving=null;renderKeepTicks();}
}
for(const tick of document.querySelectorAll('#chat-menu [data-keep]')){
  // Keep focus in the menu: some browsers blur it on press, and losing focus closes the menu.
  tick.onmousedown=event=>event.preventDefault();
  tick.onclick=()=>{
    tick.focus({preventScroll:true});
    const menu=tick.dataset.tick,keep=Number(tick.dataset.keep);
    keepTicks.wanted.set(`${menu}:${keep}`,!keepTicked(menu,keep));renderKeepTicks();
    keepTicks.saving??=saveKeepTicks();
  };
}

const contextTicks=document.querySelectorAll('[data-context-choice]');
const chatContextSaves=new Map();
let chatContextRevision=0;
function renderChatContext(){
  const id=state.history?.conversation.id;
  const choice=chatContextSaves.get(id)?.choice??state.history?.context_choice??'full';
  for(const tick of contextTicks){
    tick.disabled=!id;
    tick.setAttribute('aria-checked',String(tick.dataset.contextChoice===String(choice)));
  }
}
async function saveChatContext(conversation,pending){
  const {id,project_id}=conversation;
  try{
    let choice;
    do{
      choice=pending.choice;
      const saved=await api('/api/chat/context',{method:'PUT',body:JSON.stringify({conversation_id:id,project_id,choice})});
      chatContextRevision++;
      if(state.history?.conversation.id===id){
        state.history.context_choice=saved.context_choice;
        cacheCurrentChat();
      }
    }while(pending.choice!==choice);
    return true;
  }catch{
    notice(tr('Conversation context could not be saved.'));
    return false;
  }finally{
    chatContextSaves.delete(id);
    renderChatContext();
  }
}
for(const tick of contextTicks){
  tick.onmousedown=event=>event.preventDefault();
  tick.onclick=()=>{
    tick.focus({preventScroll:true});
    if(tick.getAttribute('aria-checked')==='true')return;
    const conversation=state.history.conversation;
    const pending=chatContextSaves.get(conversation.id)||{};
    const value=tick.dataset.contextChoice;
    pending.choice=value==='full'?value:Number(value);
    chatContextSaves.set(conversation.id,pending);
    renderChatContext();
    pending.saving??=saveChatContext(conversation,pending);
  };
}

function compactionQuery(project){const query=new URLSearchParams();if(project)query.set('project_id',project);return query;}
function showCompactionNotice(project,notice,conversation){
  if(project!==state.project||conversation!==state.history?.conversation.id)return;
  if(state.history)state.history.compaction_notice=notice;
  $('compaction-notice').hidden=!notice;$('compaction-notice-text').textContent=notice?.text||'';
  scheduleCompactionHide(project,notice);
}
// Every compaction notice leaves after the shared 5 s; a running one only hides (the watcher shows the result later).
function scheduleCompactionHide(project,notice){
  clearTimeout(compaction.hideTimer);compaction.hideKey=null;
  if(!notice)return;
  const conversation=state.history?.conversation.id;
  compaction.hideKey=`${conversation}|${notice.state}|${notice.text}`;
  compaction.hideTimer=setTimeout(()=>{
    if(conversation!==state.history?.conversation.id)return;
    $('compaction-notice').hidden=true;
    if(notice.state==='running'){if(state.history?.compaction_notice)state.history.compaction_notice.autoHidden=true;return;}
    if(state.history)state.history.compaction_notice=null;
    api('/api/chat/compact/notice/dismiss',{method:'POST',body:JSON.stringify({project_id:project,conversation_id:conversation})}).catch(()=>{});
  },NOTICE_MS);
}
function watchCompaction(project,selection,conversation=state.history?.conversation.id){
  const key=conversation;clearTimeout(compaction.timers[key]);
  compaction.timers[key]=setTimeout(async()=>{
    if(selection!==state.selection||conversation!==state.history?.conversation.id){delete compaction.timers[key];return;}
    let status;
    try{status=await api(`/api/chat/compact/status?${compactionQuery(project)}`);}
    catch{watchCompaction(project,selection,conversation);return;}
    if(status.running){watchCompaction(project,selection,conversation);return;}
    delete compaction.timers[key];
    if(selection===state.selection)await loadHistory(selection).catch(()=>{});
    showCompactionNotice(project,status.notice,conversation);
  },1500);
}
async function startCompaction(){
  closeChatMenu(true);
  if(!state.history?.messages.length)return;
  const project=state.project,selection=state.selection,conversation=state.history.conversation.id;
  try{
    await wikiUpdates.saving;await keepTicks.saving;  // a tick changed just before this click counts
    const started=await api('/api/chat/compact',{method:'POST',body:JSON.stringify({project_id:project,conversation_id:conversation})});
    showCompactionNotice(project,{text:started.message,state:'running'},conversation);
    if(started.wiki&&started.wiki.status!=='running')wikiNotice(started.wiki.message);
    watchCompaction(project,selection,conversation);
  }catch(error){showCompactionNotice(project,{text:`Chat compaction did not start: ${error.message}`,state:'failed'},conversation);}
}
$('compact-chat').onclick=()=>startCompaction();
function renderCompactionNotice(){
  const notice=state.history?.compaction_notice;
  $('compaction-notice').hidden=!notice||!!notice.autoHidden;$('compaction-notice-text').textContent=notice?.text||'';
  if(notice&&!notice.autoHidden&&compaction.hideKey!==`${state.history?.conversation.id}|${notice.state}|${notice.text}`)scheduleCompactionHide(state.project,notice);
  if(notice?.state==='running'&&!compaction.timers[state.history?.conversation.id])watchCompaction(state.project,state.selection);
}
$('compaction-notice-dismiss').onclick=action(async()=>{
  const project=state.project,conversation=state.history?.conversation.id;$('compaction-notice').hidden=true;
  if(state.history&&project===state.project)state.history.compaction_notice=null;
  await api('/api/chat/compact/notice/dismiss',{method:'POST',body:JSON.stringify({project_id:project,conversation_id:conversation})});
});
// Settings panel: the select and the "Used:" line come from the same server record and route.
let chatMemorySettings=null;
function renderChatMemorySettings(data){
  chatMemorySettings=data;const saved=data.settings,select=$('chat-memory-model');
  const manager=document.createElement('option');manager.value='latest-haiku';manager.textContent='Fastest model of the current provider (default)';select.replaceChildren(manager);
  for(const model of new Set([...data.models,...(saved.model&&saved.model!=='latest-haiku'?[saved.model]:[])])){const option=document.createElement('option');option.value=model;option.textContent=model;select.append(option);}
  select.value=saved.model||'latest-haiku';$('chat-memory-effort').value=saved.effort||'low';
  $('chat-memory-threshold').value=saved.threshold_tokens;
  // Office mode: memory on leaving a chat (hidden on Main, which has one chat per context).
  $('chat-memory-leave-messages').value=saved.leave_messages;$('chat-memory-leave-min').value=saved.leave_min_messages;$('chat-memory-leave-minutes').value=saved.leave_minutes;
  $('chat-memory-effective').textContent=data.effective?`Used: ${data.effective.model} · ${data.effective.effort}${saved.model==='latest-haiku'?' (fastest of the current provider)':''} · memory caps ${data.caps.long} long-term / ${data.caps.short} short-term (least recently used archived when over) · promoted to long-term after ${data.promote_after} reuses · timeout ${Math.round(data.timeout_seconds/60)} min`:`Compaction model unavailable: ${data.error}`;
}
async function loadChatMemorySettings(){
  const project=state.project,data=await api(`/api/chat-memory/settings?${compactionQuery(project)}`);
  if(project===state.project)renderChatMemorySettings(data);
}
$('chat-memory-form').onsubmit=action(async event=>{
  event.preventDefault();if(!chatMemorySettings)await loadChatMemorySettings();
  const body={revision:chatMemorySettings.settings.revision,model:$('chat-memory-model').value||'latest-haiku',effort:$('chat-memory-effort').value.trim()||'low',
    threshold_tokens:Number($('chat-memory-threshold').value),
    leave_messages:Number($('chat-memory-leave-messages').value),leave_min_messages:Number($('chat-memory-leave-min').value),leave_minutes:Number($('chat-memory-leave-minutes').value)};
  const data=await api(`/api/chat-memory/settings?${compactionQuery(state.project)}`,{method:'PUT',body:JSON.stringify(body)});
  renderChatMemorySettings(data);$('chat-memory-status').textContent='Saved.';
});
document.querySelector('.tabs [data-view=settings]')?.addEventListener('click',()=>loadChatMemorySettings().catch(error=>{$('chat-memory-effective').textContent=error.message;}));
