import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { JSDOM } from "jsdom";
import { api } from "../../frontend/js/api.js";
import { initWorkspace } from "../../frontend/js/workspace.js";
const html = await readFile(
  new URL("../../frontend/index.html", import.meta.url),
  "utf8",
);
const tick = () => new Promise((resolve) => setImmediate(resolve));
async function until(fn) {
  for (let i = 0; i < 100; i++) {
    if (fn()) return;
    await tick();
  }
  assert.ok(fn());
}
const profile = (id = 1) => ({
  id,
  name: "Phone",
  audio_format: "m4a",
  audio_quality: "192",
  target_scope: "downloads",
  target_device_id: null,
  target_folder_id: null,
});
function card(doc) {
  const value = doc.createElement("div");
  value.className = "yt-sync-card";
  value.dataset.syncId = "1";
  value.dataset.targetDevice = "phone";
  value.innerHTML =
    '<div class="yt-sync-caption"></div><section class="sync-detail-panel"></section>';
  doc.getElementById("yt-sync-list").replaceChildren(value);
  return value;
}
async function setup(t, options = {}) {
  const dom = new JSDOM(html, { url: "http://localhost/" });
  const keys = ["window", "document"];
  const old = Object.fromEntries(
    keys.map((k) => [k, Object.getOwnPropertyDescriptor(globalThis, k)]),
  );
  for (const key of keys)
    Object.defineProperty(globalThis, key, {
      value: dom.window[key],
      configurable: true,
    });
  Object.defineProperty(document, "hidden", {
    value: false,
    configurable: true,
  });
  let poll;
  dom.window.setInterval = (fn) => {
    poll = fn;
    return 1;
  };
  dom.window.clearInterval = () => {};
  const original = { ...api };
  const state = {
    calls: [],
    profiles: [profile()],
    handlers: new Map(),
    issues: options.issues || [],
    refreshes: 0,
  };
  state.rate = options.rate || { status_code: null, remaining_seconds: 0 };
  state.rateReads = 0;
  api.youtubeRate = async () => { state.rateReads++; return state.rate; };
  api.workspace = async (method, path, body) => {
    state.calls.push({ method, path, body });
    const handler = state.handlers.get(method + " " + path);
    if (handler) return handler(body);
    if (path === "/profiles") return state.profiles;
    if (path === "/issues") return state.issues;
    if (path.endsWith("/delivery"))
      return { state: "ready", total: 2, verified: 2 };
    if (path.endsWith("/history"))
      return { events: [], retained: [], retention_days: 7 };
    if (path === "/intake/preview")
      return {
        token: "a".repeat(32),
        profile: profile(),
        items: [
          { title: "Shared <img>", kind: "sync", source_type: "url", count: 2, state: "available" },
          { title: "Existing", state: "registered" },
        ],
      };
    if (path === "/intake/commit")
      return {
        complete: true,
        results: { 0: { state: "created", title: "Shared" } },
      };
    return {};
  };
  api.syncthingListFolders = async () => [{ id: "folder", label: "Downloads" }];
  api.syncthingListDevices = async () => [
    { device_id: "phone", name: "Phone" },
  ];
  api.getSettings = async () => ({ removed_track_retention_days: 7 });
  api.updateSettings = async (values) => values;
  api.youtubeListSyncs = async () => [
    { id: 1, playlist_name: "Existing", audio_format: "mp3" },
  ];
  document
    .getElementById("yt-refresh-syncs-btn")
    .addEventListener("click", () => state.refreshes++);
  const row = card(document);
  initWorkspace();
  document.querySelector("#sync-add-panel").open = true;
  await until(() => document.querySelector(".profile-row"));
  t.after(() => {
    Object.assign(api, original);
    dom.window.close();
    for (const key of keys) {
      if (old[key]) Object.defineProperty(globalThis, key, old[key]);
      else delete globalThis[key];
    }
  });
  return {
    ...state,
    state,
    dom,
    row,
    poll: () => poll(),
    count: (method, path) =>
      state.calls.filter((c) => c.method === method && c.path === path).length,
  };
}

test("one intake accepts mixed inputs, previews safely and commits only selected available entries", async (t) => {
  const s = await setup(t);
  const form = document.querySelector("#workspace-intake");
  form.elements.text.value = "https://youtube.com/playlist?list=shared";
  form.dispatchEvent(new s.dom.window.Event("submit", { cancelable: true }));
  await until(() => document.querySelector(".intake-item"));
  assert.match(document.querySelector(".intake-item").textContent, /<img>/);
  assert.match(document.querySelector(".intake-item").textContent, /共有URL同期/);
  assert.equal(document.querySelector(".intake-item img"), null);
  assert.equal(
    document.querySelectorAll(".intake-item input:disabled").length,
    1,
  );
  document.querySelector(".intake-preview > .btn").click();
  await until(
    () =>
      document.querySelector(".intake-preview > .btn").textContent ===
      "追加済み",
  );
  assert.deepEqual(
    s.state.calls.find((c) => c.path === "/intake/commit").body.indices,
    [0],
  );
  assert.equal(s.state.refreshes, 1);
});

test("account name search shows which playlists can sync during a yt-dlp cooldown", async t => {
  const s = await setup(t, {rate: {status_code: 403, remaining_seconds: 60}});
  s.state.handlers.set("POST /intake/preview", () => ({
    profile: profile(),
    items: ["api", "url"].map(source_type => ({
      kind: "sync", title: "Playlist", source_type, state: "available", count: 3,
    })),
  }));
  const form = document.querySelector("#workspace-intake");
  form.elements.text.value = "Playlist";
  form.dispatchEvent(new s.dom.window.Event("submit", { cancelable: true }));
  await until(() => document.querySelectorAll(".intake-item").length === 2);
  const [account, shared] = document.querySelectorAll(".intake-item");
  assert.match(account.textContent, /API同期/);
  assert.match(shared.textContent, /共有URL同期/);
});

test("editing input while its preview is pending discards stale preview", async (t) => {
  const s = await setup(t);
  let finish;
  s.state.handlers.set(
    "POST /intake/preview",
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  const form = document.querySelector("#workspace-intake");
  form.elements.text.value = "old";
  form.dispatchEvent(new s.dom.window.Event("submit", { cancelable: true }));
  await until(() => typeof finish === "function");
  form.elements.text.value = "new";
  form.elements.text.dispatchEvent(new s.dom.window.Event("input"));
  finish({
    token: "x",
    items: [{ state: "available", title: "old" }],
    profile: profile(),
  });
  await tick();
  assert.equal(document.querySelector(".intake-item"), null);
  assert.match(
    document.querySelector(".intake-box [role=status]").textContent,
    /入力が変わりました/,
  );
});

test("intake dispatch failure can retry the same plan without changing selected targets", async (t) => {
  const s = await setup(t);
  let attempts = 0;
  s.state.handlers.set("POST /intake/commit", () => {
    attempts++;
    return {
      results: {
        0: {
          state: "created",
          title: "One",
          ...(attempts === 1 ? { error: "retry" } : {}),
        },
      },
    };
  });
  const form = document.querySelector("#workspace-intake");
  form.elements.text.value = "url";
  form.dispatchEvent(new s.dom.window.Event("submit", { cancelable: true }));
  await until(() => document.querySelector(".intake-item"));
  const confirm = document.querySelector(".intake-preview > .btn");
  confirm.click();
  await until(() => confirm.textContent === "失敗した追加を再試行");
  assert.equal(document.querySelector(".intake-item input").disabled, true);
  confirm.click();
  await until(() => confirm.textContent === "追加済み");
  assert.equal(attempts, 2);
});

test("one grouped outage exposes reconnect and reports bulk retry failure without hiding the issue", async (t) => {
  const group = {
    category: "auth",
    title: "Reconnect",
    description: "Reconnect first",
    count: 20,
    items: [{ title: "One", message: "invalid_grant" }],
  };
  const s = await setup(t, { issues: [group] });
  await until(() => document.querySelector(".issue-row"));
  assert.equal(document.querySelectorAll(".issue-row").length, 1);
  assert.equal(document.querySelector(".issue-actions a").hash, "#settings");
  s.state.handlers.set("POST /issues/auth/retry", () => {
    throw Error("offline");
  });
  document.querySelector(".issue-actions button").click();
  await tick();
  assert.ok(document.querySelector(".issue-row"));
  assert.match(
    document.querySelector(".workspace-issues [role=status]").textContent,
    /offline/,
  );
});

test("tracks found during a media pause are waiting until a worker starts downloading", async t => {
  const s = await setup(t, {rate: {status_code: 403, remaining_seconds: 60}});
  const state = { state: "downloading", downloading: 0, total: 2, verified: 0 };
  s.state.handlers.set("GET /syncs/1/delivery", () => state);
  await s.poll();
  const label = s.row.querySelector(".delivery-state");
  assert.match(label.textContent, /ダウンロード待ち/);
  assert.equal(label.classList.contains("is-ready"), false);
  state.downloading = 1;
  await s.poll();
  assert.match(label.textContent, /取得中/);
});

test("delivery labels become unknown after a failure and never keep a ready badge", async (t) => {
  const s = await setup(t);
  await until(() =>
    document
      .querySelector(".delivery-state")
      .textContent.includes("持ち出し可能"),
  );
  s.state.handlers.set("GET /syncs/1/delivery", () => {
    throw Error("offline");
  });
  await s.poll();
  assert.match(document.querySelector(".delivery-state").textContent, /未確認/);
  assert.equal(
    document.querySelector(".delivery-state").classList.contains("is-ready"),
    false,
  );
});

test("history restores a retained track without leaving the drawer and keeps error text safe", async (t) => {
  const s = await setup(t);
  s.state.handlers.set("GET /syncs/1/history", () => ({
    events: [],
    retained: [
      {
        id: 2,
        title: "<script>Title</script>",
        status: "removed",
        file_retained: true,
      },
    ],
    retention_days: 7,
  }));
  const history = document.querySelector(".sync-history");
  history.open = true;
  history.dispatchEvent(new s.dom.window.Event("toggle"));
  await until(() => history.querySelector(".retained-row"));
  assert.equal(history.querySelector("script"), null);
  history.querySelector("button").click();
  await until(() => s.count("POST", "/syncs/1/tracks/2/restore") === 1);
  assert.equal(history.open, true);
  assert.equal(s.row.querySelector(".sync-history"), history);
});

test("existing profile application needs an explicit preview and confirmation", async (t) => {
  const s = await setup(t);
  s.state.handlers.set("POST /profiles/1/preview", () => ({
    token: "p",
    sync_count: 1,
    redownload_count: 3,
    existing_bytes: 1024,
  }));
  s.state.handlers.set("POST /profiles/apply", () => ({
    applied: 1,
    queued: 3,
  }));
  [...document.querySelectorAll(".profile-row button")]
    .find((b) => b.textContent === "既存同期へ適用")
    .click();
  await until(() => document.querySelector(".profile-targets input"));
  assert.equal(s.count("POST", "/profiles/apply"), 0);
  document.querySelector(".profile-targets input").click();
  [...document.querySelectorAll(".profile-apply button")]
    .find((b) => b.textContent === "変更内容と再取得量を確認")
    .click();
  await until(() => document.querySelector(".profile-apply-result button"));
  assert.match(
    document.querySelector(".profile-apply-result").textContent,
    /3曲/,
  );
  assert.equal(s.count("POST", "/profiles/apply"), 0);
  document.querySelector(".profile-apply-result button").click();
  await until(() => s.count("POST", "/profiles/apply") === 1);
});

test("saved profile remains in edit mode and destination options survive a missing device", async (t) => {
  const s = await setup(t);
  s.state.handlers.set("POST /profiles", (values) => ({ id: 9, ...values }));
  s.state.handlers.set("PUT /profiles/9", (values) => ({ id: 9, ...values }));
  const form = document.querySelector(".profile-editor form");
  assert.equal(
    form.elements.target_folder_id.options[0].textContent,
    "フォルダを指定しない",
  );
  assert.equal(
    form.elements.target_device_id.options[0].textContent,
    "端末を指定しない",
  );
  form.elements.name.value = "New";
  form.dispatchEvent(new s.dom.window.Event("submit", { cancelable: true }));
  await until(() => s.count("POST", "/profiles") === 1);
  await tick();
  form.elements.audio_quality.value = "320";
  form.dispatchEvent(new s.dom.window.Event("submit", { cancelable: true }));
  await until(() => s.count("PUT", "/profiles/9") === 1);
});

test("attention summary stays compact and the overview opens its recovery actions", async (t) => {
  const s = await setup(t, {
    issues: [
      {
        category: "network",
        title: "通信が一時的に失敗しています",
        count: 4,
        items: [],
      },
    ],
  });
  await until(() => document.querySelector(".issue-row"));
  const details = document.querySelector(".workspace-issues");
  assert.equal(details.open, false);
  assert.match(details.querySelector("summary").textContent, /4件/);
  document.querySelector(".attention-stat").click();
  assert.equal(details.open, true);
});

test("cards without a target still check whether server files exist", async (t) => {
  const s = await setup(t);
  s.row.dataset.targetDevice = "";
  s.row.dataset.serverComplete = "true";
  s.state.handlers.set("GET /syncs/1/delivery", () => ({
    state: "needs_attention",
    total: 2,
    verified: 0,
  }));
  await s.poll();
  assert.match(document.querySelector(".delivery-state").textContent, /要対応/);
  assert.equal(
    document.querySelector(".delivery-state").classList.contains("is-ready"),
    false,
  );
});

test("a video added through the unified entry updates downloads and links to them", async (t) => {
  const s = await setup(t);
  s.state.handlers.set("POST /intake/preview", () => ({
    token: "v".repeat(32),
    profile: profile(),
    items: [
      {
        kind: "url",
        url_type: "video",
        title: "Video",
        state: "available",
        count: 1,
      },
    ],
  }));
  let updated = 0;
  document.addEventListener("url-sources-updated", () => updated++);
  const form = document.querySelector("#workspace-intake");
  form.elements.text.value = "https://youtu.be/video";
  form.dispatchEvent(new s.dom.window.Event("submit", { cancelable: true }));
  await until(() => document.querySelector(".intake-item"));
  document.querySelector(".intake-preview > .btn").click();
  await until(() => document.querySelector(".intake-outcomes a"));
  assert.equal(updated, 1);
  assert.equal(document.querySelector(".intake-outcomes a").hash, "#downloads");
});

test("edit the built-in sound profile, copy it or restore it without changing a playlist", async (t) => {
  const s = await setup(t);
  const builtin = { ...profile(-2), builtin: true, name: "音質優先", audio_format: "flac", audio_quality: "best" };
  s.state.profiles = [builtin];
  s.state.handlers.set("POST /profiles", (values) => ({id: 4, ...values}));
  s.state.handlers.set("PUT /profiles/-2", (values) => {
    const changed = {...builtin, ...values, customized:true};
    s.state.profiles = [changed];
    return changed;
  });
  s.state.handlers.set("POST /profiles/-2/reset", () => {
    s.state.profiles = [builtin];
    return builtin;
  });
  const form = document.querySelector(".profile-editor form");
  const save = () => form.dispatchEvent(new s.dom.window.Event("submit", {cancelable:true}));
  const button = label => [...document.querySelectorAll(".profile-row button")].find(b => b.textContent === label);
  form.elements.namedItem("name").value = "new";
  save();
  await until(() => button("コピーして編集"));
  const fmt = form.elements.namedItem("audio_format");
  const quality = form.elements.namedItem("audio_quality");
  const name = form.elements.namedItem("name");
  button("編集").click();
  assert.equal(name.readOnly, true);
  assert.equal(quality.disabled, true);
  assert.equal(quality.value, "best");
  fmt.value = "mp3";
  fmt.dispatchEvent(new s.dom.window.Event("change"));
  assert.equal(quality.disabled, false);
  quality.value = "256";
  save();
  await until(() => button("初期値に戻す"));
  assert.equal(s.state.calls.find(c => c.method==="PUT").body.audio_quality, "256");
  assert.match(document.querySelector(".profile-row").textContent, /MP3 · 256 kbps/);
  button("初期値に戻す").click();
  await until(() => !button("初期値に戻す"));
  assert.equal(fmt.value, "flac");
  assert.equal(quality.disabled, true);
  button("コピーして編集").click();
  assert.equal(name.readOnly, false);
  assert.equal(name.value, "音質優先（コピー）");
  assert.equal(s.count("POST", "/profiles/apply"), 0);
  assert.equal(s.count("POST", "/profiles/-2/reset"), 1);
});

test("changing the selection invalidates a delayed redownload preview", async (t) => {
  const s = await setup(t);
  let resolve;
  s.state.handlers.set("POST /profiles/1/preview", () =>
    new Promise((done) => { resolve = done; }),
  );
  const button = (label) =>
    [...document.querySelectorAll("button")].find((b) => b.textContent === label);
  button("既存同期へ適用").click();
  await until(() => document.querySelector(".profile-targets input"));
  const item = document.querySelector(".profile-targets input");
  item.click();
  const check = button("変更内容と再取得量を確認");
  check.click();
  await until(() => resolve);
  item.click();
  resolve({ token: "b".repeat(32), sync_count: 1, redownload_count: 3, existing_bytes: 600 });
  await until(() => !check.disabled);
  assert.equal(button("この内容で適用・再取得"), undefined);
  assert.equal(document.querySelector(".profile-apply-result").textContent, "");
  assert.equal(s.count("POST", "/profiles/apply"), 0);
});

test("legacy yt-dlp limit is cleared on resume and not polled in the background", async t => {
  const s = await setup(t, { rate: {status_code:403, remaining_seconds:74} });
  const notices = [...document.querySelectorAll(".panel > .youtube-rate-notice")];
  assert.equal(notices.length, 4);
  assert.ok(notices.every(n => !n.hidden && /HTTP 403/.test(n.textContent) && /自動/.test(n.textContent)));
  await s.poll();
  assert.equal(s.state.rateReads, 1);
  Object.defineProperty(document, "hidden", {value:true, configurable:true});
  document.dispatchEvent(new s.dom.window.Event("youtube-rate-changed"));
  assert.equal(s.state.rateReads, 1);
  Object.defineProperty(document, "hidden", {value:false, configurable:true});
  s.state.rate = {status_code:null, remaining_seconds:0};
  document.dispatchEvent(new s.dom.window.Event("youtube-rate-changed"));
  await until(() => notices.every(n => n.hidden && n.textContent === ""));
  assert.equal(s.state.rateReads, 2);
});

test("each YouTube limit only appears where it applies and clears independently", async t => {
  const ready = { status_code: null, remaining_seconds: 0 };
  const quota = { status_code: 429, remaining_seconds: 90 };
  const media = { status_code: 403, remaining_seconds: 45 };
  const s = await setup(t, { rate: { ...ready, data_api: quota } });
  const downloads = [...document.querySelectorAll(".youtube-rate-notice")];
  const account = [...document.querySelectorAll(".youtube-api-notice")];
  const panel = document.getElementById("playlists-panel");
  const reload = (dl, api) => {
    s.state.rate = { ...dl, data_api: api };
    document.dispatchEvent(new s.dom.window.Event("youtube-rate-changed"));
  };
  assert.equal(account.length, 2);
  assert.ok(account.every(n => !n.hidden && /Data API HTTP 429/.test(n.textContent)));
  assert.ok(downloads.every(n => n.hidden));
  assert.match(panel.textContent, /共有URLの取得は続けられます/);
  reload(media, quota);
  await until(() => downloads.every(n => !n.hidden && /yt-dlp HTTP 403/.test(n.textContent)));
  assert.ok(account.every(n => !n.hidden));
  assert.doesNotMatch(panel.textContent, /API同期は使えます|共有URLの取得は続けられます/);
  reload(media, ready);
  await until(() => account.every(n => n.hidden && !n.textContent));
  assert.match(panel.textContent, /API同期は使えます/);
  assert.doesNotMatch(document.getElementById("left-panel").textContent, /API同期は使えます/);
  reload(ready, ready);
  await until(() => downloads.every(n => n.hidden && !n.textContent));
});
