'use strict';
// Tailscale and Cloudflare through the root cloud approver (ai_manager/cloud_approvals.py): the passkey prompt of an
// Approve card (the cards are in host-helper.js), and the Settings block with the project's switch, "Require passkey" and
// the passkeys. A passkey signs only what the root service wrote; the service checks it and keeps the setting, not this page.
const toBytes=text=>Uint8Array.from(atob(text.replace(/-/g,'+').replace(/_/g,'/')),c=>c.charCodeAt(0));
const toText=buffer=>btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');
const passkeyIds=list=>(list||[]).map(item=>({...item,id:toBytes(item.id)}));
const passkeyDismissed=error=>['NotAllowedError','AbortError'].includes(error?.name);
// Why this page cannot use a passkey, or ''.
function passkeyObstacle(origin){
  if(origin&&origin!==location.origin)return `Passkeys work only at ${origin}. Open Bot Boss there.`;
  if(!window.PublicKeyCredential)return 'This browser does not support passkeys here. Open Bot Boss over https in a current browser.';
  return '';
}
async function signWithPasskey(options){
  const found=await navigator.credentials.get({publicKey:{...options,challenge:toBytes(options.challenge),allowCredentials:passkeyIds(options.allowCredentials)}});
  const {clientDataJSON,authenticatorData,signature}=found.response;
  return {id:toText(found.rawId),clientDataJSON:toText(clientDataJSON),authenticatorData:toText(authenticatorData),signature:toText(signature)};
}
async function createPasskey(options){
  const made=await navigator.credentials.create({publicKey:{...options,challenge:toBytes(options.challenge),user:{...options.user,id:toBytes(options.user.id)},excludeCredentials:passkeyIds(options.excludeCredentials)}});
  return {id:toText(made.rawId),clientDataJSON:toText(made.response.clientDataJSON),attestationObject:toText(made.response.attestationObject)};
}

const cloudPanel={state:null,project:null,busy:false,wanted:false,offered:'',message:'',error:false,request:0};
function commandLine(text,command){
  const nodes=[document.createTextNode(text)];
  if(command)nodes.push(document.createTextNode(' Next step, in a terminal on Main: '),element('code',command));
  return nodes;
}
function renderCloudPanel(){
  const panel=$('cloud-panel'),found=cloudPanel.state;
  panel.hidden=state.restricted||!state.portfolio?.cloud||!found;
  if(panel.hidden)return;
  // Passkeys matter here once one is required, enrolled or being enrolled, or the owner tried to require one without having one.
  const required=found.passkey_setting==='on';
  if(required||found.passkeys.length)cloudPanel.wanted=false;
  const asked=required||cloudPanel.wanted,shown=asked||!!found.passkeys.length||found.enrolment.open;
  const obstacle=asked||found.enrolment.open?passkeyObstacle(found.origin):'',setup=found.next_step===found.enrol_command||cloudPanel.wanted&&!found.problem;
  const problem=$('cloud-problem'),note=$('cloud-passkey-note');
  const issue=found.reachable&&!found.outdated&&obstacle||found.problem||(cloudPanel.wanted?'Require passkey stays off until a passkey is enrolled.':'');
  problem.hidden=!issue;
  problem.replaceChildren(...(issue?commandLine(issue,setup||issue===obstacle?'':found.next_step):[]));
  $('cloud-guide').hidden=!shown||!!obstacle||!!found.problem&&!setup||!!found.passkeys.length&&!found.enrolment.open;
  if(setup&&!obstacle&&!found.enrolment.open)problem.append(note);
  else $('cloud-add-passkey').after(note);
  const project=cloudPanel.project,box=$('cloud-switch');  // what is shown and what the switch changes are one project
  $('cloud-project').textContent=project?`This project: ${projectName(project)}`:'No project selected';
  // The saved value only, never a guess: it changes when the server has answered.
  if(!cloudPanel.busy)box.checked=!!found.enabled;
  box.disabled=cloudPanel.busy||!project||(!found.installed&&!found.enabled);
  $('cloud-switch-note').textContent=!project?'Select a project to switch it on or off.':
    'Off by default. On: this chat may read both services, make the ordinary Cloudflare changes, and prepare every other change as a card that waits for your approval. The keys never reach the chat.';
  const require=$('cloud-require');
  if(!cloudPanel.busy)require.checked=required;
  require.disabled=cloudPanel.busy||!found.reachable||found.outdated||!['on','off'].includes(found.passkey_setting);
  $('cloud-require-note').textContent=!found.passkey_setting?'':required?'On for every project: each approval also needs your fingerprint, face or PIN. Switching it off needs your passkey.':
    'Off: pressing Approve on a card while signed in is enough. On: each approval in every project also needs your fingerprint, face or PIN, which protects you if the app itself is compromised.';
  $('cloud-passkeys').hidden=$('cloud-add-passkey').hidden=note.hidden=!shown;
  const list=$('cloud-passkeys');list.replaceChildren();
  for(const key of found.passkeys){const row=element('li');row.append(element('strong',key.label),element('code',key.fingerprint));list.append(row);}
  if(!found.passkeys.length)list.append(element('li','None yet.','muted'));
  const open=found.reachable&&!found.outdated&&found.enrolment.open,offered=open&&found.enrolment.offered;
  $('cloud-add-passkey').disabled=cloudPanel.busy||!open||!!offered||!!obstacle;
  note.classList.toggle('warning',cloudPanel.error);
  if(cloudPanel.offered&&found.passkeys.some(key=>key.fingerprint===cloudPanel.offered)){cloudPanel.message=`Enrolled: ${cloudPanel.offered}. ${required?'It can approve changes now.':'Switch on Require passkey to use it for every approval.'}`;cloudPanel.offered='';cloudPanel.error=false;}
  if(!found.reachable||found.outdated||obstacle)note.replaceChildren('Complete the setup above before adding a passkey.');
  else if(cloudPanel.offered&&!offered){
    cloudPanel.offered='';cloudPanel.error=true;cloudPanel.message='Enrollment ended without confirmation. Start again in the terminal.';
    note.replaceChildren(cloudPanel.message);
  }
  else if(offered&&cloudPanel.offered!==offered)note.replaceChildren('Another page offered a passkey. If you did not create it, answer no in the trusted terminal and start again.');
  else if(offered)note.replaceChildren('Compare this fingerprint with the one in the terminal, then answer there. Until you type yes it does not count.',element('code',offered,'cloud-fingerprint'));
  else if(cloudPanel.message)note.replaceChildren(cloudPanel.message);
  else if(open)note.replaceChildren('The terminal is waiting: press Add passkey now.');
  else note.replaceChildren(found.passkeys.length?'To add another, run this in a trusted terminal on Main.':'Run this command on Main.',element('code',found.enrol_command));
}
async function loadCloud(){
  if(state.restricted||!state.portfolio?.cloud){renderCloudPanel();return;}
  const project=state.project,request=++cloudPanel.request;
  const found=await api('/api/cloud'+(project?'?project_id='+encodeURIComponent(project):''));
  if(request!==cloudPanel.request||project!==state.project)return;
  if(project!==cloudPanel.project){cloudPanel.project=project;cloudPanel.message='';cloudPanel.error=false;}
  cloudPanel.state=found;renderCloudPanel();
}
$('cloud-switch').onchange=action(async event=>{
  const project=cloudPanel.project,enabled=event.target.checked;if(!project)return;
  cloudPanel.busy=true;renderCloudPanel();
  try{await api(`/api/projects/${encodeURIComponent(project)}/cloud`,{method:'PUT',body:JSON.stringify({enabled})});}
  finally{cloudPanel.busy=false;await loadCloud();}
});
$('cloud-require').onchange=action(async event=>{
  const required=event.target.checked;
  if(required&&!cloudPanel.state.passkeys.length){cloudPanel.wanted=true;renderCloudPanel();return;}  // it stays off: what to do first
  cloudPanel.busy=true;renderCloudPanel();
  try{
    const change={required};
    if(!required){
      const options=await api('/api/cloud/requirement/options',{method:'POST',body:'{}'});
      change.id=options.id;change.assertion=await signWithPasskey(options.public_key);
    }
    await api('/api/cloud/requirement',{method:'PUT',body:JSON.stringify(change)});
    cloudPanel.message='';cloudPanel.error=false;
  }catch(error){if(!passkeyDismissed(error))throw error;notice('Not changed: the passkey was not confirmed. A passkey is still required.');}
  finally{cloudPanel.busy=false;await loadCloud();await refresh(false);}
});
$('cloud-add-passkey').onclick=async()=>{
  if(cloudPanel.busy)return;
  cloudPanel.busy=true;cloudPanel.message='Follow the prompt of your device…';cloudPanel.error=false;renderCloudPanel();
  try{
    const options=await api('/api/cloud/passkeys/options',{method:'POST',body:'{}'});
    const offer=await api('/api/cloud/passkeys',{method:'POST',body:JSON.stringify(await createPasskey(options.public_key))});
    cloudPanel.offered=offer.fingerprint;cloudPanel.message='';
  }catch(error){
    cloudPanel.error=true;
    cloudPanel.message=error?.name==='InvalidStateError'?'This device already has an enrolled passkey.':passkeyDismissed(error)?'No passkey was made. Nothing was changed; you can press Add passkey again.':error.message;
  }finally{cloudPanel.busy=false;await loadCloud().catch(error=>notice(error.message));}
};
const cloudVisible=()=>state.view==='settings'&&!document.hidden&&!$('app').hidden;
{const show=showView;showView=function(view){show(view);if(view==='settings'){cloudPanel.wanted=false;loadCloud().catch(error=>notice(error.message));}};}
{const select=selectProject;selectProject=async function(...args){const result=await select(...args);if(cloudVisible())loadCloud().catch(error=>notice(error.message));return result;};}
setInterval(()=>{if(cloudVisible()&&!cloudPanel.busy)loadCloud().catch(()=>{});},3000);
