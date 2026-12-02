'use strict';
// Memory page: three plain tabs for the selected project (chat memory, lessons, rules).
function memoryRow(item){
  const row=element('li',undefined,'mem-row');
  row.append(element('span',item.text,'mem-text'));
  const edit=element('button','Edit'),del=element('button','Delete'),project=state.project;
  edit.onclick=()=>editor('Edit memory',[{label:'Memory',name:'text',value:item.text,long:true,rows:4,required:true}],
    async values=>{await api(`/api/projects/${project}/memory-items/${encodeURIComponent(item.id)}`,{method:'PUT',body:JSON.stringify({text:values.text})});await loadMemory();},false);
  del.onclick=action(async()=>{await api(`/api/projects/${project}/memory-items/${encodeURIComponent(item.id)}`,{method:'DELETE'});await loadMemory();notice('Archived. It stays searchable in the memory archive.');});
  const buttons=element('span',undefined,'mem-actions');buttons.append(edit,del);row.append(buttons);return row;
}
function memoryGroup(body,title,items){
  if(!items.length)return;
  body.append(element('h3',title,'mem-group'));const list=element('ul',undefined,'mem-list');
  for(const item of items)list.append(memoryRow(item));body.append(list);
}
function renderMemory(){
  const body=$('memory-body'),page=state.memoryPage,tab=state.memoryTab||'chat';
  body.replaceChildren();
  document.querySelectorAll('#memory-tabs button').forEach(b=>b.setAttribute('aria-selected',String(b.dataset.tab===tab)));
  if(!state.project||!page){body.append(element('p',state.project?'Loading…':'Select a project.','muted'));return;}
  if(tab==='chat'){
    const chat=page.chat;
    body.append(element('p',`${chat.items.length} items · ${chat.tokens.toLocaleString()} tokens`,'muted mem-size'));
    memoryGroup(body,'Long-term',chat.items.filter(i=>i.tier==='long'));
    memoryGroup(body,'Short-term',chat.items.filter(i=>i.tier!=='long'));
    if(!chat.items.length)body.append(element('p','Nothing remembered yet.'));
  }else if(tab==='lessons'){
    const data=page.lessons;
    body.append(element('p',`${data.tokens.toLocaleString()} / ${data.limit.toLocaleString()} tokens`,'muted mem-size'));
    body.append(element('h3','About this project','mem-group'));
    body.append(element('p',data.about||'No About section in AGENTS.md.','mem-about'));
    body.append(element('h3','Lessons','mem-group'));
    const lessons=(items)=>{const list=element('ul',undefined,'mem-list');for(const l of items){const row=element('li',undefined,'mem-row'),text=element('span',undefined,'mem-text');text.append(element('strong',l.title),element('small',l.date?`last helped ${l.date}`:'no date','muted'));row.append(text);list.append(row);}return list;};
    body.append(data.items.length?lessons(data.items):element('p','No active lessons.'));
    const old=element('details',undefined,'mem-archived'),summary=element('summary',`Archived (${data.archived.length})`);old.append(summary);
    if(data.archived.length)old.append(lessons(data.archived));body.append(old);
  }else{
    body.append(element('p',`RULES.md · ${page.rules.tokens.toLocaleString()} tokens · read-only`,'muted mem-size'));
    body.append(element('pre',page.rules.text,'mem-rules'));
  }
}
$('memory-tabs').addEventListener('click',event=>{const b=event.target.closest('button[data-tab]');if(!b)return;state.memoryTab=b.dataset.tab;renderMemory();});
