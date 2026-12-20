'use strict';
let modelPanel=null,modelSaving=false,modelOpener=null,modelPending=0,modelOpenVersion=0,modelOpening=false;
// Environment selector (Main only): '' is Main; any other value is a registered instance edited through
// /api/instance-model-settings. modelEnvPanel is that instance's {settings, providers}; modelEnvError says it is unreachable.
let modelEnv='',modelEnvs=null,modelEnvPanel=null,modelEnvError='',modelEnvVersion=0;
const modelDialog=$('model-dialog');
function modelScope(project){return project?'?project_id='+encodeURIComponent(project):'';}
function modelWriteScope(project=modelPanel.project_id){return modelScope(project)+(project?'&':'?')+'locked='+modelPanel.locked;}
function modelURL(project=modelPanel?.project_id){return '/api/model-settings'+modelScope(project);}
let repairManualDraft=false;
function clearModels(){$('repair-settings').hidden=true;for(const id of ['manager-choices','worker-choices','worker-mode','manager-favorites','repo-lock-container'])$(id).replaceChildren();}
const PROVIDER_LOGOS={
  codex:'<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" focusable="false"><path d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z"/></svg>',
  claude:'<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" focusable="false"><path d="M17.3041 3.541h-3.6718l6.696 16.918H24Zm-10.6082 0L0 20.459h3.7442l1.3693-3.5527h7.0052l1.3693 3.5528h3.7442L10.5363 3.5409Zm-.3712 10.2232 2.2914-5.9456 2.2914 5.9456Z"/></svg>'};
const PROVIDER_NAMES={codex:'OpenAI',claude:'Anthropic'};
const PROVIDER_LABELS={codex:'ChatGPT',claude:'Claude'};
// Display only: hidden providers' manager, worker and favorite rows are not drawn; saved choices never change.
function shownProviders(){const hidden=modelPanel?.provider_visibility?.hidden||[];return ['codex','claude'].filter(p=>!hidden.includes(p));}
function renderProviderVisibility(){
  const row=$('provider-visibility'),shown=shownProviders();row.replaceChildren();
  for(const provider of ['codex','claude']){
    const on=shown.includes(provider);
    const b=modelButton('',`Show ${PROVIDER_LABELS[provider]}`,on,()=>toggleProviderVisibility(provider),!modelPanel||(on&&shown.length===1));
    b.dataset.choice=`show-${provider}`;b.dataset.provider=provider;b.innerHTML=PROVIDER_LOGOS[provider];
    b.title=on?`${PROVIDER_LABELS[provider]} shown; tap to hide`:`${PROVIDER_LABELS[provider]} hidden; tap to show`;row.append(b);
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
const changeWorker=changeModels;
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
function isCodexWorker(worker){return isAutomatic(worker)&&worker.provider==='codex'&&typeof worker.favor_savings==='boolean';}
function codexWorker(){return {mode:'automatic',provider:'codex',favor_savings:false};}
function newPool(panel,provider){
  // The API puts the three newest family choices first; retained extras never opt themselves in.
  const choices=panel.providers[provider].choices.slice(0,3).filter(m=>m.levels.length);
  return {mode:'automatic',provider,allowed_models:choices.map(m=>m.model),allowed_efforts:[...new Set(choices.flatMap(m=>m.levels))]};
}
function togglePool(pool,key,value){
  const values=pool[key],index=values.indexOf(value);
  if(index<0)values.push(value);else if(values.length>1)values.splice(index,1);
}
const modelEfforts=choices=>[...new Set([...PICKER_LEVELS,...choices.flatMap(m=>m.levels)])];
function renderMode(mode=$('worker-mode'),settings=modelPanel.settings,change=changeWorker,label='Worker',prefix='worker',panel=modelPanel,role='worker'){
  const automatic=isAutomatic(settings[role]),providers=panel.shownProviders||shownProviders();
  const selectedProvider=settings[role]?.model?providerOf(settings[role].model):null;
  const provider=role==='worker'?providerOf(settings.worker?.model):
    selectedProvider&&providers.includes(selectedProvider)&&panel.providers[selectedProvider].choices.some(m=>m.levels.length)
      ?selectedProvider:providers.find(p=>panel.providers[p].choices.some(m=>m.levels.length));
  mode.replaceChildren();
  if(role==='worker'&&isCodexWorker(settings.worker))return;
  for(const value of ['manual','automatic']){
    const selected=automatic===(value==='automatic');
    const b=addChoice(mode,modelButton(titleLevel(value),`${label} ${titleLevel(value)}`,selected,()=>{
      if(selected)return;
      if(role==='repair'&&value==='manual'&&!panel.restorableManual){
        repairManualDraft=true;renderModels();return;
      }
      if(role==='repair'&&value==='automatic'&&repairManualDraft){repairManualDraft=false;renderModels();return;}
      change(c=>{c[role]=value==='automatic'?newPool(panel,provider):c.manual;});
    },value==='automatic'&&!provider),`${prefix}-${value}`);
    b.classList.add('effort-choice');
  }
}
function renderPair(container,role,label,panel=modelPanel,change=role==='worker'?changeWorker:changeModels,prefix=role){
  container.replaceChildren();
  // An Opus-only manager harness (Admin, Browser): the Manager picker offers Opus alone, with any effort.
  const lock=role==='manager'?panel.manager_lock:null;
  const pair=lock?lock.pair:panel.settings[role],automatic=role!=='manager'&&isAutomatic(pair);
  if(lock)container.append(element('p',`The ${lock.harness} harness runs only on Opus.`,'harness-description'));
  const providers=panel.shownProviders||shownProviders();
  for(const provider of lock?['claude']:providers){
    if(role==='worker'&&provider==='codex'){
      const card=element('div',undefined,'provider-card codex-worker');card.dataset.provider=provider;
      const row=modelRow('Codex worker');
      if(isCodexWorker(pair)){
        row.append(element('span','Automatic'));
        addChoice(row,modelButton('Favor savings','Favor savings',pair.favor_savings,
          ()=>change(c=>{c.worker.favor_savings=!c.worker.favor_savings;})), 'worker-favor-savings');
      }else{
        addChoice(row,modelButton('Automatic','Use Codex Automatic',false,
          ()=>change(c=>{c.worker=codexWorker();})), 'worker-codex-automatic');
      }
      const logo=element('span',undefined,'provider-logo');logo.innerHTML=PROVIDER_LOGOS.codex;logo.title='OpenAI';
      card.append(row,logo);
      if(!panel.providers.codex.efforts.length){
        card.append(element('p','Codex catalog unavailable','harness-description'));
      }
      container.append(card);
      continue;
    }
    if(role==='worker'&&isCodexWorker(pair)){
      const row=modelRow('Claude worker');row.classList.add('worker-provider-switch');
      addChoice(row,modelButton('Use Claude','Use Claude',false,()=>change(c=>{c.worker=newPool(panel,provider);}),
        !panel.providers[provider].choices.some(m=>m.levels.length)), 'worker-claude-provider');
      container.append(row);
      continue;
    }
    const {efforts}=panel.providers[provider],active=automatic&&pair.provider===provider;
    const choices=lock?lock.choices:[...panel.providers[provider].choices];
    if(role==='repair'&&active){
      for(const model of pair.allowed_models){
        if(!choices.some(m=>m.model===model))choices.push({model,name:model,levels:[]});
      }
    }
    const card=element('div',undefined,'provider-card');card.dataset.provider=provider;
    card.classList.toggle('automatic-pool',active);
    const models=modelRow(`${label} ${PROVIDER_NAMES[provider]} model`),levels=modelRow(`${label} ${PROVIDER_NAMES[provider]} effort`);
    const selected=choices.find(m=>m.model===pair?.model);
    for(const m of choices){
      const lit=automatic?active&&pair.allowed_models.includes(m.model):pair?.model===m.model;
      addModel(models,m,`${label} ${m.name}`,lit,
        ()=>change(c=>{if(automatic)togglePool(c[role],'allowed_models',m.model);else{c[role]={...pair};selectModel(c[role],m);}}),
        automatic?(!active||(!m.levels.length&&!lit)||(lit&&pair.allowed_models.length===1)):!m.levels.length,`${prefix}-${m.name}`);
    }
    const all=automatic?[...new Set([...modelEfforts(choices),...efforts,...(active?pair.allowed_efforts:[])])]:[...PICKER_LEVELS,...(selected?.levels||[]).filter(e=>!PICKER_LEVELS.includes(e))];
    for(const e of all){
      const lit=automatic?active&&pair.allowed_efforts.includes(e):!!selected&&pair.effort===e;
      addEffort(levels,e,`${label} ${PROVIDER_NAMES[provider]} ${titleLevel(e)}`,lit,
        ()=>change(c=>{if(automatic)togglePool(c[role],'allowed_efforts',e);else{if(lock)c[role]={...pair};c[role].effort=e;}}),
        automatic?(!active||(!lit&&!efforts.includes(e))||(lit&&pair.allowed_efforts.length===1)):!selected?.levels.includes(e),`${prefix}-${provider}-${e}`);
    }
    const logo=modelButton('',`${label} ${PROVIDER_NAMES[provider]}${automatic?' automatic pool':''}`,active,
      ()=>{if(automatic&&!active)change(c=>{c[role]=newPool(panel,provider);});},!automatic||!choices.some(m=>m.levels.length));
    logo.classList.add('provider-logo');logo.innerHTML=PROVIDER_LOGOS[provider];
    logo.title=automatic?`${PROVIDER_NAMES[provider]} automatic pool`:`${PROVIDER_NAMES[provider]}`;
    if(!automatic)logo.removeAttribute('aria-pressed');
    addChoice(card,logo,`${prefix}-${provider}-provider`);
    card.prepend(models,levels);
    if(role==='manager'&&!panel.name&&panel.providers[provider].error){
      card.append(element('p',panel.providers[provider].error,'harness-description provider-error'));
    }
    container.append(card);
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
  $('repair-settings').hidden=true;$('favorites-section').hidden=true;$('repo-lock-separator').hidden=true;$('repo-lock-container').replaceChildren();
  if(!panel){for(const id of ['manager-choices','worker-choices','worker-mode'])$(id).replaceChildren();
    if(!modelEnvError)$('worker-choices').append(element('p',`Loading ${modelEnv} settings…`,'harness-description'));
    else for(const id of ['manager-choices','worker-choices'])$(id).append(element('p','Unavailable: settings cannot be changed until it is reachable.','harness-description'));
    return;}
  renderPair($('manager-choices'),'manager','Manager',panel,changeEnvironmentModels);
  renderPair($('worker-choices'),'worker','Worker',panel,changeEnvironmentModels);
  renderMode($('worker-mode'),panel.settings,changeEnvironmentModels,'Worker','worker',panel);
}
function renderRepairModels(){
  const source=modelPanel.privileged_administration;
  // Older instance payloads may predate capability reporting; do not infer permission to save.
  const repair=source&&{...source,supported_providers:Array.isArray(source.supported_providers)?source.supported_providers:[]};
  $('repair-settings').hidden=!repair;
  if(!repair)return;
  const {selection,manual,revision}=repair.settings;
  const selectedProvider=selection?(isAutomatic(selection)?selection.provider:providerOf(selection.model)):null;
  const visible=shownProviders().filter(p=>repair.supported_providers.includes(p));
  const shown=repair.supported_providers.filter(p=>visible.includes(p)||p===selectedProvider);
  const manualProvider=manual&&providerOf(manual.model);
  const restorableManual=repair.supported_providers.includes(manualProvider)&&repair.providers[manualProvider].choices
    .some(m=>m.model===manual.model&&m.levels.includes(manual.effort));
  const panel={...repair,shownProviders:shown.length?shown:repair.supported_providers,restorableManual,
    settings:{repair:repairManualDraft?null:selection,manual}};
  const change=update=>modelMutation(async()=>{
    const next=structuredClone(panel.settings);update(next);
    const saved=await api('/api/privileged-administration/models',{method:'PUT',body:JSON.stringify({revision,selection:next.repair})});
    repairManualDraft=false;
    modelPanel.privileged_administration.settings=saved;
  });
  renderMode($('repair-mode'),panel.settings,change,'Privileged Administration','repair',panel,'repair');
  const container=$('repair-choices');
  renderPair(container,'repair','Privileged Administration',panel,change);
  const available=selection&&(isAutomatic(selection)
    ? selection.allowed_models.every(model=>panel.providers[selectedProvider].choices.some(m=>m.model===model&&m.levels.length))
      &&selection.allowed_efforts.every(e=>panel.providers[selectedProvider].efforts.includes(e))
      &&panel.providers[selectedProvider].choices.some(m=>selection.allowed_models.includes(m.model)
        &&m.levels.some(e=>selection.allowed_efforts.includes(e)))
    : panel.providers[selectedProvider].choices.some(m=>m.model===selection.model&&m.levels.includes(selection.effort)));
  if(repairManualDraft||!selection){
    container.append(element('p','Choose a model to save Manual mode.','harness-description'));
  }else if(!available||!repair.supported_providers.includes(selectedProvider)){
    const saved=isAutomatic(selection)?selection.allowed_models.join(', '):`${selection.model} · ${titleLevel(selection.effort)}`;
    container.append(element('p',`Unavailable selection: ${saved}`,'harness-description'));
  }
}
function renderModels(){
  const focused=modelDialog.contains(document.activeElement)?document.activeElement.dataset.choice:null;
  renderModelEnvironments();renderProviderVisibility();
  if(modelEnv){renderEnvironmentModels();if(focused)modelDialog.querySelector(`[data-choice="${focused}"]`)?.focus({preventScroll:true});return;}
  $('model-environment-error').hidden=true;$('favorites-section').hidden=false;$('repo-lock-separator').hidden=false;
  if(!modelPanel||modelPanel.project_id!==state.project){clearModels();return;}
  renderPair($('manager-choices'),'manager','Manager');
  renderPair($('worker-choices'),'worker','Worker');
  const repo=$('repo-lock-container');repo.replaceChildren();
  const toggle=modelButton(modelPanel.repo_name,`Repository settings: ${modelPanel.repo_name}`,modelPanel.locked,
    toggleRepoLock,!modelPanel.project_id);
  toggle.dataset.choice='repo-lock';toggle.title=modelPanel.locked?'Repository settings ON':'Repository settings OFF; edits change global settings';repo.append(toggle);
  renderMode();
  renderRepairModels();
  const favorites=$('manager-favorites');favorites.replaceChildren();
  const managerPair=modelPanel.settings.manager,canInsert=Object.values(modelPanel.providers).some(v=>v.choices.some(m=>m.model===managerPair.model&&m.levels.includes(managerPair.effort)));
  for(let slot=0;slot<2;slot++){
    const item=modelPanel.favorites[slot],row=element('div',undefined,'favorite-row');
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
  repairManualDraft=false;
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
