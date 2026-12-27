// Setup notices above the chat: an outdated root host helper (ai_manager/host_helper.py), and what is wrong with the Tailscale and
// Cloudflare service (ai_manager/cloud_access.py) where this chat may use it. Drawn with the questions panel.
function renderHostNotices(){
  const box=$('host-notices');if(!box)return;box.replaceChildren();
  const helper=state.restricted?null:state.portfolio?.host_helper,cloud=state.restricted?null:state.portfolio?.cloud;
  if(cloud?.here&&cloud.problem){
    const p=element('p',cloud.problem+' ','cloud-outdated'),setup=element('button','Open cloud settings');
    if(cloud.next_step)p.append(element('code',cloud.next_step),' ');
    setup.type='button';
    setup.onclick=action(async()=>{showView('settings');await loadCloud();$('cloud-panel').scrollIntoView({block:'start'});});
    p.append(setup);box.append(p);
  }
  if(helper?.installed&&helper.outdated){
    const p=element('p','Host helper outdated: the installed copy differs from this version. Reinstall it once with: ','host-helper-outdated');
    p.append(element('code',helper.install_command));box.append(p);
  }
}
// Drawn again only when something changed, so the focus on the button stays.
{let drawn='';const questions=renderQuestions;renderQuestions=function(){
  questions();
  const next=JSON.stringify([state.restricted,state.portfolio?.host_helper,state.portfolio?.cloud]);
  if(next!==drawn){renderHostNotices();drawn=next;}
};}
