'use strict';

const byId = id => document.getElementById(id);
const batchesUrl = '/api/share-inbox/batches';
const query = new URLSearchParams(location.search);
// This window was opened to share, so its link into the app stays on this machine (app.js noteLaunch).
try { sessionStorage.setItem('linko-launched', '1'); } catch {}
const batchKey = query.get('batch');
const batchId = /^[a-f0-9-]{36}$/.test(batchKey || '') ? batchKey : null;
const errors = new Map([
  ['worker', 'Android share is unavailable. Open Bot Boss online in Chrome, then share the files again.'],
  ['read', 'Chrome could not read the shared files. Try sharing fewer or smaller files.'],
  ['invalid', 'Share one or more nonempty files from Gallery or Files.'],
  ['count', 'Share between 1 and 16 files at a time.'],
  ['name', 'A filename is unsupported. Rename the file and share it again.'],
  ['size', 'Share up to 1 GiB per file and 2 GiB at a time.'],
  ['quota', 'Too many files are staged on this phone. Remove a staged share or finish uploading it, then share again.'],
  ['storage', 'Chrome could not save these files on this phone. Free up space or share fewer files.'],
]);
let auth;
let current;

byId('host').textContent = location.host;
byId('back').hidden = !batchId && !query.has('error');

function status(message, type) {
  const line = byId('status');
  line.textContent = message;
  line.toggleAttribute('data-error', type === 'error');
  line.toggleAttribute('data-complete', type === 'complete');
}

function readableSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  const unit = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), 3);
  return (bytes / 1024 ** unit).toLocaleString(undefined, {maximumFractionDigits: 1})
    + ' ' + ['B', 'KiB', 'MiB', 'GiB'][unit];
}

class ShareError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function api(path, {method = 'GET', type, body} = {}) {
  const headers = {};
  if (type) headers['Content-Type'] = type;
  if (method !== 'GET' && auth?.csrf) headers['X-CSRF-Token'] = auth.csrf;
  let response;
  let result;
  try {
    response = await fetch(path, {
      method, headers, body, cache: 'no-store', credentials: 'same-origin',
      signal: AbortSignal.timeout(45_000),
    });
    result = await response.json();
  } catch {
    if (!response || response.ok) throw new ShareError('Connection interrupted. Check your connection and try again.', 0);
  }
  if (response.ok) return result;
  const detail = typeof result?.detail === 'string' ? result.detail : 'Request failed (' + response.status + ').';
  throw new ShareError(detail, response.status);
}

function inboxUrl(record, path = '', offset) {
  const params = new URLSearchParams({conversation_id: record.destination.conversationId});
  if (record.destination.projectId) params.set('project_id', record.destination.projectId);
  if (offset !== undefined) params.set('offset', offset);
  return batchesUrl + path + '?' + params;
}

function promptLogin() {
  auth = null;
  byId('batch').hidden = byId('batches').hidden = true;
  byId('sign-in').hidden = false;
  status('Sign in to this instance to continue your share.');
}

async function readAuth() {
  auth = await api('/api/auth-status');
  byId('version').textContent = auth.version;
  if (auth.setup_required) {
    status('Set up this instance in Bot Boss, then return here to continue.');
    byId('refresh').hidden = false;
    return false;
  }
  if (!auth.authenticated) {
    promptLogin();
    return false;
  }
  byId('sign-in').hidden = true;
  return true;
}

async function exclusive(work) {
  if (!navigator.locks) throw new ShareError('Open this instance in Chrome over HTTPS to continue.');
  return navigator.locks.request('linko-share:' + batchId, {ifAvailable: true}, lock => {
    if (!lock) throw new ShareError('This share is open in another window. Close that window or check again.');
    return work();
  });
}

async function prepare(record) {
  // Remember the project from the first opening, including when the session has expired.
  if (!Object.hasOwn(record, 'requestedProject')) {
    let project;
    try { project = localStorage.getItem('linko-open-project'); } catch {}
    record.requestedProject = project && project !== 'all' ? project : null;
    await shareStore.save(record);
  }
  if (!await readAuth()) return false;
  if (!record.destination) {
    const project = auth.office ? null : record.requestedProject;
    const params = new URLSearchParams();
    if (project) params.set('project_id', project);
    const {conversation} = await api('/api/history?' + params);
    const projectId = conversation.project_id;
    let label = 'All Projects';
    if (projectId) {
      const {project: destination} = await api('/api/projects/' + encodeURIComponent(projectId));
      if (destination.visible === false || destination.status === 'removed') {
        throw new ShareError('This project is unavailable. Open the intended chat and share the files again.', 404);
      }
      label = destination.display_name || destination.name;
    }
    record.destination = {projectId, conversationId: conversation.id, label};
    await shareStore.save(record);
  }
  return true;
}

function progress(record, receipt) {
  const committed = receipt?.files.reduce((sum, file) => sum + file.offset, 0) || 0;
  byId('transfer').hidden = !receipt;
  byId('progress').max = record.size;
  byId('progress').value = committed;
  byId('bytes').textContent = readableSize(committed) + ' of ' + readableSize(record.size) + ' received';
}

function showBatch(record) {
  const list = byId('files');
  list.replaceChildren();
  for (const file of record.manifest) {
    const item = document.createElement('li');
    const name = document.createElement('bdi');
    const size = document.createElement('span');
    name.textContent = file.name;
    size.className = 'size';
    size.textContent = readableSize(file.size);
    item.append(name, size);
    list.append(item);
  }
  byId('destination').textContent = record.destination?.label || 'Unavailable';
  byId('batch').hidden = false;
  progress(record, record.receipt);
  const received = record.receipt?.status === 'received';
  byId('upload').hidden = received || !record.destination;
  byId('upload').textContent = record.started ? 'Resume upload' : 'Upload files';
  byId('discard').textContent = received ? 'Clear from this list' : 'Remove from phone';
  if (received) status('Upload complete. This chat’s inbox received the files.', 'complete');
  else if (record.started) status('Upload paused. Resume to check what the server received.');
  else status('Ready to upload. Check the destination below.');
}

async function showList(intakeError) {
  const records = await shareStore.list();
  const list = byId('batches');
  list.replaceChildren();
  for (const record of records.sort((a, b) => b.updated - a.updated)) {
    const item = document.createElement('li');
    const link = document.createElement('a');
    const details = document.createElement('span');
    link.href = '/share?batch=' + encodeURIComponent(record.id);
    link.textContent = record.manifest[0].name;
    link.dir = 'auto';
    details.className = 'size';
    const state = record.receipt?.status === 'received' ? 'Received' : 'On this phone';
    details.textContent = state + ' · ' + record.manifest.length + (record.manifest.length === 1 ? ' file' : ' files')
      + ' · ' + readableSize(record.size);
    item.append(link, details);
    list.append(item);
  }
  list.hidden = !records.length;
  if (intakeError) status(intakeError, 'error');
  else status(records.length ? 'Open a share to see its status or resume.' : 'Share files from Android to this installed app.');
}

async function load() {
  byId('refresh').hidden = true;
  try {
    if (batchId) {
      await exclusive(async () => {
        current = await shareStore.get(batchId);
        if (!current) {
          status('This share is no longer on this phone. Share the files again if needed.', 'error');
          byId('batch').hidden = true;
          return;
        }
        if (!await prepare(current)) return;
        showBatch(current);
        if (current.receipt?.status === 'uploading') {
          const pathname = '/' + current.receipt.id;
          await saveReceipt(current, await api(inboxUrl(current, pathname)));
          showBatch(current);
        }
      });
    } else {
      const intakeError = errors.get(query.get('error'));
      if (intakeError) status(intakeError, 'error');
      if (!await readAuth()) {
        if (intakeError) status(intakeError, 'error');
        return;
      }
      await showList(intakeError);
    }
  } catch (error) {
    if (error.status === 401) promptLogin();
    else {
      if (auth?.authenticated && current && !current.destination) showBatch(current);
      status(error instanceof ShareError ? error.message : 'Chrome could not open local share storage.', 'error');
      byId('refresh').hidden = false;
    }
  }
}

async function saveReceipt(record, receipt) {
  record.receipt = receipt;
  await shareStore.save(record, receipt.status === 'received');
  progress(record, receipt);
}

async function transfer(record) {
  const files = await shareStore.files(record.id);
  if (!files) throw new ShareError('The originals are no longer on this phone. Share the files again.');
  record.started = true;
  await shareStore.save(record);
  status('Checking the upload…');
  const receipt = record.receipt
    ? await api(inboxUrl(record, '/' + record.receipt.id))
    : await api(inboxUrl(record), {
      method: 'POST', type: 'application/json',
      body: JSON.stringify({request_id: record.id, files: record.manifest}),
    });
  await saveReceipt(record, receipt);
  if (receipt.status === 'received') return;

  status('Uploading. Keep this screen open.');
  const chunkBytes = Number(document.querySelector('main').dataset.chunkBytes);
  const path = '/' + receipt.id;
  for (let index = 0; index < files.length; index++) {
    const file = receipt.files[index];
    let offset = file.offset;
    const filePath = path + '/files/' + file.id;
    while (offset < file.size) {
      const response = await api(inboxUrl(record, filePath, offset), {
        method: 'PUT', type: 'application/octet-stream',
        body: files[index].slice(offset, offset + chunkBytes),
      });
      offset = response.files[index].offset;
      const complete = response.status === 'received';
      if (complete || Date.now() - record.updated >= 60_000) await saveReceipt(record, response);
      else progress(record, response);
      if (complete) return;
    }
  }
}

byId('sign-in').onsubmit = async event => {
  event.preventDefault();
  const button = event.currentTarget.querySelector('button');
  button.disabled = true;
  try {
    await api('/api/login', {
      method: 'POST', type: 'application/json',
      body: JSON.stringify({username: byId('username').value, password: byId('password').value}),
    });
    byId('password').value = '';
    await load();
  } catch (error) {
    status(error.message, 'error');
  } finally {
    button.disabled = false;
  }
};

byId('refresh').onclick = load;
byId('upload').onclick = async () => {
  const upload = byId('upload');
  upload.disabled = byId('discard').disabled = true;
  try {
    await exclusive(async () => {
      current = await shareStore.get(batchId);
      if (!current) throw new ShareError('This share is no longer on this phone.');
      if (!await readAuth()) return;
      if (current.receipt?.status !== 'received') await transfer(current);
      showBatch(current);
    });
  } catch (error) {
    if (error.status === 401) promptLogin();
    else {
      upload.textContent = 'Retry upload';
      const message = {
        404: 'This batch or chat is unavailable. Open the intended chat and share the files again.',
        409: 'The upload changed on the server. Retry to check the latest saved progress.',
        429: 'The inbox is busy. Wait a moment, then retry.',
      }[error.status];
      status(message || (error instanceof ShareError ? error.message : 'Could not save upload progress on this phone.'), 'error');
    }
  } finally {
    upload.disabled = byId('discard').disabled = false;
  }
};

byId('discard').onclick = async () => {
  if (current?.receipt?.status !== 'received' && !confirm('Remove the staged files from this phone?')) return;
  try {
    await exclusive(() => shareStore.discard(batchId));
    location.replace('/share');
  } catch (error) {
    status(error instanceof ShareError ? error.message : 'Could not remove this share from the phone.', 'error');
  }
};

load();
