'use strict';
// This worker handles only the Android multipart navigation. It never caches pages or calls the inbox API.
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));

function shareRedirect(query) {
  return Response.redirect(new URL('/share?' + query, self.location.origin), 303);
}

async function stageShare(request) {
  if (!request.headers.get('Content-Type')?.toLowerCase().startsWith('multipart/form-data;')) {
    return shareRedirect('error=invalid');
  }

  let files;
  try {
    files = (await request.formData()).getAll('files');
  } catch {
    return shareRedirect('error=read');
  }
  if (!files.length || files.length > shareLimits.batchFiles) return shareRedirect('error=count');

  let size = 0;
  const manifest = [];
  for (const file of files) {
    if (!(file instanceof File) || !file.size) return shareRedirect('error=invalid');
    const name = file.name;
    if (!name.trim() || [...name].length > 180 || name === '.' || name === '..' || /[/\\\p{Cc}\p{Cf}\p{Cs}]/u.test(name)) {
      return shareRedirect('error=name');
    }
    const mime = /^[a-z0-9][a-z0-9!#$&^_.+-]*\/[a-z0-9][a-z0-9!#$&^_.+-]*$/.test(file.type)
      && file.type.length <= 127 ? file.type : 'application/octet-stream';
    size += file.size;
    if (file.size > shareLimits.fileBytes || size > shareLimits.batchBytes) return shareRedirect('error=size');
    manifest.push({name, size: file.size, mime});
  }

  const id = crypto.randomUUID();
  const record = {id, manifest, size, updated: Date.now()};
  try {
    if (!await shareStore.stage(record, files, shareLimits)) return shareRedirect('error=quota');
  } catch {
    return shareRedirect('error=storage');
  }
  return shareRedirect('batch=' + id);
}

self.addEventListener('fetch', event => {
  const {request} = event;
  if (request.method === 'POST' && request.mode === 'navigate' &&
      request.url === new URL('/share-target', self.location.origin).href) {
    event.respondWith(stageShare(request));
  }
});
