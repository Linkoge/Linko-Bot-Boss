'use strict';
// Autopilot (ai_manager/autopilot.py, docs/AUTOPILOT.md) and the machine side of the ONE Autonomy select
// (ai_manager/autonomy_level.py): right under the select, compact options for the chosen level: Finish request a
// jobs/day field; Full (VM only) jobs/day and tokens/day (a number or "no limit") and its Machine access sub-option.
// On Main the Machine access row stays the read-only switch it always was. The harness button is green while Full or
// Machine access is on. Also the small Settings > Autopilot panel (status, the one setup command, goals).
// Nothing here can set a lock: Full stays disabled until scripts/autopilot_setup.sh set both. Hidden on instances.
const autopilot={data:null};
function limitText(value){return value===null||value===undefined?'no limit':String(value);}
function renderAutopilotSwitch(){
  const machine=harnessMenu.env?null:harnessMenu.data?.machine,full=!!state.autonomyFull;
  const auto=state.autonomy,autoOn=!!(auto&&auto.on);
  $('harness-button').dataset.autopilot=(full||autoOn)&&!state.restricted?'on':'off';
  const box=$('autonomy-options');box.hidden=!!state.restricted||!!harnessMenu.env||!machine;if(box.hidden)return;
  const level=harnessMenu.data.autonomy;
  const limits=$('autonomy-limits');limits.hidden=level==='ask'||!level;
  const focused=document.activeElement;
  const values=machine.limits[level==='full'?'full':'finish_request'];
  const jobs=$('autonomy-jobs'),tokens=$('autonomy-tokens');
  if(document.activeElement!==jobs)jobs.value=limitText(values.jobs);
  $('autonomy-tokens-group').hidden=level!=='full';
  if(level==='full'&&document.activeElement!==tokens)tokens.value=limitText(values.tokens);
  const hint=level==='full'?'a number or no limit':'a number';jobs.placeholder=tokens.placeholder=hint;
  jobs.title=`Autonomous jobs per 24 hours (${hint}); used ${machine.used.jobs}`;
  tokens.title=`Tokens per 24 hours for autonomous jobs (${hint}); used ${machine.used.tokens}`;
  // Machine access: Full's sub-option on a dedicated machine, the unchanged read-only switch on Main.
  const row=$('autonomy-row');row.hidden=!auto||!auto.grant||(auto.grant==='full'&&level!=='full');
  if(!row.hidden){const t=$('autonomy-toggle');t.checked=autoOn;t.setAttribute('aria-checked',String(autoOn));$('autonomy-grant').textContent=auto.label;row.title=auto.grant==='full'?'Shell and files as the worker user':'Read files and a few read-only commands; secrets blocked';}
  $('autopilot-setup-hint').hidden=machine.available||machine.reason!=='not set up';
  if(box.contains(focused)&&!focused.getClientRects().length)$('harness-autonomy').focus({preventScroll:true});/* keep focus in the menu */
}
function applyAutopilot(data){state.autopilot=data.status.level;state.autopilotOn=data.on;renderAutopilotSwitch();}
async function refreshAutopilot(){
  if(state.restricted)return;
  try{const auth=await api('/api/auth-status');state.autopilot=auth.autopilot;state.autopilotOn=auth.autopilot_on;state.autonomy=auth.autonomy;state.autonomyFull=!!auth.autonomy_full;renderAutopilotSwitch();}catch{}
}
async function saveAutonomyLimit(field){
  const machine=harnessMenu.data?.machine;if(!machine||harnessMenu.env)return;
  const level=harnessMenu.data.autonomy==='full'?'full':'finish_request',input=$(`autonomy-${field}`);
  const value=input.value.trim();if(value===limitText(machine.limits[level][field]))return;
  $('harness-status').textContent='Saving…';
  try{harnessMenu.data.machine={...machine,...await api('/api/autonomy/limits',{method:'PUT',body:JSON.stringify({level,[field]:value})})};$('harness-status').textContent='Saved.';}
  catch(error){$('harness-status').textContent='Not saved: '+error.message;}
  input.blur();renderAutopilotSwitch();
}
for(const field of ['jobs','tokens']){
  const input=$(`autonomy-${field}`);
  input.addEventListener('change',()=>saveAutonomyLimit(field));
  input.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();saveAutonomyLimit(field);}});
}
function autopilotGoalButtons(goal){
  const box=element('div',undefined,'autopilot-goal-actions');
  const ops={active:['pause','stop'],waiting:['resume','stop'],paused:['resume','stop']}[goal.status]||[];
  for(const op of ops){
    const button=element('button',op[0].toUpperCase()+op.slice(1));button.type='button';button.dataset.op=op;
    button.onclick=action(async()=>{await api(`/api/autopilot/goals/${encodeURIComponent(goal.id)}/${op}`,{method:'POST',body:'{}'});await loadAutopilot();});
    box.append(button);
  }
  return box;
}
function renderAutopilotGoals(goals){
  const list=$('autopilot-goals');list.replaceChildren();
  if(!goals.length){list.append(element('p','No goals yet. Describe one in a chat: “Autopilot goal: …”.','muted'));return;}
  for(const goal of goals){
    const card=element('div',undefined,'autopilot-goal');card.dataset.goal=goal.id;card.dataset.status=goal.status;
    const head=element('div',undefined,'autopilot-goal-head');
    head.append(element('strong',goal.title),element('span',`${goal.status} · ${Math.round((goal.score||0)*100)}%`,'muted'),autopilotGoalButtons(goal));
    card.append(head);
    if(goal.pause_reason)card.append(element('p',goal.pause_reason,'autopilot-goal-reason'));
    list.append(card);
  }
}
function renderAutopilot(data){
  autopilot.data=data;applyAutopilot(data);
  const setUp=data.set_up,partly=!setUp&&data.status.level==='partial';
  $('autopilot-state').textContent=data.main?'Main machine: Autopilot is for a dedicated machine.':
    `Set up: ${setUp?'yes':partly?'partly':'no'} · ${setUp&&data.on?'on':'off'}`;
  $('autopilot-setup').hidden=setUp||!data.command;$('autopilot-setup-command').textContent=data.command||'';
  renderAutopilotGoals(data.goals);
}
async function loadAutopilot(){if(state.restricted)return;renderAutopilot(await api('/api/autopilot'));}
for(const button of document.querySelectorAll('#autopilot-panel [data-copy]'))button.onclick=action(async()=>{
  await copyText($(button.dataset.copy).textContent);const label=button.textContent;button.textContent='Copied';setTimeout(()=>{button.textContent=label;},1500);
});
$('autonomy-toggle').onchange=async()=>{
  const toggle=$('autonomy-toggle');toggle.disabled=true;
  try{state.autonomy=await api('/api/autonomy',{method:'POST',body:JSON.stringify({on:toggle.checked})});if(harnessMenu.data?.machine&&!harnessMenu.env)harnessMenu.data.machine.access=state.autonomy;}
  catch(error){$('harness-status').textContent=error.message;await refreshAutopilot();}
  finally{toggle.disabled=false;renderAutopilotSwitch();}
};
const openAutopilot=()=>loadAutopilot().catch(error=>{$('autopilot-state').textContent=error.message;});
$('autopilot-setup-link').onclick=event=>{
  event.preventDefault();closeHarnessMenu();showView('settings');openAutopilot();$('autopilot-panel').scrollIntoView({block:'start'});
};
document.querySelector('.tabs [data-view=settings]')?.addEventListener('click',openAutopilot);
$('harness-environment').addEventListener('change',renderAutopilotSwitch);
$('harness-button').addEventListener('click',()=>{if(!$('harness-menu').hidden)refreshAutopilot();});
renderAutopilotSwitch();
