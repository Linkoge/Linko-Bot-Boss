'use strict';
// The usage dashboard (/usage) opens over the app in the same window, so the chat, view and scroll position behind it stay
// as they are. It is one history entry: the phone's Back closes it. The dashboard's own X calls closeUsagePage().
const usagePage=$('usage-page');

function openUsagePage(){
  if(usagePage.open)return;
  const frame=element('iframe'),close=element('button','×');
  frame.title='Usage dashboard';frame.src='/usage';
  close.type='button';close.setAttribute('aria-label','Close usage dashboard');close.onclick=closeUsagePage;  // until the dashboard shows its own
  frame.onload=()=>{
    let path='';try{path=frame.contentWindow.location.pathname;}catch{}  // a browser error page is unreadable
    if(path==='/usage'){usagePage.classList.remove('loading');frame.focus();return;}
    closeUsagePage();$('usage-dialog').close();notice('The usage dashboard could not be opened. Try again.');
  };
  usagePage.classList.add('loading');usagePage.replaceChildren(frame,close);windowHeader(usagePage,null,close);
  history.pushState({usagePage:true},'');usagePage.showModal();
}
function closeUsagePage(){if(usagePage.open)usagePage.close();}

usagePage.addEventListener('close',()=>{
  usagePage.replaceChildren();
  if(history.state?.usagePage)history.back();
});
window.addEventListener('popstate',()=>{if(!history.state?.usagePage)closeUsagePage();});
if(history.state?.usagePage)history.replaceState(null,'');  // reloaded while it was open
$('usage-dashboard-link').addEventListener('click',event=>{
  if(event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;
  event.preventDefault();openUsagePage();
});
