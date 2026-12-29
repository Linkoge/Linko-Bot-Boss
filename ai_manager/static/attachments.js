'use strict';
const attachmentState={drafts:new Map(JSON.parse(sessionStorage.getItem('linko-attachments-v1')||'[]')),uploads:new Set()};
function attachmentDraft(project){return attachmentState.drafts.get(project)||[];}
function saveAttachments(){sessionStorage.setItem('linko-attachments-v1',JSON.stringify([...attachmentState.drafts]));}
function clearSentAttachments(project,ids){attachmentState.drafts.set(project,attachmentDraft(project).filter(file=>!ids.includes(file.id)));saveAttachments();renderAttachments();}
function renderAttachments(){
  const files=attachmentDraft(state.project),list=$('attachment-list');list.replaceChildren();list.hidden=!files.length;
  for(const file of files){const row=element('div'),link=element('a',file.name);link.href='/api/attachments/'+file.id;link.download=file.name;link.title=file.handling||'File attachment; interpretation depends on format and provider';const remove=element('button','×');remove.type='button';remove.setAttribute('aria-label','Remove '+file.name+' from draft');remove.disabled=state.pending.has(state.project)||submissions.has(state.project);remove.onclick=()=>clearSentAttachments(state.project,[file.id]);row.append(link,remove);list.append(row);}
  const uploading=attachmentState.uploads.has(state.project);
  $('attach').disabled=uploading||state.pending.has(state.project)||submissions.has(state.project)||!state.history;
  $('attachment-status').hidden=!uploading;$('attachment-status').textContent=uploading?'Uploading…':'';
  if(typeof renderAudio==='function')renderAudio();
}
// Bind native selection and return focus to the context that actually opened the picker.
let attachmentPicker=null;
function restoreAttachmentFocus(picker,controls=[$('attach'),$('attachment-input')]){
  if(!picker?.focused||picker.project!==state.project||picker.selection!==state.selection||picker.conversation!==state.history?.conversation.id||state.view!=='chat'||$('app').hidden)return;
  // Do not steal focus if the owner selected another field/control while returning.
  if(![document.body,$('message-input'),...controls].includes(document.activeElement))return;
  if(document.activeElement===$('message-input'))return;
  $('message-input').focus({preventScroll:true});
  if($('message-input').value===picker.value)$('message-input').setSelectionRange(picker.start,picker.end,picker.direction);
}
$('attach').onclick=()=>{
  if($('attach').disabled||!state.history)return;
  const draft=$('message-input');
  attachmentPicker={project:state.project,conversation:state.history.conversation.id,selection:state.selection,focused:document.activeElement===draft,value:draft.value,start:draft.selectionStart,end:draft.selectionEnd,direction:draft.selectionDirection};
  // No await, timer, focus call or cancelled click before trusted picker activation.
  $('attachment-input').click();
};
$('attachment-input').addEventListener('cancel',()=>{
  const picker=attachmentPicker;attachmentPicker=null;restoreAttachmentFocus(picker);
});
// Some mobile browsers resume the window before dispatching change/cancel.
function attachmentPickerReturned(){
  const picker=attachmentPicker;
  if(picker&&!document.hidden)requestAnimationFrame(()=>{if(attachmentPicker===picker)restoreAttachmentFocus(picker);});
}
window.addEventListener('focus',attachmentPickerReturned);
document.addEventListener('visibilitychange',attachmentPickerReturned);
$('attachment-input').onchange=async()=>{
  const picker=attachmentPicker;attachmentPicker=null;
  const project=picker?picker.project:state.project,conversation=picker?picker.conversation:state.history?.conversation.id,files=[...$('attachment-input').files];$('attachment-input').value='';
  restoreAttachmentFocus(picker);
  if(!files.length||!conversation||attachmentState.uploads.has(project))return;
  if(files.length+attachmentDraft(project).length>4){notice('Use at most four attachments per message.');return;}
  attachmentState.uploads.add(project);renderAttachments();
  try{
    for(const file of files){
      if(!file.size||file.size>8*1024*1024)throw new Error('Each file must contain data and be at most 8 MiB.');
      const query=new URLSearchParams({name:file.name,conversation_id:conversation});if(project)query.set('project_id',project);
      const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),130000);
      let uploaded;try{uploaded=await api('/api/attachments?'+query,{method:'POST',headers:{'Content-Type':file.type||'application/octet-stream'},body:file,signal:controller.signal});}finally{clearTimeout(timeout);}
      // Do not add to a replaced chat; switching projects keeps the original draft.
      if(project===state.project&&conversation!==state.history?.conversation.id){notice('Chat changed. Uploaded file was not added to the new draft.');continue;}
      attachmentState.drafts.set(project,[...attachmentDraft(project),uploaded]);saveAttachments();renderAttachments();
    }
  }catch(error){notice(error.message+' Successfully uploaded files remain in the original draft.');}
  finally{attachmentState.uploads.delete(project);renderAttachments();}
};
function attachmentType(file){
  const suffix=(file.name||'').includes('.')?file.name.split('.').pop():'';
  return (/^[a-z0-9]{1,8}$/i.test(suffix)?suffix:(file.mime||'file').split('/').pop().split(/[.+-]/).pop()).toUpperCase().slice(0,8);
}
function renderMessageAttachments(row,message){
  if(row.dataset.attachments===JSON.stringify(message.attachments||[]))return;
  row.dataset.attachments=JSON.stringify(message.attachments||[]);row.querySelector('.message-attachments')?.remove();
  if(!message.attachments?.length)return;
  const links=element('div',undefined,'message-attachments');
  const office=document.body.classList.contains('office');
  const images=message.attachments.filter(isImageAttachment);
  for(const file of message.attachments){
    if(isImageAttachment(file))continue;
    // Office mode: a small card (name and type); the content stays in the file, opened only on demand.
    const link=office?element('a',undefined,'attachment-card'):element('a',file.name);
    if(office)link.append(element('span',file.name,'attachment-name'),element('span',attachmentType(file),'attachment-type'));
    link.href='/api/attachments/'+file.id;link.download=file.name;link.title=file.handling||'File attachment; interpretation depends on format and provider';links.append(link);}
  if(images.length)links.append(screenshotSection(images));
  row.append(links);
}
function isImageAttachment(file){return /^image\//.test(file.mime||'');}
function shotLabel(file){return (file.name||'image').replace(/\.[^./]+$/,'');}
function screenshotSection(images){
  const box=element('div',undefined,'shots'),toggle=element('button',undefined,'shots-toggle'),grid=element('div',undefined,'shots-grid');
  toggle.type='button';grid.hidden=true;toggle.setAttribute('aria-expanded','false');
  const label=open=>(open?'▾':'▸')+' Screenshots ('+images.length+')';toggle.textContent=label(false);
  toggle.onclick=()=>{
    const open=grid.hidden;grid.hidden=!open;toggle.setAttribute('aria-expanded',String(open));toggle.textContent=label(open);
    // Images are created (and so fetched) only the first time the section opens.
    if(open&&!grid.childElementCount)images.forEach((file,index)=>{
      const tile=element('button',undefined,'shot'),img=document.createElement('img');
      tile.type='button';tile.title=file.name;img.alt=shotLabel(file);img.loading='lazy';img.decoding='async';img.src='/api/attachments/'+file.id;
      img.onload=()=>{
        const portrait=img.naturalHeight>img.naturalWidth;tile.classList.add(portrait?'portrait':'landscape');
        img.style.maxWidth=Math.round(img.naturalWidth/(window.devicePixelRatio||1))+'px';
      };
      tile.append(img,element('span',shotLabel(file),'shot-name'));tile.onclick=()=>openShotViewer(images,index);grid.append(tile);
    });
  };
  box.append(toggle,grid);return box;
}
let shotViewer=null;
function openShotViewer(images,start){
  closeShotViewer();let index=start;
  const view=element('div',undefined,'shot-viewer'),img=document.createElement('img'),name=element('div',undefined,'shot-viewer-name');
  view.setAttribute('role','dialog');view.setAttribute('aria-modal','true');view.setAttribute('aria-label','Screenshot viewer');
  const close=element('button','×','shot-close'),download=element('a','⬇','shot-download'),prev=element('button','‹','shot-nav shot-prev'),next=element('button','›','shot-nav shot-next');
  for(const b of [close,prev,next])b.type='button';
  close.setAttribute('aria-label','Close');prev.setAttribute('aria-label','Previous');next.setAttribute('aria-label','Next');download.setAttribute('aria-label','Download');download.title='Download';
  const show=()=>{const file=images[index];img.src='/api/attachments/'+file.id;img.alt=shotLabel(file);name.textContent=shotLabel(file)+(images.length>1?' ('+(index+1)+'/'+images.length+')':'');download.href='/api/attachments/'+file.id;download.download=file.name;prev.hidden=next.hidden=images.length<2;};
  const move=step=>{index=(index+step+images.length)%images.length;show();};
  close.onclick=closeShotViewer;prev.onclick=()=>move(-1);next.onclick=()=>move(1);
  view.onclick=event=>{if(event.target===view)closeShotViewer();};
  let x0=null;view.addEventListener('touchstart',event=>{x0=event.touches.length===1?event.touches[0].clientX:null;},{passive:true});
  view.addEventListener('touchend',event=>{if(x0===null||images.length<2)return;const dx=event.changedTouches[0].clientX-x0;x0=null;if(Math.abs(dx)>50)move(dx<0?1:-1);});
  const keys=event=>{if(event.key==='Escape'){event.preventDefault();event.stopPropagation();closeShotViewer();}else if(event.key==='ArrowLeft'&&images.length>1)move(-1);else if(event.key==='ArrowRight'&&images.length>1)move(1);};
  document.addEventListener('keydown',keys,true);
  view.append(img,name,close,download,prev,next);windowHeader(view,null,close).prepend(download);document.body.append(view);show();close.focus();
  shotViewer={view,keys,opener:document.activeElement};
}
function closeShotViewer(){
  if(!shotViewer)return;const{view,keys}=shotViewer;shotViewer=null;document.removeEventListener('keydown',keys,true);view.remove();
}
renderAttachments();
