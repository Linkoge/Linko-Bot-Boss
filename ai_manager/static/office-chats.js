'use strict';
// Chat list and + New. The server keeps
// one open chat per project (ai_manager/office_chats.py); switching asks the server, then reloads the chat as usual.
const officeChats={list:[],openId:null,search:'',timer:null,poll:null,loading:0,switching:false};
const officeWide=()=>matchMedia('(min-width:901px)').matches;
function isOffice(){return document.body.classList.contains('office');}
function sidebarKey(){return isOffice()?'linko-office-sidebar':'linko-chat-sidebar';}
function officeSidebarOpen(){return !$('chat-sidebar').hidden;}
function setOfficeSidebar(open,remember=true){
  $('chat-sidebar').hidden=!open;$('chat-sidebar-backdrop').hidden=!open||officeWide();
  document.body.classList.toggle('chats-open',open);$('chat-list-button').setAttribute('aria-expanded',String(open));
  if(remember&&officeWide())localStorage.setItem(sidebarKey(),open?'open':'closed');
  clearInterval(officeChats.poll);officeChats.poll=null;
  if(open){loadOfficeChats().catch(()=>{});officeChats.poll=setInterval(()=>{if(!document.hidden)loadOfficeChats().catch(()=>{});},15000);}
  if(typeof updateViewport==='function')updateViewport();
}
function chatListUrl(path='',project=state.project,conversation=null){
  const query=new URLSearchParams();
  if(project&&!isOffice())query.set('project_id',project);
  if(conversation)query.set('conversation_id',conversation);
  if(!path&&officeChats.search)query.set('search',officeChats.search);
  return '/api/office/chats'+path+(query.size?'?'+query:'');
}
function leaveProjectChat(project,id){
  api(chatListUrl('/'+id+'/leave',project),{method:'POST'}).catch(()=>{});
}
function projectChatListChanged(){
  ++officeChats.loading;officeChats.list=[];officeChats.openId=null;
  $('chat-search').value='';officeChats.search='';
  if(officeSidebarOpen()){renderOfficeChats();loadOfficeChats().catch(()=>{});}
}
async function loadOfficeChats(){
  if($('app').hidden)return;
  const request=++officeChats.loading,project=state.project;
  const data=await api(chatListUrl('',project));
  if(request!==officeChats.loading||project!==state.project)return;
  officeChats.list=data.chats;officeChats.openId=data.open_id;renderOfficeChats();
}
function renderOfficeChats(){
  const list=$('chat-list'),current=officeChats.openId||state.history?.conversation.id;list.replaceChildren();
  const project=state.project;
  for(const chat of officeChats.list){
    const item=element('li',undefined,'chat-item'+(chat.id===current?' current':''));item.dataset.chat=chat.id;
    const open=element('button',undefined,'chat-open');open.type='button';open.title=chat.title;
    if(chat.id===current)open.setAttribute('aria-current','true');
    if(chat.unread&&!isOffice()){const dot=element('span',undefined,'chat-unread');dot.setAttribute('role','img');dot.setAttribute('aria-label','New activity');open.append(dot);}
    if(chat.pinned)open.append(element('span','📌','chat-pin-mark'));
    open.append(element('span',chat.title,chat.titled?'chat-title':'chat-title chat-untitled'));
    open.onclick=()=>openOfficeChat(chat.id);
    const actions=element('span',undefined,'chat-item-actions');
    const pin=element('button',chat.pinned?'★':'☆','chat-pin');pin.type='button';pin.setAttribute('aria-label',(chat.pinned?'Unpin ':'Pin ')+chat.title);pin.title=chat.pinned?'Unpin':'Pin';
    pin.onclick=action(async()=>{await api(chatListUrl('/'+chat.id,project),{method:'PATCH',body:JSON.stringify({pinned:!chat.pinned})});await loadOfficeChats();});
    const rename=element('button','✎','chat-rename');rename.type='button';rename.setAttribute('aria-label','Rename '+chat.title);rename.title='Rename';
    rename.onclick=()=>editor('Rename chat',[{name:'title',label:'Chat name',value:chat.titled?chat.title:'',required:true}],async values=>{
      await api(chatListUrl('/'+chat.id,project),{method:'PATCH',body:JSON.stringify({title:values.title})});await loadOfficeChats();return null;},false);
    const remove=element('button','×','chat-delete');remove.type='button';remove.setAttribute('aria-label','Delete '+chat.title);remove.title='Delete';
    remove.onclick=action(()=>deleteOfficeChat(chat,project));
    actions.append(pin,rename,remove);item.append(open,actions);list.append(item);
  }
  $('chat-list-status').textContent=officeChats.list.length?'':officeChats.search?'No chats match.':'No chats yet.';
}
function officeBusy(){
  if(state.pending.has(state.project)||submissions.has(state.project)){notice('Wait until your message is sent, then switch chats.');return true;}
  if(attachmentState.uploads.has(state.project)){notice('Wait until the file finishes uploading, then switch chats.');return true;}
  return false;
}
// The server changed which chat is open: drop this project's cached chat and load the open one fresh.
async function showOpenedChat(){
  setOpusNext(false);audioChanged();state.source?.close();state.source=null;state.history=null;$('messages').replaceChildren();
  chatCache.delete(state.project);persistChatCache();
  if(state.view!=='chat')showView('chat');
  await selectProject(state.project);
  if(!officeWide())setOfficeSidebar(false,false);
  loadOfficeChats().catch(()=>{});
}
async function officeSwitch(request){
  if(officeChats.switching||officeBusy())return;
  officeChats.switching=true;
  const selection=state.selection;
  try{await request();if(selection===state.selection)await showOpenedChat();}
  catch(error){notice(error.message);}
  finally{officeChats.switching=false;}
}
function openOfficeChat(id){
  if(id===state.history?.conversation.id){if(state.view!=='chat')showView('chat');if(!officeWide())setOfficeSidebar(false,false);return;}
  return officeSwitch(()=>api(chatListUrl(`/${id}/open`),{method:'POST'}));
}
function newOfficeChat(){return officeSwitch(()=>api(chatListUrl('',state.project,state.history?.conversation.id),{method:'POST'}));}
// The chat moves to the chat archive, so nothing is lost and nothing is asked.
async function deleteOfficeChat(chat,project){
  const result=await api(chatListUrl('/'+chat.id+'/delete',project),{method:'POST'});
  if(project!==state.project)return;
  if(result.opened_conversation_id)await showOpenedChat();else await loadOfficeChats();
}
// The O button: the next message of the open chat, and every task it starts, run on Opus. Kept in this page only, for one
// chat: an accepted message, another chat or a reload turns it off; a failed send does not.
let opusChat=null;
function opusOn(conversation=state.history?.conversation.id){return !!opusChat&&opusChat===conversation;}
function setOpusNext(on){opusChat=on?state.history?.conversation.id||null:null;renderOpusButton();}
function renderOpusButton(){
  if(!isOffice())return;
  const button=$('opus-button'),opus=state.history?.opus,off=opus?.available===false;
  if(state.history&&(off||opusChat!==state.history.conversation.id))opusChat=null;
  button.setAttribute('aria-pressed',String(opusOn()));button.setAttribute('aria-disabled',String(off));
  const title=off?opus.reason:'Use Opus for the next message';
  if(button.dataset.title!==title)button.title=button.dataset.title=title;  // only on a change: i18n.js translates it
}
$('opus-button').onclick=()=>{
  if(state.history?.opus?.available===false){notice(state.history.opus.reason);return;}
  setOpusNext(!opusOn());
};
$('chat-list-button').onclick=()=>{officeChats.started=true;setOfficeSidebar(!officeSidebarOpen());};
$('chat-sidebar-backdrop').onclick=()=>setOfficeSidebar(false,false);
$('new-chat').onclick=()=>newOfficeChat();
$('office-settings').onclick=()=>{showView('settings');if(typeof loadChatMemorySettings==='function')loadChatMemorySettings().catch(error=>notice(error.message));if(!officeWide())setOfficeSidebar(false,false);};
$('chat-search').oninput=()=>{clearTimeout(officeChats.timer);officeChats.timer=setTimeout(()=>{officeChats.search=$('chat-search').value.trim();loadOfficeChats().catch(error=>notice(error.message));},250);};
document.addEventListener('keydown',event=>{if(event.key==='Escape'&&officeSidebarOpen()&&!officeWide()&&!document.querySelector('dialog[open]'))setOfficeSidebar(false,false);});
// Start: wide screens keep the owner's last choice (open by default); narrow screens start closed.
function startOfficeChats(){
  if($('app').hidden||officeChats.started)return;
  officeChats.started=true;
  setOfficeSidebar(officeWide()&&(localStorage.getItem(sidebarKey())??(isOffice()?'open':'closed'))==='open',false);
}
const officeStart=setInterval(()=>{if(state.ready){clearInterval(officeStart);startOfficeChats();}},100);
// A sent message can change the list order and, a moment later, the chat title.
document.addEventListener('submit',event=>{if(event.target.id==='chat-form'){for(const delay of [400,1500,6000,15000])setTimeout(()=>{if(officeSidebarOpen())loadOfficeChats().catch(()=>{});},delay);}},true);
