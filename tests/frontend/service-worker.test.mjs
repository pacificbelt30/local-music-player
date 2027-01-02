import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {runInNewContext} from 'node:vm';

const source = await readFile(new URL('../../frontend/sw.js', import.meta.url), 'utf8');
function worker(fetch) {
  const handlers = new Map();
  const deleted = [];
  const installed = [];
  const lookups = [];
  const origin = 'https://music.home.arpa';
  const context = {
    self: {location: {origin}, addEventListener: (name, handler) => handlers.set(name, handler), skipWaiting() {}, clients: {claim() {}}},
    URL, Request, Response, JSON, fetch,
    caches: {
      open: async () => ({addAll: async requests => installed.push(...requests), put: async () => {}}),
      keys: async () => ['lmp-v18', 'lmp-v19', 'lmp-v20', 'lmp-v21', 'lmp-v22', 'other-app'],
      delete: async key => deleted.push(key),
      match: async (_, options) => { lookups.push(options?.cacheName); },
    },
  };
  runInNewContext(source, context);
  return {handlers, deleted, installed, lookups};
}

test('offline API returns a failure status, never an empty successful payload', async () => {
  const {handlers} = worker(async () => {throw new Error('offline');});
  let response;
  handlers.get('fetch')({request: new Request('http://localhost/api/v1/youtube/syncs'), respondWith: promise => response = promise});
  const result = await response;
  assert.equal(result.status, 503);
  assert.ok((await result.json()).detail);
});

test('API response and upstream failure statuses are preserved', async () => {
  const {handlers} = worker(async () => new Response(JSON.stringify({detail: 'upstream unavailable'}), {status: 502}));
  let response;
  handlers.get('fetch')({request: new Request('http://localhost/api/v1/youtube/playlists'), respondWith: promise => response = promise});
  assert.equal((await response).status, 502);
});

test('install downloads fresh shell files even when the old build is in the HTTP cache', async () => {
  const {handlers, installed} = worker();
  let installation;
  handlers.get('install')({waitUntil: promise => installation = promise});
  await installation;
  for (const request of installed) assert.equal(request.cache, 'reload', request.url);
  const paths = installed.map(request => new URL(request.url).pathname);
  for (const path of ['/', '/js/app.js', '/css/app.css']) assert.ok(paths.includes(path));
});

test('activation removes previous player shells and keeps the current and unrelated caches', async () => {
  const {handlers, deleted} = worker();
  let activation;
  handlers.get('activate')({waitUntil: promise => activation = promise});
  await activation;
  assert.deepEqual(deleted, ['lmp-v18', 'lmp-v19', 'lmp-v20', 'lmp-v21']);
});

test('the player fetches shell assets from its own active cache only', async () => {
  const {handlers, lookups} = worker(async () => new Response('fresh'));
  let response;
  handlers.get('fetch')({request: new Request('https://music.home.arpa/'), respondWith: promise => response = promise});
  assert.equal(await (await response).text(), 'fresh');
  assert.deepEqual(lookups, ['lmp-v22']);
});

test('the shell cache includes the new workspace workflow module',()=>{
  assert.match(source,/"\/js\/workspace\.js"/);
});

test('the cached shell contains the entry point and lazy-loading and track-page modules',()=>{
  for(const name of ['app.js','sync-tracks.js','panel-lifecycle.js','redownload.js'])assert.ok(source.includes('/js/'+name));
});
