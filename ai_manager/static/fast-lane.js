'use strict';
// Fast lane (Main only, ai_manager/fast_lane.py): hold Send until it shows ⚡ and release on it. The words then go
// straight to one light worker, without a manager turn or tests. The application writes the result, with Undo.
const FAST_HOLD_DELAY_MS=500;   // nothing visible happens on the button before this
const FAST_HOLD_FILL_MS=1000;   // then it fills for this long and becomes ⚡
const FAST_TOUCH_SLOP=10;       // a finger may roll this far past the button's edge; a mouse may not
let fastHold=null,fastSwallowClick=false;

function fastHoldAllowed(){
  return !state.restricted&&!!state.project&&!!$('message-input').value.trim()&&!$('send').disabled&&!audioState.session
    &&!state.pending.has(state.project)&&!submissions.has(state.project)&&!attachmentState.uploads.has(state.project);
}
function fastHoldPhase(phase){
  const button=$('send');
  fastHold.phase=phase;
  button.classList.toggle('fast-filling',phase==='filling');
  button.classList.toggle('fast-ready',phase==='ready');
  if(phase==='ready'){button.textContent='⚡';button.setAttribute('aria-label','Release to send to the fast lane');}
}
function fastHoldFill(){
  if(fastHold?.phase!=='filling')return;
  const done=(performance.now()-fastHold.started-FAST_HOLD_DELAY_MS)/FAST_HOLD_FILL_MS;
  $('send').style.setProperty('--fast-fill',Math.round(Math.min(1,Math.max(0,done))*100)+'%');
  fastHold.frame=requestAnimationFrame(fastHoldFill);
}
function endFastHold(){
  const hold=fastHold,button=$('send');if(!hold)return null;
  fastHold=null;clearTimeout(hold.timer);cancelAnimationFrame(hold.frame);
  button.classList.remove('fast-filling','fast-ready');button.style.removeProperty('--fast-fill');
  if(hold.phase==='ready'){button.textContent='↑';button.setAttribute('aria-label','Send message');}
  return hold;
}
$('send').addEventListener('pointerdown',event=>{
  fastSwallowClick=false;
  if(event.button!==0||!event.isPrimary||fastHold||!fastHoldAllowed())return;
  fastHold={pointer:event.pointerId,touch:event.pointerType!=='mouse',selection:state.selection,started:performance.now(),phase:'waiting'};
  try{$('send').setPointerCapture(event.pointerId);}catch{}
  fastHold.timer=setTimeout(()=>{
    fastHoldPhase('filling');
    if(!matchMedia('(prefers-reduced-motion:reduce)').matches)fastHoldFill();
    fastHold.timer=setTimeout(()=>fastHoldPhase('ready'),FAST_HOLD_FILL_MS);
  },FAST_HOLD_DELAY_MS);
});
// This press sends by itself on release, because a long press on a phone produces no click. The click that a mouse or a
// short tap still produces afterwards is swallowed, so nothing is ever sent twice.
document.addEventListener('click',event=>{
  if(fastSwallowClick&&event.detail&&event.target.closest?.('#send')){event.preventDefault();event.stopImmediatePropagation();}
  fastSwallowClick=false;
},true);
function cancelFastHold(){if(endFastHold())fastSwallowClick=true;}
function fastHoldLeft(event){
  const box=$('send').getBoundingClientRect(),slop=fastHold.touch?FAST_TOUCH_SLOP:0;
  return event.clientX<box.left-slop||event.clientX>box.right+slop||event.clientY<box.top-slop||event.clientY>box.bottom+slop;
}
$('send').addEventListener('pointermove',event=>{if(fastHold?.pointer===event.pointerId&&fastHoldLeft(event))cancelFastHold();});
$('send').addEventListener('pointerup',event=>{
  if(fastHold?.pointer!==event.pointerId)return;
  if(fastHoldLeft(event)||fastHold.selection!==state.selection)return cancelFastHold();
  const hold=endFastHold();fastSwallowClick=true;
  if(!fastHoldAllowed())return;
  if(hold.phase==='ready')action(()=>sendSubmission(null,false,true))();
  else $('chat-form').requestSubmit($('send'));
});
for(const kind of ['pointercancel','lostpointercapture'])$('send').addEventListener(kind,event=>{if(fastHold?.pointer===event.pointerId)cancelFastHold();});
document.addEventListener('keydown',event=>{if(fastHold&&event.key==='Escape'){event.preventDefault();event.stopPropagation();cancelFastHold();}},true);
window.addEventListener('blur',cancelFastHold);
document.addEventListener('visibilitychange',()=>{if(document.hidden)cancelFastHold();});
// The phone's long-press menu and text selection never start from this press.
for(const kind of ['contextmenu','selectstart'])document.addEventListener(kind,event=>{if(fastHold)event.preventDefault();},true);
function renderFastHint(){
  if(!state.restricted)$('send').title='Send message. In a project chat, hold it for the fast lane: quick and not tested';
}

function renderFastResult(row,m){
  const existing=row.querySelector('.fast-undo');row._fastResult=m;
  if(m.fast_result?.undo!=='available'){existing?.remove();return;}
  if(existing)return;  // a poll never replaces the button under a finger
  const button=element('button','Undo','fast-undo');button.type='button';
  button.title='Take this change back with a new commit and put that live';
  button.onclick=action(async()=>{
    const m=row._fastResult,{message}=await api(`/api/tasks/${encodeURIComponent(m.fast_result.task_id)}/undo`,{method:'POST'});
    for(const shown of [m,...(state.history?.messages||[])])if(shown.id===m.id)Object.assign(shown,message);
    for(const other of document.querySelectorAll(`[data-message="${CSS.escape(m.id)}"]`)){
      updateMessageContent(other.querySelector('.message-content'),message.content,'assistant');renderFastResult(other,m);
    }
    cacheCurrentChat();
  });
  row.querySelector('.message-content').after(button);
}
