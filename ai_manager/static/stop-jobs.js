'use strict';
// Stopping a job from the page: the Stop item of the chat menu, the card's Stop and a confirmation asked for in the chat all
// open one dialog. The server owns every state (README.md, "Stopping a job"): `stoppable` of /api/portfolio and the answer of
// POST /api/stop. A job that leaves `stoppable` is asked about once more (a repeated stop only returns its state), so
// "Stopped" is never a guess.
const STOP_KEPT_MS=60000,STOP_SEEN_KEY='linko-stop-seen';
// tracked: jobs being stopped, or just settled -> {job,task,line,sending,settledAt}. target: the job in the dialog; null = the list.
const stops={tracked:new Map(),target:null,last:null,anyway:false,error:'',timer:0,opener:null,seen:new Set()};
try{stops.seen=new Set(JSON.parse(sessionStorage.getItem(STOP_SEEN_KEY)||'[]'));}catch{/* a dismissed request may be offered again */}
const stopKey=job=>job.kind+':'+job.id;
const stopSettled=job=>job.state==='stopped'||job.state==='finished';
const stopUnasked=job=>job.state==='waiting'||job.state==='running';
const stopInScope=(project,scope=state.project)=>!scope||!project||project===scope;
const stopOfTask=id=>stops.tracked.get('task:'+id)?.job;
const lineStopKey=line=>line.kind==='host'?'host:'+line.key.replace(/^host-/,''):line.kind==='deploy'?'deploy:'+line.deploy_id:'task:'+line.task_id;

function stopLabel(job){
  if(job.state==='stopping_after_step')return tr('Stopping after this step:')+' '+tr(job.step);
  return tr({stopping:'Stopping…',stopped:'Stopped',finished:'Finished before the stop',could_not_stop:'Could not be stopped'}[job.state]||'');
}
function stopReason(job){
  if(job.state!=='could_not_stop')return '';
  return (job.remains?.length?tr('Still running:')+' '+job.remains.join(', '):tr('Part of it is still running'))+'. '+tr('It is checked again every minute.');
}
function stopElapsed(since){
  const text=elapsed(since);
  return text==='under a minute'?tr(text):text.replace(' h',' '+tr('h')).replace(' min',' '+tr('min'));
}

// ---- what the page knows ----
function stopSnapshot(key,known={}){
  const task=state.portfolio.tasks.find(t=>'task:'+t.id===key),line=state.portfolio.activity?.running.find(l=>lineStopKey(l)===key);
  return {...known,task:task||known.task,line:line||known.line};
}
// Every new portfolio: follow what is being stopped, and ask once more about a job that is no longer listed.
function noteStops(portfolio){
  const listed=new Map((portfolio.stoppable||[]).map(job=>[stopKey(job),job]));
  for(const [key,job] of listed){
    const known=stops.tracked.get(key);
    if(!stopUnasked(job))stops.tracked.set(key,{...stopSnapshot(key,known),job,settledAt:0});
    else if(known&&!known.sending)stops.tracked.delete(key);  // continued by the owner, or never asked to stop
  }
  for(const [key,known] of [...stops.tracked]){
    if(known.settledAt){if(Date.now()-known.settledAt>STOP_KEPT_MS&&key!==stops.target)stops.tracked.delete(key);}
    else if(!listed.has(key)&&!known.sending&&stopInScope(known.job.project_id,portfolio.scope_project_id))sendStop(known.job);
  }
}
async function sendStop(job,{anyway=false,confirmation}={}){
  const key=stopKey(job),before=stops.tracked.get(key);
  if(before?.sending)return;
  const asked=stopUnasked(job)||anyway;
  stops.tracked.set(key,{...stopSnapshot(key,before),job:asked?{...job,state:'stopping',stop_anyway:false}:job,sending:true});
  if(asked)renderTasks();
  try{
    const body={kind:job.kind,id:job.id,...(anyway?{anyway:true}:confirmation?{confirmation}:{})};
    const result=await api('/api/stop',{method:'POST',body:JSON.stringify(body)}),known=stops.tracked.get(key);
    if(!known)return;  // signed out meanwhile
    const now={...known.job,...result,step:result.step||known.job.step,confirmation:null};
    if(stopUnasked(now))stops.tracked.delete(key);
    else stops.tracked.set(key,{...known,job:now,sending:false,settledAt:stopSettled(now)?Date.now():0});
  }catch(error){
    if(!stops.tracked.has(key))return;
    // Refused: what the server lists counts again. A lost connection is asked again with the next update.
    if(before&&!(error.status>=400&&error.status<500&&!asked))stops.tracked.set(key,{...before,sending:false});else stops.tracked.delete(key);
    if(asked){if(stops.target===key&&$('stop-dialog').open)stops.error=error.message;else notice(error.message);}
  }
  if(asked)await refresh(false).catch(error=>updatesUnavailable(error));
  if(state.portfolio)renderTasks();
}

// ---- Tasks tab ----
// A stopped job's card and line stay for a minute with their final state; the server no longer lists them.
function withStoppedTasks(tasks){
  const listed=new Set(tasks.map(t=>t.id)),order=Object.keys(taskSections);
  const kept=[...stops.tracked.values()].map(known=>known.task).filter(t=>t&&!listed.has(t.id)&&stopInScope(t.project_id));
  return kept.length?[...tasks,...kept].sort((a,b)=>order.indexOf(taskSection(a))-order.indexOf(taskSection(b))):tasks;
}
function withStopLines(running){
  const shown=({job,settledAt})=>({step:stopLabel(job),reason:stopReason(job),until:settledAt?settledAt/1000:undefined}),keys=new Set(running.map(lineStopKey));
  const lines=running.map(line=>{const known=stops.tracked.get(lineStopKey(line));return known?{...line,...shown(known)}:line;});
  for(const [key,known] of stops.tracked){
    if(keys.has(key)||!stopInScope(known.job.project_id)||!known.line&&known.job.state!=='could_not_stop')continue;
    lines.push({key:'stop-'+key,title:known.job.title,since:known.job.since,...known.line,...shown(known)});
  }
  return lines;
}
function taskStopButton(task){
  const button=element('button','Stop');button.type='button';button.dataset.stopTask=task.id;button.setAttribute('aria-haspopup','dialog');
  button.onclick=()=>openStopDialog('task:'+task.id,{kind:'task',id:task.id,project_id:task.project_id,title:task.title,state:task.status==='running'?'running':'waiting',
    step:task.phase_label||'',since:task.execution?.work_started_at??task.execution?.started_at??null},()=>document.querySelector(`[data-stop-task="${CSS.escape(task.id)}"]`));
  return button;
}

// ---- the menu item, the list and the dialog ----
function stopJobs(){
  const jobs=(state.portfolio?.stoppable||[]).map(job=>stops.tracked.get(stopKey(job))?.job||job),keys=new Set(jobs.map(stopKey));
  return [...jobs,...[...stops.tracked].filter(([key,known])=>!keys.has(key)&&stopInScope(known.job.project_id)).map(([,known])=>known.job)];
}
function renderStops(){
  $('stop-job').disabled=!stopJobs().some(job=>!stopSettled(job));
  if($('stop-dialog').open)renderStopDialog();
}
function openStopDialog(key,job=null,opener=null){
  const dialog=$('stop-dialog');if(dialog.open)return;
  Object.assign(stops,{target:key,last:job,anyway:false,error:'',opener});
  renderStopDialog();dialog.showModal();
  (key?$('stop-keep'):$('stop-list').querySelector('button'))?.focus({preventScroll:true});
  stops.timer=setInterval(renderStopDialog,1000);  // the elapsed time; the step follows the page's own updates
}
function setShown(id,text){const node=$(id);node.hidden=!text;setLine(node,text||'');}
function renderStopList(jobs){
  const list=$('stop-list'),existing=new Map([...list.children].map(row=>[row.dataset.key,row])),keys=new Set(jobs.map(stopKey));
  for(const [key,row] of existing)if(!keys.has(key))row.remove();
  for(const [index,job] of jobs.entries()){
    let row=existing.get(stopKey(job));
    if(!row){
      row=element('li');row.dataset.key=stopKey(job);const button=element('button');button.type='button';
      button.append(element('strong'),element('span'));row.append(button);
      button.onclick=()=>{Object.assign(stops,{target:row.dataset.key,error:'',anyway:false});renderStopDialog();$('stop-keep').focus({preventScroll:true});};
    }
    const [title,step]=row.firstChild.children,time=job.since&&job.state!=='waiting'&&!stopSettled(job)?' · '+stopElapsed(job.since):'';
    setLine(title,job.title);setLine(step,(stopUnasked(job)?tr(job.step):stopLabel(job))+time);
    if(list.children[index]!==row)list.insertBefore(row,list.children[index]||null);
  }
}
function renderStopDialog(){
  const dialog=$('stop-dialog'),jobs=stopJobs(),key=stops.target,focused=document.activeElement;
  $('stop-list').hidden=!!key;
  const show={title:'Stop which job?',name:'',now:false,status:'',chat:false,note:'',warning:'',keep:'Close',stop:false,anyway:false};
  if(!key){
    renderStopList(jobs);
    if(!jobs.length)show.note='Nothing is running or waiting any more.';
  }else{
    const found=jobs.find(job=>stopKey(job)===key),sending=!!stops.tracked.get(key)?.sending;
    if(found)stops.last=found;
    // Between two projects nothing is listed yet: keep what is shown. A job that is no longer listed has ended.
    const job=found||stops.last,ended=!found&&!!state.portfolio?.stoppable;
    show.name=job.title;
    if(ended){show.title='No longer running';show.note='This job has already ended.';}
    else if(stopUnasked(job)){
      show.now=job.state==='running';show.title='Stop this job?';show.chat=!!job.confirmation;
      if(job.cannot_stop){show.title='This job cannot be stopped now';show.note=job.cannot_stop;}
      else{
        show.status=job.state==='waiting'?'It is waiting and will not start.':job.protected?'This step must not be interrupted. It will finish first, then the job stops.':'';
        show.note='Finished changes stay in place.';show.keep='Keep running';show.stop=true;
      }
    }else if(stopSettled(job)){
      show.title=job.state==='stopped'?'Stopped':'This job finished first';
      show.note=job.state==='stopped'?'Finished changes stay in place.':'It reached its own end before the stop.';
    }else if(job.state==='could_not_stop'){show.title='Could not be stopped';show.note=stopReason(job);}
    else{
      show.title='Stopping this job';show.status=stopLabel(job);show.note='Nothing new of this job starts.';
      if(job.stop_anyway&&job.kind!=='deploy'&&!sending){
        show.anyway=true;
        show.warning='Stopping in the middle of this step may leave the machine broken or unreachable.';
        if(stops.anyway){show.title='Stop anyway?';show.note='';show.keep='Keep waiting';}
      }else stops.anyway=false;
    }
    $('stop-now').hidden=!show.now;
    if(show.now){setLine($('stop-step'),job.step);$('stop-time').hidden=!job.since;if(job.since)setLine($('stop-elapsed'),stopElapsed(job.since));}
  }
  if(!key)$('stop-now').hidden=true;
  setLine($('stop-title'),show.title);setShown('stop-name',show.name);setShown('stop-chat-asked',show.chat?'You asked for this in the chat.':'');
  setLine($('stop-status'),show.status);setShown('stop-note',show.note);setShown('stop-warning',show.warning);setLine($('stop-error'),stops.error);
  setLine($('stop-keep'),show.keep);$('stop-confirm').hidden=!show.stop;$('stop-anyway').hidden=!show.anyway;
  $('stop-anyway').classList.toggle('danger',stops.anyway);
  if(dialog.open&&(!dialog.contains(focused)||focused.closest('[hidden]')))$('stop-keep').focus({preventScroll:true});
}
// A stop asked for inside a longer chat message waits for this press. It is offered once, when nothing else is open.
function offerStop(){
  if(document.querySelector('dialog[open]')||['chat-menu','project-menu','harness-menu'].some(id=>!$(id).hidden))return;
  const job=stopJobs().find(job=>stopUnasked(job)&&job.confirmation&&!stops.seen.has(job.confirmation.id));
  if(job)openStopDialog(stopKey(job),job);
}
function resetStops(){stops.tracked.clear();if($('stop-dialog').open)$('stop-dialog').close();$('stop-job').disabled=true;}

$('stop-job').onclick=()=>{
  closeChatMenu(true);
  const jobs=stopJobs().filter(job=>!stopSettled(job));
  if(jobs.length)openStopDialog(jobs.length===1?stopKey(jobs[0]):null,jobs.length===1?jobs[0]:null,()=>$('chat-menu-button'));
};
$('stop-keep').onclick=()=>{if(stops.anyway){stops.anyway=false;renderStopDialog();}else $('stop-dialog').close();};
$('stop-confirm').onclick=()=>{
  const job=stopJobs().find(job=>stopKey(job)===stops.target);
  if(!job||!stopUnasked(job))return renderStopDialog();
  stops.error='';return sendStop(job,{confirmation:job.confirmation?.id});
};
$('stop-anyway').onclick=()=>{
  const job=stopJobs().find(job=>stopKey(job)===stops.target);
  stops.error='';
  if(!stops.anyway){stops.anyway=true;renderStopDialog();$('stop-keep').focus({preventScroll:true});return;}
  stops.anyway=false;
  if(job?.stop_anyway)return sendStop(job,{anyway:true});
  renderStopDialog();
};
$('stop-dialog').onclose=()=>{
  clearInterval(stops.timer);
  const asked=stops.last?.confirmation?.id;
  if(asked){stops.seen.add(asked);try{sessionStorage.setItem(STOP_SEEN_KEY,JSON.stringify([...stops.seen].slice(-20)));}catch{/* offered again after a reload */}}
  // The card may have been rebuilt meanwhile, so its button is looked up again.
  const back=stops.opener?.();stops.opener=stops.target=stops.last=null;
  if(back?.isConnected)back.focus({preventScroll:true});
};
