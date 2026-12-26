'use strict';
// Tailscale and Cloudflare through the root cloud approver (ai_manager/cloud_approvals.py): the Settings block with the
// project's switch and what is wrong with the service. The Approve cards are in host-helper.js.
const cloudPanel={state:null,project:null,busy:false,request:0};
function commandLine(text,command){
  const nodes=[document.createTextNode(text)];
  if(command)nodes.push(document.createTextNode(' Next step, in a terminal on Main: '),element('code',command));
  return nodes;
}
function renderCloudPanel(){
  const panel=$('cloud-panel'),found=cloudPanel.state;
  panel.hidden=state.restricted||!state.portfolio?.cloud||!found;
  if(panel.hidden)return;
  const problem=$('cloud-problem');
  problem.hidden=!found.problem;
  problem.replaceChildren(...(found.problem?commandLine(found.problem,found.next_step):[]));
  const project=cloudPanel.project,box=$('cloud-switch');  // what is shown and what the switch changes are one project
  $('cloud-project').textContent=project?`This project: ${projectName(project)}`:'No project selected';
  // The saved value only, never a guess: it changes when the server has answered.
  if(!cloudPanel.busy)box.checked=!!found.enabled;
  box.disabled=cloudPanel.busy||!project||(!found.installed&&!found.enabled);
  $('cloud-switch-note').textContent=!project?'Select a project to switch it on or off.':
    'Off by default. On: this chat may read both services and make changes there. A change to who can get in, or one that cannot be restored, waits on a card for your approval. The keys never reach the chat.';
}
async function loadCloud(){
  if(state.restricted||!state.portfolio?.cloud){renderCloudPanel();return;}
  const project=state.project,request=++cloudPanel.request;
  const found=await api('/api/cloud'+(project?'?project_id='+encodeURIComponent(project):''));
  if(request!==cloudPanel.request||project!==state.project)return;
  cloudPanel.project=project;cloudPanel.state=found;renderCloudPanel();
}
$('cloud-switch').onchange=action(async event=>{
  const project=cloudPanel.project,enabled=event.target.checked;if(!project)return;
  cloudPanel.busy=true;renderCloudPanel();
  try{await api(`/api/projects/${encodeURIComponent(project)}/cloud`,{method:'PUT',body:JSON.stringify({enabled})});}
  finally{cloudPanel.busy=false;await loadCloud();}
});
const cloudVisible=()=>state.view==='settings'&&!document.hidden&&!$('app').hidden;
{const show=showView;showView=function(view){show(view);if(view==='settings'){loadCloud().catch(error=>notice(error.message));}};}
{const select=selectProject;selectProject=async function(...args){const result=await select(...args);if(cloudVisible())loadCloud().catch(error=>notice(error.message));return result;};}
setInterval(()=>{if(cloudVisible()&&!cloudPanel.busy)loadCloud().catch(()=>{});},3000);
