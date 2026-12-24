'use strict';
// The one Schedule dialog, for a To-Do and for a waiting task: "Start in" (a delay) or "Start at" (a time and a date in this
// device's time zone). The server stores one absolute time, "not before" (Tasks.start_time and Tasks.control in core.py).
const schedule={target:null,busy:false,timer:0,at:null,dateChosen:false,baseDate:null};
const DAY_MS=86400000;
function atClock(day,hours,minutes,plusDays=0){return new Date(day.getFullYear(),day.getMonth(),day.getDate()+plusDays,hours,minutes);}
const dateValue=day=>`${String(day.getFullYear()).padStart(4,'0')}-${String(day.getMonth()+1).padStart(2,'0')}-${String(day.getDate()).padStart(2,'0')}`;
const timeValue=day=>`${String(day.getHours()).padStart(2,'0')}:${String(day.getMinutes()).padStart(2,'0')}`;
function parseDate(value){const [year,month,day]=value.split('-').map(Number);return new Date(year,month-1,day);}
// "today at 16:00", "tomorrow at 04:00", "Mon, 28 Dec 2026 at 16:00"
function startMoment(epoch){
  const when=new Date(epoch*1000),now=new Date();
  const day=dateValue(when)===dateValue(now)?'today':dateValue(when)===dateValue(atClock(now,0,0,1))?'tomorrow':
    new Intl.DateTimeFormat(undefined,{weekday:'short',day:'numeric',month:'short',year:'numeric'}).format(when);
  return `${day} at ${timeValue(when)}`;
}
function startsIn(epoch){
  const minutes=Math.ceil((epoch*1000-Date.now())/60000),days=Math.floor(minutes/1440),hours=Math.floor(minutes%1440/60);
  if(minutes<=1)return 'in under a minute';
  return 'in '+[days&&`${days} ${days===1?'day':'days'}`,hours&&`${hours} h`,!days&&minutes%60&&`${minutes%60} min`].filter(Boolean).join(' ');
}
// The start the dialog stands for now: {at} in epoch seconds, or {error}.
function scheduleChoice(){
  const now=new Date();
  if($('schedule-form').elements['schedule-mode'].value==='in'){
    const read=id=>$(id).validity.badInput?NaN:Number($(id).value||0),hours=read('schedule-hours'),minutes=read('schedule-minutes');
    if(![hours,minutes].every(n=>Number.isInteger(n)&&n>=0))return {error:'Use whole hours and minutes.'};
    if(!hours&&!minutes)return {error:'Choose at least one minute.'};
    // Rounded up to the minute, so the time shown is exactly the time stored.
    return checkedStart(Math.ceil((now.getTime()+(hours*60+minutes)*60000)/60000)*60);
  }
  const [hours,minutes]=$('schedule-time').value.split(':').map(Number);
  if(!$('schedule-time').value)return {error:'Choose a time.'};
  if(schedule.dateChosen)return checkedStart(atClock(parseDate($('schedule-date').value),hours,minutes).getTime()/1000);
  // Only a time was chosen: the next time the clock shows it, or the day it was already scheduled for.
  const day=schedule.baseDate&&schedule.baseDate>now?schedule.baseDate:now;
  let when=atClock(day,hours,minutes);if(when<=now)when=atClock(day,hours,minutes,1);
  return checkedStart(when.getTime()/1000);
}
function checkedStart(at){
  if(!(at*1000>Date.now()))return {error:'That time has already passed. Choose a later one.'};
  if(at*1000>Date.now()+366*DAY_MS)return {error:'Choose a time within the next 366 days.'};
  return {at};
}
function renderSchedule(){
  const mode=$('schedule-form').elements['schedule-mode'].value,choice=scheduleChoice(),preview=$('schedule-preview');
  for(const area of document.querySelectorAll('.schedule-area'))area.classList.toggle('chosen',area.dataset.mode===mode);
  for(const button of document.querySelectorAll('.schedule-quick button'))
    button.setAttribute('aria-pressed',String(mode==='in'&&$('schedule-hours').value===button.dataset.hours&&!Number($('schedule-minutes').value)));
  if(mode==='at'&&choice.at&&!schedule.dateChosen&&document.activeElement!==$('schedule-date'))$('schedule-date').value=dateValue(new Date(choice.at*1000));
  schedule.at=choice.at||null;
  const text=choice.error||'Starts '+startMoment(choice.at);
  if(preview.textContent!==text)preview.textContent=text;
  preview.classList.toggle('warning',!!choice.error);
  $('schedule-submit').disabled=schedule.busy||!choice.at;$('schedule-cancel').disabled=schedule.busy;
}
// target: {title, start_at?, save(start_at)}; save rejects with a plain message, which stays in the dialog.
function openSchedule(target){
  const dialog=$('schedule-dialog'),form=$('schedule-form');if(dialog.open)return;
  const now=new Date(),current=target.start_at&&target.start_at*1000>now.getTime()?new Date(target.start_at*1000):null;
  const suggested=current||atClock(now,now.getHours()+1,0);
  Object.assign(schedule,{target,busy:false,dateChosen:false,baseDate:current&&atClock(current,0,0)});
  $('schedule-title').textContent=$('schedule-submit').textContent=current?'Reschedule':'Schedule';
  $('schedule-name').textContent=target.title;$('schedule-error').textContent='';
  form.elements['schedule-mode'].value=current?'at':'in';
  $('schedule-hours').value='1';$('schedule-minutes').value='0';
  $('schedule-time').value=timeValue(suggested);$('schedule-date').value=dateValue(suggested);$('schedule-date').min=dateValue(now);
  $('schedule-zone').textContent=`Time zone of this device: ${Intl.DateTimeFormat().resolvedOptions().timeZone}`;
  renderSchedule();dialog.showModal();
  form.querySelector('[name=schedule-mode]:checked').focus({preventScroll:true});  // not a field: no keyboard pops up on a phone
  schedule.timer=setInterval(renderSchedule,1000);
}
function taskScheduleButton(task,label){
  const button=element('button',label);button.type='button';
  button.onclick=()=>{
    const target={title:task.title,start_at:task.start_at,save:async start_at=>{
      try{await api(`/api/tasks/${task.id}`,{method:'PATCH',body:JSON.stringify({action:'schedule',revision:target.revision,start_at})});}
      catch(error){
        // It changed or started while the dialog was open: show that behind the dialog; trying again uses the new state.
        await refresh(false).catch(()=>{});
        target.revision=state.portfolio.tasks.find(t=>t.id===task.id)?.revision??target.revision;
        throw error;
      }
      notice(`Scheduled · Starts ${startMoment(start_at)}`);await refresh(false).catch(error=>updatesUnavailable(error));
    }};
    target.revision=task.revision;openSchedule(target);
  };
  return button;
}
for(const area of document.querySelectorAll('.schedule-area')){
  const choose=()=>{$('schedule-form').elements['schedule-mode'].value=area.dataset.mode;$('schedule-error').textContent='';renderSchedule();};
  for(const input of area.querySelectorAll('.schedule-fields input'))input.addEventListener('input',()=>{if(input.type==='date')schedule.dateChosen=!!input.value;choose();});
  for(const button of area.querySelectorAll('[data-hours]'))button.onclick=()=>{$('schedule-hours').value=button.dataset.hours;$('schedule-minutes').value='0';choose();};
  area.querySelector('[type=radio]').onchange=choose;
}
$('schedule-cancel').onclick=()=>{if(!schedule.busy)$('schedule-dialog').close();};
$('schedule-dialog').oncancel=event=>{if(schedule.busy)event.preventDefault();};
$('schedule-dialog').onclose=()=>{clearInterval(schedule.timer);schedule.target=null;};
$('schedule-form').onsubmit=async event=>{
  event.preventDefault();
  const target=schedule.target,at=schedule.at;  // exactly the time on screen
  if(!target||schedule.busy||!at)return;
  schedule.busy=true;$('schedule-error').textContent='';renderSchedule();
  let done=false;
  try{await target.save(at);done=true;}
  catch(error){if(schedule.target===target)$('schedule-error').textContent=error.message;}
  if(schedule.target!==target)return;  // signed out meanwhile
  schedule.busy=false;
  if(done)$('schedule-dialog').close();else renderSchedule();
};
