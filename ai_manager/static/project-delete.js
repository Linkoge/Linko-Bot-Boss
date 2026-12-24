'use strict';
// Delete project… (Settings → Projects and the ▾ project menu): deletes the selected project's folder on this computer after the owner types its
// name. The server repeats every check, the typed name included; GitHub is never touched (ai_manager/project_delete.py).
const deleteProject={target:null,busy:false,opened:0};
function deleteProjectReady(){
  const target=deleteProject.target;
  $('delete-project-submit').disabled=deleteProject.busy||!target?.checked||!!target.blocked||$('delete-project-name').value.trim()!==target.name;
}
// What stops Delete forever, shown right above the name field. The field itself is only disabled while a deletion runs.
function renderDeleteState(){
  const target=deleteProject.target,blocked=target?.blocked||'',recheck=$('delete-project-recheck');
  $('delete-project-checking').hidden=!!target?.checked;
  if($('delete-project-blocked').textContent!==blocked)$('delete-project-blocked').textContent=blocked;
  $('delete-project-blocked').hidden=!blocked;
  recheck.hidden=!blocked;recheck.disabled=deleteProject.busy||!target?.checked;recheck.textContent=target?.checked?'Check again':'Checking…';
  deleteProjectReady();
}
async function checkDeleteProject(){
  const target=deleteProject.target,dialog=$('delete-project-dialog'),opened=deleteProject.opened;
  target.checked=false;$('delete-project-error').textContent='';renderDeleteState();
  let check;
  // Git and GitHub may need longer than the usual read limit.
  try{check=await api(`/api/projects/${target.id}/delete-check`,{signal:AbortSignal.timeout(120000)});}
  catch(error){check={items:[],problems:[error.message]};}
  if(opened!==deleteProject.opened||!dialog.open)return;
  Object.assign(target,{checked:true,blocked:check.blocked,name:check.name||target.name,path:check.path||target.path});
  $('delete-project-path').textContent=target.path;$('delete-project-expected').textContent=target.name;
  renderDeleteCheck(check);renderDeleteState();
}
function renderDeleteCheck(check){
  const box=$('delete-project-check'),problems=check.problems||[],items=check.items||[];
  box.replaceChildren();box.classList.toggle('clear',!problems.length&&!items.length);
  if(check.previous_failure)box.append(element('p',check.previous_failure,'warning'));
  if(problems.length){
    box.append(element('p','The check could not be completed. There may be more to lose than this list shows.','warning'));
    const list=element('ul');for(const problem of problems)list.append(element('li',problem));box.append(list);
  }
  if(items.length){
    box.append(element('p','Check this before you delete:','warning'));
    for(const item of items){
      box.append(element('p',item.title));
      if(!item.examples.length)continue;
      const list=element('ul',undefined,'delete-project-examples');for(const example of item.examples)list.append(element('li',example));
      if(item.count>item.examples.length)list.append(element('li',`and ${item.count-item.examples.length} more`));
      box.append(list);
    }
  }else if(!problems.length)box.append(element('p',check.exists?'Everything in this folder is also on GitHub.':'The folder no longer exists. Only the entry in Bot Boss is removed.'));
}
async function openDeleteProject(){
  const p=state.portfolio.projects.find(p=>p.id===state.project),dialog=$('delete-project-dialog');
  if(!p){notice('Select a project first.');return;}
  if(dialog.open)return;
  ++deleteProject.opened;
  const target=deleteProject.target={id:p.id,name:displayName(p).trim(),path:p.path,checked:false,blocked:null};
  $('delete-project-title').textContent=`Delete ${target.name}`;$('delete-project-path').textContent=target.path;
  $('delete-project-expected').textContent=target.name;$('delete-project-name').value='';
  $('delete-project-check').classList.add('clear');
  $('delete-project-check').replaceChildren(element('p','Checking what exists only on this computer…','muted'));
  renderDeleteState();dialog.showModal();$('delete-project-details').scrollTop=0;
  await checkDeleteProject();
}
$('delete-project').onclick=()=>openDeleteProject();
$('delete-project-name').oninput=deleteProjectReady;
// One check per tap; the typed name stays.
$('delete-project-recheck').onclick=async()=>{if(deleteProject.target?.checked&&!deleteProject.busy)await checkDeleteProject();};
$('delete-project-cancel').onclick=()=>{if(!deleteProject.busy)$('delete-project-dialog').close();};
$('delete-project-dialog').oncancel=event=>{if(deleteProject.busy)event.preventDefault();};
$('delete-project-dialog').onclose=()=>{deleteProject.target=null;$('delete-project-name').disabled=false;};
$('delete-project-form').onsubmit=async event=>{
  event.preventDefault();
  const target=deleteProject.target,submit=$('delete-project-submit');
  if(submit.disabled||!target)return;
  deleteProject.busy=true;deleteProjectReady();submit.textContent='Deleting…';
  $('delete-project-cancel').disabled=$('delete-project-name').disabled=true;$('delete-project-error').textContent='';
  let result=null;
  try{result=await api(`/api/projects/${target.id}/delete`,{method:'POST',body:JSON.stringify({name:$('delete-project-name').value,path:target.path})});}
  catch(error){$('delete-project-error').textContent=error.status?error.message:`${error.message} The result is not confirmed: check whether the project is still listed.`;}
  deleteProject.busy=false;submit.textContent='Delete forever';$('delete-project-cancel').disabled=$('delete-project-name').disabled=false;
  deleteProjectReady();
  if(result){$('delete-project-dialog').close();state.portfolio.projects=state.portfolio.projects.filter(p=>p.id!==target.id);notice(result.message);}
  // Also after a failure: a partly deleted project is now paused.
  try{if(result&&state.project===target.id){await selectProject(null);state.drafts.delete(target.id);saveDrafts();}else await refresh(false);}
  catch(error){updatesUnavailable(error);}
};
