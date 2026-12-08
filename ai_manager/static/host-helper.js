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
// Admin harness cards (ai_manager/admin_api.py, Main only): a Tailscale, GitHub or Cloudflare change with its plain
// summary and diff. It is applied only on Approve; a done change offers Undo, which is itself a new Approve card.
const ADMIN_STATUS={pending:'Waiting for your approval',running:'Applying…',done:'Done',failed:'Failed (nothing changed)',refused:'Not applied',declined:'Declined'};
function adminCards(){
  if(state.restricted)return [];
  const current=state.history?.conversation?.id,now=Date.now()/1000;
  return (state.portfolio?.admin_actions||[]).filter(c=>c.conversation_id===current&&(c.status==='pending'||c.status==='running'||now-(c.finished_at||c.decided_at||c.created_at)<HOST_RECENT_SECONDS));
}
function renderAdminActions(){
  const box=$('host-actions');if(!box)return;
  for(const c of adminCards()){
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
