import test from "node:test";
import assert from "node:assert/strict";
import { JSDOM } from "jsdom";
import { api } from "../../frontend/js/api.js";
import { fileDescription } from "../../frontend/js/download-preferences.js";
import { openRedownload } from "../../frontend/js/redownload.js";

const tick = () => new Promise((resolve) => setImmediate(resolve));
const song = { id: 11, title: "曲名 <img>", file_format: "mp3", file_quality: "128" };
const plan = {
  token: "test",
  options: {
    audio_format: "flac",
    audio_quality: "best",
    flac_fallback: "mp3",
    flac_fallback_quality: "256",
  },
  library_count: 1,
  redownload_count: 3,
  existing_bytes: 1048576,
  unknown_quality_count: 1,
  same_count: 2,
  excluded_count: 4,
  fallback_lower_quality_count: 1,
  examples: ["例 <script>", "曲2", "曲3"],
};

function setup(t) {
  const dom = new JSDOM('<button id="opener">再取得</button>', { url: "http://localhost/" });
  const original = Object.getOwnPropertyDescriptor(globalThis, "document");
  Object.defineProperty(globalThis, "document", { value: dom.window.document, configurable: true });
  const before = { ...api };
  const calls = [];
  api.getSettings = async () => ({ default_audio_format: "mp3", default_audio_quality: "320" });
  api.youtubeListSyncs = async () => [
    { id: 21, playlist_name: "最初の同期 <img>", audio_format: "mp3" },
    { id: 22, playlist_name: "動画", audio_format: "mp4" },
    { id: 23, playlist_name: "別の同期", audio_format: "m4a" },
  ];
  api.workspace = async (method, path, values) => {
    calls.push({ method, path, values });
    return path.endsWith("preview") ? plan : { queued: 3, dispatch_errors: 0 };
  };
  const get = (selector) => document.querySelector(selector);
  get("#opener").focus();
  t.after(() => {
    dom.window.close();
    Object.assign(api, before);
    if (original) Object.defineProperty(globalThis, "document", original);
    else delete globalThis.document;
  });
  return {
    get,
    calls,
    click: (selector) => get(selector).click(),
    change: (name, value) => {
      const select = get('[name="' + name + '"]');
      select.value = value;
      select.dispatchEvent(new dom.window.Event("change", { bubbles: true }));
    },
  };
}

test("review only selected audio playlists and library, then confirm once with the reviewed token", async (t) => {
  const { get, calls, click } = setup(t);
  const events = [];
  for (const name of ["library-redownload", "sync-redownload"])
    document.addEventListener(name, () => events.push(name));
  openRedownload({ format: "flac", quality: "best" });
  await tick();
  assert.equal(get(".redownload-syncs").childElementCount, 2);
  assert.equal(get("img"), null);
  assert.equal(get("[name=audio_quality]").disabled, true);
  assert.equal(get(".redownload-preview").disabled, true);
  click(".redownload-all");
  click(".redownload-all");
  assert.equal(get(".redownload-preview").disabled, true);
  click(".redownload-all");
  click("[name=library]");
  click(".redownload-preview");
  click(".redownload-preview");
  await tick();
  assert.deepEqual(calls, [
    {
      method: "POST",
      path: "/redownload/preview",
      values: {
        library: true,
        sync_ids: [21, 23],
        audio_format: "flac",
        audio_quality: "best",
        force: false,
      },
    },
  ]);
  const review = get(".redownload-result").textContent;
  for (const text of [
    "3曲",
    "1 MB",
    "MP3 · 256 kbps",
    "1曲は現在よりも低い",
    "不明な1曲",
    "同じ設定の2曲",
    "4件",
    "例 <script>",
  ])
    assert.ok(review.includes(text), review);
  assert.equal(get("script"), null);
  click(".redownload-apply");
  click(".redownload-apply");
  click(".redownload-close");
  assert.ok(get("dialog"));
  await tick();
  assert.deepEqual(calls[1], { method: "POST", path: "/redownload/apply", values: { token: "test" } });
  assert.equal(calls.length, 2);
  assert.deepEqual(events, ["library-redownload", "sync-redownload"]);
  assert.match(get(".redownload-result").textContent, /3曲をキュー/);
  click(".redownload-close");
  assert.equal(get("dialog"), null);
  assert.equal(document.activeElement, get("#opener"));
});

for (const sync of [true, false]) {
  test(
    "single " + (sync ? "playlist" : "library") + " track adopts saved quality without fetching lists",
    async (t) => {
      const { get, calls, click } = setup(t);
      let read = false;
      api.youtubeListSyncs = async () => {
        read = true;
        return [];
      };
      openRedownload({ track: song, sync });
      await tick();
      assert.equal(read, false);
      assert.equal(get(".redownload-bulk").hidden, true);
      assert.equal(get("img"), null);
      assert.match(get(".redownload-single").textContent, /128 kbps/);
      assert.equal(get("[name=audio_quality]").value, "320");
      click("[name=force]");
      click(".redownload-preview");
      await tick();
      assert.deepEqual(calls[0].values, {
        [sync ? "sync_track_ids" : "track_ids"]: [11],
        audio_format: "mp3",
        audio_quality: "320",
        force: true,
      });
      click("[name=force]");
      assert.ok(get(".redownload-apply").hidden);
      assert.equal(get(".redownload-result").textContent, "");
    },
  );
}

test("a stale preview or delayed defaults cannot replace an explicit format choice", async (t) => {
  const { get, click, change } = setup(t);
  let resolvePreview, resolveDefaults;
  api.getSettings = () =>
    new Promise((resolve) => {
      resolveDefaults = resolve;
    });
  api.workspace = () =>
    new Promise((resolve) => {
      resolvePreview = resolve;
    });
  openRedownload({ track: song });
  click(".redownload-preview");
  change("audio_format", "ogg");
  change("audio_quality", "224");
  resolveDefaults({ default_audio_format: "flac", default_audio_quality: "best" });
  resolvePreview(plan);
  await tick();
  assert.equal(get("[name=audio_format]").value, "ogg");
  assert.equal(get("[name=audio_quality]").value, "224");
  assert.ok(get(".redownload-apply").hidden);
  assert.equal(get(".redownload-result").textContent, "");
  assert.equal(get(".redownload-preview").disabled, false);
});

test("empty selection and failed plan cannot enqueue; errors allow a fresh preview", async (t) => {
  const { get, click } = setup(t);
  let checks = 0;
  api.workspace = async (_method, path) => {
    if (path.endsWith("apply")) throw Error("対象が変わりました");
    if (++checks === 1) throw Error("offline");
    if (checks === 2) return { ...plan, redownload_count: 0, token: null };
    return plan;
  };
  openRedownload({ track: song });
  click(".redownload-preview");
  await tick();
  assert.match(get(".redownload-result").textContent, /offline/);
  click(".redownload-preview");
  await tick();
  assert.match(get(".redownload-result").textContent, /再取得する曲はありません/);
  assert.ok(get(".redownload-apply").hidden);
  click("[name=force]");
  click(".redownload-preview");
  await tick();
  click(".redownload-apply");
  await tick();
  assert.equal(get("fieldset").disabled, false);
  assert.match(get(".redownload-result").textContent, /対象が変わりました/);
  assert.ok(get(".redownload-apply").hidden);
  assert.ok(!get(".redownload-preview").hidden);
});

test("unavailable sync list still allows library review and a partial dispatch is reported", async (t) => {
  const { get, click } = setup(t);
  api.youtubeListSyncs = async () => {
    throw Error("offline");
  };
  api.workspace = async (_, path) =>
    path.endsWith("preview") ? { ...plan, library_count: 3 } : { queued: 2, dispatch_errors: 1 };
  openRedownload({ format: "mp4", quality: "best" });
  await tick();
  assert.equal(get("[name=audio_format]").value, "mp3");
  assert.equal(get("[name=audio_quality]").value, "320");
  assert.ok(!get(".redownload-retry").hidden);
  click("[name=library]");
  click(".redownload-preview");
  await tick();
  click(".redownload-apply");
  await tick();
  assert.match(get(".redownload-result").textContent, /2曲をキュー.*1曲を登録できません/);
});

test("saved media distinguishes targets, measured bitrate and an actual fallback", () => {
  assert.equal(fileDescription({ ...song, file_bitrate_kbps: 128 }), "MP3 · 128 kbps");
  assert.match(
    fileDescription({ ...song, file_bitrate_kbps: 117, fallback_from: "flac" }),
    /128 kbps.*実測 117 kbps.*FLACから代替保存/,
  );
  assert.equal(fileDescription({ file_format: "flac", file_quality: "best" }), "FLAC · 可逆圧縮");
  assert.equal(fileDescription({ file_format: "mp3" }), "MP3");
});
