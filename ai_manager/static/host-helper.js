// Approval cards. One wrapper draws every kind: open, or minimized to one line with its title and status. The kinds are root
// host helper repairs (ai_manager/host_helper.py), access changes (admin_api.py, cloud_approvals.py) and machine access
// (sensitive.py). Nothing runs before the owner opens the card and presses its Approve. Which finished cards still come is
// decided by ai_manager/cards.py. Re-rendered with the questions panel.
const HOST_STATUS={pending:'Waiting for your approval',running:'Running…',done:'Done',failed:'Failed',refused:'Refused by the helper (nothing changed)',declined:'Declined',unknown:'Outcome unknown'};
const HOST_RECENT_SECONDS=3600;
const CARD_OPEN=['pending','running'],CARD_ATTENTION=['failed','refused','partial','unknown'];
const LINE_STATUS={pending:'Waits for your approval',running:'Applying…',done:'Done',failed:'Failed',refused:'Not applied',partial:'Partly applied',unknown:'Outcome unknown',declined:'Declined',expired:'Expired',cancelled:'Job ended'};
const cardChoice=new Map();   // the owner's own minimize or open, per card and per phase (waiting, decided): true is minimized
const cardSending=new Map();  // a pressed decision whose answer is not here yet: true is an approval
const cardHidden=new Set();   // closed with ×; the server keeps the list, this covers answers that were already under way
function cardsFor(kind){
  if(state.restricted)return [];
  const current=state.history?.conversation?.id,now=Date.now()/1000;
  return (state.portfolio?.[kind]||[]).filter(c=>c.conversation_id===current&&!cardHidden.has(c.id)&&(CARD_OPEN.includes(c.status)||CARD_ATTENTION.includes(c.status)||now-(c.finished_at||c.decided_at||c.created_at)<HOST_RECENT_SECONDS));
}
const cardPhase=(c,status)=>c.id+(status==='pending'?':waiting':':decided');
// `text` is the full status in the open card, `line` the short one; `fill` adds everything below the title.
function drawCard(c,{kind='',status=c.status,text,line,fill}){
  if(cardSending.has(c.id)&&status==='pending'){status='running';line=text=cardSending.get(c.id)?'Applying…':'Sending your answer…';}
  const key=cardPhase(c,status),small=cardChoice.get(key)??status!=='pending';
  const card=element('div',undefined,`panel host-action ${kind}${small?' card-line':''}`);card.dataset.status=status;card.dataset.id=c.id;
  const button=(sign,name,style,run)=>{const b=element('button',sign,style);b.type='button';b.setAttribute('aria-label',name);b.title=name;b.onclick=run;return b;};
  const turn=minimize=>()=>{cardChoice.set(key,minimize);preserveChatPosition(renderHostActions);$('host-actions').querySelector(`[data-id="${c.id}"] ${minimize?'.card-open':'.card-minimize'}`)?.focus();};
  if(small){
    const short=line||LINE_STATUS[status]||status,open=button('',`Open card: ${c.description}. ${short}`,'card-open',turn(false));
    open.title=c.description;open.setAttribute('aria-expanded','false');
    open.append(element('span',c.description,'card-title'),element('span',short,'card-state'));card.append(open);
    if(!CARD_OPEN.includes(status))card.append(button('×',`Remove this card from the chat: ${c.description}`,'card-close',action(()=>closeCard(c.id))));
    return card;
  }
  const minimize=button('–',`Minimize card: ${c.description}`,'card-minimize',turn(true));minimize.title='Minimize';minimize.setAttribute('aria-expanded','true');
  card.append(element('strong',c.description),minimize,element('small',text||status,'host-action-status'));
  fill(card,status);
  return card;
}
// The press shrinks the card at once. The answer is on it before the next reading of the page, which may fail on its own.
async function decideCard(id,approve,send){
  cardChoice.delete(id+':decided');cardSending.set(id,approve);preserveChatPosition(renderHostActions);
  $('host-actions').querySelector(`[data-id="${id}"] .card-open`)?.focus({preventScroll:true});
  try{
    const answer=await send();
    if(answer?.id===id)for(const kind of ['host_actions','admin_actions','machine_actions']){
      const known=(state.portfolio?.[kind]||[]).find(c=>c.id===id);if(known)Object.assign(known,answer);
    }
  }finally{
    try{await refresh(false);}catch{/* the regular update follows */}
    cardSending.delete(id);preserveChatPosition(renderHostActions);
  }
}
async function closeCard(id){
  cardHidden.add(id);preserveChatPosition(renderHostActions);
  $('host-actions').querySelector('.card-open')?.focus({preventScroll:true});
  try{await api(`/api/cards/${id}/hide`,{method:'POST'});}
  catch(error){cardHidden.delete(id);preserveChatPosition(renderHostActions);throw error;}
}
function cardButton(card,label,style,run,off=false){
  const b=element('button',label,style);b.type='button';b.disabled=off;b.onclick=action(run);card.append(b);
}
// A line under the area says that there is more to scroll to.
function markCardOverflow(){const box=$('host-actions');box.classList.toggle('cards-more',box.scrollHeight>box.clientHeight+1);}
function renderHostActions(){
  const box=$('host-actions');if(!box)return;box.replaceChildren();
  const helper=state.restricted?null:state.portfolio?.host_helper;
  if(helper?.installed&&helper.outdated){const p=element('p','Host helper outdated: the installed copy differs from this version. Reinstall it once with: ','host-helper-outdated');p.append(element('code',helper.install_command));box.append(p);}
  for(const c of cardsFor('host_actions'))box.append(drawCard(c,{text:HOST_STATUS[c.status],line:c.status==='running'?'Running…':'',fill:(card,status)=>{
    if(c.error)card.append(element('small',c.error,'host-action-error'));
    if(status==='pending')for(const [label,approve] of [['Approve',true],['No',false]])
      cardButton(card,label,approve?'primary':'',()=>decideCard(c.id,approve,()=>api(`/api/host-helper/actions/${c.id}/decision`,{method:'POST',body:JSON.stringify({approve})})));
  }}));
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
const ADMIN_STATUS={pending:'Waiting for your approval',running:'Applying…',done:'Done',failed:'Failed (nothing changed)',refused:'Not applied',declined:'Declined',unknown:'Outcome unknown'};
function renderAdminActions(){
  const box=$('host-actions');if(!box)return;
  for(const c of cardsFor('admin_actions'))box.append(c.plan_id?cloudCard(c):drawCard(c,{kind:'admin-action',text:ADMIN_STATUS[c.status],fill:(card,status)=>{
    if(status==='pending')appendRisk(card,c.risk);
    if(c.diff)card.append(element('pre',c.diff,'admin-diff'));
    if(c.error)card.append(element('small',c.error,'host-action-error'));
    const decide=body=>()=>decideCard(c.id,!!body.approve,()=>api(`/api/admin/actions/${c.id}/decision`,{method:'POST',body:JSON.stringify(body)}));
    if(status==='pending'){
      cardButton(card,c.risk?'Do it':'Approve',c.risk?'':'primary',decide({approve:true}));
      if(c.risk?.can_narrow)cardButton(card,'Narrower','primary',decide({narrower:true}));
      cardButton(card,'No','',decide({approve:false}));
    }
    if(status==='done'&&c.undo_status==='available')
      cardButton(card,'Undo','',async()=>{await api(`/api/admin/undo/${c.undo_id}`,{method:'POST',body:JSON.stringify({conversation_id:c.conversation_id})});await refresh(false);});
    if(status==='done'&&c.undo_manual)card.append(element('small',c.undo_manual,'admin-undo-manual'));
  }}));
}
{const host=renderHostActions;renderHostActions=function(){host();renderAdminActions();};}
// One Tailscale or Cloudflare card. Every text on it is the root service's own.
const clock=epoch=>new Intl.DateTimeFormat(undefined,{hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(epoch*1000));
let passkeyCard='';
function cloudCard(c){
  const expired=c.status==='expired'||c.status==='pending'&&c.expires_at*1000<=Date.now();
  const status=expired?'expired':c.status,asking=passkeyCard===c.id&&status==='pending';
  const changed=c.code==='changed';
  const text=status==='pending'?(asking?'Confirm with your passkey…':c.unreachable?'Waiting. The approval service does not answer right now.':`Waiting for your approval until ${clock(c.expires_at)}`):
    {partial:'Partly applied',cancelled:'Job ended without approval',running:'Applying…',done:c.undo_status==='undone'?'Done, and undone later':'Done',failed:'Failed',refused:changed?'Not applied: it changed since this card was shown':'Not applied (nothing changed)',
      declined:'Declined (nothing changed)',expired:'Expired (nothing changed)',unknown:'Outcome unknown'}[status]||status;
  return drawCard(c,{kind:'admin-action cloud-action',status,text,line:c.undo_status==='undone'&&status==='done'?'Undone':'',fill:(card,status)=>fillCloudCard(card,c,status,asking)});
}
function fillCloudCard(card,c,status,asking){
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
  const button=(label,style,run,off)=>cardButton(card,label,style,run,off),again=run=>async()=>{try{await run();}finally{await refresh(false);}};
  const post=(path,body)=>api(`/api/admin/${path}`,{method:'POST',body:JSON.stringify(body)});
  if(status==='pending'){
    // The service sends signing data only while it requires a passkey. The digest names exactly the plan drawn on this card.
    const obstacle=c.public_key&&passkeyObstacle(state.portfolio.cloud?.origin)||state.portfolio.cloud?.problem;
    if(obstacle)card.append(element('small',obstacle,'host-action-error'));
    button(c.steps?'Approve all':c.drawbacks.length?'Do it':'Approve',c.drawbacks.length?'':'primary',async()=>{
      const approval={approve:true,digest:c.digest};
      const send=()=>decideCard(c.id,true,()=>post(`actions/${c.id}/decision`,approval));
      if(!c.public_key)return send();
      passkeyCard=c.id;renderHostActions();
      try{approval.assertion=await signWithPasskey(c.public_key);}
      catch(error){if(!passkeyDismissed(error))throw error;notice('Not approved: the passkey was not confirmed. The card still waits.');return;}
      finally{passkeyCard='';renderHostActions();}
      await send();
    },!!passkeyCard||!!obstacle||!c.digest);
    button(c.steps?'Reject':'No','',()=>decideCard(c.id,false,()=>post(`actions/${c.id}/decision`,{approve:false})),asking||!!c.unreachable);
  }
  // Never for an unknown outcome: it may have been made.
  if(!c.steps&&(status==='expired'||status==='refused')&&!c.replaced_by)button('Prepare it again','',again(()=>post(`actions/${c.id}/again`,{})));
  if(c.steps&&['done','partial','unknown'].includes(status)){
    for(const step of c.rollback)button(`Undo step ${step}`,'',again(()=>post(`undo/${c.id}`,{conversation_id:c.conversation_id,step})));
  }
  if(!c.steps&&status==='done'&&c.undo_status==='available')button('Undo','',again(()=>post(`undo/${c.id}`,{conversation_id:c.conversation_id})));
  if(status==='done'&&c.undoable==='no')card.append(element('small',c.undo_text,'admin-undo-manual'));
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
function renderMachineActions(){
  const box=$('host-actions');if(!box)return;
  for(const c of cardsFor('machine_actions'))box.append(drawCard(c,{kind:'machine-action',text:HOST_STATUS[c.status],line:c.status==='running'?'Running…':'',fill:(card,status)=>{
    if(status==='pending')appendRisk(card,c.risk);
    if(c.error)card.append(element('small',c.error,'host-action-error'));
    if(status==='pending')for(const [label,approve] of [[c.risk?'Do it':'Approve',true],['No',false]])
      cardButton(card,label,approve&&!c.risk?'primary':'',()=>decideCard(c.id,approve,()=>api(`/api/machine-actions/${c.id}/decision`,{method:'POST',body:JSON.stringify({approve})})));
  }}));
}
{const host=renderHostActions;renderHostActions=function(){host();renderMachineActions();};}
// The page asks for news every few seconds. Draw the cards again only when something on them changed, and then keep the places
// in the area and in a long diff, an opened list of changes and the focus. A card that starts to wait is scrolled into view.
{let drawn='',chat;const draw=renderHostActions,waiting=new Set();renderHostActions=function(){
  const box=$('host-actions'),now=Date.now()/1000;if(!box)return;
  const found=['host_actions','admin_actions','machine_actions'].flatMap(cardsFor);
  const cards=found.map(({public_key,...c})=>[c,!!public_key,!!c.plan_id&&c.status==='pending'&&c.expires_at<=now]);
  const here=state.history?.conversation?.id;
  const next=JSON.stringify([state.restricted,here,state.portfolio?.host_helper,state.portfolio?.cloud,passkeyCard,cards,[...cardChoice],[...cardSending]]);
  if(next===drawn)return;
  const holder=node=>node.closest('.host-action')?.dataset.id,top=box.scrollTop;
  const places=new Map([...box.querySelectorAll('.admin-diff')].map(d=>[holder(d),[d.scrollTop,d.scrollLeft]]));
  const opened=new Set([...box.querySelectorAll('.cloud-changes[open]')].map(d=>d.dataset.id));
  const focus=box.contains(document.activeElement)&&holder(document.activeElement),label=document.activeElement?.textContent,style=document.activeElement?.className;
  draw();drawn=next;
  for(const d of box.querySelectorAll('.cloud-changes'))d.open=opened.has(d.dataset.id);
  for(const d of box.querySelectorAll('.admin-diff')){const place=places.get(holder(d));if(place)[d.scrollTop,d.scrollLeft]=place;}
  if(focus)[...box.querySelectorAll(`[data-id="${focus}"] :is(button,summary,.admin-diff)`)].find(b=>b.className===style&&(b.textContent===label||style==='card-open'))?.focus({preventScroll:true});
  box.scrollTop=chat===here?top:0;
  const fresh=found.filter(c=>c.status==='pending'&&!waiting.has(c.id));for(const c of fresh)waiting.add(c.id);
  if(chat===here&&fresh.length){const card=box.querySelector(`[data-id="${fresh[0].id}"]`);if(card)box.scrollTop+=card.getBoundingClientRect().top-box.getBoundingClientRect().top;}
  chat=here;markCardOverflow();
};}
// The cards get at most half of the room above the composer, also while a phone keyboard is open; the rest stays with the messages.
{const view=$('view-chat'),composer=view.querySelector('.composer-area'),questions=$('questions');
  const share=()=>{if(view.clientHeight)view.style.setProperty('--cards-height',Math.max(48,Math.floor((view.clientHeight-composer.offsetHeight-questions.offsetHeight)/2))+'px');markCardOverflow();};
  const observer=new ResizeObserver(()=>preserveChatPosition(share));for(const node of [view,composer,questions])observer.observe(node);}
