'use strict';
// Wiki updates from the chat (ai_manager/wiki_update.py): the tick beside Compact, Add to Wiki, the result line with
// Undo or Retry, and the read-only window of one page. Markdown goes through the chat's safe renderer.
const wikiUpdates={tick:true,saving:null,wanted:null};
function wikiNotice(text){
  $('chat-notice').textContent=tr(text);$('chat-notice').hidden=false;
  clearTimeout(state.chatNoticeTimer);state.chatNoticeTimer=setTimeout(()=>$('chat-notice').hidden=true,NOTICE_MS);
}
function renderWikiControls(){
  const controls=state.history?.wiki_controls,tick=$('compact-wiki'),add=$('add-to-wiki');
  if(controls&&wikiUpdates.wanted===null)wikiUpdates.tick=controls.compact;
  const empty=!state.history?.messages.some(m=>m.role!=='wiki'),reason=controls&&!controls.available?controls.reason:'';
  tick.disabled=add.disabled=empty||!controls?.available;
  // Shown = used: where no Wiki update can run, the tick is off.
  tick.setAttribute('aria-checked',String(wikiUpdates.tick&&!reason));
  for(const button of [tick,add]){button.dataset.title??=button.title;button.title=reason||button.dataset.title;}
}
// The newest choice wins; Compact waits for `saving`, so shown = saved = used.
async function saveWikiTick(){
  try{
    while(wikiUpdates.wanted!==null){
      const enabled=wikiUpdates.wanted,saved=await api('/api/chat/compact/wiki',{method:'PUT',body:JSON.stringify({enabled})});
      if(state.history?.wiki_controls)state.history.wiki_controls.compact=saved.enabled;
      if(wikiUpdates.wanted===enabled)wikiUpdates.wanted=null;
    }
  }catch(error){
    wikiUpdates.wanted=null;wikiUpdates.tick=state.history?.wiki_controls?.compact??true;notice(`The Wiki tick was not saved: ${error.message}`);
  }finally{wikiUpdates.saving=null;renderWikiControls();}
}
// Keep focus in the menu: some browsers blur it on press, and losing focus closes the menu.
$('compact-wiki').onmousedown=event=>event.preventDefault();
$('compact-wiki').onclick=()=>{
  $('compact-wiki').focus({preventScroll:true});
  wikiUpdates.tick=wikiUpdates.wanted=!wikiUpdates.tick;renderWikiControls();
  wikiUpdates.saving??=saveWikiTick();
};
$('add-to-wiki').onclick=async()=>{
  closeChatMenu(true);const project=state.project;
  const conversation=state.history?.conversation.id;
  try{const started=await api('/api/wiki/updates',{method:'POST',body:JSON.stringify({project_id:project,conversation_id:conversation})});if(conversation===state.history?.conversation.id)wikiNotice(started.message);}
  catch(error){notice(`The Wiki update did not start: ${error.message}`);}
};
function renderWikiLine(node,message){
  const update=message.wiki_update,source=JSON.stringify(update);
  if(node._wikiLine===source)return;
  node._wikiLine=source;node.replaceChildren();
  const button=(text,run)=>{const b=element('button',text);b.type='button';b.onclick=run;return b;};
  for(const part of update.line)node.append(typeof part==='string'?part:button(part.name,()=>openWikiPage(part)));
  const change=(label,act)=>{
    const control=button(tr(label),async()=>{
      const project=state.project;control.disabled=true;
      try{
        const result=await api(`/api/wiki/updates/${encodeURIComponent(update.id)}/${act}`,{method:'POST',body:JSON.stringify({project_id:project})});
        for(const m of [message,...(state.history?.messages||[])])if(m.id===message.id)m.wiki_update=result.update;
        renderWikiLine(node,message);
      }catch(error){notice(error.message);control.disabled=false;}
    });
    control.className='wiki-action';node.append(' · ',control);
  };
  if(update.undo)change('Undo','undo');
  if(update.retry)change('Retry','retry');
}
let wikiPageRequest=0;
async function openWikiPage({path,name}){
  const request=++wikiPageRequest,query=new URLSearchParams({path});if(state.project)query.set('project_id',state.project);
  try{
    const page=await api(`/api/wiki/page?${query}`);if(request!==wikiPageRequest)return;
    $('wiki-page-title').textContent=name;$('wiki-page-archived').hidden=!page.archived;
    const content=$('wiki-page-content');content.replaceChildren(renderChatMarkdown(page.content));
    // A link to another note is not an address of this app: keep its text.
    for(const link of content.querySelectorAll('a[href]'))if(!/^[a-z][a-z+.-]*:/i.test(link.getAttribute('href')))link.replaceWith(...link.childNodes);
    if(!$('wiki-page').open)$('wiki-page').showModal();
    $('wiki-page').scrollTop=0;
  }catch(error){if(request===wikiPageRequest)notice(error.message);}
}
$('wiki-page-close').onclick=()=>$('wiki-page').close();
$('wiki-page').addEventListener('close',()=>{wikiPageRequest++;$('wiki-page-content').replaceChildren();});
