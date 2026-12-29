'use strict';
// Connections: which projects may ask each other for help, and what they may read of each other. The button is in the
// machine menu's header everywhere; the screen itself exists only on Main, whose server keeps the list and repeats every
// check (ai_manager/project_messaging.py). Another machine links to it. Names come from other machines and are only ever
// set as text.
// Each step is one history entry above the menu's own, so Back always returns one step: menu, list, checklist or question.
// Steps: list, add (checklist), choose (the stage of the new connections), change (one connection's stage), delete.
const connectionsDialog=$('connections'),connectionsConfirm=$('connections-confirm'),connectionsStage=$('connections-stage');
let connectionsData=null,connectionsFailed=false,connectionsRun=0,connectionsBusy=false,connectionsLeaving=false,connectionsPair=null,connectionsFocus=null;
const connectionsTicked=new Set();
const connectionStages=[['chat','Chat','Ask each other questions and send jobs.'],
  ['wiki','Chat + Wiki','Also search and read each other’s Wiki. Read-only.'],
  ['everything','Everything','Also open each other’s files, images included. Read-only: a change is still a request.']];
const stageName=stage=>(connectionStages.find(s=>s[0]===stage)||connectionStages[0])[1];

function renderConnectionsButton(){
  const old=$('connections-open');
  if(state.restricted){old?.remove();return;}
  if(old)return;
  const button=element('button','Connections');button.id='connections-open';button.type='button';
  button.onclick=openConnections;$('machine-menu-title').before(button);
}
async function openConnections(){
  const problem=$('machine-menu-problem');problem.textContent='';
  if(state.machinesMain===undefined)await loadMachineHere();
  if(!machineMenu.open||history.state?.connections)return;
  if(state.machinesMain)return enterConnections('list');
  const mains=(state.machines||[]).filter(m=>m.main&&!m.self&&!sameOrigin(m.url));
  if(mains.length===1)return switchMachine(mains[0],null,true);
  problem.textContent='Connections are kept on Main, and this machine does not know Main’s address. Open Bot Boss on Main and tap Connections there.';
}
// Another machine's button led here (app.js took the request from the address), perhaps through the login page.
function openLinkedConnections(){
  let asked=null;try{asked=sessionStorage.getItem(MACHINE_CONNECTIONS_KEY);sessionStorage.removeItem(MACHINE_CONNECTIONS_KEY);}catch{}
  if(!asked||!state.machinesMain||state.restricted)return;
  openMachineMenu();if(machineMenu.open&&!history.state?.connections)enterConnections('list');
}
function enterConnections(step){
  if(connectionsLeaving)return;
  history.pushState({machineMenu:true,connections:step,depth:(history.state?.depth||0)+1},'');syncConnections();
}
function leaveConnections(steps=1){
  if(connectionsLeaving||!history.state?.connections)return;
  connectionsLeaving=true;history.go(-steps);
}
function connectionsAdding(){return ['add','choose'].includes(history.state?.connections);}
function syncConnections(){
  const step=machineMenu.open?history.state?.connections:null;
  if(step!=='delete'&&step!=='change')connectionsPair=null;
  if(!connectionsPair&&connectionsConfirm.open)connectionsConfirm.close();
  if(!connectionsPair&&step!=='choose'&&connectionsStage.open)connectionsStage.close();
  if(!step){connectionsRun++;if(connectionsDialog.open)connectionsDialog.close();return;}
  if(!connectionsDialog.open){connectionsData=null;connectionsDialog.showModal();$('connections-close').focus({preventScroll:true});loadConnections();}
  if(step==='delete'&&connectionsPair&&!connectionsConfirm.open){
    $('connections-confirm-pair').textContent=connectionPairText(connectionsPair);
    $('connections-confirm-error').textContent='';connectionsConfirm.showModal();return;
  }
  $('connections-error').textContent='';renderConnections();
  if((step==='change'&&connectionsPair||step==='choose'&&connectionsTicked.size>1)&&!connectionsStage.open)openStageDialog(step);
}
function connectionPairText(pair){
  return pair.map(id=>{const p=connectionProject(id);return `${p.name} (${connectionMachine(p.machine).name})`;}).join(' ↔ ');
}
function connectionStage(pair){
  const key=[...pair].sort().join(),index=connectionsData.pairs.findIndex(p=>p.join()===key);
  return connectionsData.stages?.[index]||'chat';
}
// One question for both: the stage of new connections (Chat unless chosen otherwise) and that of an existing one.
function openStageDialog(step){
  const change=step==='change',now=change?connectionStage(connectionsPair):'chat';
  $('connections-stage-title').textContent=change?'Change access':'Choose access';
  $('connections-stage-pair').textContent=change?connectionPairText(connectionsPair)
    :`For the new connections between ${connectionsTicked.size} projects. Projects that are already connected keep their access.`;
  $('connections-stage-save').textContent=change?'Save':'Connect';$('connections-stage-error').textContent='';
  $('connections-stage-choices').replaceChildren(...connectionStages.map(([stage,name,note])=>{
    const label=element('label'),radio=element('input'),words=element('span');
    radio.type='radio';radio.name='connections-stage';radio.value=stage;radio.checked=stage===now;
    words.append(element('strong',name),element('small',note));label.append(radio,words);return label;
  }));
  connectionsStage.showModal();connectionsStage.querySelector('input:checked').focus({preventScroll:true});
}
async function loadConnections(){
  const run=++connectionsRun;connectionsFailed=false;
  let data=null;
  try{data=await api('/api/connections');}catch{}
  if(run!==connectionsRun||!connectionsDialog.open)return;
  connectionsData=data;connectionsFailed=!data;renderConnections();
}
async function saveConnections(body,problem,steps=1){
  if(connectionsBusy)return;
  const step=history.state?.connections;
  connectionsBusy=true;connectionsRun++;problem.textContent='';renderConnections();
  try{
    connectionsData=await api('/api/connections',{method:'PUT',body:JSON.stringify(body)});
    if(step!=='list'&&history.state?.connections===step)leaveConnections(steps);
  }catch(error){problem.textContent=error.message;}
  finally{connectionsBusy=false;renderConnections();}
}
function connectionMachine(id){
  if(id==='main')return {id,name:'Main',online:true};
  return connectionsData.machines.find(m=>m.id===id)||{id,name:'Removed machine',online:true};
}
function connectionProject(id){
  return connectionsData.projects.find(p=>p.id===id)||{id,name:'Removed project',machine:id.split(':')[0]};
}
function connectionSide(id){
  const project=connectionProject(id),machine=connectionMachine(project.machine),side=element('div');
  side.append(element('strong',project.name),element('small',machine.name+(machine.online?'':' · offline')));
  return side;
}
function connectionRow(pair,connected){
  const row=element('li'),names=pair.map(id=>connectionProject(id).name).join(' and '),arrow=element('span','↔','connections-arrow');
  arrow.setAttribute('aria-hidden','true');
  const button=element('button',connected?'Delete':'Connect');button.type='button';button.disabled=connectionsBusy;
  button.dataset.key='pair:'+pair.join();button.setAttribute('aria-label',`${connected?'Delete connection between':'Connect'} ${names}`);
  button.onclick=connected?()=>{connectionsPair=pair;enterConnections('delete');}
    :()=>saveConnections({left:pair[0],right:pair[1],connected:true},$('connections-error'));
  row.append(connectionSide(pair[0]),arrow,connectionSide(pair[1]),connectionAccess(pair,names,connected),button);return row;
}
function connectionAccess(pair,names,connected){
  const name=connected?stageName(connectionStage(pair)):'';
  // Projects on Main always stay on Chat, so there is nothing to change.
  if(!connected||pair.some(id=>connectionProject(id).machine==='main'))return element('span',name,'connections-stage');
  const button=element('button',name,'connections-stage');button.type='button';button.disabled=connectionsBusy;
  button.dataset.key='stage:'+pair.join();button.setAttribute('aria-label',`Access between ${names}: ${name}. Change`);
  button.onclick=()=>{connectionsPair=pair;connectionsFocus=button.dataset.key;enterConnections('change');};
  return button;
}
// Endpoint IDs are random, so the list is ordered by name instead.
function connectionOrder(pairs){
  const name=id=>connectionProject(id).name,sorted=pairs.map(pair=>[...pair].sort((a,b)=>name(a).localeCompare(name(b))));
  return sorted.sort((a,b)=>name(a[0]).localeCompare(name(b[0]))||name(a[1]).localeCompare(name(b[1])));
}
function connectionList(){
  const data=connectionsData,list=element('ul',undefined,'connections-pairs'),builtin=data.builtin;
  // The built-in pair of Main projects is not in the checklist, so once deleted it is connected again from here.
  if(builtin&&!data.pairs.some(p=>p.join()===builtin.join())&&builtin.every(id=>data.projects.some(p=>p.id===id)))list.append(connectionRow(connectionOrder([builtin])[0],false));
  list.append(...connectionOrder(data.pairs).map(pair=>connectionRow(pair,true)));
  return list.children.length?[list]:[element('p','No connections','connections-note muted')];
}
// Why a machine has nothing to tick: only what its last poll proved (Bridge.state in ai_manager/project_messaging.py).
const connectionNotes={offline:'offline',update:'needs an update',refused:'refused Main',unavailable:'unavailable'};
function connectionChecklist(){
  if(!connectionsData.machines.length)return [element('p','No other machines','connections-note muted')];
  return connectionsData.machines.map(machine=>{
    const projects=connectionsData.projects.filter(p=>p.selectable&&p.machine===machine.id);
    const section=element('section',undefined,'machine-menu-section'),heading=element('h3'),choices=element('div',undefined,'connections-choices');
    projects.sort((a,b)=>a.name.localeCompare(b.name));
    const name=element('span',machine.name,'machine-menu-name'),all=element('input'),boxes=[];
    // The machine's own tick follows its projects: ticked with all of them, half ticked with some.
    const follow=()=>{
      const count=projects.filter(p=>connectionsTicked.has(p.id)).length;
      all.checked=count===projects.length;all.indeterminate=count>0&&count<projects.length;renderConnectionsHeader();
    };
    if(projects.length){
      const label=element('label',undefined,'connections-machine');
      all.type='checkbox';all.disabled=connectionsBusy;all.dataset.key='machine:'+machine.id;
      all.setAttribute('aria-label',`All projects on ${machine.name}`);
      all.onchange=()=>{const on=all.checked;for(const [project,box] of boxes){box.checked=on;connectionsTicked[on?'add':'delete'](project.id);}follow();};
      label.append(all,name);heading.append(label);
    }else heading.append(name);
    const note=machine.online?(projects.length?'':'no projects'):connectionNotes[machine.state]||'not checked';
    if(note)heading.append(element('span','· '+note,'machine-menu-note'));
    for(const project of projects){
      const label=element('label'),box=element('input');box.type='checkbox';box.checked=connectionsTicked.has(project.id);
      box.disabled=connectionsBusy;box.dataset.key='tick:'+project.id;
      box.onchange=()=>{connectionsTicked[box.checked?'add':'delete'](project.id);follow();};
      boxes.push([project,box]);label.append(box,element('span',project.name));choices.append(label);
    }
    section.append(heading);
    if(projects.length){section.append(choices);follow();}
    return section;
  });
}
function renderConnectionsHeader(){
  const adding=connectionsAdding();
  $('connections-title').textContent=adding?'Connect projects':'Connections';
  $('connections-add').hidden=adding;$('connections-add').disabled=!connectionsData||connectionsBusy;
  $('connections-next').hidden=!adding;$('connections-next').disabled=connectionsBusy||connectionsTicked.size<2;
  $('connections-confirm-delete').disabled=$('connections-stage-save').disabled=connectionsBusy;
}
function renderConnections(){
  if(!connectionsDialog.open)return;
  const content=$('connections-content'),step=connectionsAdding()?'add':'list',scroll=content.dataset.step===step?content.scrollTop:0;
  let key=content.contains(document.activeElement)?document.activeElement.dataset.key:null;
  // The list was drawn again behind the question, so the button that opened it is a new one.
  if(connectionsFocus&&!connectionsStage.open&&history.state?.connections==='list'){key||=connectionsFocus;connectionsFocus=null;}
  if(connectionsData)for(const id of connectionsTicked)if(!connectionsData.projects.some(p=>p.id===id&&p.selectable))connectionsTicked.delete(id);
  renderConnectionsHeader();
  let nodes;
  if(connectionsData)nodes=step==='add'?connectionChecklist():connectionList();
  else{
    const note=element('div',undefined,'connections-note');note.setAttribute('role','status');
    note.append(element('div',connectionsFailed?'Connections could not be loaded':'Loading…','muted'));
    if(connectionsFailed){const retry=element('button','Try again');retry.type='button';retry.onclick=()=>{loadConnections();renderConnections();};note.append(retry);}
    nodes=[note];
  }
  content.replaceChildren(...nodes);content.dataset.step=step;content.scrollTop=scroll;
  if(key)[...content.querySelectorAll('[data-key]')].find(n=>n.dataset.key===key&&!n.disabled)?.focus({preventScroll:true});
  if(!connectionsConfirm.open&&!connectionsStage.open&&!connectionsDialog.contains(document.activeElement))$('connections-close').focus({preventScroll:true});
}
$('connections-add').onclick=()=>{connectionsTicked.clear();enterConnections('add');};
$('connections-next').onclick=()=>enterConnections('choose');
for(const id of ['connections-close','connections-confirm-cancel','connections-stage-cancel'])$(id).onclick=()=>leaveConnections();
$('connections-stage-save').onclick=()=>{
  const stage=connectionsStage.querySelector('input:checked').value,problem=$('connections-stage-error');
  if(history.state?.connections==='change')saveConnections({left:connectionsPair[0],right:connectionsPair[1],stage},problem);
  else saveConnections({projects:[...connectionsTicked],stage},problem,2);  // past the checklist, to the list
};
$('connections-confirm-delete').onclick=()=>saveConnections({left:connectionsPair[0],right:connectionsPair[1],connected:false},$('connections-confirm-error'));
for(const dialog of [connectionsDialog,connectionsConfirm,connectionsStage])dialog.addEventListener('cancel',event=>{event.preventDefault();leaveConnections();});
// Closed by the browser itself: drop the entries that are still there. The menu's own close drops all of them.
connectionsConfirm.addEventListener('close',()=>{if(connectionsDialog.open&&history.state?.connections==='delete')leaveConnections();});
connectionsStage.addEventListener('close',()=>{if(connectionsDialog.open&&['change','choose'].includes(history.state?.connections))leaveConnections();});
connectionsDialog.addEventListener('close',()=>{if(machineMenu.open&&history.state?.depth)history.go(-history.state.depth);});
machineMenu.addEventListener('close',()=>{for(const dialog of [connectionsConfirm,connectionsStage])if(dialog.open)dialog.close();if(connectionsDialog.open)connectionsDialog.close();});
window.addEventListener('popstate',()=>{connectionsLeaving=false;syncConnections();});
