'use strict';
// Settings > Remote access (ai_manager/remote.py, Main only): the PUBLIC key + one authorize command to paste on a VM, and
// per machine: ssh settings, Test/Status/Update/Restart/Logs and "Send task". Output lands in a collapsible box.
// The panel stays hidden on a VM or an instance (the API refuses there). The private key never reaches the browser.
const remoteUi={loaded:false};
function remoteOutput(box,result){
  box.replaceChildren();const details=element('details',undefined,'remote-output');details.open=true;
  details.append(element('summary',`${result.action}: ${result.ok?'ok':'failed (exit '+result.code+')'} · ${result.seconds}s`),element('pre',result.output||'(no output)'));
  box.append(details);
}
function renderRemoteMachine(row){
  const card=element('div',undefined,'remote-machine');card.dataset.machine=row.id;card.append(element('h3',row.name));
  const fields=element('div',undefined,'remote-fields'),inputs={};
  for(const [key,label] of [['user','SSH user'],['host','Host'],['path','Repo path']]){const input=element('input');input.value=row[key]||'';input.setAttribute('aria-label',`${row.name} ${label}`);input.dataset.field=key;inputs[key]=input;fields.append(input);}
  const save=element('button','Save');save.type='button';save.dataset.op='save';fields.append(save);card.append(fields);
  if(row.error)card.append(element('p',row.error,'autopilot-goal-reason'));
  const box=element('div',undefined,'remote-result'),actions=element('div',undefined,'remote-actions');
  const values=()=>Object.fromEntries(Object.entries(inputs).map(([k,i])=>[k,i.value]));
  save.onclick=action(async()=>{await api('/api/remote/'+row.id,{method:'PUT',body:JSON.stringify(values())});box.replaceChildren(element('p','Saved','muted'));});
  for(const op of ['test','status','update','restart','logs']){
    const button=element('button',op[0].toUpperCase()+op.slice(1));button.type='button';button.dataset.op=op;
    button.onclick=action(async()=>{
      box.replaceChildren(element('p',`Running ${op}…`,'muted'));
      await api('/api/remote/'+row.id,{method:'PUT',body:JSON.stringify(values())});
      remoteOutput(box,await api(`/api/remote/${row.id}/${op}`,{method:'POST',body:'{}'}));
    });actions.append(button);
  }
  const task=element('div',undefined,'remote-task'),text=element('textarea');text.placeholder='Send task to this machine';text.setAttribute('aria-label',`Task for ${row.name}`);
  const send=element('button','Send task to this machine');send.type='button';send.dataset.op='task';
  send.onclick=action(async()=>{
    await api('/api/remote/'+row.id,{method:'PUT',body:JSON.stringify(values())});
    const r=await api(`/api/remote/${row.id}/task`,{method:'POST',body:JSON.stringify({text:text.value})});
    box.replaceChildren(element('p',`Task started on ${r.machine}; its report will appear in the chat.`,'muted'));text.value='';
  });
  task.append(text,send);card.append(actions,task,box);return card;
}
function renderRemote(data){
  $('remote-panel').hidden=false;$('remote-setup').hidden=false;
  $('remote-public-key').textContent=data.public_key;$('remote-authorize').textContent=data.authorize;
  $('remote-state').textContent=data.machines.length?'':'No other machines yet: add one in the project menu → Machines.';
  $('remote-machines').replaceChildren(...data.machines.map(renderRemoteMachine));
}
async function loadRemote(){
  if(state.restricted)return;
  try{renderRemote(await api('/api/remote'));remoteUi.loaded=true;}catch{$('remote-panel').hidden=true;}
}
for(const button of document.querySelectorAll('#remote-panel [data-copy]'))button.onclick=action(async()=>{
  await copyText($(button.dataset.copy).textContent);const label=button.textContent;button.textContent='Copied';setTimeout(()=>{button.textContent=label;},1500);
});
document.querySelector('.tabs [data-view=settings]')?.addEventListener('click',loadRemote);
