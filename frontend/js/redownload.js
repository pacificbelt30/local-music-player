import { api } from "./api.js";
import {
  currentDownloadPreferences,
  loadDownloadPreferences,
  fileDescription,
  fileSize,
  isAudio,
  flacPolicyDescription,
  mediaDescription,
  setMedia,
  updateQuality,
} from "./download-preferences.js";

function summary(plan, single) {
  const { options, redownload_count: count, existing_bytes: bytes } = plan;
  const target = mediaDescription(options.audio_format, options.audio_quality);
  const lines = [count ? `${count}曲を ${target} で再取得` : "再取得する曲はありません"];
  if (count) {
    lines.push("現在のファイル容量　" + fileSize(bytes));
    if (plan.lower_quality_count)
      lines.push(`同じ形式で設定値が下がる曲が${plan.lower_quality_count}曲あります。`);
    const policy = flacPolicyDescription(options);
    if (policy) lines.push(policy);
    if (plan.fallback_lower_quality_count)
      lines.push(
        `代替形式で保存すると、${plan.fallback_lower_quality_count}曲は現在よりも低いビットレート設定で上書きされます。`,
      );
    if (plan.unknown_quality_count)
      lines.push(`保存時の音質が不明な${plan.unknown_quality_count}曲を含みます。`);
    if (!single && plan.examples?.length)
      lines.push(plan.examples.join("、") + (count > plan.examples.length ? " ほか" : ""));
  }
  if (plan.same_count) lines.push(`同じ設定の${plan.same_count}曲を除外しました。`);
  if (plan.excluded_count)
    lines.push(`動画・未取得・処理中など、対象外が${plan.excluded_count}件あります。`);
  return lines;
}

export function openRedownload({ format, quality, track, sync = false, playlist } = {}) {
  if (document.querySelector(".redownload-dialog")) return;
  const owner = document;
  const opener = owner.activeElement;
  const dialog = owner.createElement("dialog");
  dialog.className = "redownload-dialog";
  dialog.setAttribute("aria-labelledby", "redownload-title");
  dialog.innerHTML = `
    <div class="redownload-heading">
      <h2 id="redownload-title">保存済みの曲を再取得</h2>
      <button type="button" class="btn btn-ghost redownload-close">閉じる</button>
    </div>
    <form>
      <fieldset class="redownload-fields">
        <div class="redownload-single" hidden><strong></strong><p class="muted-hint"></p></div>
        <div class="redownload-bulk">
          <div class="redownload-heading">
            <h3>対象を選択</h3>
            <button type="button" class="text-button redownload-all" hidden>同期をすべて選択</button>
          </div>
          <div class="redownload-targets">
            <label><input type="checkbox" name="library">「ファイル」の全楽曲</label>
            <div class="redownload-syncs"></div>
          </div>
          <p class="redownload-loading muted-hint" role="status"></p>
          <button type="button" class="text-button redownload-retry" hidden>同期一覧を再読込</button>
        </div>
        <div class="preference-fields">
          <label class="syncthing-field"><span>今回の保存形式</span>
            <select name="audio_format"><option value="mp3">MP3</option><option value="flac">FLAC</option><option value="m4a">M4A</option><option value="aac">AAC</option><option value="ogg">OGG</option></select>
          </label>
          <label class="syncthing-field"><span>音声の品質</span>
            <select name="audio_quality" aria-describedby="redownload-hint"></select>
          </label>
        </div>
        <p id="redownload-hint" class="muted-hint"></p>
        <label class="redownload-force"><input type="checkbox" name="force">同じ形式・音質の曲も再取得する</label>
        <p class="muted-hint">今後の取得設定は変わりません。同じ形式なら成功時に差し替え、別の形式なら元ファイルも残します。</p>
      </fieldset>
      <div class="redownload-result" role="status" aria-live="polite"></div>
      <div class="redownload-actions">
        <button type="submit" class="btn btn-primary redownload-preview">対象と容量を確認</button>
        <button type="button" class="btn btn-primary redownload-apply" hidden>再取得を開始</button>
      </div>
    </form>`;
  const get = (selector) => dialog.querySelector(selector);
  const form = get("form");
  const notice = owner.querySelector(".panel.active > .youtube-rate-notice");
  if (notice) form.prepend(notice.cloneNode(true));
  const fields = get("fieldset");
  const fmt = form.elements.namedItem("audio_format");
  const rate = form.elements.namedItem("audio_quality");
  const hint = get("#redownload-hint");
  const result = get(".redownload-result");
  const preview = get(".redownload-preview");
  const apply = get(".redownload-apply");
  const close = get(".redownload-close");
  const syncs = get(".redownload-syncs");
  const all = get(".redownload-all");
  const checked = () => [...syncs.querySelectorAll("input:checked")].map((input) => Number(input.value));
  let plan = null,
    version = 0,
    applying = false;

  function show(lines, state = "") {
    result.className = "redownload-result " + state;
    result.replaceChildren(
      ...lines.map((text) => {
        const line = owner.createElement("p");
        line.textContent = text;
        return line;
      }),
    );
  }

  function invalidate() {
    version++;
    plan = null;
    updateQuality(fmt.value, rate, hint);
    all.textContent =
      checked().length === syncs.childElementCount ? "同期の選択を解除" : "同期をすべて選択";
    preview.hidden = false;
    const tooMany = checked().length > 500;
    preview.disabled =
      tooMany ||
      (!track && !playlist && !form.elements.namedItem("library").checked && !checked().length);
    apply.hidden = true;
    show(tooMany ? ["同期プレイリストは一度に500件まで選べます。"] : []);
  }

  async function listSyncs() {
    const loading = get(".redownload-loading");
    const retry = get(".redownload-retry");
    retry.hidden = true;
    loading.textContent = "同期一覧を読み込み中…";
    try {
      const values = await api.youtubeListSyncs();
      for (const value of values.filter((item) => isAudio(item.audio_format))) {
        const label = owner.createElement("label");
        const input = owner.createElement("input");
        input.type = "checkbox";
        input.value = String(value.id);
        label.append(input, owner.createTextNode(value.playlist_name));
        syncs.append(label);
      }
      all.hidden = syncs.childElementCount < 2 || syncs.childElementCount > 500;
      all.textContent = "同期をすべて選択";
      loading.textContent = syncs.childElementCount ? "" : "音声の同期プレイリストはありません。";
    } catch (error) {
      loading.textContent = "同期一覧を取得できませんでした。 " + error.message;
      retry.hidden = false;
    }
  }

  function setTarget(values) {
    const value = format || values.default_audio_format;
    const target = isAudio(value) ? value : "mp3";
    const bitrate = isAudio(value) ? quality || values.default_audio_quality : "320";
    setMedia(fmt, rate, target, bitrate, hint);
  }
  setTarget(currentDownloadPreferences());
  invalidate();
  if (track || playlist) {
    get(".redownload-bulk").hidden = true;
    get(".redownload-single").hidden = false;
    get(".redownload-single strong").textContent = track ? track.title : playlist.playlist_name;
    get(".redownload-single p").textContent = track
      ? "現在のファイル　" + fileDescription(track)
      : "この同期プレイリストの保存済み楽曲だけを対象にします。";
    const initial = version;
    loadDownloadPreferences()
      .then((values) => {
        if (version === initial && dialog.isConnected) setTarget(values);
      })
      .catch(() => {
        if (version === initial)
          show(["設定を取得できませんでした。今回の保存形式と音質を確認してください。"], "error-msg");
      });
  } else {
    get(".redownload-retry").addEventListener("click", listSyncs);
    all.addEventListener("click", () => {
      const select = checked().length !== syncs.childElementCount;
      for (const input of syncs.querySelectorAll("input")) input.checked = select;
      invalidate();
    });
    listSyncs();
  }
  fields.addEventListener("change", invalidate);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (preview.disabled || preview.hidden || applying) return;
    const selection = track
      ? { [sync ? "sync_track_ids" : "track_ids"]: [track.id] }
      : playlist
        ? { sync_ids: [playlist.id] }
        : { library: form.elements.namedItem("library").checked, sync_ids: checked() };
    const request = ++version;
    preview.disabled = true;
    show(["対象を確認中…"]);
    try {
      const response = await api.workspace("POST", "/redownload/preview", {
        ...selection,
        audio_format: fmt.value,
        audio_quality: rate.value,
        force: form.elements.namedItem("force").checked,
      });
      if (version !== request) return;
      plan = response;
      show(summary(plan, Boolean(track)), "is-preview");
      apply.hidden = !plan.token;
      preview.hidden = !apply.hidden;
      apply.textContent = plan.redownload_count + "曲の再取得を開始";
      if (plan.token) apply.focus();
      result.scrollIntoView?.({ block: "nearest" });
    } catch (error) {
      if (version === request) show([error.message], "error-msg");
    } finally {
      if (version === request) preview.disabled = false;
    }
  });
  apply.addEventListener("click", async () => {
    if (!plan?.token || applying) return;
    applying = fields.disabled = apply.disabled = close.disabled = true;
    show(["キューに登録中…"]);
    try {
      const { queued, dispatch_errors: failed } = await api.workspace("POST", "/redownload/apply", {
        token: plan.token,
      });
      const messages = [`${queued}曲をキューに登録しました。`];
      if (failed) messages.push(`${failed}曲を登録できませんでした。元のファイルは保持しています。`);
      messages.push(
        plan.library_count === plan.redownload_count
          ? "進捗は「ダウンロード」で確認できます。"
          : plan.library_count
            ? "進捗は「ダウンロード」と「同期」で確認できます。"
            : "進捗は「同期」で確認できます。",
      );
      show(messages, failed ? "has-warning" : "is-done");
      fields.hidden = apply.hidden = true;
      if (plan.library_count)
        owner.dispatchEvent(new owner.defaultView.CustomEvent("library-redownload"));
      if (plan.redownload_count > plan.library_count)
        owner.dispatchEvent(new owner.defaultView.CustomEvent("sync-redownload"));
      plan = null;
    } catch (error) {
      fields.disabled = false;
      invalidate();
      show([error.message, "状態を確認してから、もう一度対象を確認してください。"], "error-msg");
    } finally {
      applying = apply.disabled = close.disabled = false;
      if (fields.hidden) close.focus();
    }
  });
  function dismiss() {
    if (applying) return;
    version++;
    dialog.close?.();
    dialog.remove();
    opener?.focus?.({ preventScroll: true });
  }
  close.addEventListener("click", dismiss);
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    dismiss();
  });
  owner.body.append(dialog);
  if (dialog.showModal) dialog.showModal();
  else dialog.setAttribute("open", "");
}
