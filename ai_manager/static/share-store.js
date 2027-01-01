'use strict';

const shareStore = (() => {
  let opening;
  const expired = record => Date.now() - record.updated >= 24 * 60 * 60 * 1000;
  function open() {
    if (!opening) opening = new Promise((resolve, reject) => {
      const request = indexedDB.open('linko-share-inbox', 1);
      request.onupgradeneeded = () => {
        request.result.createObjectStore('shares', {keyPath: 'id'});
        request.result.createObjectStore('originals');
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => {
        opening = undefined;
        reject(request.error);
      };
    });
    return opening;
  }

  async function use(mode, work) {
    const database = await open();
    return new Promise((resolve, reject) => {
      const tx = database.transaction(['shares', 'originals'], mode, {
        durability: mode === 'readwrite' ? 'strict' : 'default',
      });
      let result;
      tx.oncomplete = () => resolve(result);
      tx.onabort = () => reject(tx.error || new Error('Local share storage is unavailable.'));
      work(tx.objectStore('shares'), tx.objectStore('originals'), value => { result = value; });
    });
  }

  function read(store, key) {
    return use('readonly', (shares, originals, done) => {
      const request = (store === 'shares' ? shares : originals).get(key);
      request.onsuccess = () => done(request.result);
    });
  }

  function remove(shares, originals, id) {
    shares.delete(id);
    originals.delete(id);
  }

  function prune(records, shares, originals) {
    return records.filter(record => {
      if (!expired(record)) return true;
      remove(shares, originals, record.id);
      return false;
    });
  }

  return {
    get: async id => {
      const record = await read('shares', id);
      return record && !expired(record) ? record : undefined;
    },
    files: id => read('originals', id),
    list: () => use('readwrite', (shares, originals, done) => {
      const request = shares.getAll();
      request.onsuccess = () => done(prune(request.result, shares, originals));
    }),
    save: (record, received = false) => use('readwrite', (shares, originals) => {
      record.updated = Date.now();
      shares.put(record);
      if (received) originals.delete(record.id);
    }),
    discard: id => use('readwrite', (shares, originals) => remove(shares, originals, id)),
    stage: (record, files, limits) => use('readwrite', (shares, originals, done) => {
      const request = shares.getAll();
      request.onsuccess = () => {
        const records = prune(request.result, shares, originals);
        const pending = records.filter(item => item.receipt?.status !== 'received');
        const used = pending.reduce((bytes, item) => bytes + item.size, 0);
        if (pending.length >= limits.pendingBatches || used + record.size > limits.localBytes) {
          done(false);
          return;
        }
        if (records.length >= limits.retainedBatches) {
          const oldest = records.filter(item => item.receipt?.status === 'received')
            .sort((a, b) => a.updated - b.updated)[0];
          remove(shares, originals, oldest.id);
        }
        shares.add(record);
        originals.add(files, record.id);
        done(true);
      };
    }),
  };
})();
