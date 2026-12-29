'use strict';
// Connections: which projects may ask each other for help. Opened from the machine menu's header, only in the Bot Boss
// project on Main. Main's server keeps the list and repeats every check (ai_manager/project_messaging.py). Names come from
// other machines and are only ever set as text.
// Each step is one history entry above the menu's own, so Back always returns one step: menu, list, checklist or question.
const connectionsDialog=$('connections'),connectionsConfirm=$('connections-confirm');
let connectionsData=null,connectionsFailed=false,connectionsRun=0,connectionsBusy=false,connectionsLeaving=false,connectionsPair=null;
const connectionsTicked=new Set();

function renderConnectionsButton(){
  const shown=!!(state.machinesMain&&!state.restricted&&state.project&&state.project===state.connectionsProject),old=$('connections-open');
  if(!shown){old?.remove();return;}
  if(old)return;
  const button=element('button','Connections');button.id='connections-open';button.type='button';
  button.onclick=()=>enterConnections('list');$('machine-menu-title').before(button);
}
function enterConnections(step){
  if(connectionsLeaving)return;
  history.pushState({machineMenu:true,connections:step,depth:(history.state?.depth||0)+1},'');syncConnections();
}
function leaveConnections(){
  if(connectionsLeaving||!history.state?.connections)return;
  connectionsLeaving=true;history.back();
}
function syncConnections(){
  const step=machineMenu.open?history.state?.connections:null;
  if(step!=='delete')connectionsPair=null;
  if(!connectionsPair&&connectionsConfirm.open)connectionsConfirm.close();
  if(!step){connectionsRun++;if(connectionsDialog.open)connectionsDialog.close();return;}
  if(!connectionsDialog.open){connectionsData=null;connectionsDialog.showModal();$('connections-close').focus({preventScroll:true});loadConnections();}
  if(step==='delete'&&connectionsPair&&!connectionsConfirm.open){
    $('connections-confirm-pair').textContent=connectionsPair.map(id=>{const p=connectionProject(id);return `${p.name} (${connectionMachine(p.machine).name})`;}).join(' ↔ ');
    $('connections-confirm-error').textContent='';connectionsConfirm.showModal();return;
  }
  $('connections-error').textContent='';renderConnections();
}
async function loadConnections(){
  const run=++connectionsRun;connectionsFailed=false;
  let data=null;
  try{data=await api('/api/connections');}catch{}
  if(run!==connectionsRun||!connectionsDialog.open)return;
  connectionsData=data;connectionsFailed=!data;renderConnections();
}
async function saveConnections(body,problem){
  if(connectionsBusy)return;
  const step=history.state?.connections;
  connectionsBusy=true;connectionsRun++;problem.textContent='';renderConnections();
  try{
    connectionsData=await api('/api/connections',{method:'PUT',body:JSON.stringify(body)});
    if(step!=='list'&&history.state?.connections===step)leaveConnections();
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
  row.append(connectionSide(pair[0]),arrow,connectionSide(pair[1]),button);return row;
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
    heading.append(element('span',machine.name,'machine-menu-name'));
    const note=machine.online?(projects.length?'':'no projects'):connectionNotes[machine.state]||'not checked';
    if(note)heading.append(element('span','· '+note,'machine-menu-note'));
    for(const project of projects.sort((a,b)=>a.name.localeCompare(b.name))){
      const label=element('label'),box=element('input');box.type='checkbox';box.checked=connectionsTicked.has(project.id);
      box.disabled=connectionsBusy;box.dataset.key='tick:'+project.id;
      box.onchange=()=>{connectionsTicked[box.checked?'add':'delete'](project.id);renderConnectionsHeader();};
      label.append(box,element('span',project.name));choices.append(label);
    }
    section.append(heading);
    if(projects.length)section.append(choices);
    return section;
  });
}
function renderConnectionsHeader(){
  const adding=history.state?.connections==='add';
  $('connections-title').textContent=adding?'Connect projects':'Connections';
  $('connections-add').hidden=adding;$('connections-add').disabled=!connectionsData||connectionsBusy;
  $('connections-save').hidden=!adding;$('connections-save').disabled=connectionsBusy||connectionsTicked.size<2;
  $('connections-confirm-delete').disabled=connectionsBusy;
}
function renderConnections(){
  if(!connectionsDialog.open)return;
  const content=$('connections-content'),step=history.state?.connections==='add'?'add':'list',scroll=content.dataset.step===step?content.scrollTop:0;
  const key=content.contains(document.activeElement)?document.activeElement.dataset.key:null;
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
  if(!connectionsConfirm.open&&!connectionsDialog.contains(document.activeElement))$('connections-close').focus({preventScroll:true});
}
$('connections-add').onclick=()=>{connectionsTicked.clear();enterConnections('add');};
$('connections-save').onclick=()=>saveConnections({projects:[...connectionsTicked]},$('connections-error'));
$('connections-close').onclick=leaveConnections;
$('connections-confirm-cancel').onclick=leaveConnections;
$('connections-confirm-delete').onclick=()=>saveConnections({left:connectionsPair[0],right:connectionsPair[1],connected:false},$('connections-confirm-error'));
for(const dialog of [connectionsDialog,connectionsConfirm])dialog.addEventListener('cancel',event=>{event.preventDefault();leaveConnections();});
// Closed by the browser itself: drop the entries that are still there. The menu's own close drops all of them.
connectionsConfirm.addEventListener('close',()=>{if(connectionsDialog.open&&history.state?.connections==='delete')leaveConnections();});
connectionsDialog.addEventListener('close',()=>{if(machineMenu.open&&history.state?.depth)history.go(-history.state.depth);});
machineMenu.addEventListener('close',()=>{if(connectionsConfirm.open)connectionsConfirm.close();if(connectionsDialog.open)connectionsDialog.close();});
window.addEventListener('popstate',()=>{connectionsLeaving=false;syncConnections();});
