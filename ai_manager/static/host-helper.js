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
