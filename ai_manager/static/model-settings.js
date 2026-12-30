'use strict';
let modelPanel=null,modelSaving=false,modelOpener=null,modelPending=0,modelOpenVersion=0,modelOpening=false;
// Environment selector (Main only): '' is Main; any other value is a registered instance edited through
// /api/instance-model-settings. modelEnvPanel is that instance's {settings, providers}; modelEnvError says it is unreachable.
let modelEnv='',modelEnvs=null,modelEnvPanel=null,modelEnvError='',modelEnvVersion=0;
const modelDialog=$('model-dialog');
function modelScope(project){return project?'?project_id='+encodeURIComponent(project):'';}
function modelWriteScope(project=modelPanel.project_id){return modelScope(project)+(project?'&':'?')+'locked='+modelPanel.locked;}
function modelURL(project=modelPanel?.project_id){return '/api/model-settings'+modelScope(project);}
function clearModels(){$('provider-switch').hidden=true;for(const id of ['manager-choices','worker-choices','manager-favorites','repo-lock-container'])$(id).replaceChildren();}
const PROVIDER_LOGOS={
  codex:'<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" focusable="false"><path d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z"/></svg>',
  claude:'<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" focusable="false"><path d="M17.3041 3.541h-3.6718l6.696 16.918H24Zm-10.6082 0L0 20.459h3.7442l1.3693-3.5527h7.0052l1.3693 3.5528h3.7442L10.5363 3.5409Zm-.3712 10.2232 2.2914-5.9456 2.2914 5.9456Z"/></svg>'};
const PROVIDER_NAMES={codex:'OpenAI',claude:'Anthropic'};
const PROVIDER_LABELS={codex:'ChatGPT',claude:'Claude'};
// One switch for the whole instance. The lines show what each part runs on; readiness arrives after the window opened.
const PROVIDER_PARTS=[['manager','Manager'],['worker','Workers'],['compaction','Compaction'],['admin','Admin']];
let providerReadiness={},switchingTo=null,switchError='';
function checkReadiness(provider){
  if(!PROVIDER_LABELS[provider]||provider in providerReadiness||state.restricted)return;
  const checks=providerReadiness;checks[provider]=null;
  api('/api/model-settings/provider-readiness?provider='+encodeURIComponent(provider)) // api() gives up after 15 s.
    .then(r=>{checks[provider]=r?.readiness||{};},error=>{checks[provider]={failed:error.message};})
    .finally(()=>{if(checks===providerReadiness&&modelDialog.open&&!modelEnv&&modelPanel)renderModels();});
}
function partState(check){
  if(!check)return 'not checked';
  if(check.ready)return 'ready';
  if(check.state==='sign_in')return 'sign-in needed';
  if(check.state==='limit')return 'limit reached'+(check.resets_at?', resets in '+usageDuration(check.resets_at):'');
  return 'unavailable';
}
function joinNames(names){return names.length<2?names.join(''):names.slice(0,-1).join(', ')+' and '+names.at(-1);}
// [[part names], state, reason] for every part that is not ready; parts with the same problem share one entry.
function partProblems(entries){
  const found=new Map();
  for(const [name,check] of entries){
    if(!check||check.ready!==false)continue;
    const text=partState(check),key=text+'|'+(check.reason||'');
    if(!found.has(key))found.set(key,[[],text,check.state==='limit'?'':check.reason||'']);
    found.get(key)[0].push(name);
  }
  return [...found.values()];
}
function refusedSwitch(provider,readiness){
  const problems=partProblems(PROVIDER_PARTS.filter(([part])=>part!=='admin').map(([part,name])=>[name,readiness[part]]));
  return [`${PROVIDER_LABELS[provider]} is not ready, so nothing was changed.`,
    ...problems.map(([names,text,reason])=>sentence(`${joinNames(names)}: ${text}`)+(reason?' '+sentence(reason):''))].join(' ');
}
function renderProviderSwitch(){
  const section=$('provider-switch'),routing=modelPanel?.routing,parts=routing?.instance;
  section.hidden=!parts||!!modelEnv||!!state.restricted;
  if(section.hidden)return;
  const choices=$('provider-switch-choices'),lines=$('provider-parts'),notes=$('provider-switch-notes');
  const used=new Set(PROVIDER_PARTS.map(([part])=>parts[part]).filter(Boolean)),all=used.size===1?[...used][0]:null;
  choices.replaceChildren();lines.replaceChildren();notes.replaceChildren();
  for(const [provider,label] of Object.entries(PROVIDER_LABELS)){
    const busy=switchingTo===provider;
    const b=addChoice(choices,modelButton((all===provider?'✓ ':'')+label,`${label} for everything`,all===provider,
      ()=>{if(!modelSaving&&!modelOpening&&all!==provider)switchProvider(provider);}),'switch-'+provider);
    // The tapped button keeps the focus while its provider is checked.
    if(busy){b.disabled=false;b.setAttribute('aria-disabled','true');b.setAttribute('aria-busy','true');}
  }
  $('provider-switch-error').textContent=switchError;
  const note=text=>notes.append(element('p',text)),entries=[];
  if(switchingTo)note(`Checking ${PROVIDER_LABELS[switchingTo]} before switching…`);
  for(const [part,name] of PROVIDER_PARTS){
    const provider=parts[part];
    if(!provider)continue; // No Admin line where the emergency agent does not exist.
    checkReadiness(provider);
    const checks=providerReadiness[provider],check=checks?.[part],line=element('dd');
    line.dataset.state=!checks?'checking':check?.ready?'ready':'problem';
    line.textContent=`${PROVIDER_LABELS[provider]||provider} · ${checks?partState(check):'checking…'}`;
    line.dataset.part=part;lines.append(element('dt',name),line);entries.push([name,check]);
  }
  if(modelPanel.locked){
    const own=routing.effective||{};
    note(`${modelPanel.repo_name} is locked to its own model settings, so this switch does not change it: Manager ${
      PROVIDER_LABELS[own.manager]}, Workers ${PROVIDER_LABELS[own.worker]}.`);
  }
  if(routing.manager_harness)note(`The ${routing.manager_harness} harness always runs its manager on ${PROVIDER_LABELS[parts.manager]}.`);
  if(!all)note('Parts use different providers. Choose one to move everything.');
  for(const [names,,reason] of partProblems(entries))if(reason)note(`${joinNames(names)}: ${reason}`); // As sent: it can end in a command to copy.
  for(const provider of used)if(providerReadiness[provider]?.failed)
    note(`${PROVIDER_LABELS[provider]} could not be checked: ${sentence(providerReadiness[provider].failed)} Reopen this window to check again.`);
}
function switchProvider(provider){
  const project=modelPanel.project_id,revision=modelPanel.routing.revision;
  if(typeof clearUsage==='function')clearUsage();
  switchingTo=provider;switchError='';modelPending++;modelSaving=true;
  $('model-save-status').textContent=`Checking ${PROVIDER_LABELS[provider]}`;renderModels();
  const reload=async()=>{
    modelPanel=await api(modelURL(project));
    if(project===state.project)setProviderIcon(modelPanel.provider,true);
    else if(typeof setUsageProvider==='function')setUsageProvider(null,true);
  };
  return orderModelIntent(async()=>{
    const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),45000);
    try{
      const saved=await api('/api/model-settings/default-provider',
        {method:'PUT',body:JSON.stringify({provider,revision,everything:true}),signal:controller.signal});
      providerReadiness={[provider]:saved.readiness};
      await reload();modelSelectionError=null;$('model-error').textContent='';
      $('model-save-status').textContent=`Everything now uses ${PROVIDER_LABELS[provider]}`;
    }catch(error){
      if(error.readiness)providerReadiness[provider]=error.readiness;
      switchError=error.readiness?refusedSwitch(provider,error.readiness):'The switch was not confirmed: '+sentence(error.message);
      $('model-save-status').textContent='Provider not switched';
      if(!modelDialog.open)notice(switchError);
      // A refused switch leaves the saved choice in force, so messages keep going out once the settings are read again.
      try{await reload();}
      catch{modelSelectionError=switchError+' Saved settings could not be refreshed; reopen settings when connected.';
        $('model-error').textContent=modelSelectionError;notice(modelSelectionError);}
    }finally{clearTimeout(timeout);switchingTo=null;modelPending--;modelSaving=modelPending>0;if(modelPanel)renderModels();}
  });
}
// Display only: hidden providers' manager, worker and favorite rows are not drawn; saved choices never change.
function shownProviders(){const hidden=modelPanel?.provider_visibility?.hidden||[];return ['codex','claude'].filter(p=>!hidden.includes(p));}
function renderProviderVisibility(){
  const row=$('provider-visibility'),shown=shownProviders();row.replaceChildren();
  for(const provider of ['codex','claude']){
    const on=shown.includes(provider);
    const b=modelButton('',`Show ${PROVIDER_LABELS[provider]} models`,on,()=>toggleProviderVisibility(provider),!modelPanel||(on&&shown.length===1));
    b.dataset.choice=`show-${provider}`;b.dataset.provider=provider;b.innerHTML=PROVIDER_LOGOS[provider];
    b.title=`${PROVIDER_LABELS[provider]} models are ${on?'shown; tap to hide':'hidden; tap to show'}. This does not switch providers.`;row.append(b);
  }
}
async function toggleProviderVisibility(provider){
  const visibility=modelPanel.provider_visibility??={hidden:[]},before=visibility.hidden||[];
  const hidden=before.includes(provider)?before.filter(p=>p!==provider):[...before,provider];
  if(hidden.length>=2)return;
  visibility.hidden=hidden;renderModels();
  try{Object.assign(visibility,await api('/api/model-picker/providers',{method:'PUT',body:JSON.stringify({hidden})}));}
  catch(error){visibility.hidden=before;notice('Provider display could not be saved: '+error.message);}
  if(modelPanel?.provider_visibility===visibility)renderModels();
}
function setProviderIcon(provider,forceUsage=false){
  if(!PROVIDER_LOGOS[provider])return;
  if(typeof setUsageProvider==='function')setUsageProvider(provider,forceUsage);
  const b=$('model-settings-button');b.innerHTML=PROVIDER_LOGOS[provider];b.dataset.provider=provider;
  b.setAttribute('aria-label',`Manager and worker settings, ${PROVIDER_NAMES[provider]} manager selected`);b.title=`${PROVIDER_NAMES[provider]} settings`;
}
function modelButton(text,label,selected,run,disabled=false){
  const b=element('button',text);b.type='button';b.setAttribute('aria-label',label);b.setAttribute('aria-pressed',String(selected));b.disabled=disabled||modelSaving||modelOpening;b.onclick=run;return b;
}
function modelMutation(run){
  const project=modelPanel.project_id;
  if(typeof clearUsage==='function')clearUsage();
  modelPending++;modelSaving=true;$('model-save-status').textContent='Saving settings';
  modelDialog.querySelectorAll('button[data-choice]').forEach(b=>b.disabled=true);
  return orderModelIntent(async()=>{
    try{
      await run();modelSelectionError=null;$('model-error').textContent='';$('model-save-status').textContent='Settings saved';if(project===state.project){setProviderIcon(modelPanel.provider,true);}else if(typeof setUsageProvider==='function')setUsageProvider(null,true);
    }catch(error){
      modelSelectionError='Model selection could not be confirmed: '+error.message;
      $('model-error').textContent=modelSelectionError;$('model-save-status').textContent='Selection not confirmed';notice(modelSelectionError);
      try{modelPanel=await api(modelURL(project));if(project===state.project){setProviderIcon(modelPanel.provider,true);}else if(typeof setUsageProvider==='function')setUsageProvider(null,true);}
      catch{notice(modelSelectionError+' Saved settings could not be refreshed; reopen settings when connected.');}
    }finally{modelPending--;modelSaving=modelPending>0;if(modelPanel)renderModels();}
  });
}
function recallManagerFavorite(slot){
  if(modelSaving||modelOpening||!modelPanel.favorites[slot]?.available)return;
  modelDialog.close();modelOpener?.focus({preventScroll:true}); // Close and restore focus in this click turn, before starting network work.
  const project=modelPanel.project_id;
  modelMutation(async()=>{const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),15000);try{modelPanel=await api(`/api/manager-favorites/${slot}/recall`+modelWriteScope(project),{method:'POST',signal:controller.signal});}finally{clearTimeout(timeout);}});
}
async function changeModels(change){
  const project=modelPanel.project_id;
  return modelMutation(async()=>{
    const next=structuredClone(modelPanel.settings);change(next);
    await api('/api/model-settings'+modelWriteScope(project),{method:'PUT',body:JSON.stringify(next)});
    modelPanel=await api(modelURL(project));
  });
}

function toggleRepoLock(){
  const project=modelPanel.project_id,revision=modelPanel.settings.revision,locked=!modelPanel.locked;
  return modelMutation(async()=>{modelPanel=await api(`/api/projects/${encodeURIComponent(project)}/model-lock`,
    {method:'PUT',body:JSON.stringify({revision,locked})});});
}
function providerOf(model){return /^claude-|^(Haiku|Sonnet|Opus)$/.test(model)?'claude':'codex';}
function modelRow(label){const row=element('div',undefined,'model-choice-row');row.setAttribute('role','group');row.setAttribute('aria-label',label);return row;}
function addChoice(row,b,key){b.dataset.choice=key;row.append(b);return b;}
function addModel(row,m,label,selected,run,disabled,key){
  const b=addChoice(row,modelButton(m.name,label,selected,run,disabled),key);b.classList.add('model-family');
}
function addEffort(row,e,label,selected,run,disabled,key){
  const b=addChoice(row,modelButton(titleLevel(e),label,selected,run,disabled),key);b.classList.add('effort-choice');
}
function selectModel(pair,m){pair.model=m.model;if(!m.levels.includes(pair.effort))pair.effort=m.levels[0];}
const PICKER_LEVELS=['low','medium','high'];
function isAutomatic(worker){return worker?.mode==='automatic';}
// The saved worker provider, also from older payloads (an exact pair or a pool) that predate Automatic tiers.
function workerProvider(worker){
  if(PROVIDER_NAMES[worker?.provider])return worker.provider;
  return typeof worker?.model==='string'?providerOf(worker.model):null;
}
const sentence=text=>String(text).trim().replace(/[.\s]*$/,'.');
function workerNote(panel,provider){
  const label=PROVIDER_LABELS[provider]||provider,info=panel.providers?.[provider];
  if(!info?.tiers?.length)return sentence(`${label} is not available for workers: ${info?.error||'no worker models are installed'}`);
  const ready=panel===modelPanel?providerReadiness[provider]?.worker:null;
  if(ready&&ready.ready===false)return sentence(`${label} is not ready for workers: ${ready.reason||'not signed in'}`);
  return '';
}
function renderWorkers(panel=modelPanel,change=changeModels){
  const container=$('worker-choices'),worker=panel.settings?.worker||{},selected=workerProvider(worker);
  // The emergency agent exists only on this unrestricted application, never on the registered instances.
  const shared=!state.restricted&&panel===modelPanel;
  container.replaceChildren(element('div',shared?'Workers and emergency agent: Automatic':'Automatic — manager chooses per task','worker-summary'));
  const current=isAutomatic(worker)&&typeof worker.favor_savings==='boolean'&&selected;
  if(current&&panel===modelPanel)checkReadiness(selected);
  const shown=panel.shownProviders||shownProviders();
  const providers=['codex','claude'].filter(p=>panel.providers?.[p]&&shown.includes(p));
  // Hidden rows stay hidden, but the owner still learns where workers run and can switch from here.
  if(current&&!providers.includes(selected))container.append(element('p',
    `Workers use ${PROVIDER_LABELS[selected]} (hidden above). ${workerNote(panel,selected)}`.trim(),'harness-description worker-note'));
  const pick=provider=>change(c=>{c.worker={mode:'automatic',provider,favor_savings:current?worker.favor_savings:false};});
  if(!current)container.append(element('p',selected
    ?`The saved worker setting is from an older version (${PROVIDER_LABELS[selected]}). Choose a provider to save it as Automatic.`
    :'No worker provider is saved. Choose one.','harness-description worker-note'));
  const row=modelRow('Worker preferences');
  for(const provider of providers){
    const tiers=panel.providers[provider].tiers||[];
    if(current&&provider===selected){
      const list=element('div',undefined,'worker-tiers');
      for(const tier of tiers)list.append(element('span',tier.name+' · '+tier.model));
      if(!tiers.length)list.textContent=PROVIDER_NAMES[provider]+' catalog unavailable';
      container.append(list);
      const note=workerNote(panel,provider);
      if(note)container.append(element('p',note,'harness-description worker-note'));
      addChoice(row,modelButton('Favor savings','Favor savings',worker.favor_savings,
        ()=>change(c=>{c.worker={mode:'automatic',provider,favor_savings:!worker.favor_savings};})), 'worker-favor-savings');
    }else{
      const label=provider==='claude'?'Use Claude':'Use Codex';
      addChoice(row,modelButton(label,label,false,()=>pick(provider),!tiers.length),'worker-'+provider+'-provider');
    }
  }
  container.append(row);
}
function renderManager(panel=modelPanel,change=changeModels){
  const container=$('manager-choices');container.replaceChildren();
  // An Opus-only manager harness (Admin, Browser): the Manager picker offers Opus alone, with any effort.
  const lock=panel.manager_lock,pair=lock?lock.pair:panel.settings.manager;
  if(lock)container.append(element('p',`The ${lock.harness} harness runs only on Opus.`,'harness-description'));
  const providers=panel.shownProviders||shownProviders();
  for(const provider of lock?['claude']:providers){
    const info=panel.providers?.[provider];
    if(!info)continue;
    let choices=lock?lock.choices:info.choices;
    // The retained 5.5 Opus may be present for a favorite or saved selection. Represent the
    // current selection with the Opus button, preserving its exact model and effort in its title and actions.
    if(provider==='claude'&&!lock){
      const retained=choices.find(m=>m.model==='claude-opus-5-5'&&m.name!=='Opus');
      if(retained)choices=choices.filter(m=>m!==retained).map(m=>
        m.name==='Opus'&&pair?.model===retained.model?{...retained,name:'Opus'}:m);
    }
    const name=PROVIDER_NAMES[provider];
    const card=element('div',undefined,'provider-card');card.dataset.provider=provider;
    const models=modelRow(`Manager ${name} model`),levels=modelRow(`Manager ${name} effort`);
    const selected=choices.find(m=>m.model===pair?.model);
    for(const m of choices){
      addModel(models,m,`Manager ${m.name}`,pair?.model===m.model,
        ()=>change(c=>{c.manager={...pair};selectModel(c.manager,m);}),!m.levels.length,`manager-${m.name}`);
      models.lastElementChild.title=m.model;
    }
    for(const e of [...PICKER_LEVELS,...(selected?.levels||[]).filter(e=>!PICKER_LEVELS.includes(e))]){
      addEffort(levels,e,`Manager ${name} ${titleLevel(e)}`,!!selected&&pair.effort===e,
        ()=>change(c=>{if(lock)c.manager={...pair};c.manager.effort=e;}),!selected?.levels?.includes(e),`manager-${provider}-${e}`);
    }
    const logo=modelButton('',`Manager ${name}`,false,null,true);
    logo.classList.add('provider-logo');logo.innerHTML=PROVIDER_LOGOS[provider];logo.title=name;
    logo.removeAttribute('aria-pressed');
    addChoice(card,logo,`manager-${provider}-provider`);
    if(!panel.name&&info.error)card.append(element('p',info.error,'harness-description provider-error'));
    card.prepend(models,levels);container.append(card);
  }
}
function renderModelEnvironments(){
  const select=$('model-environment');select.hidden=!!state.restricted||!(modelEnvs?.length>1);
  if(select.hidden)return;
  select.replaceChildren();
  for(const env of modelEnvs){const option=element('option',env.name);option.value=env.main?'':env.name;select.append(option);}
  select.value=modelEnv;
}
function renderEnvironmentModels(){
  const panel=modelEnvPanel,error=$('model-environment-error');
  error.textContent=modelEnvError;error.hidden=!modelEnvError;
  $('favorites-section').hidden=true;$('repo-lock-separator').hidden=true;$('repo-lock-container').replaceChildren();
  if(!panel){for(const id of ['manager-choices','worker-choices'])$(id).replaceChildren();
    if(!modelEnvError)$('worker-choices').append(element('p',`Loading ${modelEnv} settings…`,'harness-description'));
    else for(const id of ['manager-choices','worker-choices'])$(id).append(element('p','Unavailable: settings cannot be changed until it is reachable.','harness-description'));
    return;}
  renderManager(panel,changeEnvironmentModels);
  renderWorkers(panel,changeEnvironmentModels);
}
// Scripts older than the server must not interpret its settings payload: the owner reloads first.
function renderStaleModels(){
  clearModels();$('provider-visibility').replaceChildren();$('model-environment').hidden=true;
  $('favorites-section').hidden=true;$('repo-lock-separator').hidden=true;
  const container=$('manager-choices');
  container.append(element('p','Bot Boss was updated while this page was open. Reload to see and change the settings.','harness-description stale-build-note'));
  const reload=addChoice(container,modelButton('Reload','Reload Bot Boss',false,()=>location.reload()),'stale-reload');
  reload.removeAttribute('aria-pressed');reload.disabled=false;
}
function renderModels(){
  const focused=modelDialog.contains(document.activeElement)?document.activeElement.dataset.choice:null;
  if(state.staleBuild){renderStaleModels();return;}
  renderModelEnvironments();renderProviderVisibility();renderProviderSwitch();
  if(modelEnv){renderEnvironmentModels();if(focused)modelDialog.querySelector(`[data-choice="${focused}"]`)?.focus({preventScroll:true});return;}
  $('model-environment-error').hidden=true;$('favorites-section').hidden=false;$('repo-lock-separator').hidden=false;
  if(!modelPanel||modelPanel.project_id!==state.project){clearModels();return;}
  renderManager();
  renderWorkers();
  const repo=$('repo-lock-container');repo.replaceChildren();
  const toggle=modelButton(modelPanel.repo_name,`Repository settings: ${modelPanel.repo_name}`,modelPanel.locked,
    toggleRepoLock,!modelPanel.project_id);
  toggle.dataset.choice='repo-lock';toggle.title=modelPanel.locked?'Repository settings ON':'Repository settings OFF; edits change global settings';repo.append(toggle);
  const favorites=$('manager-favorites');favorites.replaceChildren();
  const managerPair=modelPanel.settings.manager||{},canInsert=Object.values(modelPanel.providers||{}).some(v=>(v.choices||[]).some(m=>m.model===managerPair.model&&m.levels?.includes(managerPair.effort)));
  for(let slot=0;slot<2;slot++){
    const item=modelPanel.favorites?.[slot],row=element('div',undefined,'favorite-row');
    if(item&&!shownProviders().includes(item.provider))continue;
    const insert=addChoice(row,modelButton('Insert',`Insert current Manager into favorite ${slot+1}`,false,
      ()=>modelMutation(async()=>{modelPanel.favorites=await api(`/api/manager-favorites/${slot}`+modelScope(modelPanel.project_id),{method:'PUT'});}),!canInsert),`favorite-insert-${slot}`);
    insert.removeAttribute('aria-pressed');
    const matching=!!item?.available&&item.pair.model===managerPair.model&&item.pair.effort===managerPair.effort;
    const entry=addChoice(row,modelButton('',item?`Recall Manager favorite ${slot+1}`:`Empty Manager favorite ${slot+1}`,matching,
      ()=>recallManagerFavorite(slot),!item?.available),`favorite-recall-${slot}`);
    entry.classList.add('favorite-entry');
    if(item){
      const label=element('span',undefined,'favorite-label');
      label.append(element('span',titleLevel(item.pair.effort),'favorite-effort'));
      const model=modelPanel.providers[item.provider]?.choices.find(m=>m.model===item.pair.model);
      label.append(element('span',model?.name||item.pair.model));
      if(!item.available)label.append(element('span','Unavailable','favorite-effort'));
      entry.append(label);
      const logo=element('span',undefined,'favorite-logo');logo.innerHTML=PROVIDER_LOGOS[item.provider]||'';entry.append(logo);
    }else entry.append(element('span','Empty','favorite-effort'));
    favorites.append(row);
  }
  if(focused)modelDialog.querySelector(`[data-choice="${focused}"]`)?.focus({preventScroll:true});
}
async function changeEnvironmentModels(change){
  if(modelSaving||modelOpening||!modelEnvPanel)return;
  const env=modelEnv,panel=modelEnvPanel,next=structuredClone(panel.settings);change(next);modelSaving=true;
  const query='/api/instance-model-settings?name='+encodeURIComponent(env);
  $('model-save-status').textContent=`Saving ${env} settings`;renderModels();
  return orderModelIntent(async()=>{try{
    const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),15000);
    let confirmed;
    try{confirmed=await api(query,{method:'PUT',body:JSON.stringify(next),signal:controller.signal});}
    finally{clearTimeout(timeout);}
    if(modelEnvPanel===panel){modelEnvPanel=confirmed;modelEnvError='';}
    $('model-error').textContent='';$('model-save-status').textContent=`${env} settings saved`;
  }catch(error){
    const message=`${env}: model settings could not be confirmed: ${error.message}`;
    $('model-error').textContent=message;$('model-save-status').textContent='Selection not confirmed';notice(message);
    try{const fresh=await api(query);if(modelEnvPanel===panel)modelEnvPanel=fresh;}
    catch(reload){if(modelEnvPanel===panel){modelEnvPanel=null;modelEnvError=`${env} is unreachable: ${reload.message}`;}}
  }finally{modelSaving=false;renderModels();}});
}
async function loadModelEnvironments(){
  if(state.restricted)return;
  try{modelEnvs=(await api('/api/environments')).environments;}catch{modelEnvs=[{name:'Main',main:true}];}
  if(!modelEnvs.some(env=>(env.main?'':env.name)===modelEnv)){modelEnv='';modelEnvPanel=null;modelEnvError='';}
}
async function loadEnvironmentModels(){
  const env=modelEnv,version=++modelEnvVersion;modelEnvPanel=null;modelEnvError='';$('model-error').textContent='';
  if(!env){renderModels();return;}
  $('model-save-status').textContent=`Loading ${env} settings`;renderModels();
  try{
    const panel=await api('/api/instance-model-settings?name='+encodeURIComponent(env));
    if(version!==modelEnvVersion||env!==modelEnv)return;
    modelEnvPanel=panel;$('model-save-status').textContent=`${env} settings loaded`;
  }catch(error){if(version!==modelEnvVersion||env!==modelEnv)return;modelEnvError=`${env} is unreachable: ${error.message}`;$('model-save-status').textContent=`${env} is unreachable`;}
  renderModels();
}
$('model-environment').onchange=()=>{modelEnv=$('model-environment').value;loadEnvironmentModels();};
function titleLevel(value){return value[0].toUpperCase()+value.slice(1);}
async function openModels(event){
  const project=state.project;
  if(!modelSaving){providerReadiness={};switchError='';}
  const version=++modelOpenVersion;modelOpening=true;
  modelOpener=event?.currentTarget||$('model-settings-button');closeChatMenu();closeProjectMenu();
  if(modelPanel?.project_id===project)renderModels();
  else clearModels();
  $('model-error').textContent=modelSelectionError||'';
  $('model-save-status').textContent=modelSaving?'Saving settings':'Loading settings';
  if(!modelDialog.open)modelDialog.showModal();modelDialog.scrollTop=0;$('model-close').focus({preventScroll:true});
  // The environment list and the selected instance's settings load beside Main's own panel.
  loadModelEnvironments().then(()=>{if(version!==modelOpenVersion||!modelDialog.open)return;if(modelEnv)loadEnvironmentModels();else renderModels();});
  try{
    await orderModelIntent(async()=>{
      const panel=await api(modelURL(project));
      if(version!==modelOpenVersion||!modelDialog.open||project!==state.project)return;
      modelPanel=panel;setProviderIcon(panel.provider);modelOpening=false;renderModels();
    });
  }catch(error){
    if(version===modelOpenVersion){modelPanel=null;clearModels();$('model-save-status').textContent='Settings unavailable';}
    throw error;
  }finally{if(version===modelOpenVersion){modelOpening=false;if(modelPanel)renderModels();}}
}
$('model-settings-button').onclick=action(openModels);
$('load-models').onclick=action(openModels);
$('model-close').onclick=()=>modelDialog.close();
modelDialog.addEventListener('close',()=>{if(modelDialog.open)return;modelOpenVersion++;modelOpening=false;modelOpener?.focus({preventScroll:true});});
modelDialog.addEventListener('click',event=>{if(event.target===modelDialog){const r=modelDialog.getBoundingClientRect();if(event.clientX<r.left||event.clientX>r.right||event.clientY<r.top||event.clientY>r.bottom)modelDialog.close();}});
modelDialog.addEventListener('keydown',event=>{
  if(event.key==='Tab'){
    const buttons=[...modelDialog.querySelectorAll('select:not([hidden]),button:not(:disabled)')].filter(e=>e.getClientRects().length),first=buttons[0],last=buttons.at(-1);
    if(event.shiftKey&&document.activeElement===first){event.preventDefault();last.focus();}
    else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first.focus();}
  }
  if(['ArrowRight','ArrowLeft','ArrowDown','ArrowUp','Home','End'].includes(event.key)&&document.activeElement.matches('[data-choice]')){
    const group=document.activeElement.parentElement,buttons=[...group.querySelectorAll('button:not(:disabled)')],index=buttons.indexOf(document.activeElement);
    if(!buttons.length)return;event.preventDefault();
    const next=event.key==='Home'?0:event.key==='End'?buttons.length-1:(index+(event.key==='ArrowLeft'||event.key==='ArrowUp'?-1:1)+buttons.length)%buttons.length;
    buttons[next].focus();
  }
});
