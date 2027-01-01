'use strict';
// The machine button in the top row: a tap shows every Bot Boss machine and its projects on one full screen, in the same
// fixed order on every machine (the list's order, Main first; projects by when they were added); a hold goes back to the
// previous project, on this machine or another. ai_manager/machine_projects.py collects
// the other machines' lists; their names are untrusted and only ever set as text.
const MACHINE_HOLD_MS=500,MACHINE_HOLD_MOVE=10,MACHINE_REFRESH_MS=10000;
const machineMenu=$('machine-menu'),machineButton=$('machine-back-button');
let machineRows=null,machineMenuRun=0,machineHold=null,machineSwallowClick=false,machineRefresh=null;
const machineNotes={unknown:'unknown',offline:'offline',update:'needs update',unavailable:'project list unavailable'};

function ownMenuProjects(){
  return (state.portfolio?.projects||[]).filter(p=>p.visible!==false&&!['archived','removed'].includes(p.status))
    .sort((a,b)=>a.created_at-b.created_at||(a.id<b.id?-1:1)).map(p=>({id:p.id,name:displayName(p)}));
}
function machineMenuRows(){
  const rows=(machineRows||(state.machines||[]).map(m=>({...m,state:'unknown',projects:[]})))
    .map(m=>m.self||sameOrigin(m.url)?{...m,state:'here',projects:ownMenuProjects()}:m);
  if(!rows.some(m=>m.state==='here'))rows.unshift({id:'here',name:'This machine',state:'here',projects:ownMenuProjects()});
  return rows;
}
function machineSection(m){
  const here=m.state==='here',offline=m.state==='offline',section=element('section',undefined,'machine-menu-section'+(here?' current':'')+(offline?' offline':''));
  const heading=element('h3'),name=element(here?'span':'button',m.name,'machine-menu-name');
  if(!here){name.type='button';name.title='Go to '+m.name;name.dataset.key='machine:'+m.id;name.onclick=()=>switchMachine(m);}
  heading.append(name);
  if(here)heading.setAttribute('aria-current','true');  // the red highlight says it on screen
  const note=here?'':machineNotes[m.state];
  if(note)heading.append(element('span','· '+note,'machine-menu-note'));
  section.append(heading);
  const list=element('div',undefined,'machine-menu-projects');
  const projects=m.projects;
  for(const p of projects){
    const button=element('button',p.name,here&&state.project===p.id?'selected':'');button.type='button';
    button.dataset.key=`project:${m.id}:${p.id||''}`;button.dataset.project=p.id||'';button.disabled=offline;
    if(here&&state.project===p.id)button.setAttribute('aria-current','true');
    button.onclick=here?action(()=>{closeMachineMenu(false);return openProject(p.id);}):()=>switchMachine(m,p.id);
    list.append(button);
  }
  if(projects.length)section.append(list);
  else if(here||m.state==='online')section.append(element('p','No projects','muted'));
  return section;
}
// Only a section that changed is replaced, so an answer from one machine never moves a button of another under a finger.
function renderMachineMenu(){
  if(typeof renderConnectionsButton==='function')renderConnectionsButton();
  const content=$('machine-menu-content'),rows=machineMenuRows(),old=new Map([...content.children].map(n=>[n.dataset.machine,n]));
  const key=machineMenu.contains(document.activeElement)?document.activeElement.dataset.key:null,scroll=content.scrollTop;
  const sections=rows.map(m=>{
    const signature=JSON.stringify([m.name,m.url,m.state,m.projects,m.state==='here'&&state.project]),same=old.get(m.id);
    if(same?._signature===signature)return same;
    const section=machineSection(m);section.dataset.machine=m.id;section._signature=signature;return section;
  });
  if(sections.length!==content.children.length||sections.some((n,i)=>n!==content.children[i])){
    content.replaceChildren(...sections);content.scrollTop=scroll;
    if(key)([...content.querySelectorAll('[data-key]')].find(n=>n.dataset.key===key&&!n.disabled)||$('machine-menu-close')).focus({preventScroll:true});
  }
}
async function loadMachineMenu(run){
  const current=()=>run===machineMenuRun&&machineMenu.open;
  try{
    const rows=(await api('/api/machines/projects')).machines;
    if(!current())return;
    machineRows=rows;
  }catch(error){
    if(!current())return;
    machineRows=machineMenuRows().filter(m=>m.url).map(m=>({...m,state:'unknown'}));
  }
  renderMachineMenu();
  machineRefresh=setTimeout(()=>loadMachineMenu(run),MACHINE_REFRESH_MS);
}
function invalidateMachineProjects(){
  machineRows=null;
  if(machineMenu.open){
    clearTimeout(machineRefresh);
    loadMachineMenu(++machineMenuRun);
  }
}
function openMachineMenu(){
  if(machineMenu.open||state.restricted||$('app').hidden)return;
  closeProjectMenu();closeChatMenu();if(typeof closeHarnessMenu==='function')closeHarnessMenu();
  // One history entry, so the phone's Back button closes the menu instead of leaving the page.
  if(!history.state?.machineMenu)history.pushState({machineMenu:true},'');
  if(machineRows)machineRows=machineRows.map(m=>({...m,state:'unknown'}));
  $('machine-menu-problem').textContent='';
  renderMachineMenu();machineMenu.showModal();$('machine-menu-content').scrollTop=0;
  $('machine-menu-close').focus({preventScroll:true});
  loadMachineMenu(++machineMenuRun);
}
function closeMachineMenu(focus=true){
  if(!machineMenu.open)return;
  machineMenuRun++;clearTimeout(machineRefresh);machineMenu.close();
  if(focus)machineButton.focus({preventScroll:true});else document.activeElement?.blur?.();
}
$('machine-menu-close').onclick=()=>closeMachineMenu();
machineMenu.addEventListener('cancel',event=>{event.preventDefault();closeMachineMenu();});
machineMenu.addEventListener('close',()=>{if(history.state?.machineMenu)history.go(-1-(history.state.depth||0));});  // the one place that drops the entry, with those of connections.js above it
window.addEventListener('popstate',()=>{if(!history.state?.machineMenu)closeMachineMenu();});  // connections.js adds entries above the menu's own
window.addEventListener('pageshow',event=>{if(event.persisted){endMachineHold();closeMachineMenu(false);forgetAway();renderMachineBack();}});  // back from another machine
if(history.state?.machineMenu)history.replaceState(null,'');  // reloaded while it was open

// The hold: back to the project viewed before this one; the menu while there is none or its machine does not answer. It
// does not wait for the release, and the click that a release still makes is swallowed.
let machineHoldBusy=false;
const holdMachineButton=action(async()=>{
  const back=previousProject();
  if(!back)return openMachineMenu();
  if(!back.machine)return openProject(back.project);
  if(machineHoldBusy)return;
  machineHoldBusy=true;
  const selection=state.selection;
  try{
    const available=await machineAvailable(back.machine);
    if(selection!==state.selection||machineMenu.open||$('app').hidden)return;  // the owner went elsewhere meanwhile
    if(available)return switchMachine(back.machine,back.project);
    openMachineMenu();$('machine-menu-problem').textContent=back.name+' is unavailable.';
  }finally{machineHoldBusy=false;}
});
function endMachineHold(){if(machineHold){clearTimeout(machineHold.timer);machineHold=null;}}
function machineHoldLeft(event){
  const box=machineButton.getBoundingClientRect();
  return event.clientX<box.left||event.clientX>box.right||event.clientY<box.top||event.clientY>box.bottom;
}
document.addEventListener('pointerdown',()=>{machineSwallowClick=false;endMachineHold();},true);
machineButton.addEventListener('pointerdown',event=>{
  if(event.button!==0||!event.isPrimary||state.restricted)return;
  machineHold={pointer:event.pointerId,x:event.clientX,y:event.clientY,fired:false};
  machineHold.timer=setTimeout(()=>{if(!machineHold)return;machineHold.fired=machineSwallowClick=true;holdMachineButton();},MACHINE_HOLD_MS);
});
document.addEventListener('pointermove',event=>{
  if(machineHold?.pointer!==event.pointerId||machineHold.fired)return;
  if(machineHoldLeft(event)){endMachineHold();machineSwallowClick=true;}  // slid off: neither a tap nor a hold
  else if(Math.hypot(event.clientX-machineHold.x,event.clientY-machineHold.y)>MACHINE_HOLD_MOVE)clearTimeout(machineHold.timer);
},true);
for(const kind of ['pointerup','pointercancel'])document.addEventListener(kind,event=>{if(machineHold?.pointer===event.pointerId)endMachineHold();},true);
window.addEventListener('blur',endMachineHold);
document.addEventListener('click',event=>{
  if(machineSwallowClick&&event.detail){event.preventDefault();event.stopImmediatePropagation();}
  machineSwallowClick=false;
},true);
// Right click, the ContextMenu key and Shift+F10 do what the hold does; a phone's own long-press menu never shows.
document.addEventListener('contextmenu',event=>{
  const own=event.target.closest?.('#machine-back-button');
  if(!own&&!machineHold)return;
  event.preventDefault();if(own&&!machineHold&&!machineSwallowClick)holdMachineButton();
},true);
document.addEventListener('selectstart',event=>{if(machineHold)event.preventDefault();},true);
