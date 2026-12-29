'use strict';
// Bot Boss's own version (ai_manager/self_update.py): the first line of the project menu, Settings > Version with the
// auto-update switch and Update now, and each saved machine's version (latest / behind by N / unknown / offline / unavailable).
const versionState={data:null,peers:null,peersAt:0,peersLoading:false,updating:false};
function versionWhen(t){return t?new Date(t*1000).toLocaleString([],{dateStyle:'short',timeStyle:'short'}):'never';}
function versionLabel(){return versionState.data?.label||state.version||'';}
function versionStatus(){const d=versionState.data;if(d&&d.deploy_installed===false)return 'Deploy not installed';if(!d||d.behind==null)return '';return d.behind>0?`behind by ${d.behind}`:'latest';}
function versionTimes(){const d=versionState.data;return d?`Last checked ${versionWhen(d.checked_at)} · last updated ${versionWhen(d.updated_at)}`:'';}
function versionRefreshViews(){renderVersionPanel();if(!$('project-menu').hidden&&!renderingProjectMenu)refreshProjectMenu();}
async function loadVersion(){
  let data;try{data=await api('/api/self-update');}catch{return;}
  // Re-render only on a change: an extra rebuild of the open menu can race a click on one of its entries.
  if(JSON.stringify(data)===JSON.stringify(versionState.data))return;
  versionState.data=data;versionRefreshViews();
}
async function updateNow(){
  if(versionState.updating)return;versionState.updating=true;versionRefreshViews();
  let restarting=false;
  try{
    const before=versionState.data?.commit;
    versionState.data=await api('/api/self-update/check',{method:'POST',body:'{}'});notice(versionState.data.line||versionState.data.reason||'Checked');
    if(versionState.data.state==='deploy_missing')return;
    if(versionState.data.state==='updated'){restarting=true;versionRefreshViews();await waitForRestart(before);}
  }catch(error){notice(error.message);}
  finally{if(!restarting||versionState.updating){versionState.updating=false;versionRefreshViews();}}
}
// After a pull the deploy tests, restarts (health check, rollback on failure) and the page reloads on the new commit.
async function waitForRestart(oldCommit){
  const end=Date.now()+15*60000;
  while(Date.now()<end){
    await new Promise(r=>setTimeout(r,1500));
    try{const r=await fetch('/api/version',{cache:'no-store'});if(r.ok){const v=await r.json();if(v.commit&&v.commit!==oldCommit){location.reload();return;}}}catch{}
    try{const d=await api('/api/self-update');const f=d.deploy;
      if(f&&['failed','rolled_back','rollback_failed'].includes(f.status)){
        versionState.data=d;notice((f.status==='rolled_back'?'Update rolled back (health check failed): ':'Update failed: ')+f.reason);return;}}catch{}
  }
  notice('The update did not finish restarting; check the deploy status.');
}
async function installDeploy(){
  if(versionState.updating)return;versionState.updating=true;versionRefreshViews();
  try{versionState.data=await api('/api/self-update/install-deploy',{method:'POST',body:'{}'});notice('Deploy installed');}
  catch(error){notice(error.message);versionState.updating=false;versionRefreshViews();return;}
  versionState.updating=false;await updateNow();
}
function installButton(){
  const button=element('button',versionState.updating?'Installing…':'Install');button.type='button';button.dataset.project='install-deploy';
  button.disabled=versionState.updating;button.title='Deploy not installed: install it, then update';button.onclick=installDeploy;return button;
}
function updateButton(){
  if(versionState.data?.deploy_installed===false||versionState.data?.state==='deploy_missing')return installButton();
  const button=element('button',versionState.updating?'Updating…':'Update');button.type='button';button.dataset.project='self-update';
  button.disabled=versionState.updating;button.title='Update from GitHub now (refused while work runs or files changed)';button.onclick=updateNow;return button;
}
// The very first entry of the project menu, shown with or without a selected project.
function renderVersionHead(content){
  const box=element('div',undefined,'project-menu-version');box.setAttribute('role','group');box.setAttribute('aria-label','Bot Boss version');
  box.append(element('span','Bot Boss '+(versionLabel()||'…'),'project-menu-version-label'));
  if(versionState.data&&versionState.data.available!==false){
    box.append(element('span',versionStatus(),'muted project-menu-version-times'),updateButton());
    if(versionState.data.line)box.append(element('span',versionState.data.line,'muted project-menu-version-line'));
  }
  content.append(box);
}
async function loadMachineVersions(force){
  if(state.restricted||versionState.peersLoading||(!force&&Date.now()-versionState.peersAt<60000))return;
  versionState.peersLoading=true;let changed=false;
  try{const r=await api('/api/machines/versions'),peers=Object.fromEntries(r.machines.map(m=>[m.id,m]));
    changed=JSON.stringify(peers)!==JSON.stringify(versionState.peers||{});versionState.peers=peers;versionState.peersAt=Date.now();}
  catch{}
  finally{versionState.peersLoading=false;}
  if(changed&&!$('project-menu').hidden&&!renderingProjectMenu)refreshProjectMenu();
}
function machineVersion(m){
  const peer=versionState.peers?.[m.id];
  if(!peer)return element('span','…','machine-version muted');
  const text=peer.version===undefined?peer.state:`${peer.version} · ${peer.state==='behind'?'behind by '+peer.behind:'latest'}`;
  const badge=element('span',text,'machine-version '+peer.state);badge.dataset.versionState=peer.state;
  if(peer.commit)badge.title=peer.commit;return badge;
}
function renderVersionPanel(){
  const d=versionState.data;
  $('version-label').textContent=versionLabel()||'…';
  const own=!!d&&d.available!==false;
  $('version-auto').hidden=!own;if(!own)return;
  $('version-status').textContent=versionStatus();
  const toggle=$('version-auto-toggle');toggle.checked=!!d.enabled;
  toggle.parentElement.hidden=!!state.restricted;toggle.disabled=!!state.restricted;
  $('version-auto-note').textContent=d.main?'Main machine: task merges already deploy here; off by default. Update only checks and reports.':'On by default on machines other than Main: updates when idle, never forced.';
  $('version-times').textContent=versionTimes();
  $('version-reason').textContent=d.line||d.reason||'';
  $('version-update').disabled=versionState.updating;$('version-update').textContent=versionState.updating?'Updating…':(d.deploy_installed===false?'Install deploy':'Update');
}
$('version-auto-toggle').onchange=action(async()=>{
  const toggle=$('version-auto-toggle');toggle.disabled=true;
  try{versionState.data=await api('/api/self-update',{method:'PUT',body:JSON.stringify({enabled:toggle.checked})});}
  finally{toggle.disabled=false;versionRefreshViews();}
});
$('version-update').onclick=()=>versionState.data?.deploy_installed===false?installDeploy():updateNow();
$('project-menu-button').addEventListener('click',()=>{if(!$('project-menu').hidden){loadVersion();loadMachineVersions();}});
document.querySelector('.tabs [data-view=settings]')?.addEventListener('click',loadVersion);
renderVersionPanel();
// Settings > Flaky tests (Main only; the server rejects instances and style.css hides the panel there).
async function loadFlaky(){
  if(state.restricted)return;
  const list=$('flaky-list');
  try{
    const top=(await api('/api/flaky')).top;list.replaceChildren();
    $('flaky-status').textContent=top.length?'':'No flaky tests recorded.';
    for(const item of top)list.append(element('li',`${item.test} · ${item.count}× · last ${new Date(item.last_seen*1000).toISOString().slice(0,10)}`));
  }catch(error){$('flaky-status').textContent=error.message;}
}
document.querySelector('.tabs [data-view=settings]')?.addEventListener('click',loadFlaky);
