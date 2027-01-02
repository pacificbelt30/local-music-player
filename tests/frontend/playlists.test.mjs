import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {JSDOM} from 'jsdom';
import {initNavigation} from '../../frontend/js/navigation.js';

const html = await readFile(new URL('../../frontend/index.html', import.meta.url), 'utf8');
let moduleId = 0;
const originalGlobals = Object.fromEntries(['window', 'document', 'location', 'history', 'fetch', 'alert', 'confirm', 'CustomEvent'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => {resolve = yes; reject = no;});
  return {promise, resolve, reject};
}
async function until(condition) {
  for (let attempt = 0; attempt < 100; attempt++) {
    if (condition()) return;
    await new Promise(resolve => setImmediate(resolve));
  }
  assert.ok(condition(), 'UI did not reach the expected state');
}
const playlist = (id = 'PL1') => ({playlist_id: id, title: 'Playlist ' + id, item_count: 2, privacy_status: 'public', total_duration_secs: 120});
const sync = (id = 1, playlistId = 'PL1') => ({id, playlist_id: playlistId, playlist_name: 'Playlist ' + playlistId, source_type: 'api', audio_format: 'mp3', audio_quality: '192', enabled: true, track_count: 2, downloaded_count: 1, last_synced: null, last_error: 'server error'});
const track = (id = 10) => ({id, title: 'Song ' + id, artist: 'Artist', status: 'failed', error_message: 'track error', duration_secs: 60});

async function setup(t, options = {}) {
  const dom = new JSDOM(html, {url: 'http://localhost/', pretendToBeVisual:true});
  for (const key of ['window', 'document', 'location', 'history', 'CustomEvent']) {
    Object.defineProperty(globalThis, key, {value: dom.window[key], configurable: true, writable: true});
  }
  const state = {playlists: options.playlists || [playlist()], syncs: options.syncs || [sync()], calls: [], handlers: new Map(), alerts: []};
  if (options.livePolling) {
    Object.defineProperty(dom.window.document, 'hidden', {value:false, configurable:true});
    dom.window.setInterval = callback => {state.poll = callback;return 1;};
    dom.window.clearInterval = () => {};
  }
  globalThis.alert = message => state.alerts.push(message);
  globalThis.confirm = () => true;
  globalThis.fetch = async (path, opts = {}) => {
    const method = opts.method || 'GET';
    const parsed=new URL(path,'http://localhost');
    const paged=parsed.pathname.endsWith('/tracks/page');
    const key = `${method} ${paged ? parsed.pathname : path}`;
    const body = opts.body ? JSON.parse(opts.body) : null;
    state.calls.push({key, body});
    let value;
    if (state.handlers.has(key)) value = await state.handlers.get(key)(body);
    else if (path.endsWith('/youtube/auth/status')) value = options.authStatus || {authenticated: true};
    else if (path.endsWith('/youtube/playlists?include_durations=false')) value = state.playlists;
    else if (path.endsWith('/youtube/syncs') && method === 'GET') value = state.syncs;
    else if (paged) value = [track()];
    else if (/\/syncs\/\d+$/.test(path) && method === 'PATCH') {
      const id = Number(path.split('/').at(-1));
      state.syncs = state.syncs.map(s => s.id === id ? {...s, ...body} : s);
      value = state.syncs.find(s => s.id === id);
    } else if (path.endsWith('/youtube/syncs') && method === 'POST') {
      value = {...sync(2), source_type: body.source_type || 'api', audio_format: body.audio_format};
      state.syncs = [...state.syncs, value];
    } else if (method === 'DELETE') {
      const id = Number(path.match(/\/syncs\/(\d+)/)?.[1]);
      state.syncs = state.syncs.filter(s => s.id !== id);
      return new Response(null, {status: 204});
    } else value = {};
    if(paged&&Array.isArray(value))value={items:value,total:value.length,offset:Number(parsed.searchParams.get('offset')||0),limit:50};
    return value instanceof Response ? value : new Response(JSON.stringify(value), {status: 200, headers: {'Content-Type': 'application/json'}});
  };
  t.after(() => {
    dom.window.close();
    for (const [key, descriptor] of Object.entries(originalGlobals)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  });
  const {initPlaylists} = await import(new URL(`../../frontend/js/playlists.js?test=${++moduleId}`, import.meta.url));
  // Match app.js so the initial route is set before playlist polling subscribes.
  if (options.navigation) initNavigation();
  initPlaylists();
  dom.window.document.getElementById("sync-add-panel").open=true;
  await until(() => (options.authStatus?.authenticated === false ? document.querySelector('#yt-connect-btn') : document.querySelector('.yt-pl-item')) && (state.syncs.length ? document.querySelector('.yt-sync-card') : document.querySelector('#yt-sync-list .empty-state')));
  state.doc = dom.window.document;
  state.count = key => state.calls.filter(call => call.key === key).length;
  return state;
}

async function expandDetails(state) {
  const card = state.doc.querySelector('.yt-sync-card');
  card.querySelector('.yt-sync-detail-btn').click();
  card.querySelector('.yt-tracks-toggle').click();
  await until(() => card.querySelector('.yt-track-item'));
  card.querySelector('.yt-sync-error-detail-btn').click();
  card.querySelector('.yt-track-error-btn').click();
  return {card, tracks: card.querySelector('.yt-sync-tracks'), track: card.querySelector('.yt-track-item')};
}

test('pause and resume update only the card, preserving tracks, errors, scroll and account rows', async t => {
  const state = await setup(t);
  const {card, tracks, track: trackRow} = await expandDetails(state);
  const accountRow = state.doc.querySelector('.yt-pl-item');
  const toggle = card.querySelector('.yt-sync-toggle-btn');
  const readCount = state.count('GET /api/v1/youtube/playlists?include_durations=false');
  tracks.scrollTop = 53;
  toggle.click();
  await until(() => toggle.textContent === '再開');
  assert.equal(state.doc.querySelector('.yt-sync-card'), card);
  assert.equal(card.querySelector('.yt-sync-tracks'), tracks);
  assert.equal(card.querySelector('.yt-track-item'), trackRow);
  assert.equal(tracks.style.display, '');
  assert.equal(tracks.scrollTop, 53);
  assert.equal(card.querySelector('.yt-sync-error-detail').style.display, '');
  assert.equal(card.querySelector('.yt-track-error-text').style.display, '');
  assert.equal(state.doc.querySelector('.yt-pl-item'), accountRow);
  assert.equal(state.count('GET /api/v1/youtube/playlists?include_durations=false'), readCount);
  toggle.click();
  await until(() => toggle.textContent === '一時停止');
  assert.equal(state.count('PATCH /api/v1/youtube/syncs/1'), 2);
});

test('adding another format does not refetch or erase account playlists', async t => {
  const state = await setup(t);
  const {card, tracks} = await expandDetails(state);
  const account = state.doc.querySelector('.yt-pl-item');
  const button = account.querySelector('.yt-add-sync-btn');
  const readCount = state.count('GET /api/v1/youtube/playlists?include_durations=false');
  const pending = deferred();
  state.handlers.set('POST /api/v1/youtube/syncs', async () => {
    await pending.promise;
    const result = {...sync(2), source_type: 'url', audio_format: 'm4a'};
    state.syncs.push(result);
    return result;
  });
  button.click();
  state.doc.getElementById('yt-sync-format').value = 'm4a';
  state.doc.getElementById('yt-sync-confirm-btn').click();
  assert.equal(state.doc.querySelector('.yt-pl-item'), account);
  assert.equal(button.textContent, '追加中…');
  pending.resolve();
  await until(() => state.doc.querySelectorAll('.yt-sync-card').length === 2 && !button.disabled);
  assert.equal(state.count('GET /api/v1/youtube/playlists?include_durations=false'), readCount);
  assert.equal(state.doc.querySelector('.yt-pl-item'), account);
  assert.equal(state.doc.querySelector('[data-sync-id="1"]'), card);
  assert.equal(card.querySelector('.yt-sync-tracks'), tracks);
  assert.equal(tracks.style.display, '');
  assert.equal(button.textContent, '+ 別形式で同期');
});

test('slow sync refresh preserves DOM, expanded tracks and keyboard focus before and after response', async t => {
  const state = await setup(t);
  const {card, tracks} = await expandDetails(state);
  const toggle = card.querySelector('.yt-sync-toggle-btn');
  toggle.focus();
  const pending = deferred();
  state.handlers.set('GET /api/v1/youtube/syncs', () => pending.promise);
  state.doc.getElementById('yt-refresh-syncs-btn').click();
  assert.equal(state.doc.querySelector('.yt-sync-card'), card);
  assert.equal(state.doc.activeElement, toggle);
  pending.resolve([{...sync(), downloaded_count: 2}]);
  await until(() => card.querySelector('.yt-sync-progress').textContent.includes('2/2'));
  assert.equal(state.doc.activeElement, toggle);
  assert.equal(card.querySelector('.yt-sync-tracks'), tracks);
  assert.equal(tracks.style.display, '');
});

test('failed sync refresh preserves cards and retry succeeds without replacing controls', async t => {
  const state = await setup(t);
  const {card, tracks} = await expandDetails(state);
  state.handlers.set('GET /api/v1/youtube/syncs', () => {throw new Error('offline');});
  state.doc.getElementById('yt-refresh-syncs-btn').click();
  await until(() => state.doc.getElementById('yt-sync-list-status').textContent.includes('offline'));
  assert.equal(state.doc.querySelector('.yt-sync-card'), card);
  assert.equal(tracks.style.display, '');
  state.handlers.delete('GET /api/v1/youtube/syncs');
  state.doc.getElementById('yt-refresh-syncs-btn').click();
  await until(() => !state.doc.getElementById('yt-sync-list-status').textContent);
  assert.equal(state.doc.querySelector('.yt-sync-card'), card);
});

test('slow and failed account refresh retain rows, scroll position and focus', async t => {
  const state = await setup(t);
  const row = state.doc.querySelector('.yt-pl-item');
  const list = state.doc.getElementById('yt-account-playlists');
  const button = row.querySelector('.yt-add-sync-btn');
  list.scrollTop = 88;
  button.focus();
  const pending = deferred();
  state.handlers.set('GET /api/v1/youtube/playlists?include_durations=false', () => pending.promise);
  state.doc.getElementById('yt-refresh-account-btn').click();
  assert.equal(state.doc.querySelector('.yt-pl-item'), row);
  pending.reject(new Error('account offline'));
  await until(() => state.doc.getElementById('yt-account-status').textContent.includes('account offline'));
  assert.equal(state.doc.querySelector('.yt-pl-item'), row);
  assert.equal(list.scrollTop, 88);
  assert.equal(state.doc.activeElement, button);
});

test('account refresh updates titles in place without losing focus', async t => {
  const state = await setup(t);
  const row = state.doc.querySelector('.yt-pl-item');
  const button = row.querySelector('.yt-add-sync-btn');
  button.focus();
  state.playlists = [{...playlist(), title: 'Renamed playlist'}];
  state.doc.getElementById('yt-refresh-account-btn').click();
  await until(() => row.querySelector('.yt-pl-title').textContent === 'Renamed playlist');
  assert.equal(state.doc.querySelector('.yt-pl-item'), row);
  assert.equal(state.doc.activeElement, button);
  assert.equal(button.dataset.name, 'Renamed playlist');
});

test('stale sync read cannot undo a saved pause', async t => {
  const state = await setup(t);
  const card = state.doc.querySelector('.yt-sync-card');
  const toggle = card.querySelector('.yt-sync-toggle-btn');
  const stale = deferred();
  state.handlers.set('GET /api/v1/youtube/syncs', () => stale.promise);
  state.doc.getElementById('yt-refresh-syncs-btn').click();
  toggle.click();
  await until(() => toggle.textContent === '再開');
  stale.resolve([sync()]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(toggle.dataset.enabled, 'false');
  assert.equal(toggle.textContent, '再開');
});

test('stale sync read cannot resurrect a deleted card or its sync badge', async t => {
  const state = await setup(t);
  const stale = deferred();
  state.handlers.set('GET /api/v1/youtube/syncs', () => stale.promise);
  state.doc.getElementById('yt-refresh-syncs-btn').click();
  state.doc.querySelector('.yt-sync-delete-btn').click();
  await until(() => !state.doc.querySelector('.yt-sync-card'));
  stale.resolve([sync()]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(state.doc.querySelector('.yt-sync-card'), null);
  assert.equal(state.doc.querySelector('.yt-add-sync-btn').textContent, '+ 同期追加');
});

test('failed pause leaves the prior state and restores the button', async t => {
  const state = await setup(t);
  const {card, tracks} = await expandDetails(state);
  const toggle = card.querySelector('.yt-sync-toggle-btn');
  state.handlers.set('PATCH /api/v1/youtube/syncs/1', () => new Response(JSON.stringify({detail: 'save failed'}), {status: 500}));
  toggle.click();
  await until(() => card.querySelector('.yt-sync-action-status').textContent.includes('save failed'));
  assert.equal(toggle.dataset.enabled, 'true');
  assert.equal(toggle.textContent, '一時停止');
  assert.equal(toggle.disabled, false);
  assert.equal(tracks.style.display, '');
});

test('failed addition keeps account rows and restores the original button label', async t => {
  const state = await setup(t);
  const row = state.doc.querySelector('.yt-pl-item');
  const button = row.querySelector('.yt-add-sync-btn');
  state.handlers.set('POST /api/v1/youtube/syncs', () => new Response(JSON.stringify({detail: 'duplicate format'}), {status: 409}));
  button.click();
  state.doc.querySelector('input[name="yt-sync-method"][value="api"]').checked = true;
  state.doc.getElementById('yt-sync-confirm-btn').click();
  await until(() => !button.disabled);
  assert.equal(button.textContent, '+ 別形式で同期');
  assert.equal(state.doc.querySelector('.yt-pl-item'), row);
  assert.match(state.doc.getElementById('yt-account-status').textContent, /duplicate format/);
  assert.equal(state.count('GET /api/v1/youtube/playlists?include_durations=false'), 1);
});

test('successful privacy switch updates the cached badge without refetching playlists', async t => {
  const state = await setup(t, {playlists: [{...playlist(), privacy_status: 'private'}]});
  const row = state.doc.querySelector('.yt-pl-item');
  const button = row.querySelector('.yt-add-sync-btn');
  button.click();
  state.doc.querySelector('input[name="yt-sync-method"][value="url-switch"]').checked = true;
  state.doc.getElementById('yt-sync-confirm-btn').click();
  await until(() => !button.disabled);
  assert.equal(button.dataset.privacy, 'unlisted');
  assert.match(row.querySelector('.yt-pl-meta-row').textContent, /限定公開/);
  assert.equal(state.count('GET /api/v1/youtube/playlists?include_durations=false'), 1);
});

test('two account refreshes cannot apply an older response last', async t => {
  const state = await setup(t);
  const older = deferred(), newer = deferred();
  let request = 0;
  state.handlers.set('GET /api/v1/youtube/playlists?include_durations=false', () => (++request === 1 ? older.promise : newer.promise));
  state.doc.getElementById('yt-refresh-account-btn').click();
  state.doc.getElementById('yt-refresh-account-btn').click();
  newer.resolve([{...playlist(), title: 'Newer title'}]);
  await until(() => state.doc.querySelector('.yt-pl-title').textContent === 'Newer title');
  older.resolve([{...playlist(), title: 'Older title'}]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(state.doc.querySelector('.yt-pl-title').textContent, 'Newer title');
});

test('malformed offline payload does not clear cached account or sync lists', async t => {
  const state = await setup(t);
  const row = state.doc.querySelector('.yt-pl-item');
  const card = state.doc.querySelector('.yt-sync-card');
  state.handlers.set('GET /api/v1/youtube/playlists?include_durations=false', () => ({}));
  state.handlers.set('GET /api/v1/youtube/syncs', () => ({}));
  state.doc.getElementById('yt-refresh-account-btn').click();
  state.doc.getElementById('yt-refresh-syncs-btn').click();
  await until(() => state.doc.getElementById('yt-account-status').classList.contains('error-msg') && state.doc.getElementById('yt-sync-list-status').classList.contains('error-msg'));
  assert.equal(state.doc.querySelector('.yt-pl-item'), row);
  assert.equal(state.doc.querySelector('.yt-sync-card'), card);
});

test('refresh binds each action only once', async t => {
  const state = await setup(t);
  for (let i = 0; i < 3; i++) {
    state.doc.getElementById('yt-refresh-syncs-btn').click();
    await until(() => !state.doc.getElementById('yt-sync-list').hasAttribute('aria-busy'));
  }
  state.doc.querySelector('.yt-sync-toggle-btn').click();
  await until(() => state.doc.querySelector('.yt-sync-toggle-btn').textContent === '再開');
  assert.equal(state.count('PATCH /api/v1/youtube/syncs/1'), 1);
});

test('URL-based addition keeps the existing sync and account cards visible', async t => {
  const state = await setup(t);
  const {card, tracks} = await expandDetails(state);
  const account = state.doc.querySelector('.yt-pl-item');
  const pending = deferred();
  state.handlers.set('POST /api/v1/youtube/syncs', async () => {
    await pending.promise;
    const result = {...sync(2, 'PL2'), source_type: 'url'};
    state.syncs.push(result);
    return result;
  });
  state.doc.getElementById('yt-playlist-url-input').value = 'https://www.youtube.com/playlist?list=PL2';
  state.doc.getElementById('yt-add-url-btn').click();
  assert.equal(state.doc.querySelector('.yt-sync-card'), card);
  pending.resolve();
  await until(() => state.doc.querySelectorAll('.yt-sync-card').length === 2 && !state.doc.getElementById('yt-add-url-btn').disabled);
  assert.equal(state.doc.querySelector('[data-sync-id="1"]'), card);
  assert.equal(card.querySelector('.yt-sync-tracks'), tracks);
  assert.equal(state.doc.querySelector('.yt-pl-item'), account);
  assert.equal(state.count('GET /api/v1/youtube/playlists?include_durations=false'), 1);
});

test('manual sync completion refresh keeps expanded tracks and disclosures', async t => {
  const state = await setup(t);
  const {card, tracks} = await expandDetails(state);
  t.mock.timers.enable({apis: ['setTimeout']});
  const button = card.querySelector('.yt-sync-now-btn');
  button.click();
  await until(() => button.textContent === 'キュー登録済み');
  state.syncs = [{...sync(), downloaded_count: 2}];
  t.mock.timers.tick(3000);
  await until(() => card.querySelector('.yt-sync-progress').textContent.includes('2/2'));
  assert.equal(state.doc.querySelector('.yt-sync-card'), card);
  assert.equal(card.querySelector('.yt-sync-tracks'), tracks);
  assert.equal(tracks.style.display, '');
  assert.equal(card.querySelector('.yt-sync-error-detail').style.display, '');
  assert.equal(state.count('GET /api/v1/youtube/playlists?include_durations=false'), 1);
});

test('track refresh failure retains previously loaded rows and their error details', async t => {
  const state = await setup(t);
  const {card, tracks, track: row} = await expandDetails(state);
  const pending = deferred();
  state.handlers.set('GET /api/v1/youtube/syncs/1/tracks/page', () => pending.promise);
  card.querySelector('.yt-tracks-toggle').click();
  card.querySelector('.yt-tracks-toggle').click();
  assert.equal(tracks.querySelector('.yt-track-item'), row);
  pending.reject(new Error('tracks offline'));
  await until(() => tracks.querySelector('.sync-track-feedback.error-msg'));
  assert.equal(tracks.querySelector('.yt-track-item'), row);
  assert.equal(row.querySelector('.yt-track-error-text').style.display, '');
});

test('an older track response cannot overwrite the latest expanded list', async t => {
  const state = await setup(t);
  const {card, tracks} = await expandDetails(state);
  const older = deferred(), newer = deferred();
  let request = 0;
  state.handlers.set('GET /api/v1/youtube/syncs/1/tracks/page', () => (++request === 1 ? older.promise : newer.promise));
  for (let i = 0; i < 2; i++) {
    card.querySelector('.yt-tracks-toggle').click();
    card.querySelector('.yt-tracks-toggle').click();
  }
  newer.resolve([{...track(), title: 'Newer song'}]);
  await until(() => tracks.textContent.includes('Newer song'));
  older.resolve([{...track(), title: 'Older song'}]);
  await new Promise(resolve => setImmediate(resolve));
  assert.match(tracks.textContent, /Newer song/);
});

test('an in-flight account response cannot reverse a successful privacy change', async t => {
  const state = await setup(t, {playlists: [{...playlist(), privacy_status: 'private'}]});
  const pending = deferred();
  state.handlers.set('GET /api/v1/youtube/playlists?include_durations=false', () => pending.promise);
  state.doc.getElementById('yt-refresh-account-btn').click();
  const button = state.doc.querySelector('.yt-add-sync-btn');
  button.click();
  state.doc.querySelector('input[name="yt-sync-method"][value="url-switch"]').checked = true;
  state.doc.getElementById('yt-sync-confirm-btn').click();
  await until(() => !button.disabled);
  pending.resolve([{...playlist(), privacy_status: 'private'}]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(button.dataset.privacy, 'unlisted');
  assert.equal(state.doc.getElementById('yt-account-playlists').hasAttribute('aria-busy'), false);
});

test('disconnect invalidates pending account reads and clears account-specific cache', async t => {
  const state = await setup(t);
  const pending = deferred();
  state.handlers.set('GET /api/v1/youtube/playlists?include_durations=false', () => pending.promise);
  state.doc.getElementById('yt-refresh-account-btn').click();
  state.handlers.set('GET /api/v1/youtube/auth/status', () => ({authenticated: false}));
  state.doc.getElementById('yt-disconnect-btn').click();
  await until(() => state.doc.getElementById('yt-playlist-picker').style.display === 'none');
  pending.resolve([playlist()]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(state.doc.querySelector('.yt-pl-item'), null);
});

test('a pending settings save prevents a competing delete on the same card', async t => {
  const state = await setup(t);
  const card = state.doc.querySelector('.yt-sync-card');
  const pending = deferred();
  state.handlers.set('PATCH /api/v1/youtube/syncs/1', () => pending.promise);
  const toggle = card.querySelector('.yt-sync-toggle-btn');
  const remove = card.querySelector('.yt-sync-delete-btn');
  toggle.click();
  assert.equal(remove.disabled, true);
  remove.click();
  assert.equal(state.count('DELETE /api/v1/youtube/syncs/1?delete_files=true'), 0);
  pending.resolve({...sync(), enabled: false});
  await until(() => !toggle.disabled);
  assert.equal(remove.disabled, false);
  assert.equal(state.doc.querySelector('.yt-sync-card'), card);
});

test('settings save restores keyboard focus only if it was lost when disabling the button', async t => {
  const state = await setup(t);
  const toggle = state.doc.querySelector('.yt-sync-toggle-btn');
  const pending = deferred();
  state.handlers.set('PATCH /api/v1/youtube/syncs/1', () => pending.promise);
  toggle.focus();
  toggle.click();
  // Simulate browsers moving focus to the document when disabling a button.
  state.doc.body.tabIndex = -1;
  state.doc.body.focus();
  assert.equal(state.doc.activeElement, state.doc.body);
  pending.resolve({...sync(), enabled: false});
  await until(() => !toggle.disabled);
  assert.equal(state.doc.activeElement, toggle);
});

test('settings save does not steal focus if the user moves to another control', async t => {
  const state = await setup(t);
  const toggle = state.doc.querySelector('.yt-sync-toggle-btn');
  const pending = deferred();
  state.handlers.set('PATCH /api/v1/youtube/syncs/1', () => pending.promise);
  toggle.focus();
  toggle.click();
  const other = state.doc.querySelector('.yt-add-sync-btn');
  other.focus();
  pending.resolve({...sync(), enabled: false});
  await until(() => !toggle.disabled);
  assert.equal(state.doc.activeElement, other);
});

test('OAuth check reports refresh refusal without rebuilding playlist or track views', async t => {
  const state = await setup(t);
  const card = state.doc.querySelector('.yt-sync-card');
  const account = state.doc.querySelector('.yt-pl-item');
  const button = state.doc.querySelector('#yt-auth-check-btn');
  const pending = deferred();
  state.handlers.set('POST /api/v1/youtube/auth/check', () => pending.promise);
  button.click();
  assert.equal(button.disabled, true);
  pending.resolve({authenticated:true, refresh_token_set:true, refresh_status:'reauth_required', refresh_error:'invalid_grant'});
  await until(() => !button.disabled);
  assert.match(state.doc.querySelector('#yt-auth-badge').textContent, /再認証/);
  assert.match(state.doc.querySelector('#yt-oauth-status').textContent, /不明/);
  assert.equal(state.doc.querySelector('.yt-sync-card'), card);
  assert.equal(state.doc.querySelector('.yt-pl-item'), account);
  assert.equal(state.count('GET /api/v1/youtube/playlists?include_durations=false'), 1);
});

test('OAuth check network failure restores the check button', async t => {
  const state = await setup(t);
  state.handlers.set('POST /api/v1/youtube/auth/check', () => {throw new Error('offline');});
  const button = state.doc.querySelector('#yt-auth-check-btn');
  button.click();
  await until(() => !button.disabled);
  assert.match(state.doc.querySelector('#yt-oauth-status').textContent, /確認に失敗/);
});

test('sync overview reflects pause, errors and deletion without refetching account playlists',async t=>{
  const state=await setup(t);
  assert.equal(state.doc.querySelector('#sync-total').textContent,'1');
  assert.equal(state.doc.querySelector('#sync-enabled').textContent,'1');
  assert.equal(state.doc.querySelector('#sync-errors').textContent,'1');
  const card=state.doc.querySelector('.yt-sync-card');
  card.querySelector('.yt-sync-toggle-btn').click();
  await until(()=>state.doc.querySelector('#sync-enabled').textContent==='0');
  card.querySelector('.yt-sync-delete-btn').click();
  await until(()=>state.doc.querySelector('#sync-total').textContent==='0');
  assert.equal(state.doc.querySelector('#sync-errors').textContent,'0');
});
test('details open on demand, remain open through refresh and close with Escape',async t=>{
  const state=await setup(t);
  const card=state.doc.querySelector('.yt-sync-card'),drawer=card.querySelector('.sync-detail-panel'),button=card.querySelector('.yt-sync-detail-btn');
  assert.equal(drawer.hidden,true);
  button.click();assert.equal(drawer.hidden,false);
  assert.equal(button.getAttribute('aria-expanded'),'true');
  state.doc.querySelector('#yt-refresh-syncs-btn').click();
  await until(()=>!state.doc.querySelector('#yt-sync-list').hasAttribute('aria-busy'));
  assert.equal(card.querySelector('.sync-detail-panel'),drawer);
  assert.equal(drawer.hidden,false);
  drawer.querySelector('.close-sync-detail').dispatchEvent(new window.KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
  assert.equal(drawer.hidden,true);
  assert.equal(state.doc.activeElement,button);
});

test('manual sync failure and retry results are shown inside the open details panel',async t=>{
  const state=await setup(t);
  const card=state.doc.querySelector('.yt-sync-card');card.querySelector('.yt-sync-detail-btn').click();
  const drawer=card.querySelector('.sync-detail-panel'),button=drawer.querySelector('.yt-sync-now-btn'),status=drawer.querySelector('.yt-sync-detail-status');
  state.handlers.set('POST /api/v1/youtube/syncs/1/run',()=>new Response(JSON.stringify({detail:'通信できません'}),{status:503}));
  button.click();assert.match(status.textContent,/依頼中/);
  await until(()=>!button.disabled);
  assert.match(status.textContent,/同期に失敗しました: 通信できません/);
  assert.equal(status.classList.contains('error-msg'),true);
  assert.equal(drawer.hidden,false);
  state.handlers.set('POST /api/v1/youtube/syncs/1/run',()=>({ok:true}));
  t.mock.timers.enable({apis:['setTimeout']});
  button.click();await until(()=>status.textContent==='同期をキューに追加しました');
  assert.equal(status.classList.contains('error-msg'),false);
  t.mock.timers.tick(3000);
  // The button resets before the asynchronous list refresh finishes.
  await until(()=>!button.disabled && !state.doc.querySelector('#yt-sync-list').hasAttribute('aria-busy'));
  assert.equal(drawer.hidden,false);
});

test('sync deletion failure is visible beside the delete control in details',async t=>{
  const state=await setup(t);
  const card=state.doc.querySelector('.yt-sync-card');card.querySelector('.yt-sync-detail-btn').click();
  state.handlers.set('DELETE /api/v1/youtube/syncs/1?delete_files=true',()=>new Response(JSON.stringify({detail:'削除できません'}),{status:500}));
  card.querySelector('.yt-sync-delete-btn').click();
  await until(()=>!card.querySelector('.yt-sync-delete-btn').disabled);
  assert.match(card.querySelector('.sync-detail-panel .yt-sync-detail-status').textContent,/削除に失敗/);
  assert.equal(state.doc.querySelector('.yt-sync-card'),card);
});

test('URL addition announces the named playlist and offers a stable jump to it',async t=>{
  const state=await setup(t);
  state.doc.querySelector('#yt-playlist-url-input').value='https://www.youtube.com/playlist?list=PL2';
  state.doc.querySelector('#yt-add-url-btn').click();
  await until(()=>!state.doc.querySelector('#yt-sync-add-result').hidden);
  const card=state.doc.querySelector('[data-sync-id="2"]');
  assert.match(state.doc.querySelector('#yt-sync-add-message').textContent,/Playlist PL1.*追加しました/);
  assert.equal(card.classList.contains('just-added'),true);
  let scrolled=false;card.scrollIntoView=()=>{scrolled=true;};
  state.doc.querySelector('#yt-view-added-sync').click();
  assert.equal(scrolled,true);
  assert.equal(state.doc.activeElement,card.querySelector('.yt-sync-detail-btn'));
  state.doc.querySelector('#yt-dismiss-add-result').click();
  assert.equal(state.doc.querySelector('#yt-sync-add-result').hidden,true);
});

test('account addition also shows completion; a subsequent failed add hides old success',async t=>{
  const state=await setup(t);
  state.doc.querySelector('.yt-add-sync-btn').click();state.doc.querySelector('#yt-sync-confirm-btn').click();
  await until(()=>!state.doc.querySelector('#yt-sync-add-result').hidden);
  state.handlers.set('POST /api/v1/youtube/syncs',()=>new Response(JSON.stringify({detail:'追加できません'}),{status:500}));
  state.doc.querySelector('#yt-playlist-url-input').value='https://www.youtube.com/playlist?list=PL3';
  state.doc.querySelector('#yt-add-url-btn').click();
  await until(()=>!state.doc.querySelector('#yt-add-url-btn').disabled);
  assert.equal(state.doc.querySelector('#yt-sync-add-result').hidden,true);
  assert.match(state.doc.querySelector('#yt-add-url-error').textContent,/追加できません/);
});

test('jump handles a playlist deleted after the completion notice',async t=>{
  const state=await setup(t);
  state.doc.querySelector('#yt-playlist-url-input').value='https://www.youtube.com/playlist?list=PL2';
  state.doc.querySelector('#yt-add-url-btn').click();
  await until(()=>!state.doc.querySelector('#yt-sync-add-result').hidden);
  state.doc.querySelector('[data-sync-id="2"] .yt-sync-delete-btn').click();
  await until(()=>!state.doc.querySelector('[data-sync-id="2"]'));
  state.doc.querySelector('#yt-view-added-sync').click();
  assert.match(state.doc.querySelector('#yt-sync-add-message').textContent,/一覧にありません/);
});

test('connected account sees addition guidance instead of a request to connect again',async t=>{
  const state=await setup(t,{navigation:true,authStatus:{authenticated:true,refresh_status:'available'}});
  assert.match(state.doc.querySelector('#yt-connection-guide-message').textContent,/追加できます/);
  assert.equal(state.doc.querySelector('#yt-connection-guide-action').textContent,'接続設定を開く');
  state.doc.querySelector('#yt-connection-guide-action').click();
  assert.equal(state.doc.querySelector('.panel.active').id,'settings-panel');
  assert.equal(state.count('GET /api/v1/youtube/syncs'),1);
});

test('disconnected account is guided to connect while URL sync remains available',async t=>{
  const state=await setup(t,{authStatus:{authenticated:false}});
  assert.match(state.doc.querySelector('#yt-connection-guide-message').textContent,/共有URL.*接続なし/);
  assert.equal(state.doc.querySelector('#yt-connection-guide-action').textContent,'設定でYouTubeに接続');
  assert.equal(state.doc.querySelector('#yt-playlist-picker').style.display,'none');
  assert.ok(state.doc.querySelector('#yt-playlist-url-input'));
});

test('connection check updates guidance after refusal and recovery without replacing account rows',async t=>{
  const state=await setup(t,{authStatus:{authenticated:true,refresh_status:'available'}});
  const account=state.doc.querySelector('.yt-pl-item');
  const check=state.doc.querySelector('#yt-auth-check-btn');
  state.handlers.set('POST /api/v1/youtube/auth/check',()=>({authenticated:true,refresh_status:'reauth_required'}));
  check.click();await until(()=>!check.disabled);
  assert.equal(state.doc.querySelector('#yt-connection-guide-action').textContent,'設定で再認証');
  state.handlers.set('POST /api/v1/youtube/auth/check',()=>({authenticated:true,refresh_status:'available'}));
  check.click();await until(()=>!check.disabled);
  assert.match(state.doc.querySelector('#yt-connection-guide-message').textContent,/追加できます/);
  assert.equal(state.doc.querySelector('.yt-pl-item'),account);
});

test('failed status check shows unknown connection state without demanding reauthentication',async t=>{
  const state=await setup(t);
  state.handlers.set('POST /api/v1/youtube/auth/check',()=>{throw new Error('offline');});
  const check=state.doc.querySelector('#yt-auth-check-btn');check.click();await until(()=>!check.disabled);
  assert.match(state.doc.querySelector('#yt-connection-guide-message').textContent,/取得できません/);
  assert.doesNotMatch(state.doc.querySelector('#yt-connection-guide-message').textContent,/再認証/);
});

test('disconnect updates addition guidance to disconnected state',async t=>{
  const state=await setup(t);
  state.handlers.set('GET /api/v1/youtube/auth/status',()=>({authenticated:false}));
  state.doc.querySelector('#yt-disconnect-btn').click();
  await until(()=>state.doc.querySelector('#yt-connect-btn'));
  assert.equal(state.doc.querySelector('#yt-connection-guide-action').textContent,'設定でYouTubeに接続');
});

test('clicking a sync row or its title opens details and a second click keeps it open',async t=>{
  const state=await setup(t);
  const card=state.doc.querySelector('.yt-sync-card'),drawer=card.querySelector('.sync-detail-panel');
  assert.equal(drawer.hidden,true);
  card.querySelector('.yt-sync-name').click();
  assert.equal(drawer.hidden,false);
  assert.equal(card.querySelector('.yt-sync-detail-btn').getAttribute('aria-expanded'),'true');
  card.click();assert.equal(drawer.hidden,false);
  drawer.querySelector('.close-sync-detail').click();assert.equal(drawer.hidden,true);
  card.click();assert.equal(drawer.hidden,false);
});

test('row pause and drawer controls never trigger a separate row-open action',async t=>{
  const state=await setup(t);
  const card=state.doc.querySelector('.yt-sync-card'),drawer=card.querySelector('.sync-detail-panel');
  card.querySelector('.yt-sync-toggle-btn').click();
  await until(()=>!card.querySelector('.yt-sync-toggle-btn').disabled);
  assert.equal(drawer.hidden,true);
  card.click();
  drawer.querySelector('.yt-sync-error-detail-btn').click();
  assert.equal(drawer.hidden,false);
  drawer.querySelector('.close-sync-detail').click();
  assert.equal(drawer.hidden,true);
  assert.equal(card.querySelector('.yt-sync-detail-btn').getAttribute('aria-expanded'),'false');
});

test('opening another row closes the previous drawer and text selection does not open it',async t=>{
  const state=await setup(t,{syncs:[sync(1),sync(2)]});
  const [first,second]=state.doc.querySelectorAll('.yt-sync-card');
  const range=state.doc.createRange();range.selectNodeContents(first.querySelector('.yt-sync-name'));
  const selection=window.getSelection();selection.addRange(range);
  first.click();assert.equal(first.querySelector('.sync-detail-panel').hidden,true);
  selection.removeAllRanges();first.click();second.click();
  assert.equal(first.querySelector('.sync-detail-panel').hidden,true);
  assert.equal(first.classList.contains('details-open'),false);
  assert.equal(second.querySelector('.sync-detail-panel').hidden,false);
});

test('details button retains an explicit accessible name after playlist metadata changes',async t=>{
  const state=await setup(t);
  const card=state.doc.querySelector('.yt-sync-card');
  assert.equal(card.querySelector('.yt-sync-detail-btn').getAttribute('aria-label'),'Playlist PL1の詳細を開く');
  state.syncs=[{...sync(),playlist_name:'更新後のプレイリスト'}];
  state.doc.querySelector('#yt-refresh-syncs-btn').click();
  await until(()=>!state.doc.querySelector('#yt-sync-list').hasAttribute('aria-busy'));
  assert.equal(card.querySelector('.yt-sync-detail-btn').getAttribute('aria-label'),'更新後のプレイリストの詳細を開く');
  assert.equal(card.querySelector('.yt-sync-name').title,'更新後のプレイリスト');
});

test('paused and attention states stay distinct when changing sync settings',async t=>{
  const state=await setup(t,{syncs:[{...sync(),last_error:null}]});
  const card=state.doc.querySelector('.yt-sync-card'),badge=card.querySelector('.yt-sync-state');
  card.querySelector('.yt-sync-toggle-btn').click();await until(()=>!card.querySelector('.yt-sync-toggle-btn').disabled);
  assert.match(badge.textContent,/一時停止/);
  assert.equal(badge.classList.contains('is-paused'),true);
  assert.equal(badge.classList.contains('needs-attention'),false);
  state.syncs=[{...sync(),enabled:false,last_error:'同期エラー'}];
  state.doc.querySelector('#yt-refresh-syncs-btn').click();await until(()=>!state.doc.querySelector('#yt-sync-list').hasAttribute('aria-busy'));
  assert.match(badge.textContent,/要対応/);
  assert.equal(badge.classList.contains('needs-attention'),true);
  assert.equal(badge.classList.contains('is-paused'),false);
});


test('background refresh preserves the drawer, track rows, expanded errors, focus and scroll', async t => {
  const state = await setup(t, {livePolling:true});
  const {card,tracks,track:row} = await expandDetails(state);
  tracks.scrollTop = 85;
  const button = row.querySelector('.yt-track-error-btn');button.focus();
  state.syncs = state.syncs.map(s=>({...s,downloaded_count:2}));
  state.handlers.set('GET /api/v1/youtube/syncs/1/tracks/page',()=>[{...track(),error_message:'updated error'}]);
  await state.poll();
  assert.equal(state.doc.querySelector('.yt-sync-card'),card);
  assert.equal(tracks.querySelector('.yt-track-item'),row);
  assert.equal(row.querySelector('.yt-track-error-btn'),button);
  assert.equal(state.doc.activeElement,button);
  assert.equal(row.querySelector('.yt-track-error-text').style.display,'');
  assert.equal(row.querySelector('.yt-track-error-text').textContent,'updated error');
  assert.equal(tracks.scrollTop,85);
  assert.equal(card.querySelector('.sync-detail-panel').hidden,false);
  assert.match(card.querySelector('.yt-sync-progress').textContent,/2\/2/);
  assert.equal(state.count('GET /api/v1/youtube/playlists?include_durations=false'),1);
});

test('background refresh updates download status in place and uses the latest playback URL',async t=>{
  const state=await setup(t,{livePolling:true});
  const {tracks,track:row}=await expandDetails(state);
  state.handlers.set('GET /api/v1/youtube/syncs/1/tracks/page',()=>[{...track(),status:'complete',stream_url:'/fresh-stream'}]);
  await state.poll();
  assert.equal(tracks.querySelector('.yt-track-item'),row);
  assert.equal(row.querySelector('.status-badge').textContent,'完了');
  assert.equal(row.querySelector('.yt-track-error-btn'),null);
  let played;window.addEventListener('play-playlist-track',event=>{played=event.detail;},{once:true});
  row.click();assert.equal(played.stream_url,'/fresh-stream');
});

test('polling skips hidden workspaces and documents and blocks overlapping requests',async t=>{
  const state=await setup(t,{livePolling:true});
  const initial=state.count('GET /api/v1/youtube/syncs');
  state.doc.getElementById('playlists-panel').classList.remove('active');await state.poll();
  assert.equal(state.count('GET /api/v1/youtube/syncs'),initial);
  state.doc.getElementById('playlists-panel').classList.add('active');
  Object.defineProperty(state.doc,'hidden',{value:true,configurable:true});await state.poll();
  assert.equal(state.count('GET /api/v1/youtube/syncs'),initial);
  Object.defineProperty(state.doc,'hidden',{value:false,configurable:true});
  const waiting=deferred();state.handlers.set('GET /api/v1/youtube/syncs',()=>waiting.promise);
  const first=state.poll();await state.poll();
  assert.equal(state.count('GET /api/v1/youtube/syncs'),initial+1);
  waiting.resolve(state.syncs);await first;
});

test('polling does not overwrite a pending pause and keeps the list through transient errors',async t=>{
  const state=await setup(t,{livePolling:true});
  const card=state.doc.querySelector('.yt-sync-card');
  const waiting=deferred();state.handlers.set('PATCH /api/v1/youtube/syncs/1',()=>waiting.promise);
  card.querySelector('.yt-sync-toggle-btn').click();
  const initial=state.count('GET /api/v1/youtube/syncs');await state.poll();
  assert.equal(state.count('GET /api/v1/youtube/syncs'),initial);
  waiting.resolve({...state.syncs[0],enabled:false});await until(()=>!card.dataset.mutating);
  state.handlers.set('GET /api/v1/youtube/syncs',()=>{throw Error('offline');});
  await state.poll();assert.equal(state.doc.querySelector('.yt-sync-card'),card);
  assert.match(state.doc.getElementById('yt-sync-list-status').textContent,/offline/);
  state.handlers.delete('GET /api/v1/youtube/syncs');await state.poll();
  assert.equal(state.doc.getElementById('yt-sync-list-status').textContent,'');
});

test('playlist drawer previews all saved songs or a single track while keeping current sync defaults', async t => {
  const state = await setup(t);
  const path = "POST /api/v1/workspace/redownload/preview";
  state.handlers.set(path, payload => ({
    options:payload,token:"test",redownload_count:1,library_count:0,existing_bytes:17836,
  }));
  state.handlers.set("GET /api/v1/youtube/syncs/1/tracks/page", () => [
    {...track(),status:"complete",error_message:null,file_format:"flac",file_quality:"best",stream_url:"/music"},
    {...track(12),status:"complete",error_message:null,file_format:"mp4"},
  ]);
  const card = state.doc.querySelector(".yt-sync-card");
  card.querySelector(".yt-sync-detail-btn").click();
  const before = state.count("GET /api/v1/youtube/syncs");
  card.querySelector(".redownload-playlist").click();
  state.doc.querySelector(".redownload-preview").click();
  await until(() => !state.doc.querySelector(".redownload-apply").hidden);
  const first = state.calls.find(c => c.key===path).body;
  assert.deepEqual(first.sync_ids,[1]);
  assert.equal(first.library,undefined);
  assert.match(state.doc.querySelector(".redownload-result").textContent,/17.4 KB/);
  state.doc.querySelector(".redownload-close").click();
  card.querySelector(".yt-tracks-toggle").click();
  await until(() => card.querySelectorAll(".yt-track-item").length===2);
  const [one,two] = card.querySelectorAll(".yt-track-item");
  assert.equal(two.querySelector(".redownload-track").hidden,true);
  one.querySelector(".redownload-track").click();
  assert.match(state.doc.querySelector(".redownload-single").textContent,/FLAC/);
  state.doc.querySelector(".redownload-preview").click();
  await until(() => state.count(path)===2);
  assert.deepEqual(state.calls.filter(c => c.key===path)[1].body.sync_track_ids,[10]);
  assert.equal(state.count("GET /api/v1/youtube/syncs"),before);
  assert.equal(state.count("PATCH /api/v1/youtube/syncs/1"),0);
  assert.equal(state.count("POST /api/v1/workspace/redownload/apply"),0);
});

test('only explicitly selected playlist durations are fetched and a pending click is deduplicated', async t => {
  const items = [playlist('PL1'), playlist('PL2')].map(p => ({...p, total_duration_secs: null}));
  const s = await setup(t, {playlists: items});
  const url = 'GET /api/v1/youtube/playlists/PL2/duration';
  const pending = deferred();
  s.handlers.set(url, () => pending.promise);
  assert.equal(s.count('GET /api/v1/youtube/playlists?include_durations=false'), 1);
  assert.equal(s.count(url), 0);
  const row = document.querySelector('[data-playlist-id="PL2"].yt-pl-item');
  row.querySelector('.yt-duration-btn').click();
  assert.equal(row.querySelector('.yt-duration-btn').disabled, true);
  row.querySelector('.yt-duration-btn').click();
  pending.resolve({total_duration_secs: 125});
  await until(() => row.querySelector('.yt-pl-meta'));
  assert.match(row.textContent, /2分/);
  assert.equal(s.count(url), 1);
  assert.equal(s.count('GET /api/v1/youtube/playlists/PL1/duration'), 0);
});

test('rate limited duration keeps the playlist available for adding and later requests', async t => {
  const state = await setup(t, {playlists: [{...playlist(), total_duration_secs:null}]});
  const row = document.querySelector('.yt-pl-item');
  const url = 'GET /api/v1/youtube/playlists/PL1/duration';
  state.handlers.set(url, () => new Response(JSON.stringify({detail:'しばらくお待ちください'}), {status:429}));
  row.querySelector('.yt-duration-btn').click();
  await until(() => row.querySelector('.error-msg'));
  assert.match(row.textContent, /しばらく/);
  assert.equal(row.querySelector('.yt-add-sync-btn').disabled, false);
  state.handlers.set(url, () => ({total_duration_secs: 23}));
  row.querySelector('.yt-duration-btn').click();
  await until(() => row.querySelector('.yt-pl-meta'));
  assert.match(row.textContent, /23秒/);
  assert.equal(row.querySelector('.error-msg'), null);
});

for (const status of [403, 429]) test('privacy change stops retries on HTTP ' + status, async t => {
  const s = await setup(t, {playlists:[{...playlist(), privacy_status:'private'}]});
  s.handlers.set('POST /api/v1/youtube/syncs', () => new Response(JSON.stringify({detail:'利用制限中'}), {status}));
  const button = document.querySelector('.yt-add-sync-btn');
  button.click();
  document.querySelector('input[name="yt-sync-method"][value="url-switch"]').checked = true;
  document.getElementById('yt-sync-confirm-btn').click();
  await until(() => !button.disabled);
  assert.equal(s.count('POST /api/v1/youtube/syncs'), 1);
  assert.match(document.getElementById('yt-account-status').textContent, /利用制限中/);
});

test('the playlist details and replacement dialog reflect an existing yt-dlp limit', async t => {
  await setup(t);
  const banner = document.querySelector('#left-panel > .youtube-rate-notice');
  banner.textContent = 'HTTP 403';
  banner.hidden = false;
  document.querySelector('.yt-sync-detail-btn').click();
  assert.match(document.querySelector('.sync-detail-panel .youtube-rate-notice').textContent, /403/);
  document.querySelector('.redownload-playlist').click();
  assert.match(document.querySelector('.redownload-dialog .youtube-rate-notice').textContent, /403/);
  document.querySelector('.redownload-close').click();
});

test('only API playlist details show an API-only limit', async t => {
  await setup(t, {syncs: [sync(), {...sync(2, 'PLurl'), source_type:'url'}]});
  const banner = document.querySelector('#settings-panel > .youtube-api-notice');
  banner.textContent = 'Data API HTTP 429';
  banner.hidden = false;
  const [api, url] = document.querySelectorAll('.yt-sync-detail-btn');
  api.click();
  assert.match(document.querySelector('.sync-detail-panel .youtube-api-notice').textContent, /429/);
  document.querySelector('.redownload-playlist').click();
  assert.equal(document.querySelector('.redownload-dialog .youtube-api-notice'), null);
  assert.equal(document.querySelector('.redownload-dialog .youtube-rate-notice').hidden, true);
  document.querySelector('.redownload-close').click();
  url.click();
  assert.equal(url.getAttribute('aria-expanded'), 'true');
  assert.equal(document.querySelector('.sync-detail-panel:not([hidden]) .youtube-api-notice'), null);
});

function updateLimits(mediaPaused, apiPaused) {
  document.dispatchEvent(new CustomEvent('youtube-rate-updated', {detail: {mediaPaused, apiPaused}}));
}

test('yt-dlp cooldown offers an explicit API choice without changing the default', async t => {
  const s = await setup(t, {syncs: []});
  updateLimits(true, false);
  const add = document.querySelector('.yt-add-sync-btn');
  add.click();
  const dialog = document.getElementById('yt-add-sync-dialog');
  const save = dialog.querySelector('#yt-sync-confirm-btn');
  assert.equal(dialog.querySelector('.media-overrides').open, true);
  assert.equal(dialog.querySelector('input[value="url"]').checked, true);
  assert.equal(save.disabled, true);
  assert.match(dialog.querySelector('#yt-dialog-method-summary').textContent, /API同期なら/);
  dialog.querySelector('input[value="api"]').click();
  assert.equal(save.disabled, false);
  assert.match(dialog.querySelector('#yt-dialog-method-summary').textContent, /再開後/);
  save.click();
  await until(() => !add.disabled);
  const request = s.calls.find(c => c.key === 'POST /api/v1/youtube/syncs');
  assert.equal(request.body.playlist_id, 'PL1');
  assert.equal(request.body.source_url, undefined);
  assert.equal(s.count('PATCH /api/v1/settings'), 0);
  assert.equal(s.count('GET /api/v1/youtube/playlists?include_durations=false'), 1);
});

test('a new limit during add prevents a privacy change until both services recover', async t => {
  const s = await setup(t, {playlists: [{...playlist(), privacy_status:'private'}]});
  document.querySelector('.yt-add-sync-btn').click();
  const save = document.getElementById('yt-sync-confirm-btn');
  document.querySelector('input[value="url-switch"]').click();
  assert.equal(save.disabled, false);
  for (const [media, api] of [[true, false], [true, true], [false, true]]) {
    updateLimits(media, api);
    assert.equal(save.disabled, true);
    save.click();
    assert.equal(s.count('PATCH /api/v1/youtube/playlists/PL1/privacy'), 0);
    assert.equal(s.count('POST /api/v1/youtube/syncs'), 0);
  }
  updateLimits(false, false);
  assert.equal(save.disabled, false);
});
