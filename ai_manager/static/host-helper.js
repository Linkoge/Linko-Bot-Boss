// Root host helper cards (ai_manager/host_helper.py): a fixed host repair the manager or owner proposed waits here, in its
// chat, as one plain-English line with Approve / No. Nothing runs before Approve. Re-rendered with the questions panel.
const HOST_STATUS={pending:'Waiting for your approval',running:'Running…',done:'Done',failed:'Failed',refused:'Refused by the helper (nothing changed)',declined:'Declined'};
const HOST_RECENT_SECONDS=3600;
function hostActionCards(){
  if(state.restricted)return [];
  const current=state.history?.conversation?.id,now=Date.now()/1000;
  return (state.portfolio?.host_actions||[]).filter(c=>c.conversation_id===current&&(c.status==='pending'||c.status==='running'||now-(c.finished_at||c.decided_at||c.created_at)<HOST_RECENT_SECONDS));
}
function renderHostActions(){
  const box=$('host-actions');if(!box)return;box.replaceChildren();
  const helper=state.restricted?null:state.portfolio?.host_helper;
  if(helper?.installed&&helper.outdated){const p=element('p','Host helper outdated: the installed copy differs from this version. Reinstall it once with: ','host-helper-outdated');p.append(element('code',helper.install_command));box.append(p);}
  for(const c of hostActionCards()){
    const card=element('div',undefined,'panel host-action');card.dataset.status=c.status;card.dataset.id=c.id;
    card.append(element('strong',c.description),element('small',HOST_STATUS[c.status]||c.status,'host-action-status'));
    if(c.error)card.append(element('small',c.error,'host-action-error'));
    if(c.status==='pending')for(const [label,approve] of [['Approve',true],['No',false]]){
      const b=element('button',label,approve?'primary':'');b.type='button';
      b.onclick=action(async()=>{await api(`/api/host-helper/actions/${c.id}/decision`,{method:'POST',body:JSON.stringify({approve})});await refresh(false);});
      card.append(b);
    }
    box.append(card);
  }
}
{const questions=renderQuestions;renderQuestions=function(){questions();renderHostActions();};}
// A change that weakens security (ai_manager/risk.py): the drawback, a narrower way and any warning about the request.
function appendRisk(card,risk){
  if(!risk)return;
  card.classList.add('risk-action');
  for(const text of risk.warnings||[])card.append(element('small',text,'card-risk card-warning'));
  card.append(element('small',risk.drawback,'card-risk'));
  if(risk.alternative)card.append(element('small',risk.alternative,'card-alternative'));
}
// Access-change cards (Main only): a GitHub change (ai_manager/admin_api.py), or a Tailscale or Cloudflare change that the
// root cloud approver wrote down (ai_manager/cloud_approvals.py), with its plain summary and diff. It is applied only on
// Approve, with the owner's passkey where the root service requires one; a done change offers Undo, which is itself a new Approve card.
const ADMIN_STATUS={pending:'Waiting for your approval',running:'Applying…',done:'Done',failed:'Failed (nothing changed)',refused:'Not applied',declined:'Declined'};
function adminCards(){
  if(state.restricted)return [];
  const current=state.history?.conversation?.id,now=Date.now()/1000;
  return (state.portfolio?.admin_actions||[]).filter(c=>c.conversation_id===current&&(c.status==='pending'||c.status==='running'||now-(c.finished_at||c.decided_at||c.created_at)<HOST_RECENT_SECONDS));
}
function renderAdminActions(){
  const box=$('host-actions');if(!box)return;
  for(const c of adminCards()){
    if(c.plan_id){box.append(cloudCard(c));continue;}
    const card=element('div',undefined,'panel host-action admin-action');card.dataset.status=c.status;card.dataset.id=c.id;
    card.append(element('strong',c.description),element('small',ADMIN_STATUS[c.status]||c.status,'host-action-status'));
    if(c.status==='pending')appendRisk(card,c.risk);
    if(c.diff)card.append(element('pre',c.diff,'admin-diff'));
    if(c.error)card.append(element('small',c.error,'host-action-error'));
    const button=(label,primary,run)=>{const b=element('button',label,primary?'primary':'');b.type='button';b.onclick=action(async()=>{await run();await refresh(false);});card.append(b);};
    const decide=body=>()=>api(`/api/admin/actions/${c.id}/decision`,{method:'POST',body:JSON.stringify(body)});
    if(c.status==='pending'){
      button(c.risk?'Do it':'Approve',!c.risk,decide({approve:true}));
      if(c.risk?.can_narrow)button('Narrower',true,decide({narrower:true}));
      button('No',false,decide({approve:false}));
    }
    if(c.status==='done'&&c.undo_status==='available')
      button('Undo',false,()=>api(`/api/admin/undo/${c.undo_id}`,{method:'POST',body:JSON.stringify({conversation_id:c.conversation_id})}));
    if(c.status==='done'&&c.undo_manual)card.append(element('small',c.undo_manual,'admin-undo-manual'));
    box.append(card);
  }
}
{const host=renderHostActions;renderHostActions=function(){host();renderAdminActions();};}
// One Tailscale or Cloudflare card. Every text on it is the root service's own.
const clock=epoch=>new Intl.DateTimeFormat(undefined,{hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(epoch*1000));
let passkeyCard='';
function cloudCard(c){
  const card=element('div',undefined,'panel host-action admin-action cloud-action'),expired=c.status==='expired'||c.status==='pending'&&c.expires_at*1000<=Date.now();
  const status=expired?'expired':c.status,asking=passkeyCard===c.id&&status==='pending';card.dataset.status=status;card.dataset.id=c.id;
  const changed=c.code==='changed';
  const text=status==='pending'?(asking?'Confirm with your passkey…':c.unreachable?'Waiting. The approval service does not answer right now.':`Waiting for your approval until ${clock(c.expires_at)}`):
    {partial:'Partly applied',cancelled:'Job ended without approval',running:'Applying…',done:c.undo_status==='undone'?'Done, and undone later':'Done',failed:'Failed',refused:changed?'Not applied: it changed since this card was shown':'Not applied (nothing changed)',
      declined:'Declined (nothing changed)',expired:'Expired (nothing changed)',unknown:'Outcome unknown'}[status]||status;
  card.append(element('strong',c.description),element('small',text,'host-action-status'));
  if(c.steps){
    if(status==='pending')card.append(element('small','Single use · Up to 8 minutes or until this job ends, whichever comes first.','cloud-lines'));
    const steps=element('ol',undefined,'cloud-steps');
    for(const step of c.steps)steps.append(element('li',step));
    card.append(steps);
  }
  if(status==='pending'){
    if(c.drawbacks.length)card.classList.add('risk-action');
    for(const line of c.request_warnings||[])card.append(element('small',line,'card-risk card-warning'));
    for(const line of c.drawbacks)card.append(element('small',line,'card-risk'));
  }
  if(c.diff){
    const lines=c.diff.replace(/\n$/,'').split('\n'),diff=element('pre',undefined,'admin-diff');diff.append(...lines.map(line=>element('div',line||' ')));  // long lines wrap, indented
    diff.tabIndex=0;diff.setAttribute('role','region');diff.setAttribute('aria-label','Exact change');
    if(c.steps){
      const changes=element('details',undefined,'cloud-changes');
      changes.dataset.id=c.id;
      changes.append(element('summary',`Inspect exact changes (${lines.length} lines)`),diff);
      card.append(changes);
    }else if(lines.length>10||c.diff.length>500)card.append(element('small',`Exact change, ${lines.length} lines: scroll to see all of it`,'cloud-lines'));
    if(!c.steps)card.append(diff);
  }
  if(status==='pending')card.append(element('small',c.undo_text,'cloud-undo-text'));
  if(c.key)card.append(element('small',[`Key id ${c.key.id||'unknown'}`,c.key.tag,`VM ${c.key.target}`,c.key.expires==='used up'?'used up':`valid until ${c.key.expires}`,c.key.outcome==='joined'?'joined':'not joined',...('revoked' in c.key?[c.key.revoked?'revoked':'NOT revoked']:[])].join(' · '),'cloud-key'));
  if(c.error)card.append(element('small',c.error,'host-action-error'));
  if(status==='done'&&c.result_text&&c.result_text!=='Done.')card.append(element('small',c.result_text,'cloud-result'));
  const button=(label,style,run,off=false)=>{const b=element('button',label,style);b.type='button';b.disabled=off;b.onclick=action(async()=>{try{await run();}finally{await refresh(false);}});card.append(b);};
  const post=(path,body)=>api(`/api/admin/${path}`,{method:'POST',body:JSON.stringify(body)});
  if(status==='pending'){
    // The service sends signing data only while it requires a passkey. The digest names exactly the plan drawn on this card.
    const obstacle=c.public_key&&passkeyObstacle(state.portfolio.cloud?.origin)||state.portfolio.cloud?.problem;
    if(obstacle)card.append(element('small',obstacle,'host-action-error'));
    button(c.steps?'Approve all':c.drawbacks.length?'Do it':'Approve',c.drawbacks.length?'':'primary',async()=>{
      const approval={approve:true,digest:c.digest};
      if(!c.public_key){await post(`actions/${c.id}/decision`,approval);return;}
      passkeyCard=c.id;renderHostActions();
      try{approval.assertion=await signWithPasskey(c.public_key);}
      catch(error){if(!passkeyDismissed(error))throw error;notice('Not approved: the passkey was not confirmed. The card still waits.');return;}
      finally{passkeyCard='';renderHostActions();}
      await post(`actions/${c.id}/decision`,approval);
    },!!passkeyCard||!!obstacle||!c.digest);
    button(c.steps?'Reject':'No','',()=>post(`actions/${c.id}/decision`,{approve:false}),asking||!!c.unreachable);
  }
  // Never for an unknown outcome: it may have been made.
  if(!c.steps&&(status==='expired'||status==='refused')&&!c.replaced_by)button('Prepare it again','',()=>post(`actions/${c.id}/again`,{}));
  if(c.steps&&['done','partial','unknown'].includes(status)){
    for(const step of c.rollback)button(`Undo step ${step}`,'',()=>post(`undo/${c.id}`,{conversation_id:c.conversation_id,step}));
  }
  if(!c.steps&&status==='done'&&c.undo_status==='available')button('Undo','',()=>post(`undo/${c.id}`,{conversation_id:c.conversation_id}));
  if(status==='done'&&c.undoable==='no')card.append(element('small',c.undo_text,'admin-undo-manual'));
  return card;
}
// Where the chat may use the service: what is wrong with it and the next step, as for the host helper.
{const host=renderHostActions;renderHostActions=function(){
  host();
  const box=$('host-actions'),cloud=state.restricted?null:state.portfolio?.cloud;
  if(box&&cloud?.here){
    const obstacle=cloud.passkey_setting==='on'?passkeyObstacle(cloud.origin):'',issue=obstacle||cloud.problem;
    if(!issue)return;
    const p=element('p',issue+' ','host-helper-outdated cloud-outdated'),setup=element('button','Open cloud settings');
    if(!obstacle&&cloud.next_step!==cloud.enrol_command)p.append(element('code',cloud.next_step),' ');
    setup.type='button';
    setup.onclick=action(async()=>{showView('settings');await loadCloud();$('cloud-panel').scrollIntoView({block:'start'});});
    p.append(setup);box.prepend(p);
  }
};}
// Machine access on the always-ask list (ai_manager/sensitive.py): a shell command or file write that pays, sends as the
// owner, submits personal data or changes accounts/keys waits here; it runs only on Approve, even on Full.
function machineCards(){
  if(state.restricted)return [];
  const current=state.history?.conversation?.id,now=Date.now()/1000;
  return (state.portfolio?.machine_actions||[]).filter(c=>c.conversation_id===current&&(c.status==='pending'||c.status==='running'||now-(c.finished_at||c.decided_at||c.created_at)<HOST_RECENT_SECONDS));
}
function renderMachineActions(){
  const box=$('host-actions');if(!box)return;
  for(const c of machineCards()){
    const card=element('div',undefined,'panel host-action machine-action');card.dataset.status=c.status;card.dataset.id=c.id;
    card.append(element('strong',c.description),element('small',HOST_STATUS[c.status]||c.status,'host-action-status'));
    if(c.status==='pending')appendRisk(card,c.risk);
    if(c.error)card.append(element('small',c.error,'host-action-error'));
    if(c.status==='pending')for(const [label,approve] of [[c.risk?'Do it':'Approve',true],['No',false]]){
      const b=element('button',label,approve&&!c.risk?'primary':'');b.type='button';
      b.onclick=action(async()=>{await api(`/api/machine-actions/${c.id}/decision`,{method:'POST',body:JSON.stringify({approve})});await refresh(false);});
      card.append(b);
    }
    box.append(card);
  }
}
{const host=renderHostActions;renderHostActions=function(){host();renderMachineActions();};}
// The page asks for news every few seconds. Draw the cards again only when something on them changed, so that a long diff
// keeps its place and a button its focus.
{let drawn='';const draw=renderHostActions;renderHostActions=function(){
  const box=$('host-actions'),now=Date.now()/1000;if(!box)return;
  const cards=[...hostActionCards(),...adminCards(),...machineCards()].map(({public_key,...c})=>[c,!!public_key,!!c.plan_id&&c.status==='pending'&&c.expires_at<=now]);
  const next=JSON.stringify([state.restricted,state.history?.conversation?.id,state.portfolio?.host_helper,state.portfolio?.cloud,passkeyCard,cards]);
  if(next===drawn)return;
  const places=new Map([...box.querySelectorAll('.admin-diff')].map(d=>[d.parentElement.dataset.id,[d.scrollTop,d.scrollLeft]]));
  const opened=new Set([...box.querySelectorAll('.cloud-changes[open]')].map(d=>d.dataset.id));
  draw();drawn=next;
  for(const d of box.querySelectorAll('.cloud-changes'))d.open=opened.has(d.dataset.id);
  for(const d of box.querySelectorAll('.admin-diff')){const place=places.get(d.parentElement.dataset.id);if(place)[d.scrollTop,d.scrollLeft]=place;}
};}
